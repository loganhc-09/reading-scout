#!/usr/bin/env python3
"""
Reading Scout — Weekly Edition (Tier 2)

A simpler version of Reading Scout that runs once a week.
No dashboard, no cron, no database. Just:
  1. You paste your themes (or it extracts them from a transcript)
  2. It searches 4 free sources
  3. It scores and returns your top reads
  4. You give it feedback to get better over time

Requirements: Python 3.9+, anthropic API key (for scoring)
Optional: YouTube Data API key

Usage:
    # Extract themes from a transcript, then find reads
    python weekly_scout.py --transcript ~/meetings/latest.md

    # Use themes you already know
    python weekly_scout.py --themes "AI agents" "cybersecurity" "personal knowledge systems"

    # Use a saved profile (themes + preferences from previous runs)
    python weekly_scout.py --profile my_profile.json

    # Just search, no Claude scoring (free, no API key needed)
    python weekly_scout.py --themes "AI agents" --free
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional

# ── Config ──

PROFILE_DIR = Path.home() / ".reading-scout"
DEFAULT_PROFILE = PROFILE_DIR / "profile.json"
MAX_RESULTS = 10
SKIP_DOMAINS = {"pinterest.com", "facebook.com", "instagram.com", "tiktok.com"}


def ensure_profile_dir():
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)


# ── HTTP ──

def http_get(url, timeout=15, accept="application/json"):
    # type: (str, int, str) -> str
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "ReadingScout/2.0 (personal research tool)",
            "Accept": accept,
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except Exception as e:
        print("  [skip] %s — %s" % (url[:50], e), file=sys.stderr)
        return ""


# ── Theme Extraction ──

def extract_themes_from_transcript(transcript_path):
    # type: (str) -> List[str]
    """Use Claude to extract themes from a meeting transcript."""
    path = Path(transcript_path).expanduser()
    if not path.exists():
        print("Transcript not found: %s" % path)
        sys.exit(1)

    text = path.read_text()
    # Truncate to ~15K chars to keep costs low
    if len(text) > 15000:
        text = text[:15000]

    prompt = """Extract the 5-10 key topics/themes this person is actively thinking about
from this transcript. Return ONLY a JSON array of short theme strings.

Focus on:
- Specific technologies, tools, or concepts they're exploring
- Problems they're trying to solve
- Ideas they're excited or concerned about
- Industries or domains they're engaged with

NOT generic themes like "AI" or "technology" — be specific.

Transcript:
%s

Return format: ["theme 1", "theme 2", ...]""" % text

    result = call_claude_api(prompt)
    if not result:
        print("Could not extract themes. Try --themes instead.")
        sys.exit(1)

    try:
        # Find JSON array in response
        match = re.search(r'\[.*?\]', result, re.DOTALL)
        if match:
            return json.loads(match.group())
    except json.JSONDecodeError:
        pass

    print("Could not parse themes. Raw response:")
    print(result[:500])
    sys.exit(1)


def call_claude_api(prompt, max_tokens=1000):
    # type: (str, int) -> str
    """Call Claude via the Anthropic Python SDK or CLI."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")

    if api_key:
        # Use SDK directly
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=api_key)
            response = client.messages.create(
                model="claude-haiku-4-20250414",
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
            return response.content[0].text
        except ImportError:
            pass  # Fall through to CLI
        except Exception as e:
            print("  [warn] API call failed: %s" % e, file=sys.stderr)
            return ""

    # Fallback: Claude CLI
    try:
        cmd = ["claude", "-p", "--model", "haiku", "--no-session-persistence"]
        result = subprocess.run(
            cmd, input=prompt, capture_output=True, text=True, timeout=120,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except FileNotFoundError:
        print("Neither ANTHROPIC_API_KEY nor claude CLI found.")
        print("Set ANTHROPIC_API_KEY or install Claude Code: npm install -g @anthropic-ai/claude-code")
        sys.exit(1)
    except Exception as e:
        print("  [warn] CLI call failed: %s" % e, file=sys.stderr)

    return ""


# ── Source Scanners ──

def scan_hackernews(themes, max_per_theme=5):
    # type: (List[str], int) -> List[Dict]
    """Search Hacker News via Algolia API (free, no key needed)."""
    finds = []
    for theme in themes:
        query = urllib.parse.quote(theme)
        url = "https://hn.algolia.com/api/v1/search_by_date?query=%s&tags=story&hitsPerPage=%d" % (
            query, max_per_theme
        )
        raw = http_get(url)
        if not raw:
            continue
        try:
            data = json.loads(raw)
            for hit in data.get("hits", []):
                article_url = hit.get("url", "")
                if not article_url:
                    article_url = "https://news.ycombinator.com/item?id=%s" % hit.get("objectID", "")
                finds.append({
                    "title": hit.get("title", ""),
                    "url": article_url,
                    "source": "hackernews",
                    "author": hit.get("author", ""),
                    "points": hit.get("points", 0),
                    "published": hit.get("created_at", ""),
                    "matched_theme": theme,
                })
        except json.JSONDecodeError:
            continue
    return finds


def scan_reddit(themes, subreddits=None, max_per_theme=5):
    # type: (List[str], Optional[List[str]], int) -> List[Dict]
    """Search Reddit via JSON API (free, no key needed)."""
    if subreddits is None:
        subreddits = ["artificial", "MachineLearning", "ChatGPT", "LocalLLaMA"]
    finds = []
    for theme in themes:
        query = urllib.parse.quote(theme)
        url = "https://www.reddit.com/search.json?q=%s&sort=relevance&t=week&limit=%d" % (
            query, max_per_theme
        )
        raw = http_get(url, accept="application/json")
        if not raw:
            continue
        try:
            data = json.loads(raw)
            for child in data.get("data", {}).get("children", []):
                post = child.get("data", {})
                post_url = post.get("url", "")
                if any(d in post_url for d in SKIP_DOMAINS):
                    continue
                finds.append({
                    "title": post.get("title", ""),
                    "url": post_url,
                    "source": "reddit",
                    "author": post.get("author", ""),
                    "points": post.get("score", 0),
                    "published": "",
                    "matched_theme": theme,
                    "subreddit": post.get("subreddit", ""),
                })
        except json.JSONDecodeError:
            continue
    return finds


def scan_google_news(themes, max_per_theme=5):
    # type: (List[str], int) -> List[Dict]
    """Search Google News via RSS (free, no key needed)."""
    finds = []
    for theme in themes:
        query = urllib.parse.quote(theme)
        url = "https://news.google.com/rss/search?q=%s&hl=en-US&gl=US&ceid=US:en" % query
        raw = http_get(url, accept="application/xml")
        if not raw:
            continue
        try:
            root = ET.fromstring(raw)
            items = root.findall(".//item")
            for item in items[:max_per_theme]:
                title = item.findtext("title", "")
                link = item.findtext("link", "")
                pub_date = item.findtext("pubDate", "")
                source_el = item.findtext("source", "")
                finds.append({
                    "title": title,
                    "url": link,
                    "source": "google_news",
                    "author": source_el,
                    "points": 0,
                    "published": pub_date,
                    "matched_theme": theme,
                })
        except ET.ParseError:
            continue
    return finds


def scan_arxiv(themes, categories=None, max_per_theme=3):
    # type: (List[str], Optional[List[str]], int) -> List[Dict]
    """Search arXiv API (free, no key needed)."""
    if categories is None:
        categories = ["cs.CY", "cs.HC", "cs.CL"]
    cat_filter = "+OR+".join("cat:%s" % c for c in categories)
    finds = []
    for theme in themes:
        query = urllib.parse.quote(theme)
        url = "http://export.arxiv.org/api/query?search_query=all:%s+AND+(%s)&sortBy=submittedDate&sortOrder=descending&max_results=%d" % (
            query, cat_filter, max_per_theme
        )
        raw = http_get(url, accept="application/xml")
        if not raw:
            continue
        try:
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            root = ET.fromstring(raw)
            for entry in root.findall("atom:entry", ns):
                title = entry.findtext("atom:title", "", ns).strip().replace("\n", " ")
                link_el = entry.find("atom:id", ns)
                link = link_el.text if link_el is not None else ""
                summary = entry.findtext("atom:summary", "", ns).strip()[:200]
                published = entry.findtext("atom:published", "", ns)
                authors = [a.findtext("atom:name", "", ns) for a in entry.findall("atom:author", ns)]
                finds.append({
                    "title": title,
                    "url": link,
                    "source": "arxiv",
                    "author": ", ".join(authors[:3]),
                    "points": 0,
                    "published": published,
                    "matched_theme": theme,
                    "summary": summary,
                })
        except ET.ParseError:
            continue
    return finds


# ── Scoring ──

def deduplicate(finds):
    # type: (List[Dict]) -> List[Dict]
    """Remove duplicate URLs, keeping highest-scored version."""
    seen = {}  # type: Dict[str, Dict]
    for f in finds:
        url = f.get("url", "").split("?")[0].rstrip("/")  # normalize
        if not url:
            continue
        existing = seen.get(url)
        if existing is None or f.get("points", 0) > existing.get("points", 0):
            seen[url] = f
    return list(seen.values())


def basic_score(finds, themes):
    # type: (List[Dict], List[str]) -> List[Dict]
    """Simple scoring without Claude. Based on source quality + theme match."""
    source_weights = {
        "hackernews": 1.2,
        "arxiv": 1.1,
        "google_news": 1.0,
        "reddit": 0.9,
    }
    for f in finds:
        score = 0.0
        # Source weight
        score += source_weights.get(f.get("source", ""), 1.0) * 0.3
        # Points signal (normalized)
        pts = f.get("points", 0)
        if pts > 0:
            import math
            score += min(math.log(pts + 1) / 10.0, 0.3)
        # Theme match — title word overlap
        title_words = set(f.get("title", "").lower().split())
        theme_words = set(f.get("matched_theme", "").lower().split())
        overlap = len(title_words & theme_words)
        if overlap > 0:
            score += min(overlap * 0.1, 0.3)
        f["score"] = round(score, 3)
    finds.sort(key=lambda x: x.get("score", 0), reverse=True)
    return finds


def claude_score(finds, themes, top_n=15):
    # type: (List[Dict], List[str], int) -> List[Dict]
    """Use Claude to score relevance and write connection text for top candidates."""
    # Pre-filter to top candidates by basic score
    candidates = basic_score(finds, themes)[:top_n]

    articles_text = ""
    for i, f in enumerate(candidates):
        articles_text += "%d. [%s] %s — %s\n   URL: %s\n   Matched theme: %s\n\n" % (
            i + 1, f.get("source", ""), f.get("title", ""),
            f.get("author", "unknown"), f.get("url", ""),
            f.get("matched_theme", ""),
        )

    prompt = """You are a reading scout. Given these themes that a person is actively thinking about:

Themes: %s

And these candidate articles:

%s

For each article, return a JSON array where each item has:
- "index": the article number (1-based)
- "score": 0.0 to 1.0 (how relevant to their active thinking)
- "connection": one sentence explaining WHY this connects to their thinking. Be specific.
- "skip": true if the connection is forced/vague, false if genuine

Only include articles with score >= 0.3. Skip anything that's a stretch.
Return ONLY the JSON array, no other text.""" % (
        json.dumps(themes), articles_text
    )

    result = call_claude_api(prompt, max_tokens=2000)
    if not result:
        return candidates  # Fall back to basic scoring

    try:
        match = re.search(r'\[.*\]', result, re.DOTALL)
        if match:
            scored = json.loads(match.group())
            for item in scored:
                idx = item.get("index", 0) - 1
                if 0 <= idx < len(candidates) and not item.get("skip", False):
                    candidates[idx]["score"] = item.get("score", 0)
                    candidates[idx]["connection"] = item.get("connection", "")
    except (json.JSONDecodeError, KeyError):
        pass  # Fall back to basic scoring

    candidates.sort(key=lambda x: x.get("score", 0), reverse=True)
    return candidates


# ── Profile ──

def load_profile(path=None):
    # type: (Optional[str]) -> Dict
    if path is None:
        path = str(DEFAULT_PROFILE)
    p = Path(path)
    if p.exists():
        return json.loads(p.read_text())
    return {"themes": [], "pillars": [], "skip_keywords": [], "feedback_history": []}


def save_profile(profile, path=None):
    # type: (Dict, Optional[str]) -> None
    ensure_profile_dir()
    if path is None:
        path = str(DEFAULT_PROFILE)
    Path(path).write_text(json.dumps(profile, indent=2))
    print("Profile saved to %s" % path)


# ── Output ──

def format_results(finds, max_results=10):
    # type: (List[Dict], int) -> str
    lines = []
    lines.append("")
    lines.append("=" * 60)
    lines.append("  YOUR READING SCOUT — %s" % datetime.date.today().strftime("%B %d, %Y"))
    lines.append("=" * 60)
    lines.append("")

    top = [f for f in finds if f.get("score", 0) >= 0.3][:max_results]
    if not top:
        top = finds[:3]  # Show something even if scores are low

    # Top 3
    lines.append("TOP READS:")
    lines.append("")
    for i, f in enumerate(top[:3]):
        lines.append("  %d. %s" % (i + 1, f.get("title", "")))
        if f.get("connection"):
            lines.append("     → %s" % f["connection"])
        lines.append("     %s | %s | score: %.2f" % (
            f.get("source", ""), f.get("author", "")[:30], f.get("score", 0)
        ))
        lines.append("     %s" % f.get("url", ""))
        lines.append("")

    # More reads
    if len(top) > 3:
        lines.append("MORE IF YOU HAVE TIME:")
        lines.append("")
        for i, f in enumerate(top[3:], start=4):
            lines.append("  %d. %s" % (i, f.get("title", "")))
            if f.get("connection"):
                lines.append("     → %s" % f["connection"])
            lines.append("     %s" % f.get("url", ""))
            lines.append("")

    lines.append("─" * 60)
    lines.append("Scanned %d candidates across %d sources." % (
        len(finds), len(set(f.get("source", "") for f in finds))
    ))
    lines.append("Themes: %s" % ", ".join(set(f.get("matched_theme", "") for f in finds[:20])))
    lines.append("")
    return "\n".join(lines)


def save_results_markdown(finds, output_path=None):
    # type: (List[Dict], Optional[str]) -> str
    """Save results as a markdown file for easy sharing/reading."""
    if output_path is None:
        ensure_profile_dir()
        output_path = str(PROFILE_DIR / ("reads-%s.md" % datetime.date.today().isoformat()))

    top = [f for f in finds if f.get("score", 0) >= 0.3][:MAX_RESULTS]
    if not top:
        top = finds[:3]

    lines = []
    lines.append("# Reading Scout — %s" % datetime.date.today().strftime("%B %d, %Y"))
    lines.append("")

    lines.append("## Top reads")
    lines.append("")
    for i, f in enumerate(top[:3], start=1):
        lines.append("### %d. %s" % (i, f.get("title", "")))
        if f.get("connection"):
            lines.append("*%s*" % f["connection"])
        lines.append("")
        lines.append("- **Source:** %s" % f.get("source", ""))
        if f.get("author"):
            lines.append("- **Author:** %s" % f["author"])
        lines.append("- **Link:** %s" % f.get("url", ""))
        lines.append("")

    if len(top) > 3:
        lines.append("## More if you have time")
        lines.append("")
        for i, f in enumerate(top[3:], start=4):
            lines.append("**%d. [%s](%s)**" % (i, f.get("title", ""), f.get("url", "")))
            if f.get("connection"):
                lines.append("*%s*" % f["connection"])
            lines.append("")

    Path(output_path).write_text("\n".join(lines))
    print("Saved to %s" % output_path)
    return output_path


# ── Main ──

def run(themes, free_mode=False, save_md=True, profile_path=None):
    # type: (List[str], bool, bool, Optional[str]) -> None
    print("Reading Scout — scanning for: %s" % ", ".join(themes))
    print("")

    # Load profile for skip keywords etc
    profile = load_profile(profile_path)

    # Scan all sources in sequence (parallel would need threading)
    print("Scanning Hacker News...")
    finds = scan_hackernews(themes)
    print("  Found %d candidates" % len(finds))

    print("Scanning Reddit...")
    reddit_finds = scan_reddit(themes)
    finds.extend(reddit_finds)
    print("  Found %d candidates" % len(reddit_finds))

    print("Scanning Google News...")
    news_finds = scan_google_news(themes)
    finds.extend(news_finds)
    print("  Found %d candidates" % len(news_finds))

    print("Scanning arXiv...")
    arxiv_finds = scan_arxiv(themes)
    finds.extend(arxiv_finds)
    print("  Found %d candidates" % len(arxiv_finds))

    print("")
    print("Total candidates: %d" % len(finds))

    # Deduplicate
    finds = deduplicate(finds)
    print("After dedup: %d" % len(finds))

    # Filter skip keywords
    skip_kw = set(k.lower() for k in profile.get("skip_keywords", []))
    if skip_kw:
        before = len(finds)
        finds = [f for f in finds if not any(
            kw in f.get("title", "").lower() for kw in skip_kw
        )]
        print("After skip filter: %d (removed %d)" % (len(finds), before - len(finds)))

    # Score
    if free_mode:
        print("Scoring (basic — no API)...")
        finds = basic_score(finds, themes)
    else:
        print("Scoring with Claude...")
        finds = claude_score(finds, themes)

    # Output
    print(format_results(finds))

    # Save markdown
    if save_md:
        save_results_markdown(finds)

    # Update profile with themes
    profile["themes"] = themes
    profile["last_run"] = datetime.date.today().isoformat()
    save_profile(profile, profile_path)


def main():
    parser = argparse.ArgumentParser(
        description="Reading Scout — Weekly Edition. Find reads that connect to your thinking.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python weekly_scout.py --themes "AI agents" "cybersecurity" "personal OS"
  python weekly_scout.py --transcript ~/meetings/latest.md
  python weekly_scout.py --themes "AI agents" --free
  python weekly_scout.py --profile my_profile.json
        """,
    )
    parser.add_argument("--themes", nargs="+", help="Topics you're thinking about")
    parser.add_argument("--transcript", help="Path to a meeting transcript to extract themes from")
    parser.add_argument("--profile", help="Path to a saved profile JSON", default=None)
    parser.add_argument("--free", action="store_true", help="Free mode — no Claude API, basic scoring only")
    parser.add_argument("--no-save", action="store_true", help="Don't save results as markdown")

    args = parser.parse_args()

    # Determine themes
    themes = []  # type: List[str]
    if args.themes:
        themes = args.themes
    elif args.transcript:
        print("Extracting themes from transcript...")
        themes = extract_themes_from_transcript(args.transcript)
        print("Found themes: %s" % ", ".join(themes))
    elif args.profile:
        profile = load_profile(args.profile)
        themes = profile.get("themes", []) + profile.get("pillars", [])
    else:
        # Try default profile
        profile = load_profile()
        themes = profile.get("themes", []) + profile.get("pillars", [])

    if not themes:
        print("No themes found. Use --themes or --transcript to get started.")
        print("")
        print("  python weekly_scout.py --themes \"AI agents\" \"cybersecurity\"")
        print("  python weekly_scout.py --transcript ~/meetings/latest-call.md")
        sys.exit(1)

    run(themes, free_mode=args.free, save_md=not args.no_save, profile_path=args.profile)


if __name__ == "__main__":
    main()
