#!/usr/bin/env python3
"""
Reading Scout — a personal reading agent that learns what you care about
from your conversations, then finds articles connecting to your thinking.

Architecture:
  1. Theme-mining agents extract what you're actively thinking about
  2. Source-scanning agents search 7 sources for matching content
  3. A 5-factor scoring engine ranks every candidate
  4. A connection writer explains WHY each article matters to you
  5. A feedback loop reweights everything based on your engagement

Usage:
    python reading_scout.py run                    # full pipeline
    python reading_scout.py run --dry-run          # no notifications
    python reading_scout.py queue                  # show current queue
    python reading_scout.py feedback <id> read|discussed|saved|skipped [note]
    python reading_scout.py learn                  # recalculate preferences
    python reading_scout.py stats                  # engagement stats
    python reading_scout.py themes                 # show active themes
    python reading_scout.py ingest <url> [-c "comment"]  # manually share a link
"""

import argparse
import datetime
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

# ── Load Config ──
try:
    import config
except ImportError:
    print("ERROR: config.py not found. Copy config.example.py to config.py and customize it.")
    sys.exit(1)

DATABASE_PATH = getattr(config, "DATABASE_PATH", Path("reading_scout.db"))
MEETING_TRANSCRIPTS_DIR = getattr(config, "MEETING_TRANSCRIPTS_DIR", Path.home() / "meetings")
CONTENT_ARCHIVE = getattr(config, "CONTENT_ARCHIVE", Path.home() / "content" / "posts.json")
SHARED_LINKS_DIR = getattr(config, "SHARED_LINKS_DIR", Path.home() / "shared-links")

MAX_THEMES = getattr(config, "MAX_THEMES", 20)
THEME_DECAY_DAYS = getattr(config, "THEME_DECAY_DAYS", 14)
MIN_MENTIONS_FOR_KEEP = getattr(config, "MIN_MENTIONS_FOR_KEEP", 2)
MAX_FINDS_PER_RUN = getattr(config, "MAX_FINDS_PER_RUN", 25)
MIN_CONNECTION_SCORE = getattr(config, "MIN_CONNECTION_SCORE", 0.25)
MAX_ARTICLE_AGE_DAYS = getattr(config, "MAX_ARTICLE_AGE_DAYS", 14)

BIG_DROP_KEYWORDS = getattr(config, "BIG_DROP_KEYWORDS", {"anthropic", "openai"})
BIG_DROP_HN_POINTS = getattr(config, "BIG_DROP_HN_POINTS", 200)
SKIP_TITLE_KEYWORDS = getattr(config, "SKIP_TITLE_KEYWORDS", set())
RSS_FEEDS = getattr(config, "RSS_FEEDS", [])
REDDIT_SUBREDDITS = getattr(config, "REDDIT_SUBREDDITS", [])
ARXIV_CATEGORIES = getattr(config, "ARXIV_CATEGORIES", ["cs.CY", "cs.HC", "cs.CL"])
PILLAR_THEMES = getattr(config, "PILLAR_THEMES", [])

CLAUDE_MODEL = getattr(config, "CLAUDE_MODEL", "haiku")
CLAUDE_BUDGET = getattr(config, "CLAUDE_BUDGET_PER_CALL", 0.10)
CLAUDE_TIMEOUT = getattr(config, "CLAUDE_TIMEOUT", 60)
NOTIFICATION_METHOD = getattr(config, "NOTIFICATION_METHOD", "print")


# ── Schema ──

def init_tables(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS scout_themes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            theme_text TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_ref TEXT,
            source_quote TEXT,
            source_person TEXT,
            first_seen TEXT DEFAULT (datetime('now')),
            last_seen TEXT DEFAULT (datetime('now')),
            mention_count INTEGER DEFAULT 1,
            active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_scout_themes_active
            ON scout_themes(active, last_seen DESC);

        CREATE TABLE IF NOT EXISTS scout_finds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE,
            title TEXT NOT NULL,
            author TEXT,
            source_type TEXT,
            summary TEXT,
            connection_text TEXT,
            connected_theme_ids TEXT,
            connection_score REAL DEFAULT 0,
            read_time_min INTEGER DEFAULT 5,
            published_at TEXT,
            status TEXT DEFAULT 'queued',
            surfaced_at TEXT,
            feedback_at TEXT,
            feedback_note TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_scout_finds_status ON scout_finds(status);
        CREATE INDEX IF NOT EXISTS idx_scout_finds_score ON scout_finds(connection_score DESC);

        CREATE TABLE IF NOT EXISTS scout_forwards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            title TEXT,
            user_comment TEXT,
            themes_extracted TEXT,
            processed INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS scout_prefs (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS scout_engagement (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            find_id INTEGER REFERENCES scout_finds(id),
            action TEXT NOT NULL,
            note TEXT,
            theme_ids TEXT,
            source_type TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_scout_engagement_created
            ON scout_engagement(created_at);
    """)


def get_db():
    conn = sqlite3.connect(str(DATABASE_PATH))
    init_tables(conn)
    return conn


# ── HTTP Helper ──

def _http_get(url, timeout=15, accept="application/json"):
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "ReadingScout/1.0 (personal research tool)",
            "Accept": accept,
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except Exception as e:
        print("  [warn] %s — %s" % (url[:60], e), file=sys.stderr)
        return ""


# ── Claude Caller ──

def call_claude(prompt, with_tools=False, budget=None, timeout_sec=None):
    """Call Claude via the Claude CLI. Install: npm install -g @anthropic-ai/claude-code"""
    if budget is None:
        budget = CLAUDE_BUDGET
    if timeout_sec is None:
        timeout_sec = CLAUDE_TIMEOUT

    cmd = [
        "claude",
        "-p",
        "--model", CLAUDE_MODEL,
        "--no-session-persistence",
        "--max-budget-usd", str(budget),
    ]
    if with_tools:
        cmd.extend([
            "--allowedTools", "Read,Bash(sqlite3*),Bash(grep*),Bash(cat*),Bash(ls*),Bash(head*),Grep,Glob",
        ])
    else:
        cmd.extend(["--tools", ""])

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)

    try:
        result = subprocess.run(
            cmd, input=prompt, capture_output=True, text=True,
            timeout=timeout_sec + 120, env=env,
        )
        if result.returncode != 0:
            print("Claude exited %d: %s" % (result.returncode, result.stderr[:300]),
                  file=sys.stderr)
            return ""
        return result.stdout.strip()
    except Exception as e:
        print("Claude call failed: %s" % e, file=sys.stderr)
        return ""


def run_agent(name, prompt, with_tools=True, budget=0.40, timeout_sec=180):
    """Run a named agent with logging."""
    start = datetime.datetime.now()
    print("  >> %s starting..." % name, file=sys.stderr)
    result = call_claude(prompt, with_tools=with_tools, budget=budget, timeout_sec=timeout_sec)
    elapsed = (datetime.datetime.now() - start).total_seconds()
    status = "finished (%.1fs, %d chars)" if result else "failed (%.1fs)"
    print("  << %s %s" % (name, status % (elapsed, len(result)) if result else status % elapsed),
          file=sys.stderr)
    return result


# ════════════════════════════════════════════════
# THEME-MINING AGENTS
# ════════════════════════════════════════════════

def agent_meeting_miner():
    """Extract themes from recent meeting/call transcripts."""
    transcript_dir = str(MEETING_TRANSCRIPTS_DIR)
    return run_agent("Meeting Miner", """You are analyzing recent call/meeting transcripts to extract specific intellectual themes being actively explored.

YOUR TASK: Read the most recent meeting transcripts (last 7 days) from %s
Use the Read tool to read the 5-8 most recent .md files (sorted by filename, newest first).

Look for SPECIFIC positions, tensions, and questions being discussed — NOT generic topics.

Good examples:
- "The gap between AI adoption hype and actual workplace integration is growing"
- "Productive struggle is the key variable in whether AI tutoring helps or hurts"
- "Personal brand is ascending over company brand as career insurance"

Bad examples (DO NOT return these):
- "AI education"
- "Future of work"
- "Content creation"

For each theme, report:
THEME: [1-2 sentence specific position/tension/question]
QUOTE: [verbatim or near-verbatim quote from the conversation]
PERSON: [who was being talked to]

Extract 5-10 themes. Prioritize themes that appear across multiple calls.

CRITICAL: Use EXACTLY this format for each theme:
THEME: [specific position/tension in 1-2 sentences]
QUOTE: [verbatim quote]
PERSON: [who was being talked to]""" % transcript_dir)


def agent_content_miner():
    """Extract themes from content you create (posts, scripts, notes)."""
    content_path = str(CONTENT_ARCHIVE)
    return run_agent("Content Miner", """You are analyzing recent content to extract specific intellectual positions being taken publicly.

YOUR TASK: Read the content archive at %s
It may be a JSON array or directory of files. Focus on the 10-15 most RECENT entries.

Look for SPECIFIC positions being taken — these are public-facing ideas.

For each theme:
THEME: [1-2 sentence specific position]
QUOTE: [key phrase from the content]

Extract 5-8 themes. Focus on ideas with the most conviction or detail.

CRITICAL: Use EXACTLY this format:
THEME: [specific position in 1-2 sentences]
QUOTE: [key phrase from the content]""" % content_path)


def agent_shares_parser():
    """Extract themes from recently shared/forwarded links."""
    db_path = str(DATABASE_PATH)
    links_dir = str(SHARED_LINKS_DIR)
    return run_agent("Shares Parser", """You are analyzing links that were recently forwarded/shared — these represent the HIGHEST signal of current interests.

YOUR TASK: Check two places:

1. Query the scout_forwards table:
   sqlite3 '%s' "SELECT url, title, user_comment, created_at FROM scout_forwards ORDER BY created_at DESC LIMIT 15"

2. Check %s for recent .md files and grep for http links.

For each forwarded link, extract what intellectual theme it connects to.

For each theme:
THEME: [1-2 sentence description of the interest]
SOURCE: [URL or title that was forwarded]
COMMENT: [what was said about it, if anything]

Extract 3-8 themes.

CRITICAL: Use EXACTLY this format:
THEME: [specific interest in 1-2 sentences]
SOURCE: [URL or title]
COMMENT: [what was said about it]""" % (db_path, links_dir))


# ════════════════════════════════════════════════
# THEME PROCESSING
# ════════════════════════════════════════════════

def parse_agent_themes(agent_output):
    """Parse THEME:/QUOTE:/PERSON: format from agent output."""
    themes = []
    current = {}

    for line in agent_output.split("\n"):
        line = line.strip()
        if not line:
            continue

        tm = re.match(r'(?:\d+\.\s*)?(?:\*\*)?(?:-\s*)?THEME:?\s*(?:\*\*)?\s*(.+)', line, re.IGNORECASE)
        if tm:
            if current.get("theme"):
                themes.append(current)
            current = {"theme": tm.group(1).strip().strip('"').strip('*')}
            continue

        for key, pattern in [("quote", "QUOTE"), ("person", "PERSON"),
                             ("source", "SOURCE"), ("comment", "COMMENT"), ("views", "VIEWS")]:
            m = re.match(r'(?:\*\*)?(?:-\s*)?%s:?\s*(?:\*\*)?\s*(.+)' % pattern, line, re.IGNORECASE)
            if m:
                current[key] = m.group(1).strip().strip('"').strip('*')
                break

    if current.get("theme"):
        themes.append(current)
    return themes


def upsert_themes(parsed_themes, source_type):
    """Upsert parsed themes into DB. Returns count of new themes."""
    conn = get_db()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0

    existing = conn.execute(
        "SELECT id, theme_text FROM scout_themes WHERE active = 1"
    ).fetchall()

    for t in parsed_themes:
        theme_text = t.get("theme", "").strip()
        if not theme_text or len(theme_text) < 20:
            continue

        # Deduplicate by word overlap (Jaccard similarity)
        matched_id = None
        theme_words = set(theme_text.lower().split())
        for row in existing:
            existing_words = set(row[1].lower().split())
            overlap = len(theme_words & existing_words)
            union = len(theme_words | existing_words)
            if union > 0 and overlap / union > 0.35:
                matched_id = row[0]
                break

        quote = t.get("quote", t.get("comment", ""))
        person = t.get("person", t.get("source", ""))

        if matched_id:
            conn.execute("""
                UPDATE scout_themes
                SET mention_count = mention_count + 1, last_seen = ?,
                    source_quote = CASE WHEN length(?) > length(COALESCE(source_quote, ''))
                                       THEN ? ELSE source_quote END
                WHERE id = ?
            """, (now, quote, quote, matched_id))
        else:
            conn.execute("""
                INSERT INTO scout_themes (theme_text, source_type, source_quote,
                    source_person, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (theme_text, source_type, quote[:300], person[:100], now, now))
            inserted += 1

    conn.commit()
    return inserted


def decay_stale_themes():
    """Deactivate themes not seen in THEME_DECAY_DAYS with few mentions."""
    conn = get_db()
    cutoff = (
        datetime.datetime.now() - datetime.timedelta(days=THEME_DECAY_DAYS)
    ).strftime("%Y-%m-%d %H:%M:%S")
    result = conn.execute("""
        UPDATE scout_themes SET active = 0
        WHERE active = 1 AND last_seen < ? AND mention_count < ?
    """, (cutoff, MIN_MENTIONS_FOR_KEEP))
    conn.commit()
    return result.rowcount


def enforce_theme_cap():
    """Hard cap: deactivate lowest-signal themes if over MAX_THEMES."""
    conn = get_db()
    active_count = conn.execute(
        "SELECT COUNT(*) FROM scout_themes WHERE active = 1"
    ).fetchone()[0]
    if active_count <= MAX_THEMES:
        return 0
    excess = active_count - MAX_THEMES
    result = conn.execute("""
        UPDATE scout_themes SET active = 0
        WHERE id IN (
            SELECT id FROM scout_themes
            WHERE active = 1 AND source_type != 'pillar'
            ORDER BY mention_count ASC, last_seen ASC
            LIMIT ?
        )
    """, (excess,))
    conn.commit()
    return result.rowcount


def seed_pillar_themes():
    """Seed permanent pillar themes from config (if any)."""
    if not PILLAR_THEMES:
        return
    conn = get_db()
    for theme_text in PILLAR_THEMES:
        existing = conn.execute(
            "SELECT id FROM scout_themes WHERE theme_text = ? AND source_type = 'pillar'",
            (theme_text,)
        ).fetchone()
        if not existing:
            conn.execute("""
                INSERT INTO scout_themes (theme_text, source_type, mention_count, active)
                VALUES (?, 'pillar', 999, 1)
            """, (theme_text,))
    conn.commit()


def load_active_themes():
    conn = get_db()
    rows = conn.execute("""
        SELECT id, theme_text, source_type, source_quote, source_person,
               mention_count, last_seen
        FROM scout_themes WHERE active = 1
        ORDER BY mention_count DESC, last_seen DESC
    """).fetchall()
    return [dict(zip(
        ["id", "theme_text", "source_type", "source_quote", "source_person",
         "mention_count", "last_seen"], row
    )) for row in rows]


# ════════════════════════════════════════════════
# SOURCE-SCANNING AGENTS
# ════════════════════════════════════════════════

def _theme_to_queries(theme_text):
    """Convert a theme into 1-2 search queries."""
    words = re.findall(r'\b[a-zA-Z]{3,}\b', theme_text.lower())
    stopwords = {
        "about", "being", "before", "between", "there", "their", "these",
        "those", "where", "which", "while", "would", "could", "should",
        "that", "this", "with", "from", "have", "what", "when", "into",
        "need", "instead", "every", "just", "more", "also", "like",
        "going", "want", "give", "take", "real", "thing", "than",
        "not", "the", "and", "for", "are", "but", "all", "can",
        "will", "your", "you", "she", "her", "his", "our", "its",
        "making", "actually", "choosing", "whether", "distinction",
    }
    words = [w for w in words if w not in stopwords]
    if len(words) < 2:
        return []
    scored = [(w, len(w) / 20.0) for w in words]
    scored.sort(key=lambda x: x[1], reverse=True)
    seen = set()
    unique = []
    for w, s in scored:
        if w not in seen:
            seen.add(w)
            unique.append(w)
    queries = [" ".join(unique[:3])]
    if len(unique) > 3:
        queries.append(" ".join(unique[1:4]))
    return queries


def agent_hn_scanner(themes):
    """Search Hacker News via Algolia API."""
    two_weeks_ago = int(
        (datetime.datetime.now() - datetime.timedelta(days=14)).timestamp()
    )
    items = []
    seen = set()

    for theme in themes[:8]:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries:
            url = (
                "https://hn.algolia.com/api/v1/search"
                "?query=%s&tags=story"
                "&numericFilters=created_at_i>%d"
                "&hitsPerPage=8" % (urllib.parse.quote(query), two_weeks_ago)
            )
            data = _http_get(url)
            if not data:
                continue
            try:
                for hit in json.loads(data).get("hits", []):
                    obj_id = hit.get("objectID")
                    if obj_id in seen or not hit.get("title") or hit.get("points", 0) < 2:
                        continue
                    seen.add(obj_id)
                    hn_ts = hit.get("created_at_i")
                    pub_at = datetime.datetime.fromtimestamp(hn_ts).isoformat() if hn_ts else None
                    items.append({
                        "title": hit["title"],
                        "url": hit.get("url") or "https://news.ycombinator.com/item?id=%s" % obj_id,
                        "source_type": "hn",
                        "author": hit.get("author", ""),
                        "summary": "%d points, %d comments" % (hit.get("points", 0), hit.get("num_comments", 0)),
                        "read_time_min": 6,
                        "theme_id": theme["id"],
                        "published_at": pub_at,
                    })
            except (json.JSONDecodeError, KeyError):
                continue
            time.sleep(0.5)

    print("  [HN] %d candidates" % len(items), file=sys.stderr)
    return items


def agent_reddit_scanner(themes):
    """Search Reddit for theme-connected discussions."""
    items = []
    seen = set()

    for theme in themes[:6]:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries[:1]:
            url = (
                "https://www.reddit.com/search.json"
                "?q=%s&sort=relevance&t=month&limit=5"
                % urllib.parse.quote(query)
            )
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                })
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = resp.read().decode("utf-8")
            except Exception as e:
                print("  [warn] Reddit: %s" % e, file=sys.stderr)
                data = ""
            if not data:
                continue
            try:
                listing = json.loads(data)
                for child in listing.get("data", {}).get("children", []):
                    post = child.get("data", {})
                    post_id = post.get("id", "")
                    if post_id in seen or not post.get("title"):
                        continue
                    seen.add(post_id)
                    score = post.get("score", 0)
                    if score < 10:
                        continue
                    created_utc = post.get("created_utc")
                    pub_at = datetime.datetime.fromtimestamp(created_utc).isoformat() if created_utc else None
                    items.append({
                        "title": post["title"][:200],
                        "url": "https://reddit.com%s" % post.get("permalink", ""),
                        "source_type": "reddit",
                        "author": "r/%s" % post.get("subreddit", ""),
                        "summary": "%d upvotes, %d comments" % (score, post.get("num_comments", 0)),
                        "read_time_min": 5,
                        "theme_id": theme["id"],
                        "published_at": pub_at,
                    })
            except (json.JSONDecodeError, KeyError):
                continue
            time.sleep(1)

    print("  [Reddit] %d candidates" % len(items), file=sys.stderr)
    return items


def agent_youtube_scanner(themes):
    """Search YouTube via Data API v3."""
    items = []
    seen = set()
    api_key = os.environ.get("YOUTUBE_API_KEY", "")
    if not api_key:
        print("  [YouTube] No YOUTUBE_API_KEY set, skipping", file=sys.stderr)
        return items

    for theme in themes[:6]:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries[:1]:
            url = (
                "https://www.googleapis.com/youtube/v3/search"
                "?part=snippet&type=video&maxResults=5"
                "&order=relevance&publishedAfter=%s"
                "&q=%s&key=%s" % (
                    (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%dT00:00:00Z"),
                    urllib.parse.quote(query),
                    api_key,
                )
            )
            data = _http_get(url)
            if not data:
                continue
            try:
                for item in json.loads(data).get("items", []):
                    vid = item.get("id", {}).get("videoId", "")
                    snippet = item.get("snippet", {})
                    title = snippet.get("title", "")
                    if vid in seen or not title:
                        continue
                    seen.add(vid)
                    pub_at = snippet.get("publishedAt", "")[:19] or None
                    items.append({
                        "title": title[:200],
                        "url": "https://youtube.com/watch?v=%s" % vid,
                        "source_type": "youtube",
                        "author": snippet.get("channelTitle", ""),
                        "summary": snippet.get("description", "")[:150],
                        "read_time_min": 10,
                        "theme_id": theme["id"],
                        "published_at": pub_at,
                    })
            except (json.JSONDecodeError, KeyError):
                continue
            time.sleep(0.5)

    print("  [YouTube] %d candidates" % len(items), file=sys.stderr)
    return items


def agent_academic_scanner(themes):
    """Search arXiv for theme-connected papers."""
    items = []
    seen = set()
    cat_filter = "+AND+(" + "+OR+".join("cat:%s" % c for c in ARXIV_CATEGORIES) + ")"

    for theme in themes[:6]:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries[:1]:
            arxiv_url = (
                "http://export.arxiv.org/api/query"
                "?search_query=%s%s"
                "&sortBy=submittedDate&sortOrder=descending&max_results=2"
                % (urllib.parse.quote("all:%s" % query), cat_filter)
            )
            data = _http_get(arxiv_url, accept="application/xml")
            if data:
                try:
                    root = ET.fromstring(data)
                    ns = {"atom": "http://www.w3.org/2005/Atom"}
                    for entry in root.findall("atom:entry", ns):
                        title_el = entry.find("atom:title", ns)
                        title = title_el.text.strip().replace("\n", " ") if title_el is not None else ""
                        if not title or title.lower() in seen:
                            continue
                        if any(kw in title.lower() for kw in SKIP_TITLE_KEYWORDS):
                            continue
                        seen.add(title.lower())
                        authors = entry.findall("atom:author/atom:name", ns)
                        first_author = authors[0].text if authors else "Unknown"
                        et_al = " et al." if len(authors) > 1 else ""
                        summary_el = entry.find("atom:summary", ns)
                        abstract = summary_el.text.strip().replace("\n", " ")[:300] if summary_el is not None else ""
                        # Require keyword overlap
                        theme_words = set(re.findall(r'\b[a-z]{4,}\b', theme["theme_text"].lower()))
                        abstract_words = set(re.findall(r'\b[a-z]{4,}\b', abstract.lower()))
                        if not (theme_words & abstract_words):
                            continue
                        id_el = entry.find("atom:id", ns)
                        pub_el = entry.find("atom:published", ns)
                        pub_at = pub_el.text[:19] if pub_el is not None and pub_el.text else None
                        items.append({
                            "title": title[:200],
                            "url": id_el.text if id_el is not None else "",
                            "source_type": "arxiv",
                            "author": "%s%s" % (first_author, et_al),
                            "summary": abstract.split(". ")[0][:200] if abstract else "",
                            "read_time_min": 12,
                            "theme_id": theme["id"],
                            "published_at": pub_at,
                        })
                except Exception:
                    pass
            time.sleep(1)

    print("  [Academic] %d candidates" % len(items), file=sys.stderr)
    return items


def agent_rss_scanner(themes):
    """Scan curated RSS feeds."""
    items = []
    seen = set()
    cutoff = datetime.datetime.now() - datetime.timedelta(days=MAX_ARTICLE_AGE_DAYS)

    for feed_url, feed_name in RSS_FEEDS:
        data = _http_get(feed_url, timeout=10, accept="application/xml")
        if not data:
            continue
        try:
            root = ET.fromstring(data)
            entries = root.findall(".//item") or root.findall(
                ".//{http://www.w3.org/2005/Atom}entry"
            )
            for entry in entries[:10]:
                title_el = entry.find("title")
                link_el = entry.find("link")
                desc_el = entry.find("description")
                pubdate_el = entry.find("pubDate")
                # Atom fallback
                if title_el is None:
                    title_el = entry.find("{http://www.w3.org/2005/Atom}title")
                if link_el is None:
                    link_el = entry.find("{http://www.w3.org/2005/Atom}link")
                if pubdate_el is None:
                    pubdate_el = entry.find("{http://www.w3.org/2005/Atom}published") or \
                                 entry.find("{http://www.w3.org/2005/Atom}updated")

                published_at = None
                if pubdate_el is not None and pubdate_el.text:
                    try:
                        from email.utils import parsedate_to_datetime
                        published_at = parsedate_to_datetime(pubdate_el.text)
                        if published_at.tzinfo:
                            published_at = published_at.replace(tzinfo=None)
                        if published_at < cutoff:
                            continue
                    except Exception:
                        try:
                            published_at = datetime.datetime.fromisoformat(
                                pubdate_el.text.replace("Z", "+00:00")
                            ).replace(tzinfo=None)
                            if published_at < cutoff:
                                continue
                        except Exception:
                            pass

                title = ""
                if title_el is not None and title_el.text:
                    title = title_el.text.strip()[:200]
                if not title or title.lower() in seen:
                    continue
                seen.add(title.lower())

                url = ""
                if link_el is not None:
                    url = link_el.text or link_el.get("href", "")

                description = ""
                if desc_el is not None and desc_el.text:
                    description = re.sub(r'<[^>]+>', '', desc_el.text)[:200]

                items.append({
                    "title": title, "url": url.strip(), "source_type": "rss",
                    "author": feed_name, "summary": description,
                    "read_time_min": 8, "theme_id": None,
                    "published_at": published_at.isoformat() if published_at else None,
                })
        except Exception as e:
            print("  [warn] RSS %s: %s" % (feed_name[:20], e), file=sys.stderr)

    print("  [RSS] %d candidates" % len(items), file=sys.stderr)
    return items


def agent_google_news_scanner(themes):
    """Search Google News RSS (free, no API key)."""
    items = []
    seen = set()

    for theme in themes[:8]:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries[:1]:
            url = (
                "https://news.google.com/rss/search"
                "?q=%s&hl=en-US&gl=US&ceid=US:en"
                % urllib.parse.quote(query)
            )
            data = _http_get(url, timeout=10, accept="application/xml")
            if not data:
                continue
            try:
                root = ET.fromstring(data)
                for item_el in root.findall(".//item")[:5]:
                    title_el = item_el.find("title")
                    link_el = item_el.find("link")
                    pubdate_el = item_el.find("pubDate")
                    source_el = item_el.find("source")

                    title = title_el.text.strip() if title_el is not None and title_el.text else ""
                    if not title or title.lower() in seen:
                        continue
                    if any(kw in title.lower() for kw in SKIP_TITLE_KEYWORDS):
                        continue
                    seen.add(title.lower())

                    link = link_el.text.strip() if link_el is not None and link_el.text else ""
                    source_name = source_el.text.strip() if source_el is not None and source_el.text else "Google News"

                    published_at = None
                    if pubdate_el is not None and pubdate_el.text:
                        try:
                            from email.utils import parsedate_to_datetime
                            published_at = parsedate_to_datetime(pubdate_el.text)
                            if published_at.tzinfo:
                                published_at = published_at.replace(tzinfo=None)
                            if published_at < datetime.datetime.now() - datetime.timedelta(days=MAX_ARTICLE_AGE_DAYS):
                                continue
                        except Exception:
                            pass

                    items.append({
                        "title": title[:200], "url": link, "source_type": "google_news",
                        "author": source_name[:50], "summary": "via %s" % source_name,
                        "read_time_min": 7, "theme_id": theme["id"],
                        "published_at": published_at.isoformat() if published_at else None,
                    })
            except Exception:
                continue
            time.sleep(0.3)

    print("  [Google News] %d candidates" % len(items), file=sys.stderr)
    return items


def agent_openalex_scanner(themes):
    """Search OpenAlex for academic papers (free, no API key)."""
    items = []
    seen = set()
    six_months_ago = (datetime.datetime.now() - datetime.timedelta(days=180)).strftime("%Y-%m-%d")

    for theme in themes[:6]:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries[:1]:
            url = (
                "https://api.openalex.org/works"
                "?search=%s&per_page=3"
                "&sort=cited_by_count:desc"
                "&filter=from_publication_date:%s,is_oa:true"
                "&select=id,title,authorships,publication_date,cited_by_count,"
                "abstract_inverted_index,primary_location"
                % (urllib.parse.quote(query), six_months_ago)
            )
            data = _http_get(url, timeout=15)
            if not data:
                continue
            try:
                result = json.loads(data)
                for work in result.get("results", []):
                    title = work.get("title", "")
                    if not title or title.lower() in seen:
                        continue
                    if any(kw in title.lower() for kw in SKIP_TITLE_KEYWORDS):
                        continue
                    seen.add(title.lower())

                    # Reconstruct abstract from inverted index
                    abstract = ""
                    inv_idx = work.get("abstract_inverted_index")
                    if inv_idx:
                        word_positions = []
                        for word, positions in inv_idx.items():
                            for pos in positions:
                                word_positions.append((pos, word))
                        word_positions.sort()
                        abstract = " ".join(w for _, w in word_positions)[:300]

                    theme_words = set(re.findall(r'\b[a-z]{4,}\b', theme["theme_text"].lower()))
                    abstract_words = set(re.findall(r'\b[a-z]{4,}\b', (title + " " + abstract).lower()))
                    if not (theme_words & abstract_words):
                        continue

                    authorships = work.get("authorships", [])
                    first_author = authorships[0].get("author", {}).get("display_name", "Unknown") if authorships else "Unknown"
                    et_al = " et al." if len(authorships) > 1 else ""

                    paper_url = ""
                    loc = work.get("primary_location", {})
                    if loc:
                        paper_url = loc.get("pdf_url", "") or loc.get("landing_page_url", "")
                    if not paper_url:
                        paper_url = work.get("id", "")

                    items.append({
                        "title": title[:200], "url": paper_url,
                        "source_type": "openalex",
                        "author": "%s%s" % (first_author, et_al),
                        "summary": (abstract.split(". ")[0][:200] if abstract else "") +
                                   (" (%d citations)" % work.get("cited_by_count", 0) if work.get("cited_by_count", 0) > 0 else ""),
                        "read_time_min": 12, "theme_id": theme["id"],
                        "published_at": work.get("publication_date"),
                    })
            except (json.JSONDecodeError, KeyError):
                continue
            time.sleep(0.3)

    print("  [OpenAlex] %d candidates" % len(items), file=sys.stderr)
    return items


# ════════════════════════════════════════════════
# SCORING + FEEDBACK LOOP
# ════════════════════════════════════════════════

def load_prefs():
    conn = get_db()
    prefs = {}
    rows = conn.execute("SELECT key, value FROM scout_prefs").fetchall()
    for row in rows:
        try:
            prefs[row[0]] = json.loads(row[1])
        except (json.JSONDecodeError, TypeError):
            prefs[row[0]] = row[1]
    return prefs


def save_pref(key, value):
    conn = get_db()
    conn.execute("""
        INSERT OR REPLACE INTO scout_prefs (key, value, updated_at)
        VALUES (?, ?, datetime('now'))
    """, (key, json.dumps(value)))
    conn.commit()


def score_candidate(candidate, themes, existing_urls, source_counts, prefs):
    """5-factor scoring engine. Returns (score, best_theme_id, best_theme)."""
    title_summary = "%s %s" % (candidate.get("title", ""), candidate.get("summary", ""))
    title_words = set(re.findall(r'\b[a-z]{3,}\b', title_summary.lower()))

    # 1. Theme connection (35%)
    best_connection = 0.0
    best_theme_id = candidate.get("theme_id")
    best_theme = None
    theme_weights = prefs.get("theme_weights", {})

    for theme in themes:
        theme_words = set(re.findall(r'\b[a-z]{3,}\b', theme["theme_text"].lower()))
        if not theme_words:
            continue
        overlap = len(title_words & theme_words)
        union = len(title_words | theme_words)
        jaccard = overlap / union if union else 0.0

        # Boost by learned theme weight
        jaccard *= theme_weights.get(str(theme["id"]), 1.0)

        # Boost high-signal theme sources
        if theme["source_type"] == "session_share":
            jaccard *= 1.5
        elif theme["source_type"] == "discord_forward":
            jaccard *= 1.3

        if jaccard > best_connection:
            best_connection = jaccard
            best_theme_id = theme["id"]
            best_theme = theme

    # 2. Theme recency (25%)
    recency = 0.5
    if best_theme and best_theme.get("last_seen"):
        try:
            last_seen = datetime.datetime.strptime(best_theme["last_seen"][:19], "%Y-%m-%d %H:%M:%S")
            days_ago = (datetime.datetime.now() - last_seen).total_seconds() / 86400
            recency = math.exp(-days_ago / 7.0)
        except (ValueError, TypeError):
            pass

    # 3. Source quality (15%) — learned from feedback
    source = candidate.get("source_type", "hn")
    source_weights = prefs.get("source_weights", {})
    source_score = source_weights.get(source, 0.5)
    total_sources = sum(source_counts.values()) or 1
    source_share = source_counts.get(source, 0) / total_sources
    diversity = 1.0 - source_share
    source_combined = source_score * 0.6 + diversity * 0.4

    # 4. Novelty (10%)
    novelty = 0.0 if candidate.get("url") in existing_urls else 1.0

    # 5. Article freshness (15%)
    freshness = 0.5
    pub_date_str = candidate.get("published_at")
    if pub_date_str:
        try:
            pub_date = datetime.datetime.fromisoformat(pub_date_str[:19])
            article_age_days = (datetime.datetime.now() - pub_date).total_seconds() / 86400
            freshness = max(0.0, math.exp(-article_age_days / 5.0))
        except (ValueError, TypeError):
            pass

    score = (
        best_connection * 0.35
        + recency * 0.25
        + source_combined * 0.15
        + novelty * 0.10
        + freshness * 0.15
    )

    # Saturation penalty
    if best_theme_id:
        conn = get_db()
        recent_count = conn.execute("""
            SELECT COUNT(*) FROM scout_finds
            WHERE status IN ('queued', 'surfaced')
            AND connected_theme_ids LIKE ?
            AND surfaced_at > datetime('now', '-7 days')
        """, ("%%%d%%" % best_theme_id,)).fetchone()[0]
        if recent_count >= 3:
            score *= 0.7

    return score, best_theme_id, best_theme


def learn():
    """Recalculate learned preferences from all engagement data."""
    conn = get_db()

    # Source engagement rates
    source_stats = conn.execute("""
        SELECT source_type,
               COUNT(*) as total,
               SUM(CASE WHEN status IN ('read', 'discussed', 'saved') THEN 1 ELSE 0 END) as engaged,
               SUM(CASE WHEN status = 'discussed' THEN 1 ELSE 0 END) as discussed
        FROM scout_finds
        WHERE status IN ('read', 'discussed', 'saved', 'skipped', 'surfaced')
        GROUP BY source_type
    """).fetchall()

    source_weights = {}
    for row in source_stats:
        total = row[1]
        if total >= 3:
            rate = row[2] / total
            discuss_bonus = row[3] / total
            source_weights[row[0]] = round(min(rate + discuss_bonus * 0.3, 1.0), 3)
        else:
            source_weights[row[0]] = 0.5
    save_pref("source_weights", source_weights)

    # Theme engagement weights
    theme_stats = conn.execute("""
        SELECT sf.connected_theme_ids, sf.status
        FROM scout_finds sf
        WHERE sf.status IN ('read', 'discussed', 'saved', 'skipped', 'surfaced')
          AND sf.connected_theme_ids IS NOT NULL
    """).fetchall()

    theme_engagement = {}
    for row in theme_stats:
        try:
            theme_ids = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            continue
        engaged = row[1] in ("read", "discussed", "saved")
        for tid in theme_ids:
            key = str(tid)
            if key not in theme_engagement:
                theme_engagement[key] = {"engaged": 0, "total": 0}
            theme_engagement[key]["total"] += 1
            if engaged:
                theme_engagement[key]["engaged"] += 1

    theme_weights = {}
    for tid, stats in theme_engagement.items():
        if stats["total"] >= 2:
            theme_weights[tid] = round(0.5 + (stats["engaged"] / stats["total"]) * 0.5, 3)
        else:
            theme_weights[tid] = 1.0
    save_pref("theme_weights", theme_weights)

    print("[learn] Source weights: %s" % json.dumps(source_weights))
    print("[learn] Theme weights (%d themes): %s" % (len(theme_weights), json.dumps(theme_weights)))


# ════════════════════════════════════════════════
# CONNECTION WRITER
# ════════════════════════════════════════════════

def agent_connection_writer(candidates_with_themes):
    """Generate "This connects to..." text for top candidates."""
    results = []
    skip_count = 0
    total_count = 0

    for ind_score, candidate, theme in candidates_with_themes:
        total_count += 1
        source_context = ""
        if theme.get("source_quote"):
            source_context = '\nContext: "%s"' % theme["source_quote"][:200]

        prompt = """You are analyzing this theme being actively explored:
"%s"%s

This article might be relevant:
Title: %s
Summary: %s

Write ONE sentence explaining why this would be interesting to someone exploring this theme.
Start with "This connects to..." Be specific — reference the actual article content AND the theme.

IMPORTANT: A forced or vague connection is WORSE than no connection.
Respond SKIP if:
- The connection requires mental gymnastics or stretching
- The article is about a different field unless it directly relates to the theme
- You'd have to use phrases like "broadly relates" or "in the same way that" """ % (
            theme.get("theme_text", ""), source_context,
            candidate.get("title", ""), candidate.get("summary", ""),
        )

        result = call_claude(prompt, with_tools=False, budget=0.10, timeout_sec=60)
        if result and result.strip() != "SKIP" and not result.strip().startswith("SKIP"):
            connection = result.strip().strip('"')
            if ". " in connection and len(connection) > 200:
                connection = connection[:connection.index(". ") + 1]

            # Post-filter: require keyword overlap
            candidate_text = "%s %s %s" % (
                candidate.get("title", ""), candidate.get("summary", ""), connection)
            candidate_words = set(re.findall(r'\b[a-z]{4,}\b', candidate_text.lower()))
            theme_words = set(re.findall(r'\b[a-z]{4,}\b', theme.get("theme_text", "").lower()))
            if candidate_words & theme_words:
                results.append((candidate, theme, connection, ind_score))
                print("    + (%.3f) %s" % (ind_score, candidate["title"][:50]), file=sys.stderr)
            else:
                skip_count += 1
        else:
            skip_count += 1

        time.sleep(0.3)

    skip_rate = skip_count / total_count if total_count else 0
    print("  SKIP rate: %d/%d (%.0f%%)" % (skip_count, total_count, skip_rate * 100), file=sys.stderr)
    return results


# ════════════════════════════════════════════════
# BIG DROP NOTIFICATIONS
# ════════════════════════════════════════════════

def check_big_drops(candidates):
    big_drops = []
    for c in candidates:
        text = ("%s %s %s" % (c.get("title", ""), c.get("author", ""), c.get("summary", ""))).lower()
        matched_keyword = None
        for kw in BIG_DROP_KEYWORDS:
            if kw in text:
                matched_keyword = kw
                break
        is_viral_hn = False
        if c.get("source_type") == "hn":
            try:
                points = int(c.get("summary", "0").split(" ")[0])
                if points >= BIG_DROP_HN_POINTS:
                    is_viral_hn = True
            except (ValueError, IndexError):
                pass
        if matched_keyword or is_viral_hn:
            reason = matched_keyword or ("viral HN (%s)" % c.get("summary", "")[:30])
            big_drops.append((c, reason))
    return big_drops


def send_notification(big_drops, dry_run=False):
    if not big_drops:
        return
    lines = ["Big Drop Alert — %d item%s:\n" % (len(big_drops), "s" if len(big_drops) > 1 else "")]
    for candidate, reason in big_drops[:5]:
        emoji = {"hn": "📰", "reddit": "💬", "youtube": "🎥", "arxiv": "📄",
                 "rss": "📝", "openalex": "🔬", "google_news": "🗞️"}.get(
            candidate.get("source_type", ""), "📡")
        lines.append("%s %s\n  Triggered by: %s\n  %s\n" % (
            emoji, candidate.get("title", "")[:100], reason, candidate.get("url", "")))

    message = "\n".join(lines)
    if dry_run or NOTIFICATION_METHOD == "print":
        print("\n" + message)
    # Add your own notification method here (Discord, Slack, email, etc.)


# ════════════════════════════════════════════════
# MAIN PIPELINE
# ════════════════════════════════════════════════

def archive_stale_finds():
    conn = get_db()
    result = conn.execute("""
        UPDATE scout_finds SET status = 'archived'
        WHERE status = 'queued' AND surfaced_at < datetime('now', '-7 days')
    """)
    conn.commit()
    return result.rowcount


def run_pipeline(dry_run=False):
    """Full pipeline: mine themes -> search sources -> score -> connect -> store."""
    conn = get_db()
    now = datetime.datetime.now()
    print("[scout] %s — starting pipeline" % now.strftime("%Y-%m-%d %H:%M"), file=sys.stderr)

    archived = archive_stale_finds()
    if archived:
        print("  Archived %d stale finds" % archived, file=sys.stderr)

    # Seed pillar themes
    seed_pillar_themes()

    # ── Phase 1: Theme Mining ──
    print("\n[Phase 1] Mining themes...", file=sys.stderr)

    meeting_output = agent_meeting_miner()
    content_output = agent_content_miner()
    shares_output = agent_shares_parser()

    meeting_themes = parse_agent_themes(meeting_output) if meeting_output else []
    content_themes = parse_agent_themes(content_output) if content_output else []
    shares_themes = parse_agent_themes(shares_output) if shares_output else []

    new_m = upsert_themes(meeting_themes, "call")
    new_c = upsert_themes(content_themes, "content")
    new_s = upsert_themes(shares_themes, "shared_link")

    print("  Themes: %d from meetings, %d from content, %d from shares (new: %d/%d/%d)"
          % (len(meeting_themes), len(content_themes), len(shares_themes), new_m, new_c, new_s),
          file=sys.stderr)

    decayed = decay_stale_themes()
    if decayed:
        print("  Decayed %d stale themes" % decayed, file=sys.stderr)
    capped = enforce_theme_cap()
    if capped:
        print("  Capped %d excess themes (max %d)" % (capped, MAX_THEMES), file=sys.stderr)

    # ── Phase 2: Source Scanning ──
    themes = load_active_themes()
    if not themes:
        print("[scout] No active themes. Stopping.", file=sys.stderr)
        return

    print("\n[Phase 2] Scanning sources (%d active themes)..." % len(themes), file=sys.stderr)

    candidates = []
    candidates.extend(agent_hn_scanner(themes))
    candidates.extend(agent_reddit_scanner(themes))
    candidates.extend(agent_youtube_scanner(themes))
    candidates.extend(agent_academic_scanner(themes))
    candidates.extend(agent_rss_scanner(themes))
    candidates.extend(agent_google_news_scanner(themes))
    candidates.extend(agent_openalex_scanner(themes))

    # Source health summary
    source_health = {}
    for c in candidates:
        src = c.get("source_type", "unknown")
        source_health[src] = source_health.get(src, 0) + 1
    print("  Source health: %s" % ", ".join(
        "%s=%d" % (k, v) for k, v in sorted(source_health.items(), key=lambda x: -x[1])
    ), file=sys.stderr)
    print("  Total candidates: %d" % len(candidates), file=sys.stderr)

    if not candidates:
        print("[scout] No candidates found.", file=sys.stderr)
        return

    # ── Big Drop Check ──
    big_drops = check_big_drops(candidates)
    if big_drops:
        print("\n  🚨 %d big drop(s) detected!" % len(big_drops), file=sys.stderr)
        send_notification(big_drops, dry_run=dry_run)

    # ── Phase 3: Scoring ──
    print("\n[Phase 3] Scoring candidates...", file=sys.stderr)

    existing_urls = set(
        row[0] for row in conn.execute("SELECT url FROM scout_finds").fetchall() if row[0]
    )
    source_counts = {}
    for c in candidates:
        src = c.get("source_type", "hn")
        source_counts[src] = source_counts.get(src, 0) + 1

    prefs = load_prefs()
    scored = []
    for c in candidates:
        score, theme_id, theme = score_candidate(c, themes, existing_urls, source_counts, prefs)
        if score >= MIN_CONNECTION_SCORE and c.get("url") not in existing_urls:
            scored.append((score, c, theme_id, theme))

    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:MAX_FINDS_PER_RUN]
    print("  %d above threshold (%.2f)" % (len(top), MIN_CONNECTION_SCORE), file=sys.stderr)

    # ── Phase 4: Connection Writing ──
    print("\n[Phase 4] Generating connections...", file=sys.stderr)
    candidates_for_connection = [(score, c, theme) for score, c, _, theme in top if theme]
    connected = agent_connection_writer(candidates_for_connection[:12])

    # ── Phase 5: Store Results ──
    print("\n[Phase 5] Storing results...", file=sys.stderr)
    inserted = 0
    for candidate, theme, connection_text, ind_score in connected:
        try:
            conn.execute("""
                INSERT OR IGNORE INTO scout_finds
                    (url, title, author, source_type, summary, connection_text,
                     connected_theme_ids, connection_score, read_time_min,
                     published_at, surfaced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """, (
                candidate.get("url", ""), candidate.get("title", ""),
                candidate.get("author", ""), candidate.get("source_type", ""),
                candidate.get("summary", ""), connection_text,
                json.dumps([theme["id"]]) if theme else "[]",
                round(ind_score, 3), candidate.get("read_time_min", 5),
                candidate.get("published_at"),
            ))
            inserted += 1
        except sqlite3.IntegrityError:
            pass

    conn.commit()
    print("  Inserted %d new finds" % inserted, file=sys.stderr)

    # ── Phase 6: Learn ──
    learn()

    print("\n[scout] Pipeline complete: %d themes, %d candidates, %d finds stored"
          % (len(themes), len(candidates), inserted), file=sys.stderr)


# ════════════════════════════════════════════════
# FEEDBACK + CLI COMMANDS
# ════════════════════════════════════════════════

def record_feedback(find_id, action, note=""):
    conn = get_db()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    find = conn.execute(
        "SELECT connected_theme_ids, source_type FROM scout_finds WHERE id = ?", (find_id,)
    ).fetchone()
    if not find:
        print("Find %d not found." % find_id)
        return

    conn.execute("UPDATE scout_finds SET status = ?, feedback_at = ?, feedback_note = ? WHERE id = ?",
                 (action, now, note, find_id))
    conn.execute("INSERT INTO scout_engagement (find_id, action, note, theme_ids, source_type) VALUES (?, ?, ?, ?, ?)",
                 (find_id, action, note, find[0], find[1]))

    if action in ("read", "discussed", "saved"):
        try:
            theme_ids = json.loads(find[0]) if find[0] else []
            for tid in theme_ids:
                conn.execute("UPDATE scout_themes SET mention_count = mention_count + 1, last_seen = ? WHERE id = ?",
                             (now, tid))
        except (json.JSONDecodeError, TypeError):
            pass

    conn.commit()
    print("Recorded: find %d -> %s" % (find_id, action))
    learn()


def show_queue(limit=10):
    conn = get_db()
    rows = conn.execute("""
        SELECT id, title, source_type, connection_text, connection_score, read_time_min, author
        FROM scout_finds WHERE status IN ('queued', 'surfaced')
        ORDER BY connection_score DESC LIMIT ?
    """, (limit,)).fetchall()
    if not rows:
        print("No scout finds queued. Run 'run' first.")
        return
    print("Scout queue (%d items):\n" % len(rows))
    for row in rows:
        emoji = {"hn": "📰", "reddit": "💬", "youtube": "🎥", "arxiv": "📄",
                 "rss": "📝", "openalex": "🔬", "google_news": "🗞️"}.get(row[2], "📡")
        print("  [%d] %s %s  [%dm]" % (row[0], emoji, row[1][:60], row[5]))
        if row[3]:
            print("       -> %s" % row[3][:80])
        print()


def show_stats():
    conn = get_db()
    themes = conn.execute("SELECT COUNT(*) FROM scout_themes WHERE active = 1").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM scout_finds").fetchone()[0]
    queued = conn.execute("SELECT COUNT(*) FROM scout_finds WHERE status IN ('queued','surfaced')").fetchone()[0]
    read = conn.execute("SELECT COUNT(*) FROM scout_finds WHERE status = 'read'").fetchone()[0]
    discussed = conn.execute("SELECT COUNT(*) FROM scout_finds WHERE status = 'discussed'").fetchone()[0]
    saved = conn.execute("SELECT COUNT(*) FROM scout_finds WHERE status = 'saved'").fetchone()[0]
    skipped = conn.execute("SELECT COUNT(*) FROM scout_finds WHERE status = 'skipped'").fetchone()[0]

    print("Scout Stats:")
    print("  Active themes: %d" % themes)
    print("  Total finds: %d" % total)
    print("  Queue: %d | Read: %d | Discussed: %d | Saved: %d | Skipped: %d"
          % (queued, read, discussed, saved, skipped))
    if total > 0:
        engagement = (read + discussed + saved) / max(total - queued, 1)
        print("  Engagement rate: %.0f%%" % (engagement * 100))

    prefs = load_prefs()
    sw = prefs.get("source_weights", {})
    if sw:
        print("\n  Source weights (learned):")
        for src, w in sorted(sw.items(), key=lambda x: x[1], reverse=True):
            print("    %s: %.2f" % (src, w))


def show_themes():
    themes = load_active_themes()
    if not themes:
        print("No active themes. Run 'run' first.")
        return
    print("Active themes (%d):\n" % len(themes))
    for t in themes:
        print("  [%d] (%dx, last %s) %s" % (t["id"], t["mention_count"],
              t["last_seen"][:10] if t["last_seen"] else "?", t["theme_text"][:80]))
        if t["source_quote"]:
            print("       \"%s\"" % t["source_quote"][:60])


def ingest_url(url, comment="", priority="high"):
    """Manually share a URL — highest signal path."""
    conn = get_db()
    existing = conn.execute("SELECT id FROM scout_finds WHERE url = ?", (url,)).fetchone()
    if existing:
        print("Already in scout_finds (id=%d)" % existing[0])
        return existing[0]

    # Fetch page title
    page_data = _http_get(url, timeout=15, accept="text/html")
    title = url
    summary = comment
    if page_data:
        match = re.search(r'<title[^>]*>([^<]+)</title>', page_data[:5000], re.IGNORECASE)
        if match:
            title = match.group(1).strip()
        meta_match = re.search(
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)',
            page_data[:10000], re.IGNORECASE
        )
        if meta_match and not comment:
            summary = meta_match.group(1).strip()[:300]

    try:
        conn.execute("INSERT OR IGNORE INTO scout_forwards (url, title, user_comment, processed) VALUES (?, ?, ?, 1)",
                     (url, title, comment))
    except Exception:
        pass

    score = 0.95 if priority == "high" else 0.80
    connection = "Manually shared%s." % ((" — \"%s\"" % comment[:100]) if comment else "")
    conn.execute("""
        INSERT OR IGNORE INTO scout_finds
            (url, title, source_type, summary, connection_text,
             connection_score, status, surfaced_at)
        VALUES (?, ?, 'session_share', ?, ?, ?, 'queued', datetime('now'))
    """, (url, title, summary, connection, score))
    conn.commit()

    find_id = conn.execute("SELECT id FROM scout_finds WHERE url = ?", (url,)).fetchone()
    print("Ingested: [%d] %s (score=%.2f)" % (find_id[0] if find_id else 0, title[:60], score))
    return find_id[0] if find_id else None


# ── CLI ──

def main():
    parser = argparse.ArgumentParser(description="Reading Scout — personal reading agent")
    sub = parser.add_subparsers(dest="command")

    r = sub.add_parser("run", help="Run the full pipeline")
    r.add_argument("--dry-run", action="store_true")

    q = sub.add_parser("queue", help="Show current reading queue")
    q.add_argument("--limit", type=int, default=10)

    fb = sub.add_parser("feedback", help="Give feedback on an article")
    fb.add_argument("find_id", type=int)
    fb.add_argument("action", choices=["read", "discussed", "saved", "skipped"])
    fb.add_argument("note", nargs="?", default="")

    ig = sub.add_parser("ingest", help="Manually share a URL")
    ig.add_argument("url")
    ig.add_argument("--comment", "-c", default="")
    ig.add_argument("--priority", choices=["high", "normal"], default="high")

    sub.add_parser("learn", help="Recalculate learned preferences")
    sub.add_parser("stats", help="Show engagement stats")
    sub.add_parser("themes", help="Show active themes")

    args = parser.parse_args()

    if args.command == "run":
        run_pipeline(dry_run=args.dry_run)
    elif args.command == "queue":
        show_queue(args.limit)
    elif args.command == "feedback":
        record_feedback(args.find_id, args.action, args.note)
    elif args.command == "ingest":
        ingest_url(args.url, comment=args.comment, priority=args.priority)
    elif args.command == "learn":
        learn()
    elif args.command == "stats":
        show_stats()
    elif args.command == "themes":
        show_themes()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
