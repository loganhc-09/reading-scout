# Reading Scout

A personal reading agent that learns what you care about from your conversations, then finds articles and papers that connect to your thinking.

**Not a feed reader. Not a recommendation engine. A mirror of your intellectual life.**

Built by [Logan Currie](https://loganinthefuture.com). Presented at [AI Recess](https://joinairecess.com).

> **Part of a larger system.** Reading Scout is the learning-loops piece of [Claude Chief of Staff](https://github.com/loganhc-09/claude-chief-of-staff). See [learning-loops.md](https://github.com/loganhc-09/claude-chief-of-staff/blob/main/learning-loops.md) for how it connects to the memory, briefing, and feedback systems.

---

## Pick your level

| Tier | Time to set up | What you get | What you need |
|------|---------------|-------------|---------------|
| **[Tier 1](#tier-1--10-minutes)** | 10 minutes | Claude extracts your themes + finds reads in conversation | Claude Pro or a Claude Project |
| **[Tier 2](#tier-2--weekly-scout)** | 30 minutes | A script you run weekly that searches 4 sources and scores results | Python 3.9+, optional Anthropic API key |
| **[Tier 3](#tier-3--full-system)** | 1-2 hours | Automated daily pipeline with 7 sources, feedback loop, and local dashboard | Python 3.9+, Anthropic API key |

Start with Tier 1. You can always level up later.

---

## Tier 1 — 10 minutes

No code. No API key. Just Claude.

**[Open the Tier 1 prompt guide →](https://docs.google.com/document/d/XXXXX)**

The short version:
1. Open Claude (claude.ai or the app) and create a new Project
2. Upload 2-3 recent meeting transcripts, voice memos, or notes from your week
3. Use the starter prompt below
4. Claude extracts what you're thinking about and finds relevant reads

**Starter prompt:**

```
Read through my uploaded transcripts and notes. Extract the 5-8 specific topics
I'm actively thinking about right now — not generic stuff like "AI" but specific
threads like "how AI agents handle payments" or "cybersecurity in agentic systems."

Then for each topic, find me 1-2 recent articles, papers, or threads I should
read. For each one, tell me in one sentence why it connects to my thinking.

Give me a "top 3 reads" at the top — the three things most worth my time today.
```

**Make it better over time:**
- Add new transcripts each week
- Tell Claude which reads you liked: "I really liked the article about X — find me more like that"
- Tell Claude what to skip: "Stop recommending stuff about protein folding, I don't care"
- Add your own writing (blog posts, scripts, outlines) for richer theme extraction

---

## Tier 2 — Weekly Scout

A Python script you run once a week (or whenever you want). Searches 4 free sources, scores results, outputs your top reads as a markdown file.

### Setup

```bash
git clone https://github.com/loganhc-09/reading-scout.git
cd reading-scout
pip install -r requirements.txt
```

### Run it

**Option A — give it themes you already know:**
```bash
python weekly_scout.py --themes "AI agents" "cybersecurity" "personal knowledge systems"
```

**Option B — extract themes from a transcript:**
```bash
python weekly_scout.py --transcript ~/meetings/latest-call.md
```

**Option C — free mode (no API key, basic scoring):**
```bash
python weekly_scout.py --themes "AI agents" --free
```

### What it does

1. Takes your themes (you provide them or it extracts from a transcript)
2. Searches Hacker News, Reddit, Google News, and arXiv
3. Deduplicates and filters noise
4. Scores by relevance (Claude-scored or basic mode)
5. Outputs your top reads to terminal + saves a markdown file

### Make it better

- Your themes are saved to `~/.reading-scout/profile.json` between runs
- Add `skip_keywords` to your profile to filter noise permanently
- Add `pillars` for topics that never go away (your permanent interests)
- Run it again next week — it picks up where you left off

### Example output

```
============================================================
  YOUR READING SCOUT — March 28, 2026
============================================================

TOP READS:

  1. Building an Agent Economy: Payments, Identity, and Trust
     → Connects to your interest in how AI agents handle financial transactions autonomously
     hackernews | @samaltman | score: 0.87
     https://example.com/article-1

  2. Google's Quiet Distribution Advantage in AI
     → Maps, Gmail, YouTube — Gemini is everywhere while others fight for installs
     google_news | The Verge | score: 0.82
     https://example.com/article-2

  3. Headless Browser Agents: The Infrastructure Nobody's Watching
     → This is the plumbing under the agent economy you've been tracking
     arxiv | Chen et al. | score: 0.78
     https://arxiv.org/abs/2603.12345
```

---

## Tier 3 — Full system

Automated pipeline that runs daily (or twice daily). Seven sources, a 5-factor scoring engine, a feedback loop that learns from your engagement, and connection writing that explains *why* each article matters to you.

### How it works

```
┌─────────────────┐     ┌──────────────┐     ┌─────────────┐     ┌──────────────┐
│  Theme Mining    │ ──▶ │   7 Source    │ ──▶ │  5-Factor    │ ──▶ │  Connection  │
│  (3 agents)      │     │   Scanners   │     │  Scoring     │     │  Writer      │
└─────────────────┘     └──────────────┘     └─────────────┘     └──────────────┘
 Calls, notes,           HN, Reddit,          Connection,         "This connects
 content you create      YouTube, arXiv,       recency,            to your thinking
                         RSS, Google News,     source quality,     about..."
                         OpenAlex              novelty, freshness
```

### The evolution (what we learned building this)

**V1** tried keyword search — too literal, missed everything interesting.
**V2** tried extracting themes from everything — 130 themes, everything scored the same.
**V3** (current) listens to three high-signal sources: calls you're on, content you create, and links you share. Themes decay after 14 days. Hard cap of 20.

### Setup

```bash
git clone https://github.com/loganhc-09/reading-scout.git
cd reading-scout
pip install -r requirements.txt
cp config.example.py config.py
# Edit config.py with your paths and preferences
```

### Configure

Edit `config.py` to tell it where your thinking lives:

```python
# Where your meeting transcripts are (.md files from Granola, Otter, etc.)
MEETING_TRANSCRIPTS_DIR = Path.home() / "meetings"

# Content you create (posts, scripts, outlines)
CONTENT_ARCHIVE = Path.home() / "content" / "posts.json"

# Links you've forwarded or shared
SHARED_LINKS_DIR = Path.home() / "shared-links"

# RSS feeds you trust
RSS_FEEDS = [
    ("https://www.oneusefulthing.org/feed", "One Useful Thing (Mollick)"),
    ("https://hai.stanford.edu/news/rss.xml", "Stanford HAI"),
]

# Permanent interests (never decay)
PILLAR_THEMES = [
    "How AI changes expertise and career value",
    "Personal knowledge systems and second brains",
]

# Topics to always skip
SKIP_TITLE_KEYWORDS = {"protein folding", "autonomous driving"}
```

### Run

```bash
# Full pipeline
python reading_scout.py run

# See your reading queue
python reading_scout.py queue

# Give feedback (this is how it learns)
python reading_scout.py feedback 42 read
python reading_scout.py feedback 43 skipped

# See what the system has learned
python reading_scout.py stats

# See active themes
python reading_scout.py themes

# Manually share a link (highest signal — 1.5x score boost)
python reading_scout.py ingest https://example.com/cool-article --comment "This is relevant because..."
```

### Schedule it

Run twice daily with cron:
```bash
crontab -e
# Add:
30 6 * * * cd /path/to/reading-scout && python reading_scout.py run >> /tmp/reading-scout.log 2>&1
30 13 * * * cd /path/to/reading-scout && python reading_scout.py run >> /tmp/reading-scout.log 2>&1
```

### The scoring engine

Every candidate gets a composite score from five factors:

| Factor | Weight | What it measures |
|--------|--------|-----------------|
| Theme connection | 35% | How directly it connects to your active thinking |
| Theme recency | 25% | How recently you talked about this topic |
| Source quality | 15% | Learned from your read/skip behavior over time |
| Article freshness | 15% | Newer articles score higher |
| Novelty | 10% | You haven't seen this URL before |

### The feedback loop

Every time you mark something as read, saved, discussed, or skipped — the system adjusts:
- Source weights shift (which sources do you actually engage with?)
- Theme weights shift (which themes lead to reads?)
- The skip rate should be high — 75-85% of candidates get filtered out. If everything gets through, nothing is signal.

---

## Design principles

1. **Conversations are the highest-signal source of intent.** What you talk about reveals what you care about more than what you bookmark.
2. **Forgetting is a feature.** Themes decay after 14 days. If you stopped talking about it, you stopped caring about it.
3. **Constraint creates relevance.** 20 themes max. More than that and everything matches everything.
4. **The skip rate should be high.** 75-85% of connection attempts should be filtered out.
5. **A forced connection is worse than no connection.** The connection writer says SKIP rather than stretch.

---

## Customizing

### Add your own sources
Each source scanner is a standalone function. Create one that takes `themes` and returns candidates with: `title`, `url`, `source`, `author`, `points`, `published`, `matched_theme`.

### Change the theme sources
The theme miners are the most personal part. Swap them for whatever captures your thinking — journal entries, Slack messages, bookmarks, voice memos, email threads.

### Change the output
Default outputs to terminal + markdown. You could route to Discord, Slack, email digest, Obsidian, Notion, or an RSS feed.

---

## License

MIT — take it, fork it, make it yours.
