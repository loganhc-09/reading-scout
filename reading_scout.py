#!/usr/bin/env python3
"""
Reading Scout — finds articles/papers that connect to Logan's live themes.

Takes active themes from scout_themes, searches multiple sources,
scores by connection strength, and generates connection explanations.

Usage:
    python3 ~/Scripts/reading_scout.py scout              # full run
    python3 ~/Scripts/reading_scout.py queue [--limit N]   # show current queue
    python3 ~/Scripts/reading_scout.py feedback <id> read|discussed|saved|skipped [note]
    python3 ~/Scripts/reading_scout.py stats               # connection stats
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

sys.path.insert(0, os.path.expanduser("~/Scripts"))
import memory

DB_PATH = os.path.expanduser("~/Vault/60-Memory/memory.db")

MIN_CONNECTION_SCORE = 0.4
MAX_FINDS_PER_RUN = 20
MAX_CONNECTIONS_PER_RUN = 12  # Haiku calls for connection text


# ── Schema ──

def init_tables(conn):
    conn.executescript("""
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
            pov_pillar TEXT,
            read_time_min INTEGER DEFAULT 5,
            status TEXT DEFAULT 'queued',
            surfaced_at TEXT,
            feedback_at TEXT,
            feedback_note TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_scout_finds_status
            ON scout_finds(status);
        CREATE INDEX IF NOT EXISTS idx_scout_finds_score
            ON scout_finds(connection_score DESC);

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
    """)


def _ensure_effectiveness_column(conn):
    """Add effectiveness column to scout_themes if missing."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(scout_themes)").fetchall()}
    if "effectiveness" not in cols:
        conn.execute("ALTER TABLE scout_themes ADD COLUMN effectiveness REAL DEFAULT 0.5")
        conn.commit()


def get_db():
    conn = memory.get_db()
    init_tables(conn)
    _ensure_effectiveness_column(conn)
    return conn


# ── HTTP Helper ──

def _http_get(url, timeout=15, accept="application/json"):
    # type: (str, int, str) -> str | None
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "LoganOS-Scout/1.0 (personal research tool)",
            "Accept": accept,
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except Exception as e:
        print("  [warn] %s... — %s" % (url[:60], e), file=sys.stderr)
        return None


# ── Theme Loading ──

def load_active_themes():
    # type: () -> list
    """Load active themes from DB."""
    conn = get_db()
    rows = conn.execute("""
        SELECT id, theme_text, source_type, source_quote, source_person,
               mention_count, last_seen, COALESCE(effectiveness, 0.5)
        FROM scout_themes
        WHERE active = 1
        ORDER BY mention_count DESC, effectiveness DESC, last_seen DESC
    """).fetchall()

    return [
        {
            "id": row[0],
            "theme_text": row[1],
            "source_type": row[2],
            "source_quote": row[3] or "",
            "source_person": row[4] or "",
            "mention_count": row[5],
            "last_seen": row[6] or "",
            "effectiveness": row[7],
        }
        for row in rows
    ]


# ── Search Sources ──

def _theme_to_queries(theme_text):
    # type: (str) -> list
    """Convert a theme into 1-2 search queries."""
    words = re.findall(r'\b[a-zA-Z]{3,}\b', theme_text.lower())
    stopwords = {
        "about", "being", "before", "between", "there", "their", "these",
        "those", "where", "which", "while", "would", "could", "should",
        "making", "actually", "choosing", "whether", "distinction",
        "that", "this", "with", "from", "have", "what", "when", "into",
        "need", "instead", "every", "just", "more", "also", "like",
        "going", "want", "give", "take", "real", "thing", "than",
        "not", "the", "and", "for", "are", "but", "all", "can",
        "will", "your", "you", "she", "her", "his", "our", "its",
        "differentiator", "actual", "core", "market", "issue",
        "secondary", "feature", "beat", "skip", "framing",
    }
    # Domain-relevant keywords score higher
    domain_boost = {
        "ai", "automation", "workers", "career", "brand", "personal",
        "learning", "curriculum", "women", "language", "skills",
        "self-efficacy", "cognitive", "agentic", "claude", "agent",
        "podcast", "content", "community", "adoption", "displacement",
        "experiments", "friction", "safety", "psychological",
    }
    words = [w for w in words if w not in stopwords]
    if len(words) < 2:
        return []

    # Score words: domain-relevant ones first, then by length
    scored = [(w, (2 if w in domain_boost else 0) + len(w) / 20.0) for w in words]
    scored.sort(key=lambda x: x[1], reverse=True)
    # Deduplicate while preserving order
    seen = set()
    unique = []
    for w, s in scored:
        if w not in seen:
            seen.add(w)
            unique.append(w)
    query_words = unique[:4]

    queries = [" ".join(query_words)]
    # Add a second query from different words if available
    if len(unique) > 4:
        queries.append(" ".join(unique[2:6]))
    return queries


def search_hn(themes, per_theme=8):
    # type: (list, int) -> list
    """Search HN Algolia for theme-related stories."""
    week_ago = int(
        (datetime.datetime.now() - datetime.timedelta(days=14)).timestamp()
    )
    items = []
    seen = set()

    for theme in themes:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries:
            encoded = urllib.parse.quote(query)
            url = (
                "https://hn.algolia.com/api/v1/search"
                "?query=%s&tags=story"
                "&numericFilters=created_at_i>%d"
                "&hitsPerPage=%d" % (encoded, week_ago, per_theme)
            )
            data = _http_get(url)
            if not data:
                continue

            try:
                result = json.loads(data)
                for hit in result.get("hits", []):
                    obj_id = hit.get("objectID")
                    if obj_id in seen:
                        continue
                    seen.add(obj_id)

                    title = hit.get("title", "")
                    points = hit.get("points", 0)
                    story_url = (
                        hit.get("url")
                        or "https://news.ycombinator.com/item?id=%s" % obj_id
                    )

                    if not title or points < 5:
                        continue

                    items.append({
                        "title": title,
                        "url": story_url,
                        "source_type": "hn",
                        "author": hit.get("author", ""),
                        "summary": "%d points, %d comments on HN"
                                   % (points, hit.get("num_comments", 0)),
                        "read_time_min": 6,
                        "theme_id": theme["id"],
                    })
            except (json.JSONDecodeError, KeyError):
                continue
            time.sleep(0.5)

    return items


def search_scholar(themes, per_theme=3):
    # type: (list, int) -> list
    """Search Semantic Scholar for theme-related papers."""
    items = []
    seen = set()

    for theme in themes:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries:
            encoded = urllib.parse.quote(query)
            url = (
                "https://api.semanticscholar.org/graph/v1/paper/search"
                "?query=%s&limit=%d"
                "&fields=title,authors,year,citationCount,abstract,url"
                "&year=2024-2026" % (encoded, per_theme)
            )
            data = _http_get(url)
            if not data:
                continue

            try:
                result = json.loads(data)
                for paper in result.get("data", []):
                    title = paper.get("title", "")
                    if not title or title.lower() in seen:
                        continue
                    seen.add(title.lower())

                    authors = paper.get("authors", [])
                    first_author = (
                        authors[0].get("name", "Unknown") if authors else "Unknown"
                    )
                    et_al = " et al." if len(authors) > 1 else ""
                    abstract = (paper.get("abstract") or "")[:300]
                    paper_url = paper.get("url") or ""

                    items.append({
                        "title": title[:200],
                        "url": paper_url,
                        "source_type": "scholar",
                        "author": "%s%s" % (first_author, et_al),
                        "summary": abstract.split(". ")[0][:200] if abstract else "",
                        "read_time_min": 12,
                        "theme_id": theme["id"],
                    })
            except (json.JSONDecodeError, KeyError):
                continue
            time.sleep(1.5)

    return items


def search_arxiv(themes, per_theme=3):
    # type: (list, int) -> list
    """Search arXiv for theme-related papers."""
    items = []
    seen = set()

    for theme in themes:
        queries = _theme_to_queries(theme["theme_text"])
        for query in queries:
            # Restrict to CS/CY categories relevant to Logan's work
            cat_filter = "+AND+(cat:cs.AI+OR+cat:cs.CY+OR+cat:cs.HC+OR+cat:cs.CL+OR+cat:cs.LG)"
            encoded = urllib.parse.quote("all:%s" % query) + cat_filter
            url = (
                "http://export.arxiv.org/api/query"
                "?search_query=%s"
                "&sortBy=submittedDate&sortOrder=descending"
                "&max_results=%d" % (encoded, per_theme)
            )
            data = _http_get(url, accept="application/xml")
            if not data:
                continue

            try:
                root = ET.fromstring(data)
                ns = {"atom": "http://www.w3.org/2005/Atom"}
                for entry in root.findall("atom:entry", ns):
                    title_el = entry.find("atom:title", ns)
                    title = (
                        title_el.text.strip().replace("\n", " ")
                        if title_el is not None else ""
                    )
                    if not title or title.lower() in seen:
                        continue
                    seen.add(title.lower())

                    authors = entry.findall("atom:author/atom:name", ns)
                    first_author = authors[0].text if authors else "Unknown"
                    et_al = " et al." if len(authors) > 1 else ""

                    summary_el = entry.find("atom:summary", ns)
                    abstract = (
                        summary_el.text.strip().replace("\n", " ")[:300]
                        if summary_el is not None else ""
                    )

                    id_el = entry.find("atom:id", ns)
                    paper_url = id_el.text if id_el is not None else ""

                    items.append({
                        "title": title[:200],
                        "url": paper_url,
                        "source_type": "arxiv",
                        "author": "%s%s" % (first_author, et_al),
                        "summary": abstract.split(". ")[0][:200] if abstract else "",
                        "read_time_min": 12,
                        "theme_id": theme["id"],
                    })
            except Exception:
                continue
            time.sleep(1)

    return items


# ── Scoring ──

def _word_overlap(text_a, text_b):
    # type: (str, str) -> float
    """Simple word overlap score (Jaccard-like)."""
    words_a = set(re.findall(r'\b[a-z]{3,}\b', text_a.lower()))
    words_b = set(re.findall(r'\b[a-z]{3,}\b', text_b.lower()))
    if not words_a or not words_b:
        return 0.0
    intersection = len(words_a & words_b)
    union = len(words_a | words_b)
    return intersection / union if union else 0.0


def score_candidate(candidate, themes, existing_urls, source_counts):
    # type: (dict, list, set, dict) -> tuple
    """Score a candidate article. Returns (score, best_theme_id, best_theme)."""
    title_summary = "%s %s" % (candidate.get("title", ""), candidate.get("summary", ""))

    # 1. Theme connection strength (weight 0.50)
    best_connection = 0.0
    best_theme_id = candidate.get("theme_id")
    best_theme = None

    for theme in themes:
        overlap = _word_overlap(title_summary, theme["theme_text"])
        # Boost if theme is from a forwarded link (highest signal)
        if theme["source_type"] == "discord_forward":
            overlap *= 1.3
        if overlap > best_connection:
            best_connection = overlap
            best_theme_id = theme["id"]
            best_theme = theme

    # 2. Theme recency (weight 0.25)
    recency = 0.5
    if best_theme and best_theme.get("last_seen"):
        try:
            last_seen = datetime.datetime.strptime(
                best_theme["last_seen"][:19], "%Y-%m-%d %H:%M:%S"
            )
            days_ago = (datetime.datetime.now() - last_seen).total_seconds() / 86400
            recency = math.exp(-days_ago / 7.0)
        except (ValueError, TypeError):
            pass

    # 3. Source diversity (weight 0.15)
    source = candidate.get("source_type", "hn")
    total_sources = sum(source_counts.values()) or 1
    source_share = source_counts.get(source, 0) / total_sources
    diversity = 1.0 - source_share  # boost underrepresented

    # 4. Novelty — penalize if URL already exists (weight 0.10)
    novelty = 0.0 if candidate.get("url") in existing_urls else 1.0

    # 5. Theme effectiveness — learned from feedback (weight 0.20)
    effectiveness = 0.5  # neutral default
    if best_theme:
        effectiveness = best_theme.get("effectiveness", 0.5)

    score = (
        best_connection * 0.40
        + effectiveness * 0.20
        + recency * 0.20
        + diversity * 0.10
        + novelty * 0.10
    )

    return score, best_theme_id, best_theme


# ── Connection Text Generation ──

CONNECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "connection": {"type": "string"},
        "skip": {"type": "boolean"},
    },
    "required": ["connection", "skip"],
}


def generate_connection(candidate, theme):
    # type: (dict, dict) -> str | None
    """Generate a connection sentence using Haiku."""
    prompt = """Logan has been exploring this theme in recent conversations:
Theme: "%s"
She said: "%s"
(Context: talking to %s)

This article might connect:
Title: %s
Summary: %s

Write ONE sentence explaining how this connects to what Logan is thinking about.
Be specific — reference her actual words or the person she was talking to.
Format: "This connects to [specific reference]..."
If the connection is weak or forced, set skip to true.""" % (
        theme.get("theme_text", ""),
        theme.get("source_quote", "")[:200],
        theme.get("source_person", "unknown"),
        candidate.get("title", ""),
        candidate.get("summary", ""),
    )

    schema_str = json.dumps(CONNECTION_SCHEMA)
    cmd = [
        "claude",
        "-p",
        "--model", "haiku",
        "--output-format", "json",
        "--json-schema", schema_str,
        "--no-session-persistence",
        "--tools", "",
        "--max-budget-usd", "0.10",
    ]

    try:
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)

        result = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        if result.returncode != 0:
            return None

        parsed = json.loads(result.stdout.strip())

        # Extract structured output
        data = None
        if "structured_output" in parsed and parsed["structured_output"]:
            data = parsed["structured_output"]
        elif "result" in parsed:
            r = parsed["result"]
            if isinstance(r, dict):
                data = r
            elif isinstance(r, str):
                try:
                    data = json.loads(r)
                except (json.JSONDecodeError, ValueError):
                    pass
        elif "connection" in parsed:
            data = parsed

        if data and not data.get("skip", False):
            return data.get("connection", "")
        return None

    except Exception as e:
        print("  [warn] Connection generation failed: %s" % e, file=sys.stderr)
        return None


# ── Core Scout ──

def scout():
    """Full scout run: themes -> search -> score -> connect."""
    conn = get_db()

    # Load themes
    themes = load_active_themes()
    if not themes:
        print("[scout] No active themes. Run theme_miner.py mine first.")
        return

    print("[scout] %d active themes" % len(themes))

    # Limit to top 8 themes by mention count + recency
    themes = themes[:8]

    # Search all sources
    print("[scout] Searching sources...")
    candidates = []
    candidates.extend(search_hn(themes))
    print("  HN: %d candidates" % len(candidates))

    scholar_results = search_scholar(themes)
    candidates.extend(scholar_results)
    print("  Scholar: %d candidates" % len(scholar_results))

    arxiv_results = search_arxiv(themes)
    candidates.extend(arxiv_results)
    print("  arXiv: %d candidates" % len(arxiv_results))

    if not candidates:
        print("[scout] No candidates found.")
        return

    # Get existing URLs to avoid duplicates
    existing = conn.execute(
        "SELECT url FROM scout_finds"
    ).fetchall()
    existing_urls = set(row[0] for row in existing if row[0])

    # Count current source distribution for diversity scoring
    source_counts = {}
    for c in candidates:
        src = c.get("source_type", "hn")
        source_counts[src] = source_counts.get(src, 0) + 1

    # Score all candidates
    scored = []
    for c in candidates:
        score, theme_id, theme = score_candidate(
            c, themes, existing_urls, source_counts
        )
        if score >= MIN_CONNECTION_SCORE:
            scored.append((score, c, theme_id, theme))

    # Sort by score descending, take top N
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:MAX_FINDS_PER_RUN]

    print("[scout] %d candidates above threshold (%.2f)" % (len(top), MIN_CONNECTION_SCORE))

    # Generate connection text for top candidates
    connection_count = 0
    inserted = 0
    for score, candidate, theme_id, theme in top:
        if candidate.get("url") in existing_urls:
            continue

        connection_text = None
        if theme and connection_count < MAX_CONNECTIONS_PER_RUN:
            print("  Connecting: %s..." % candidate["title"][:50])
            connection_text = generate_connection(candidate, theme)
            connection_count += 1
            time.sleep(0.5)

        if not connection_text:
            # Skip items where connection is forced
            continue

        try:
            conn.execute("""
                INSERT OR IGNORE INTO scout_finds
                    (url, title, author, source_type, summary, connection_text,
                     connected_theme_ids, connection_score, read_time_min)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                candidate.get("url", ""),
                candidate.get("title", ""),
                candidate.get("author", ""),
                candidate.get("source_type", ""),
                candidate.get("summary", ""),
                connection_text,
                json.dumps([theme_id]) if theme_id else "[]",
                round(score, 3),
                candidate.get("read_time_min", 5),
            ))
            inserted += 1
            existing_urls.add(candidate.get("url", ""))
        except sqlite3.IntegrityError:
            pass

    conn.commit()
    print("[scout] Inserted %d new finds (used %d Haiku calls)" % (inserted, connection_count))


# ── Commands ──

def show_queue(limit=10):
    # type: (int) -> None
    conn = get_db()
    rows = conn.execute("""
        SELECT id, title, source_type, connection_text, connection_score,
               read_time_min, created_at
        FROM scout_finds
        WHERE status = 'queued'
        ORDER BY connection_score DESC
        LIMIT ?
    """, (limit,)).fetchall()

    if not rows:
        print("No scout finds queued. Run 'scout' first.")
        return

    print("Scout queue (%d items):\n" % len(rows))
    for row in rows:
        print("  [%d] (%.2f) %s [%s, %dm]" % (row[0], row[4], row[1][:60], row[2], row[5]))
        if row[3]:
            print("       -> %s" % row[3][:80])
        print()


def _recalculate_theme_effectiveness(conn, theme_id):
    # type: (sqlite3.Connection, int) -> float
    """Recalculate a theme's effectiveness from all feedback on its finds.

    effectiveness = weighted_positives / total_actions
    gathered=1.0, saved=0.7, read=0.3, skipped=0.0
    """
    # Find all non-queued scout_finds linked to this theme
    rows = conn.execute("""
        SELECT status, COUNT(*) as cnt
        FROM scout_finds
        WHERE connected_theme_ids LIKE ?
        AND status NOT IN ('queued', 'surfaced')
        GROUP BY status
    """, ("%%%d%%" % theme_id,)).fetchall()

    if not rows:
        return 0.5  # no feedback yet, stay neutral

    weights = {"gathered": 1.0, "saved": 0.7, "read": 0.3,
               "discussed": 0.7, "skipped": 0.0}
    numerator = 0.0
    total = 0
    for status, cnt in rows:
        numerator += weights.get(status, 0.0) * cnt
        total += cnt

    if total == 0:
        return 0.5

    effectiveness = numerator / total
    # Clamp to [0.05, 1.0] — never fully zero so themes can recover
    return max(0.05, min(1.0, effectiveness))


def record_feedback(find_id, action, note=""):
    # type: (int, str, str) -> None
    conn = get_db()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn.execute("""
        UPDATE scout_finds
        SET status = ?, feedback_at = ?, feedback_note = ?
        WHERE id = ?
    """, (action, now, note, find_id))
    conn.commit()

    # Recalculate effectiveness for all connected themes
    row = conn.execute(
        "SELECT connected_theme_ids FROM scout_finds WHERE id = ?", (find_id,)
    ).fetchone()
    if row and row[0]:
        try:
            theme_ids = json.loads(row[0])
            for tid in theme_ids:
                eff = _recalculate_theme_effectiveness(conn, tid)
                conn.execute(
                    "UPDATE scout_themes SET effectiveness = ?, last_seen = ? WHERE id = ?",
                    (round(eff, 3), now, tid)
                )
            conn.commit()
            print("  Updated effectiveness for %d theme(s)" % len(theme_ids))
        except (json.JSONDecodeError, TypeError):
            pass

    print("Recorded: find %d -> %s" % (find_id, action))


def show_stats():
    conn = get_db()

    total_finds = conn.execute(
        "SELECT COUNT(*) FROM scout_finds"
    ).fetchone()[0]

    status_rows = conn.execute(
        "SELECT status, COUNT(*) FROM scout_finds GROUP BY status"
    ).fetchall()
    status_counts = {r[0]: r[1] for r in status_rows}

    try:
        forwards = conn.execute(
            "SELECT COUNT(*) FROM scout_forwards"
        ).fetchone()[0]
    except Exception:
        forwards = 0

    print("Scout Stats:")
    print("  Total finds: %d" % total_finds)
    for st in ["queued", "read", "saved", "gathered", "skipped"]:
        print("  %s: %d" % (st.capitalize(), status_counts.get(st, 0)))
    print("  Forwarded links: %d" % forwards)

    # Theme effectiveness leaderboard
    theme_rows = conn.execute("""
        SELECT id, theme_text, COALESCE(effectiveness, 0.5), mention_count
        FROM scout_themes WHERE active = 1
        ORDER BY effectiveness DESC
    """).fetchall()
    if theme_rows:
        print("\nTheme Effectiveness:")
        for tid, text, eff, mentions in theme_rows:
            bar = "#" * int(eff * 20)
            print("  [%.2f] %-40s  mentions=%d  %s" % (eff, text[:40], mentions, bar))


# ── CLI ──

def main():
    parser = argparse.ArgumentParser(description="Reading Scout")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("scout")

    q = sub.add_parser("queue")
    q.add_argument("--limit", type=int, default=10)

    fb = sub.add_parser("feedback")
    fb.add_argument("find_id", type=int)
    fb.add_argument("action", choices=["read", "discussed", "saved", "skipped", "gathered"])
    fb.add_argument("note", nargs="?", default="")

    sub.add_parser("stats")

    args = parser.parse_args()

    if args.command == "scout":
        scout()
    elif args.command == "queue":
        show_queue(args.limit)
    elif args.command == "feedback":
        record_feedback(args.find_id, args.action, args.note)
    elif args.command == "stats":
        show_stats()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
