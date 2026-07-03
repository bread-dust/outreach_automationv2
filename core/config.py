"""Application configuration.

Static defaults live here. Runtime-mutable settings (API keys etc.) are loaded
from ``data/settings.json`` on startup and can be changed via the /settings UI.
"""

import json
import os
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "outreach.db"

DATA_DIR.mkdir(exist_ok=True)


def _load_local_env() -> None:
    """Load simple KEY=VALUE pairs from .env without adding a dependency."""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    try:
        lines = env_path.read_text("utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_local_env()

DATABASE_URL = f"sqlite:///{DB_PATH.as_posix()}"

# ---------------------------------------------------------------------------
# Runtime settings (persisted to data/settings.json)
# ---------------------------------------------------------------------------
_SETTINGS_PATH = DATA_DIR / "settings.json"
_runtime_settings: dict = {}
_settings_mtime: float = 0.0
_settings_lock = threading.Lock()


def _load_settings() -> dict:
    """Load runtime settings from disk and remember the mtime."""
    global _runtime_settings, _settings_mtime
    if _SETTINGS_PATH.exists():
        try:
            _runtime_settings = json.loads(_SETTINGS_PATH.read_text("utf-8"))
            _settings_mtime = _SETTINGS_PATH.stat().st_mtime
        except (json.JSONDecodeError, OSError):
            _runtime_settings = {}
            _settings_mtime = 0.0
    return _runtime_settings


def _maybe_reload_settings() -> None:
    """Re-read settings.json if its mtime advanced since we last loaded.

    Lets manual edits to data/settings.json take effect without restarting the
    process. save_settings() updates the in-memory dict directly so it doesn't
    rely on this path.

    File deletion is treated as "settings reset to empty" — without this,
    stale values would silently keep being served from memory after the file
    is removed.
    """
    global _runtime_settings, _settings_mtime
    try:
        mtime = _SETTINGS_PATH.stat().st_mtime
    except FileNotFoundError:
        # File was deleted (or never existed). Drop any in-memory cache so we
        # don't keep serving stale values.
        if _runtime_settings or _settings_mtime:
            with _settings_lock:
                _runtime_settings = {}
                _settings_mtime = 0.0
        return
    except OSError:
        # Other I/O issues (locked, perm error): leave current state alone.
        return
    if mtime <= _settings_mtime:
        return
    with _settings_lock:
        # Recheck inside the lock to avoid races between concurrent readers.
        try:
            current = _SETTINGS_PATH.stat().st_mtime
        except FileNotFoundError:
            _runtime_settings = {}
            _settings_mtime = 0.0
            return
        except OSError:
            return
        if current <= _settings_mtime:
            return
        _load_settings()


def save_settings(updates: dict) -> None:
    """Merge *updates* into runtime settings and persist to disk."""
    global _runtime_settings, _settings_mtime
    with _settings_lock:
        _runtime_settings.update(updates)
        _SETTINGS_PATH.write_text(json.dumps(_runtime_settings, indent=2, ensure_ascii=False), "utf-8")
        try:
            _settings_mtime = _SETTINGS_PATH.stat().st_mtime
        except OSError:
            pass


def get_setting(key: str, default=None):
    """Read a single runtime setting (falls back to *default*).

    Picks up out-of-process edits to settings.json automatically via mtime.
    """
    _maybe_reload_settings()
    return _runtime_settings.get(key, default)


_load_settings()

# Crawler defaults
CRAWL_CONCURRENCY = 5
CRAWL_PAGE_LIMIT = 10       # max target pages to fetch per domain
CRAWL_FOLLOW_LIMIT = 3      # max 1-layer follow links per domain
CRAWL_TIMEOUT = 15          # seconds per request
CRAWL_MAX_RETRIES = 3

# 429 handling: per-domain cooldown after a rate-limit hit. On 429 the crawler
# aborts the domain for the current batch and sets task.status = "rate_limited";
# the task stays in that state until manually retried via retry_all.
CRAWL_RATE_LIMIT_COOLDOWN = 600   # seconds (default when no Retry-After header)
CRAWL_RATE_LIMIT_COOLDOWN_MAX = 3600  # cap on Retry-After we honor
CRAWL_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Only declare brotli in Accept-Encoding if the environment can decode it,
# otherwise the server may return br-encoded bytes that requests leaves as
# opaque garbage (status 200 but unreadable body).
def _detect_accept_encoding() -> str:
    encodings = ["gzip", "deflate"]
    try:
        import brotli  # noqa: F401
        encodings.append("br")
    except ImportError:
        try:
            import brotlicffi  # noqa: F401
            encodings.append("br")
        except ImportError:
            pass
    try:
        import zstandard  # noqa: F401
        encodings.append("zstd")
    except ImportError:
        pass
    return ", ".join(encodings)


_ACCEPT_ENCODING = _detect_accept_encoding()

# Realistic browser headers — Cloudflare/Akamai fingerprint missing headers
CRAWL_DEFAULT_HEADERS = {
    "User-Agent": CRAWL_USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8,"
        "application/signed-exchange;v=b3;q=0.7"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": _ACCEPT_ENCODING,
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "DNT": "1",
}
# Contact-page fallback paths split into two tiers. Privacy / terms are
# poor email sources and frequently the first pages WAFs throttle (because
# bots scrape them at scale), so we defer them to a "tier 2" pass that only
# runs when tier 1 produced no emails. This cuts 429 storms substantially
# without losing real contacts.
CRAWL_CONTACT_PATHS_PRIMARY = [
    "/contact", "/contact-us", "/about", "/about-us",
    "/impressum", "/kontakt",
    "/partnerships", "/collaborate", "/advertise", "/sponsor",
]
CRAWL_CONTACT_PATHS_FALLBACK = [
    "/privacy", "/privacy-policy",
    "/terms", "/terms-of-service",
]
# Backwards-compat alias — some callers still use the combined list.
CRAWL_CONTACT_PATHS = CRAWL_CONTACT_PATHS_PRIMARY + CRAWL_CONTACT_PATHS_FALLBACK
# Cap on how many tier-2 (privacy/terms + sitemap P4/P5) pages we attempt
# when tier 1 returns zero emails.
CRAWL_FALLBACK_PAGE_LIMIT = 4

# Phase B: Page priority keywords for smart crawling (P1 = highest)
PAGE_PRIORITY_KEYWORDS = {
    "P1": ["contact", "contact-us", "about", "about-us", "impressum"],
    "P2": ["write-for-us", "contribute", "guest-post", "submit", "editorial", "team", "authors"],
    "P3": ["advertise", "advertising", "partner", "partnerships", "collaborate", "sponsor", "media-kit"],
    "P4": ["resources", "blog", "articles", "magazine", "news"],
    "P5": ["privacy", "terms"],
}

# Phase B: Email role priority keywords
EMAIL_ROLE_KEYWORDS = {
    "P1": ["editor", "editorial", "contribute", "partnership", "partnerships", "advertising"],
    "P2": ["contact", "hello", "info", "team"],
    "P3": ["support", "service", "customerservice", "customer-service"],
}
EMAIL_EXCLUDE_PREFIXES = ["noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster"]

# Phase B: Sitemap fallback paths
SITEMAP_FALLBACK_PATHS = [
    "/sitemap.xml", "/sitemap_index.xml", "/post-sitemap.xml",
    "/page-sitemap.xml", "/sitemap.txt", "/sitemap-index.xml",
]

# Sitemap traversal budget — prevents pathological sites (100+ child sitemaps,
# sitemaps with tens of thousands of <loc> entries) from pinning a worker for
# minutes. Any one limit is enough to stop traversal; parse_sitemap() returns
# whatever it has accumulated so far.
SITEMAP_MAX_FETCHES = 20        # max HTTP GETs across the whole sitemap tree
SITEMAP_MAX_URLS = 5000         # max <loc> URLs collected per domain
SITEMAP_DEADLINE_SECONDS = 30   # wall-clock budget for the whole discovery step

# Domain fitness screening
PLATFORM_BLACKLIST_PATH = DATA_DIR / "platform_blacklist.txt"
BLACKLISTED_TLDS = {".gov", ".edu", ".mil"}

# Phase A: Email validation
DISPOSABLE_DOMAINS_PATH = DATA_DIR / "disposable_domains.txt"
FREE_EMAIL_PROVIDERS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "yahoo.co.uk", "yahoo.co.jp", "yahoo.fr", "yahoo.de",
    "aol.com", "icloud.com", "me.com", "mac.com",
    "qq.com", "163.com", "126.com", "sina.com", "foxmail.com",
    "mail.ru", "yandex.ru", "yandex.com",
    "gmx.com", "gmx.de", "web.de", "t-online.de",
    "protonmail.com", "proton.me", "tutanota.com", "zoho.com",
}

# Delivery defaults
SEND_INTERVAL_MINUTES = 1  # Scheduler tick frequency; actual cadence controlled by sender profile
SEND_DAILY_LIMIT = 50
SEND_MAX_RETRIES = 3
IMAP_SYNC_INTERVAL_MINUTES = 10

# AI gateway defaults (overridden by runtime settings if set)
SUB2API_BASE = "http://8.135.23.5:8080"
SUB2API_OPENAI_KEY = ""  # Bearer key — prefer runtime setting "ai_key" or legacy "sub2api_key"
AI_PROVIDER = "openai"   # openai | claude | gemini
AI_MODEL = "gpt-5.4"
AI_RESEARCH_TIMEOUT = int(os.getenv("AI_RESEARCH_TIMEOUT", "120"))  # seconds
AI_RESEARCH_REQUEST_INTERVAL_SECONDS = float(os.getenv("AI_RESEARCH_REQUEST_INTERVAL_SECONDS", "20"))
AI_DRAFT_TIMEOUT = int(os.getenv("AI_DRAFT_TIMEOUT", "120"))


def get_ai_provider() -> str:
    """Return the active AI provider (runtime setting > config constant)."""
    return get_setting("ai_provider") or os.getenv("AI_PROVIDER") or AI_PROVIDER


def get_ai_base_url() -> str:
    """Return the user-configured AI base URL, or empty string.

    When empty, ``ai_client`` falls back to a provider-appropriate default
    (Sub2API for openai, api.anthropic.com for claude, googleapis for gemini).
    """
    return (
        get_setting("ai_base_url")
        or os.getenv("AI_BASE_URL")
        or os.getenv("GOOGLE_GEMINI_BASE_URL")
        or ""
    )


def get_ai_key() -> str:
    """Return the active AI API key (runtime setting > config constant)."""
    return (
        get_setting("ai_key")
        or get_setting("sub2api_key")
        or os.getenv("AI_KEY")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("ANTHROPIC_API_KEY")
        or SUB2API_OPENAI_KEY
    )


def get_ai_model() -> str:
    """Return the active AI model (runtime setting > config constant)."""
    return get_setting("ai_model") or os.getenv("AI_MODEL") or os.getenv("GEMINI_MODEL") or AI_MODEL


def is_ai_configured() -> bool:
    """Check if AI API key is present."""
    return bool(get_ai_key())

# Server
HOST = "127.0.0.1"
PORT = 8899
