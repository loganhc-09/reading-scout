"""
Reading Scout Configuration
Copy this file to config.py and customize for your setup.
"""
from pathlib import Path

# ── Database ──
# Where scout stores themes, finds, and engagement data
DATABASE_PATH = Path("reading_scout.db")

# ── Theme Mining Sources ──
# Customize these paths to match where YOUR thinking lives

# Meeting transcripts — .md files from your call recorder (Granola, Otter, etc.)
MEETING_TRANSCRIPTS_DIR = Path.home() / "meetings"

# Content you create — JSON array with entries like {transcript, date, caption}
CONTENT_ARCHIVE = Path.home() / "content" / "posts.json"

# Links you've shared/forwarded — directory of .md files with URLs
SHARED_LINKS_DIR = Path.home() / "shared-links"

# ── Theme Settings ──
MAX_THEMES = 20              # Hard cap on active themes
THEME_DECAY_DAYS = 14        # Themes not mentioned in N days get deactivated
MIN_MENTIONS_FOR_KEEP = 2    # Themes need N mentions to survive decay

# ── Scoring ──
MAX_FINDS_PER_RUN = 25       # Max articles to store per pipeline run
MIN_CONNECTION_SCORE = 0.25  # Minimum score to surface an article
MAX_ARTICLE_AGE_DAYS = 14    # Skip articles older than this

# ── RSS Feeds ──
# Curated feeds you trust. Add your own!
RSS_FEEDS = [
    # ("https://example.com/feed.xml", "Display Name"),
    ("https://www.oneusefulthing.org/feed", "One Useful Thing (Mollick)"),
    ("https://hai.stanford.edu/news/rss.xml", "Stanford HAI"),
    ("https://www.technologyreview.com/feed/", "MIT Tech Review"),
]

# ── Watchlist ──
# Articles matching these keywords trigger a push notification.
# Add people, orgs, and topics you ALWAYS want to hear about.
BIG_DROP_KEYWORDS = {
    "anthropic", "openai", "google deepmind",
    # Add your own...
}

# High-signal HN threshold (points)
BIG_DROP_HN_POINTS = 200

# ── Skip List ──
# Articles with these terms in the title are filtered out.
# Add domains/topics that are noise for you.
SKIP_TITLE_KEYWORDS = {
    "protein folding", "drug discovery", "medical imaging",
    "autonomous driving", "self-driving",
    "3d reconstruction", "gaussian splat",
    # Add your own...
}

# ── Reddit Subreddits ──
# Subreddits to prioritize (searches all of Reddit, but these get a boost)
REDDIT_SUBREDDITS = [
    "artificial", "MachineLearning", "ChatGPT", "LocalLLaMA",
]

# ── arXiv Categories ──
# Which arXiv categories to search (narrow = better signal)
ARXIV_CATEGORIES = ["cs.CY", "cs.HC", "cs.CL"]

# ── Claude Settings ──
# The model used for connection writing and theme extraction
CLAUDE_MODEL = "haiku"
CLAUDE_BUDGET_PER_CALL = 0.10  # Max USD per Claude call
CLAUDE_TIMEOUT = 60            # Seconds

# ── Notification Settings ──
# How to notify you of big drops. Options: "print", "discord", "slack", "none"
NOTIFICATION_METHOD = "print"

# Discord webhook URL (if using discord notifications)
# DISCORD_WEBHOOK = "https://discord.com/api/webhooks/..."

# Slack webhook URL (if using slack notifications)
# SLACK_WEBHOOK = "https://hooks.slack.com/services/..."

# ── Pillar Themes ──
# Permanent themes that never decay. These are your core intellectual interests.
# They'll always be active alongside conversation-extracted themes.
PILLAR_THEMES = [
    # "How AI changes the nature of expertise and skill development",
    # "The gap between AI hype and real workplace adoption",
    # Add your own core interests...
]
