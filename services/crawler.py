"""Crawler service: imports domains, discovers pages, extracts emails and contact info.

Uses a 4-stage smart discovery pipeline:
  1. Discovery: robots.txt → sitemap → canonical host
  2. HTTP Fast Path: homepage + high-value pages via requests
  3. Block Detection: identify intercepted/captcha pages before extracting
  4. Browser Fallback: Playwright takes over when critical pages are blocked

Emails are aggregated per domain (not duplicated) and validated before entering
the staged pool. Blocked-page emails are never collected.
"""

import csv
import io
import json
import logging
import re
import time
import threading as _threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Set
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from core.config import (
    BLACKLISTED_TLDS,
    CRAWL_CONCURRENCY,
    CRAWL_CONTACT_PATHS,
    CRAWL_CONTACT_PATHS_FALLBACK,
    CRAWL_CONTACT_PATHS_PRIMARY,
    CRAWL_DEFAULT_HEADERS,
    CRAWL_FALLBACK_PAGE_LIMIT,
    CRAWL_FOLLOW_LIMIT,
    CRAWL_MAX_RETRIES,
    CRAWL_PAGE_LIMIT,
    CRAWL_RATE_LIMIT_COOLDOWN,
    CRAWL_RATE_LIMIT_COOLDOWN_MAX,
    CRAWL_TIMEOUT,
    CRAWL_USER_AGENT,
    EMAIL_ROLE_KEYWORDS,
    PLATFORM_BLACKLIST_PATH,
)
from core.database import SessionLocal
from core.models import AiResearchCache, CrawlBatch, CrawlPageLog, CrawlTask, EventLog, StagedContact, Contact
from services.site_discovery import (
    SitemapBudget,
    find_sitemaps,
    is_allowed_by_robots,
    parse_sitemap,
    filter_sitemap_by_priority,
    discover_nav_links,
    merge_target_pages,
    extract_follow_links,
    extract_page_metadata,
)
from services.ai_nav_analyzer import analyze_nav_links, extract_all_nav_links

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Failure taxonomy — structured reasons for why a crawl task did not yield
# a usable result. Stored on CrawlTask.failure_code so the funnel can be
# aggregated without parsing free-text error_message strings.
#
# Exactly ONE code per terminal path. None on success. Keep this list short
# and orthogonal — "why did we give up on this domain" from the outreach
# pipeline's point of view, not a mirror of HTTP status codes.
# ---------------------------------------------------------------------------

class CrawlFailureCode:
    BLOCKED_BY_ROBOTS   = "BLOCKED_BY_ROBOTS"    # robots.txt Disallow: / on homepage
    DOMAIN_UNREACHABLE  = "DOMAIN_UNREACHABLE"   # DNS / connection fatal before any page fetched
    BLOCKED_BY_SITE     = "BLOCKED_BY_SITE"      # anti-bot / WAF / captcha blocked every attempt
    RATE_LIMITED        = "RATE_LIMITED"         # circuit breaker tripped after repeated 429/blocks
    NO_EMAIL_FOUND      = "NO_EMAIL_FOUND"       # crawl completed cleanly but no emails extracted
    INTERNAL_ERROR      = "INTERNAL_ERROR"       # unexpected exception in the crawl pipeline

    # Set later by other services (not by the crawler itself), kept here so
    # there is one canonical source of truth for the enum:
    AI_UNFIT            = "AI_UNFIT"             # AI research judged the domain unfit for outreach

    ALL = frozenset({
        BLOCKED_BY_ROBOTS, DOMAIN_UNREACHABLE, BLOCKED_BY_SITE,
        RATE_LIMITED, NO_EMAIL_FOUND, INTERNAL_ERROR, AI_UNFIT,
    })


# ---------------------------------------------------------------------------
# Platform blacklist — skip crawling for known unsuitable domains
# ---------------------------------------------------------------------------

_platform_blacklist: set[str] | None = None


def _load_platform_blacklist() -> set[str]:
    """Load platform blacklist from file (cached after first call)."""
    global _platform_blacklist
    if _platform_blacklist is not None:
        return _platform_blacklist
    path = PLATFORM_BLACKLIST_PATH
    if not path.exists():
        logger.warning("Platform blacklist file not found: %s", path)
        _platform_blacklist = set()
        return _platform_blacklist
    domains = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lower()
            if line and not line.startswith("#"):
                domains.add(line)
    _platform_blacklist = domains
    logger.info("Loaded %d platform blacklist domains", len(domains))
    return _platform_blacklist


def _is_platform_blacklisted(domain: str) -> bool:
    """Check if a domain is on the platform blacklist or has a blacklisted TLD."""
    blacklist = _load_platform_blacklist()
    d = domain.lower()
    # Exact match
    if d in blacklist:
        return True
    # Subdomain match (e.g. "old.reddit.com" matches "reddit.com")
    for bl_domain in blacklist:
        if d.endswith("." + bl_domain):
            return True
    # TLD check (.gov, .edu, .mil)
    for tld in BLACKLISTED_TLDS:
        if d.endswith(tld):
            return True
    return False


# ---------------------------------------------------------------------------
# FetchResult — replaces bare (html, status) tuple
# ---------------------------------------------------------------------------

@dataclass
class FetchResult:
    """Rich return type for every page fetch."""
    html: Optional[str] = None
    status_code: Optional[int] = None
    final_url: Optional[str] = None
    fetch_method: str = "requests"
    ok: bool = False
    rate_limited: bool = False   # True when 429 hit or domain cooldown is active


# ---------------------------------------------------------------------------
# Per-domain rate-limit cooldown
#
# When a host returns 429 we stop hitting it for the current run — retrying
# other paths on the same domain only makes the block worse. State is kept in
# a process-local dict guarded by a Lock, shared between the requests and
# Playwright paths so the browser fallback also honors the cooldown.
# ---------------------------------------------------------------------------

_domain_cooldowns: dict[str, float] = {}   # host (lowercase) -> cooldown_until unix ts
_domain_cooldown_lock = _threading.Lock()


def _host_of(url_or_host: str) -> str:
    """Return lowercased host for either a full URL or a bare host string."""
    if "://" in url_or_host or url_or_host.startswith("//"):
        return urlparse(url_or_host).netloc.lower()
    return url_or_host.split("/", 1)[0].lower()


def _cooldown_remaining(url_or_host: str) -> float:
    """Seconds remaining on the cooldown for this host, or 0 if none active."""
    host = _host_of(url_or_host)
    if not host:
        return 0.0
    with _domain_cooldown_lock:
        until = _domain_cooldowns.get(host)
        if until is None:
            return 0.0
        remaining = until - time.time()
        if remaining <= 0:
            _domain_cooldowns.pop(host, None)
            return 0.0
        return remaining


_COOLDOWN_MIN = 30  # floor — guards against Retry-After: 0 pathological responses


def _set_cooldown(url_or_host: str, seconds: float) -> float:
    """Register a cooldown and return the effective duration used.

    The caller passes whatever it considers the right wait — usually the
    Retry-After header value, or CRAWL_RATE_LIMIT_COOLDOWN as default. We
    only clamp the bounds: a tiny floor so 0/1-second responses still buy
    real breathing room, and CRAWL_RATE_LIMIT_COOLDOWN_MAX as the cap so a
    perverse HTTP-date Retry-After can't pin a domain out for hours.
    """
    host = _host_of(url_or_host)
    if not host:
        return 0.0
    duration = max(_COOLDOWN_MIN, min(seconds, CRAWL_RATE_LIMIT_COOLDOWN_MAX))
    with _domain_cooldown_lock:
        _domain_cooldowns[host] = time.time() + duration
    return duration


def clear_domain_cooldown(*hosts: str) -> None:
    """Clear cooldown(s) so a user-initiated retry runs immediately.

    For each host passed, also clears the ``www.<host>`` / ``<host>``-without-
    ``www`` variant — 429s typically land on the canonical host
    (e.g. ``www.example.com``) while the task row only stores the bare domain
    (``example.com``). Without this expansion a manual retry would clear the
    wrong key and immediately re-trip the cooldown after the canonical
    redirect resolves.
    """
    keys: set[str] = set()
    for h in hosts:
        if not h:
            continue
        h = h.lower().strip()
        if not h:
            continue
        keys.add(h)
        if h.startswith("www."):
            keys.add(h[4:])
        else:
            keys.add("www." + h)
    if not keys:
        return
    with _domain_cooldown_lock:
        for k in keys:
            _domain_cooldowns.pop(k, None)


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Parse Retry-After header; accepts integer seconds or HTTP-date."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(value)
        if dt is None:
            return None
        from datetime import timezone
        now = datetime.now(tz=dt.tzinfo or timezone.utc)
        return max(0.0, (dt - now).total_seconds())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Email extraction helpers
# ---------------------------------------------------------------------------

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
FALSE_POSITIVE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
NOREPLY_PREFIXES = (
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster",
)
SOCIAL_DOMAINS = (
    "facebook.com", "fb.com", "twitter.com", "x.com",
    "instagram.com", "linkedin.com", "youtube.com",
    "pinterest.com", "tiktok.com", "github.com",
)


def _is_valid_email(email: str) -> bool:
    """Filter out common false positive emails."""
    email_lower = email.lower()
    for ext in FALSE_POSITIVE_EXTENSIONS:
        if email_lower.endswith(ext):
            return False
    local_part = email_lower.split("@")[0]
    for prefix in NOREPLY_PREFIXES:
        if local_part.startswith(prefix):
            return False
    return True


def _extract_emails_from_html(html: str) -> Set[str]:
    """Extract emails via regex + mailto: links + JSON-LD from HTML content."""
    emails: Set[str] = set()
    for match in EMAIL_RE.findall(html):
        if _is_valid_email(match):
            emails.add(match.lower())
    soup = BeautifulSoup(html, "lxml")
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        if href.startswith("mailto:"):
            raw = href.replace("mailto:", "").split("?")[0].strip()
            if EMAIL_RE.fullmatch(raw) and _is_valid_email(raw):
                emails.add(raw.lower())
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            _extract_emails_from_jsonld(data, emails)
        except (json.JSONDecodeError, TypeError):
            pass
    return emails


def _extract_emails_from_jsonld(data, emails: Set[str]):
    """Recursively extract emails from JSON-LD structured data."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key.lower() == "email" and isinstance(value, str):
                clean = value.replace("mailto:", "").strip()
                if EMAIL_RE.fullmatch(clean) and _is_valid_email(clean):
                    emails.add(clean.lower())
            else:
                _extract_emails_from_jsonld(value, emails)
    elif isinstance(data, list):
        for item in data:
            _extract_emails_from_jsonld(item, emails)


def _extract_contact_form_urls(html: str, base_url: str) -> List[str]:
    """Find URLs that look like contact/inquiry forms."""
    forms: List[str] = []
    soup = BeautifulSoup(html, "lxml")
    for form in soup.find_all("form"):
        action = form.get("action", "")
        if action:
            full = urljoin(base_url, action)
            forms.append(full)
    contact_keywords = ("contact", "inquiry", "enquiry", "reach", "get in touch")
    for a_tag in soup.find_all("a", href=True):
        text = (a_tag.get_text() or "").lower()
        href = a_tag["href"].lower()
        if any(kw in text or kw in href for kw in contact_keywords):
            full = urljoin(base_url, a_tag["href"])
            if full not in forms:
                forms.append(full)
    return forms


def _extract_social_links(html: str, base_url: str) -> List[str]:
    """Extract social media profile links."""
    links: List[str] = []
    soup = BeautifulSoup(html, "lxml")
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        parsed = urlparse(href)
        domain = parsed.netloc.lower()
        if domain.startswith("www."):
            domain = domain[4:]
        if any(domain.endswith(sd) for sd in SOCIAL_DOMAINS):
            full = urljoin(base_url, href)
            if full not in links:
                links.append(full)
    return links


def _classify_email_role(local_part: str) -> str:
    """Classify email role tier by local part."""
    lp = local_part.lower().replace(".", "").replace("-", "").replace("_", "")
    for tier, keywords in EMAIL_ROLE_KEYWORDS.items():
        for kw in keywords:
            normalized_kw = kw.replace("-", "").replace("_", "")
            if lp == normalized_kw or lp.startswith(normalized_kw):
                return tier
    return "P4"


# ---------------------------------------------------------------------------
# Block page classifier
# ---------------------------------------------------------------------------

# HTTP status codes that indicate blocking / access denial
_BLOCK_STATUS_CODES = {401, 402, 403, 406, 409, 429, 503}

# High-confidence keywords: if any of these appear, page is blocked regardless of length.
# These are specific enough that real content pages virtually never contain them.
_BLOCK_KEYWORDS_HIGH = [
    "verify you are human", "are you a robot", "are not a robot",
    "checking your browser", "just a moment",
    "enable javascript and cookies to continue",
    "attention required", "additional verification required",
    "press & hold", "press and hold",
    "unusual traffic from your computer",
    "automated requests from your computer",
    "perimeterx", "px-captcha", "distil_r_captcha",
    "cf-browser-verification", "cf-challenge",
    "akamai bot manager", "access to this page has been denied",
]

# Lower-confidence keywords: require short body or few nav links to confirm
_BLOCK_KEYWORDS_LOW = [
    "access denied", "access issue",
    "captcha", "please verify",
    "blocked", "forbidden", "security check",
    "cloudflare", "incapsula", "sucuri", "akamai",
    "ip address", "contact support",
    "unusual traffic", "automated request",
]

# Title patterns that are dead giveaways
_BLOCK_TITLE_PATTERNS = [
    "access denied", "just a moment", "attention required",
    "security check", "blocked", "403 forbidden",
    "please wait", "checking your browser", "robot or human",
    "are you a robot",
]

# Minimum visible text length for a "real" page
_MIN_BODY_TEXT_LEN = 200


def _is_block_page(html: str, status_code: Optional[int]) -> tuple[bool, Optional[str]]:
    """Detect whether a page is a block / captcha / WAF interception page.

    Uses a 3-tier detection strategy:
      1. HTTP status code (instant)
      2. High-confidence keywords (no body-length check needed)
      3. Title patterns + low-confidence keywords with body heuristics

    Returns: (is_blocked, reason_string_or_None)
    """
    # Tier 1: Status code
    if status_code and status_code in _BLOCK_STATUS_CODES:
        return True, f"HTTP {status_code}"

    if not html:
        return False, None

    html_lower = html.lower()

    # Tier 2: High-confidence keywords — no confirmation needed
    for kw in _BLOCK_KEYWORDS_HIGH:
        if kw in html_lower:
            return True, f"block_keyword:{kw}"

    # Tier 2b: Title-based detection
    soup = BeautifulSoup(html, "lxml")
    title_text = ""
    if soup.title and soup.title.string:
        title_text = soup.title.string.strip().lower()
    for pattern in _BLOCK_TITLE_PATTERNS:
        if pattern in title_text:
            return True, f"block_title:{pattern}"

    # Tier 3: Low-confidence keywords — need body-length or nav confirmation
    body_text = soup.get_text(separator=" ", strip=True)
    nav_links = soup.find_all("a", href=True)
    for kw in _BLOCK_KEYWORDS_LOW:
        if kw in html_lower:
            if len(body_text) < _MIN_BODY_TEXT_LEN:
                return True, f"keyword:{kw}+short_body"
            if len(nav_links) < 3 and len(body_text) < 500:
                return True, f"keyword:{kw}+no_nav"

    # Tier 4: JS-only shell (body almost empty, many scripts)
    body = soup.find("body")
    if body:
        body_only = body.get_text(separator=" ", strip=True)
        scripts = soup.find_all("script")
        if len(body_only) < 50 and len(scripts) > 2:
            return True, "js_shell"

    return False, None


# ---------------------------------------------------------------------------
# HTTP fetching
# ---------------------------------------------------------------------------

class _DomainUnreachable(Exception):
    """Raised when a domain-level connection problem makes further fetches pointless."""


_FATAL_ERROR_TYPES = (
    requests.exceptions.SSLError,
    requests.exceptions.ConnectionError,
)


_req_local = _threading.local()


def _get_requests_session() -> requests.Session:
    """Return a thread-local Session so cookies (e.g. cf_clearance) persist
    across all requests to the same domain on this worker."""
    session = getattr(_req_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(CRAWL_DEFAULT_HEADERS)
        _req_local.session = session
    return session


def _reset_requests_session() -> None:
    """Clear the thread-local session — call before starting a new domain so
    cookies from one site don't leak into another."""
    session = getattr(_req_local, "session", None)
    if session is not None:
        try:
            session.close()
        except Exception:
            pass
    _req_local.session = None


def _fetch_page(url: str, raise_on_fatal: bool = False, referer: str | None = None) -> FetchResult:
    """Fetch a page with retries and exponential backoff. Returns FetchResult.

    Uses a realistic browser header set to reduce WAF block rate. Pass
    ``referer`` for non-homepage requests so the Sec-Fetch-Site / Referer
    pair matches real browser behaviour (same-origin navigation).

    429 handling: on the first 429 for a host we honor Retry-After (or apply
    CRAWL_RATE_LIMIT_COOLDOWN as default) and return immediately with
    ``rate_limited=True``. No URL-level retry — the domain is globally
    limited, hammering the same path would only deepen the block. Other 5xx
    errors still use the 2/4/8s exponential backoff.
    """
    # Pre-check the cooldown: if this host was just 429'd elsewhere in the
    # same batch, skip the request entirely rather than walking into the
    # block. This shares state across the requests/Playwright paths.
    remaining = _cooldown_remaining(url)
    if remaining > 0:
        return FetchResult(
            fetch_method="requests", status_code=429, final_url=url,
            ok=False, rate_limited=True,
        )

    session = _get_requests_session()
    headers = {}
    if referer:
        headers["Referer"] = referer
        headers["Sec-Fetch-Site"] = "same-origin"
    result = FetchResult(fetch_method="requests")
    for attempt in range(CRAWL_MAX_RETRIES):
        try:
            resp = session.get(url, headers=headers, timeout=CRAWL_TIMEOUT, allow_redirects=True)
            result.status_code = resp.status_code
            result.final_url = resp.url
            result.html = resp.text  # always capture body (needed for block detection)
            if resp.status_code == 200:
                result.ok = True
                return result
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                cooldown = _set_cooldown(url, retry_after or CRAWL_RATE_LIMIT_COOLDOWN)
                result.rate_limited = True
                ra_note = f" (Retry-After={retry_after}s)" if retry_after else ""
                logger.warning("HTTP 429 for %s — domain cooldown %ds%s", url, int(cooldown), ra_note)
                return result
            if resp.status_code in (500, 502, 503, 504):
                wait = 2 ** (attempt + 1)
                logger.warning("HTTP %d for %s, retrying in %ds", resp.status_code, url, wait)
                time.sleep(wait)
                continue
            # Non-retryable status (404, 403, etc.) — html preserved for block detection
            return result
        except _FATAL_ERROR_TYPES as exc:
            if raise_on_fatal:
                raise _DomainUnreachable(f"{url}: {exc}") from exc
            if attempt == 0:
                logger.warning("Connection error for %s: %s (will retry %d more time(s))",
                               url, type(exc).__name__, CRAWL_MAX_RETRIES - 1 - attempt)
            time.sleep(2 ** (attempt + 1))
        except requests.RequestException as exc:
            wait = 2 ** (attempt + 1)
            if attempt == 0:
                logger.warning("Request error for %s: %s, retrying in %ds", url, exc, wait)
            time.sleep(wait)
    return result


# ---------------------------------------------------------------------------
# Playwright (thread-local browser + context-level discovery)
# ---------------------------------------------------------------------------

_pw_local = _threading.local()
_pw_available: Optional[bool] = None  # None = not yet checked
_pw_semaphore = _threading.Semaphore(2)  # limit concurrent browser instances to avoid OOM

# Resource types to block in Playwright (saves bandwidth and avoids ad-script hangs)
_PW_BLOCKED_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}
# Common ad / tracking domains to block
_PW_BLOCKED_DOMAINS = {
    "doubleclick.net", "googlesyndication.com", "googleadservices.com",
    "google-analytics.com", "googletagmanager.com", "facebook.net",
    "facebook.com", "analytics.tiktok.com", "ads-twitter.com",
    "amazon-adsystem.com", "adnxs.com", "adsrvr.org",
}


def _pw_block_resources(route):
    """Abort requests for heavy/unnecessary resources in Playwright."""
    req = route.request
    if req.resource_type in _PW_BLOCKED_RESOURCE_TYPES:
        route.abort()
        return
    url_lower = req.url.lower()
    for ad_domain in _PW_BLOCKED_DOMAINS:
        if ad_domain in url_lower:
            route.abort()
            return
    route.continue_()


def _get_playwright_browser():
    """Return a thread-local Playwright browser, creating one if needed.

    Limited to 2 concurrent browser instances via semaphore to prevent OOM
    when multiple crawl batches or retries run in parallel.
    """
    global _pw_available
    if _pw_available is False:
        return None

    browser = getattr(_pw_local, "browser", None)
    if browser is not None:
        return browser

    # Acquire semaphore before creating a new instance
    if not _pw_semaphore.acquire(timeout=CRAWL_TIMEOUT * 3):
        logger.warning("Playwright semaphore timeout — too many concurrent browser instances")
        return None

    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        _pw_local.pw = pw
        _pw_local.browser = pw.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-features=IsolateOrigins,site-per-process",
                "--no-sandbox",
                "--disable-web-security",
                "--disable-dev-shm-usage",
            ],
        )
        _pw_available = True
        _pw_local._holds_semaphore = True
        return _pw_local.browser
    except Exception:
        _pw_semaphore.release()
        _pw_available = False
        logger.info("Playwright not available, skipping JS rendering fallback")
        return None


# JS injected before page scripts run — removes common automation markers
# that Cloudflare/DataDome/etc check for.
_PW_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
window.chrome = window.chrome || {runtime: {}};
const origQuery = window.navigator.permissions && window.navigator.permissions.query;
if (origQuery) {
    window.navigator.permissions.query = (p) => (
        p && p.name === 'notifications'
            ? Promise.resolve({state: Notification.permission})
            : origQuery(p)
    );
}
"""


def _build_pw_context(browser):
    """Create a Playwright BrowserContext with realistic fingerprint + stealth."""
    context = browser.new_context(
        user_agent=CRAWL_USER_AGENT,
        viewport={"width": 1920, "height": 1080},
        locale="en-US",
        timezone_id="America/New_York",
        java_script_enabled=True,
        extra_http_headers={
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": CRAWL_DEFAULT_HEADERS["Accept-Encoding"],
            "Accept": CRAWL_DEFAULT_HEADERS["Accept"],
            "Upgrade-Insecure-Requests": "1",
            "DNT": "1",
        },
    )
    context.add_init_script(_PW_STEALTH_JS)
    context.route("**/*", _pw_block_resources)
    return context


def _get_or_create_pw_context(browser):
    """Return a thread-local Playwright context, creating one if needed.

    Sharing one context across all Playwright fetches for a single domain
    preserves cookies from JS challenges (Cloudflare cf_clearance, DataDome
    datadome, etc.) — without this, each page re-triggers the challenge.
    """
    context = getattr(_pw_local, "context", None)
    if context is not None:
        return context
    context = _build_pw_context(browser)
    _pw_local.context = context
    return context


def _close_pw_context() -> None:
    """Close the thread-local Playwright context — call at domain boundary."""
    context = getattr(_pw_local, "context", None)
    if context is not None:
        try:
            context.close()
        except Exception:
            pass
        _pw_local.context = None


def _sync_pw_cookies_to_requests() -> int:
    """Copy cookies from the Playwright context into the requests Session.

    If Playwright solved a Cloudflare/DataDome JS challenge, the challenge
    cookies (cf_clearance, datadome, __cf_bm, ...) live in the browser
    context. Bridging them to the thread-local requests Session lets HTTP
    follow-up fetches bypass the same challenge without re-rendering.

    Returns the number of cookies copied.
    """
    context = getattr(_pw_local, "context", None)
    if context is None:
        return 0
    session = getattr(_req_local, "session", None)
    if session is None:
        return 0
    try:
        pw_cookies = context.cookies()
    except Exception:
        return 0
    copied = 0
    for c in pw_cookies:
        try:
            session.cookies.set(
                name=c.get("name"),
                value=c.get("value"),
                domain=c.get("domain"),
                path=c.get("path") or "/",
                secure=c.get("secure", False),
            )
            copied += 1
        except Exception:
            continue
    return copied


def _cleanup_playwright_thread():
    """Close thread-local Playwright context/browser and release the semaphore."""
    _close_pw_context()
    browser = getattr(_pw_local, "browser", None)
    if browser:
        try:
            browser.close()
        except Exception:
            pass
        _pw_local.browser = None
    pw = getattr(_pw_local, "pw", None)
    if pw:
        try:
            pw.stop()
        except Exception:
            pass
        _pw_local.pw = None
    if getattr(_pw_local, "_holds_semaphore", False):
        _pw_semaphore.release()
        _pw_local._holds_semaphore = False


def _fetch_page_playwright(url: str, referer: str | None = None) -> FetchResult:
    """Fetch a single page via Playwright, reusing the shared domain context.

    The context persists across calls within one domain so cookies obtained
    from a JS challenge on the homepage (cf_clearance etc.) carry over to
    subsequent targeted retries — which is exactly the retry flow that
    needs them most.

    Honors the shared per-domain cooldown set by the requests path, so the
    browser fallback doesn't walk into a 429 the requests path already saw.
    """
    # Pre-check the shared cooldown
    if _cooldown_remaining(url) > 0:
        return FetchResult(
            fetch_method="playwright", status_code=429, final_url=url,
            ok=False, rate_limited=True,
        )

    result = FetchResult(fetch_method="playwright")
    browser = _get_playwright_browser()
    if browser is None:
        return result
    page = None
    try:
        context = _get_or_create_pw_context(browser)
        page = context.new_page()
        goto_kwargs = {"timeout": CRAWL_TIMEOUT * 1000, "wait_until": "domcontentloaded"}
        if referer:
            goto_kwargs["referer"] = referer
        resp = page.goto(url, **goto_kwargs)
        # Small wait for JS-based challenges (Cloudflare turnstile etc.) to resolve
        try:
            page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass
        result.html = page.content()
        result.status_code = resp.status if resp else None
        result.final_url = page.url
        result.ok = bool(result.html)
        if result.status_code == 429:
            retry_after = None
            try:
                retry_after = _parse_retry_after(resp.headers.get("retry-after")) if resp else None
            except Exception:
                pass
            cooldown = _set_cooldown(url, retry_after or CRAWL_RATE_LIMIT_COOLDOWN)
            result.rate_limited = True
            result.ok = False
            logger.warning("Playwright HTTP 429 for %s — domain cooldown %ds", url, int(cooldown))
    except Exception as exc:
        logger.warning("Playwright fetch failed for %s: %s", url, exc)
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass
    return result


def _browser_discover_and_crawl(
    base_url: str,
    robot_parser,
) -> tuple[Optional[str], List[dict], list[FetchResult]]:
    """Full browser discovery fallback.

    Renders the homepage in Playwright, rediscovers nav links from the rendered
    DOM, then fetches high-value pages within the same browser session.

    Returns: (homepage_html, nav_pages, fetch_results_for_logging)
    """
    browser = _get_playwright_browser()
    if browser is None:
        return None, [], []

    results: list[FetchResult] = []

    # Honor cooldown set by an earlier path (requests fetch, prior PW call, etc.)
    if _cooldown_remaining(base_url) > 0:
        logger.info("Browser discovery skipped for %s — domain in 429 cooldown", base_url)
        fr = FetchResult(fetch_method="playwright", final_url=base_url, rate_limited=True)
        results.append(fr)
        return None, [], results

    try:
        # Use (and keep) the shared domain context so any cookies earned here
        # (cf_clearance from JS challenges, etc.) remain available for the
        # Stage-4 targeted retry that runs afterwards.
        context = _get_or_create_pw_context(browser)
        page = context.new_page()

        # 1) Render homepage
        t0 = time.time()
        resp = page.goto(base_url, timeout=CRAWL_TIMEOUT * 2000, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass
        homepage_html = page.content()
        hp_status = resp.status if resp else None
        hp_result = FetchResult(
            html=homepage_html,
            status_code=hp_status,
            final_url=page.url,
            fetch_method="playwright",
            ok=bool(homepage_html),
        )
        if hp_status == 429:
            retry_after = None
            try:
                retry_after = _parse_retry_after(resp.headers.get("retry-after")) if resp else None
            except Exception:
                pass
            cooldown = _set_cooldown(page.url or base_url, retry_after or CRAWL_RATE_LIMIT_COOLDOWN)
            hp_result.rate_limited = True
            hp_result.ok = False
            logger.warning("Browser discovery HTTP 429 for %s — domain cooldown %ds",
                           base_url, int(cooldown))
        results.append(hp_result)

        homepage_final = page.url
        page.close()

        # On 429 stop the whole browser discovery — don't burn more nav fetches
        # against a domain that just told us to back off.
        if hp_result.rate_limited:
            return None, [], results

        if not homepage_html:
            return None, [], results

        # 2) Rediscover nav links from rendered DOM
        nav_pages = discover_nav_links(homepage_html, homepage_final)

        # 3) Fetch high-value pages (P1-P2 only) within same context
        fetched_urls = {homepage_final, base_url}
        for nav in nav_pages:
            if nav["tier"] not in ("P1", "P2"):
                continue
            nav_url = nav["url"]
            if nav_url in fetched_urls:
                continue
            if _is_disallowed(nav_url, robot_parser):
                continue
            # Re-check cooldown each iteration in case a parallel worker on
            # another path tripped 429 against the same host since we started.
            if _cooldown_remaining(nav_url) > 0:
                logger.info("Browser nav skipped for %s — domain in 429 cooldown", nav_url)
                results.append(FetchResult(
                    fetch_method="playwright", final_url=nav_url, rate_limited=True
                ))
                break
            fetched_urls.add(nav_url)

            try:
                nav_page = context.new_page()
                nav_resp = nav_page.goto(
                    nav_url,
                    timeout=CRAWL_TIMEOUT * 1000,
                    wait_until="domcontentloaded",
                    referer=homepage_final,
                )
                nav_status = nav_resp.status if nav_resp else None
                nav_html = nav_page.content()
                fr = FetchResult(
                    html=nav_html,
                    status_code=nav_status,
                    final_url=nav_page.url,
                    fetch_method="playwright",
                    ok=bool(nav_html),
                )
                if nav_status == 429:
                    retry_after = None
                    try:
                        retry_after = _parse_retry_after(nav_resp.headers.get("retry-after")) if nav_resp else None
                    except Exception:
                        pass
                    cooldown = _set_cooldown(
                        nav_page.url or nav_url,
                        retry_after or CRAWL_RATE_LIMIT_COOLDOWN,
                    )
                    fr.rate_limited = True
                    fr.ok = False
                    logger.warning("Browser nav HTTP 429 for %s — domain cooldown %ds",
                                   nav_url, int(cooldown))
                results.append(fr)
                nav_page.close()
                # Stop the loop on 429 so we don't keep adding fuel to the fire.
                if fr.rate_limited:
                    break
            except Exception as exc:
                logger.debug("Browser fallback page error %s: %s", nav_url, exc)
                results.append(FetchResult(fetch_method="playwright", final_url=nav_url))

            if len(fetched_urls) > 8:
                break  # Limit browser fetches

        return homepage_html, nav_pages, results

    except Exception as exc:
        logger.warning("Browser discovery failed for %s: %s", base_url, exc)
        return None, [], results


# ---------------------------------------------------------------------------
# Domain normalization & helpers
# ---------------------------------------------------------------------------

def _normalize_domain(raw: str) -> str:
    """Canonicalize a raw domain input to a comparable host form.

    Accepts any of: bare domain, full URL, protocol-relative URL, host:port,
    trailing slash/dot, mixed case, IDN Unicode, user:pass@host. Returns the
    lowercased ASCII host with ``www.`` and port stripped, or ``""`` on
    unparseable input.

    Intentional non-goals:
      - Does NOT collapse subdomains to eTLD+1 — ``blog.example.com`` and
        ``shop.example.com`` are separate outreach targets (different editors,
        different content, often different owners). Only variants of the same
        host are deduped.
      - Does NOT validate that the host actually resolves.
    """
    if not raw:
        return ""
    raw = raw.strip()
    if not raw:
        return ""

    # Make urlparse's netloc-detection reliable:
    #   - protocol-relative "//host" → prepend scheme
    #   - bare "host" / "host/path" / "host:port" → prepend scheme
    if raw.startswith("//"):
        raw = "https:" + raw
    elif "://" not in raw:
        raw = "https://" + raw

    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""

    # urlparse.hostname is already lowercased and strips userinfo + port
    host = parsed.hostname
    if not host:
        return ""

    # FQDN trailing dot (valid DNS but not useful for dedup)
    host = host.rstrip(".")
    if not host:
        return ""

    # www prefix. NOTE: removeprefix, NOT lstrip — see domain_selection.py
    # for the same reason (lstrip strips a character set).
    host = host.removeprefix("www.")

    # IDN → punycode so downstream HTTP libs and DB comparisons behave
    try:
        host = host.encode("idna").decode("ascii")
    except (UnicodeError, UnicodeDecodeError):
        # Unencodable (mixed-script, too long, etc.) — keep the unicode form
        # rather than crashing; downstream crawl may still work.
        pass

    return host


def _domain_to_url(domain: str) -> str:
    return f"https://{domain}"


def _is_disallowed(url: str, robot_parser) -> bool:
    """Check if a URL is disallowed by robots.txt using the proper parser."""
    return not is_allowed_by_robots(robot_parser, url)


def _resolve_canonical_host(result: FetchResult, domain: str) -> str:
    """Determine the canonical host from the homepage fetch result.

    Uses final_url (after redirects) to detect www-redirects like
    bhg.com → www.bhg.com.
    """
    if result.final_url:
        parsed = urlparse(result.final_url)
        host = parsed.netloc.lower()
        if host and host != domain:
            logger.info("Canonical host resolved: %s → %s", domain, host)
            return host
    return domain


# ---------------------------------------------------------------------------
# Import domains
# ---------------------------------------------------------------------------

def import_domains(
    db: Session,
    domains: List[str],
    source_type: str = "manual",
    filename: Optional[str] = None,
    force_recrawl: bool = False,
    prescreen_mode: str = "legacy",
) -> dict:
    """Create a CrawlBatch with one CrawlTask per unique domain.

    Returns dict with import summary counts.
    Domains on the platform blacklist are always skipped (regardless of mode).
    Domains already known in CrawlTask / StagedContact / Contact are skipped
    unless ``force_recrawl=True``.

    ``prescreen_mode`` controls Layer-1 triage:
      - ``"legacy"`` (default): only the exact platform blacklist + TLD check
        apply, matching pre-prescreen behavior. No AiResearchCache writes.
      - ``"v2"``: every surviving domain runs ``prescreen_rules()``; rows
        marked ``reject`` get a cache entry but no CrawlTask (so we never
        spend crawl budget on them); ``pass`` / ``review`` rows proceed to
        CrawlTask creation, with the prescreen verdict cached for Layer-3
        budget gating and UI display.
    """
    from services.prescreen import prescreen_rules, record_prescreen

    normalized_mode = (prescreen_mode or "legacy").strip().lower()
    if normalized_mode not in {"legacy", "v2"}:
        normalized_mode = "legacy"

    seen: Set[str] = set()
    clean_domains: List[str] = []
    skipped_blacklist = 0
    skipped_existing = 0
    skipped_duplicate_input = 0
    skipped_prescreen = 0
    prescreen_stats = {"pass": 0, "review": 0, "reject": 0}

    if force_recrawl:
        existing_domains: set[str] = set()
    else:
        existing_domains = set(
            d for (d,) in db.query(CrawlTask.domain).distinct().all() if d
        )
        existing_domains.update(
            d for (d,) in db.query(StagedContact.domain).distinct().all() if d
        )
        existing_domains.update(
            d
            for (d,) in db.query(Contact.domain)
            .filter(Contact.is_deleted == False)  # noqa: E712
            .distinct()
            .all()
            if d
        )

    # First pass: dedup + platform blacklist + existing-domain skip. This is
    # the same behavior in both modes — prescreen_mode only changes what
    # happens to the domains that survive this round.
    for raw in domains:
        d = _normalize_domain(raw)
        if not d:
            continue
        if d in seen:
            skipped_duplicate_input += 1
            continue
        seen.add(d)
        if _is_platform_blacklisted(d):
            skipped_blacklist += 1
            continue
        if d in existing_domains:
            skipped_existing += 1
            continue
        clean_domains.append(d)

    # Second pass (v2 only): rule prescreen. Rule-rejected domains still
    # get a CrawlTask row (with status=skipped_prescreen) so they show up
    # in batch totals, /tasks listings, and can be revived via the
    # include_skipped flag on /prescreen-ai. Dropping them entirely here
    # would hide the "we rule-rejected N domains" signal from every UI
    # that reads the batch after import.
    prescreen_results: dict[str, "PrescreenResult"] = {}
    prescreen_reject_domains: set[str] = set()
    if normalized_mode == "v2":
        for d in clean_domains:
            result = prescreen_rules(db, d)
            record_prescreen(db, d, result)
            prescreen_results[d] = result
            prescreen_stats[result.status] = prescreen_stats.get(result.status, 0) + 1
            if result.status == "reject":
                skipped_prescreen += 1
                prescreen_reject_domains.add(d)
        # Persist the prescreen cache writes before we create the batch so
        # they survive even if the batch creation fails. Using flush keeps
        # the same transaction for atomicity with the batch/task inserts.
        db.flush()

    if not clean_domains:
        return {
            "batch": None,
            "skipped_blacklist": skipped_blacklist,
            "skipped_existing": skipped_existing,
            "skipped_duplicate_input": skipped_duplicate_input,
            "skipped_prescreen": skipped_prescreen,
            "prescreen_stats": prescreen_stats,
            "prescreen_mode": normalized_mode,
        }

    batch = CrawlBatch(
        source_type=source_type,
        source_filename=filename,
        # Includes rule-rejected domains so downstream accounting matches
        # the "we saw N domains at import" story. The crawler's finalize
        # logic subtracts skipped_prescreen when classifying batch status
        # (see services.crawler batch status recompute), so rejects don't
        # pull the batch into a never-completed state.
        domain_count=len(clean_domains),
        status="pending",
        prescreen_mode=normalized_mode,
    )
    db.add(batch)
    db.flush()

    for domain in clean_domains:
        initial_status = (
            "skipped_prescreen" if domain in prescreen_reject_domains else "pending"
        )
        task = CrawlTask(batch_id=batch.id, domain=domain, status=initial_status)
        if initial_status == "skipped_prescreen":
            # Mirror the rule reason onto the task so the UI can show why
            # this domain was held back without joining AiResearchCache.
            pr = prescreen_results.get(domain)
            if pr is not None:
                task.error_message = f"prescreen_rule_reject: {pr.reason}"[:500]
        db.add(task)

    extra_parts = []
    if skipped_blacklist:
        extra_parts.append(f"skipped {skipped_blacklist} blacklisted")
    if skipped_existing:
        extra_parts.append(f"skipped {skipped_existing} existing")
    if skipped_duplicate_input:
        extra_parts.append(f"skipped {skipped_duplicate_input} duplicate-in-input")
    if skipped_prescreen:
        extra_parts.append(f"prescreen rejected {skipped_prescreen}")
    if normalized_mode == "v2":
        extra_parts.append(
            f"prescreen pass/review/reject = "
            f"{prescreen_stats['pass']}/{prescreen_stats['review']}/{prescreen_stats['reject']}"
        )
    extra_msg = f", {', '.join(extra_parts)}" if extra_parts else ""
    db.add(EventLog(
        event_type="crawl",
        entity_type="batch",
        entity_id=batch.id,
        message=f"Imported {len(clean_domains)} domains{extra_msg} (source: {source_type}, mode: {normalized_mode})",
    ))
    db.commit()
    logger.info(
        "Created batch %d mode=%s with %d domains (%d blacklisted, %d existing, %d dup-in-input, %d prescreen-reject)",
        batch.id,
        normalized_mode,
        len(clean_domains),
        skipped_blacklist,
        skipped_existing,
        skipped_duplicate_input,
        skipped_prescreen,
    )
    return {
        "batch": batch,
        "skipped_blacklist": skipped_blacklist,
        "skipped_existing": skipped_existing,
        "skipped_duplicate_input": skipped_duplicate_input,
        "skipped_prescreen": skipped_prescreen,
        "prescreen_stats": prescreen_stats,
        "prescreen_mode": normalized_mode,
    }


def parse_csv_domains(file_content: bytes) -> List[str]:
    """Parse domains from CSV bytes. Expects a 'domain' column."""
    text = file_content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    domains: List[str] = []
    if reader.fieldnames is None:
        return domains
    domain_col = None
    for col in reader.fieldnames:
        if col.strip().lower() == "domain":
            domain_col = col
            break
    if domain_col is None:
        domain_col = reader.fieldnames[0]
    for row in reader:
        val = row.get(domain_col, "").strip()
        if val:
            domains.append(val)
    return domains


# ---------------------------------------------------------------------------
# Crawl a single domain (4-stage pipeline)
# ---------------------------------------------------------------------------

def crawl_single_domain(db: Session, task_id: int):
    """Crawl one domain using the 4-stage anti-block pipeline:

    Stage 1 — Discovery: robots.txt → sitemap → canonical host
    Stage 2 — HTTP Fast Path: homepage + high-value pages
    Stage 3 — Block Detection: classify each page before extraction
    Stage 4 — Browser Fallback: Playwright takes over blocked critical pages
    """
    task = db.query(CrawlTask).get(task_id)
    if task is None:
        logger.error("CrawlTask %d not found", task_id)
        return

    task.status = "running"
    task.attempt_count += 1
    db.commit()

    # Fresh session/context per domain — prevents cookie leakage between
    # unrelated sites and keeps the Playwright context lifetime bounded.
    _reset_requests_session()
    _close_pw_context()

    domain = task.domain
    base_url = _domain_to_url(domain)
    pages_crawled = 0
    blocked_count = 0
    blocked_reasons: list[str] = []
    consecutive_blocks = 0          # 429 / block circuit breaker
    rate_limited = False            # set True when breaker trips
    pw_consecutive_fails = 0        # Playwright failure circuit breaker

    email_data: dict[str, dict] = {}
    all_contact_forms: List[str] = []
    all_social_links: List[str] = []

    # --- Prescreen-aware crawl budget ---
    # A domain that cleared Layer-1/2 with a strong "pass" verdict gets the
    # normal budget; a "review" domain gets a reduced budget since we're
    # uncertain it's worth spending the full 10 fetches on. "reject" tasks
    # never reach this function (they're marked ``skipped_prescreen`` and
    # filtered out by the runner), but we defend-in-depth just in case.
    page_limit = CRAWL_PAGE_LIMIT
    follow_limit = CRAWL_FOLLOW_LIMIT
    fallback_page_limit = CRAWL_FALLBACK_PAGE_LIMIT
    prescreen_verdict: str | None = None
    cache_row = (
        db.query(AiResearchCache)
        .filter(AiResearchCache.domain == domain)
        .first()
    )
    if cache_row and cache_row.prescreen_status:
        prescreen_verdict = cache_row.prescreen_status
        if prescreen_verdict == "review":
            # Half budget, integer-floored, minimum 2 pages so discovery
            # still works (homepage + at least one contact candidate).
            page_limit = max(2, CRAWL_PAGE_LIMIT // 2)
            follow_limit = max(1, CRAWL_FOLLOW_LIMIT // 2)
            fallback_page_limit = max(1, CRAWL_FALLBACK_PAGE_LIMIT // 2)
            logger.info(
                "Prescreen=review for %s: reduced budget pages=%d follow=%d fallback=%d",
                domain, page_limit, follow_limit, fallback_page_limit,
            )
        elif prescreen_verdict == "reject":
            # Shouldn't happen — /start filters these — but be defensive.
            logger.warning(
                "Prescreen=reject task %d (%s) reached crawler; aborting",
                task_id, domain,
            )
            task.status = "skipped_prescreen"
            task.last_crawled_at = datetime.utcnow()
            task.error_message = f"prescreen_reject: {cache_row.prescreen_reason or ''}"[:500]
            db.commit()
            return

    # --- Helper: log a page fetch to CrawlPageLog ---
    def _log_page(url: str, result: FetchResult, was_blocked: bool = False,
                  blocked_reason: str | None = None, page_type: str | None = None,
                  emails_found: int = 0, duration_ms: int | None = None,
                  skipped_reason: str | None = None):
        db.add(CrawlPageLog(
            task_id=task.id,
            url=url,
            final_url=result.final_url if result else None,
            http_status=result.status_code if result else None,
            fetch_method=result.fetch_method if result else "skipped",
            page_type=page_type,
            emails_found=emails_found,
            was_blocked=was_blocked,
            blocked_reason=blocked_reason,
            skipped_reason=skipped_reason,
            duration_ms=duration_ms,
        ))

    def _log_skipped(url: str, reason: str):
        db.add(CrawlPageLog(
            task_id=task.id, url=url, fetch_method="skipped", skipped_reason=reason,
        ))

    # --- Helper: fetch + block-check + extract ---
    def _fetch_check_extract(
        url: str,
        method: str = "requests",
        referer: str | None = None,
        **fetch_kw,
    ) -> tuple[Optional[str], bool]:
        """Fetch a page, check for blocking, extract if clean.

        Pass ``referer`` (usually the homepage or parent page URL) so that
        Sec-Fetch-Site/Referer match real browser navigation. Without it,
        internal links would send Sec-Fetch-Site: none which looks like a
        direct fetch — exactly the pattern bot-detection looks for.

        Returns: (html_or_None, was_blocked)
        """
        nonlocal pages_crawled, blocked_count, consecutive_blocks, pw_consecutive_fails, rate_limited

        t0 = time.time()
        if method == "playwright":
            result = _fetch_page_playwright(url, referer=referer)
        else:
            result = _fetch_page(url, referer=referer, **fetch_kw)
        elapsed = int((time.time() - t0) * 1000)

        # 429 / active cooldown — abort domain for this run. The cooldown is
        # already set inside _fetch_page / _fetch_page_playwright, so no need
        # to retry: every subsequent request to this host would short-circuit
        # on the cooldown gate anyway.
        if result.rate_limited:
            rate_limited = True
            blocked_count += 1
            blocked_reasons.append(f"{url}: HTTP 429 (domain cooldown)")
            _log_page(url, result, was_blocked=True,
                      blocked_reason="rate_limited", duration_ms=elapsed)
            return None, True

        if not result.ok:
            # Track Playwright failures
            if method == "playwright":
                pw_consecutive_fails += 1

            # Still check for blocking on non-200 responses (403, 503, etc.)
            if result.status_code and result.status_code in _BLOCK_STATUS_CODES:
                blocked_count += 1
                consecutive_blocks += 1
                reason = f"HTTP {result.status_code}"
                if result.html:
                    _, kw_reason = _is_block_page(result.html, result.status_code)
                    if kw_reason:
                        reason = kw_reason
                blocked_reasons.append(f"{url}: {reason}")
                _log_page(url, result, was_blocked=True, blocked_reason=reason, duration_ms=elapsed)
                return None, True
            _log_page(url, result, duration_ms=elapsed)
            return None, False

        # Success — reset circuit breakers
        consecutive_blocks = 0
        if method == "playwright":
            pw_consecutive_fails = 0
        pages_crawled += 1

        # Block detection (Stage 3)
        blocked, reason = _is_block_page(result.html, result.status_code)
        if blocked:
            blocked_count += 1
            consecutive_blocks += 1
            if reason:
                blocked_reasons.append(f"{url}: {reason}")
            meta = extract_page_metadata(result.html)
            _log_page(url, result, was_blocked=True, blocked_reason=reason,
                      page_type=meta.get("page_type"), duration_ms=elapsed)
            return result.html, True

        # Clean page — reset block counter, extract data
        consecutive_blocks = 0
        meta = extract_page_metadata(result.html)
        page_type = meta.get("page_type", "other")
        page_emails = len(_extract_emails_from_html(result.html))

        _log_page(url, result, page_type=page_type,
                  emails_found=page_emails, duration_ms=elapsed)

        _process_page(result.html, result.final_url or url, domain,
                      email_data, all_contact_forms, all_social_links,
                      page_type, meta)

        return result.html, False

    try:
        # =================================================================
        # Stage 1: Discovery — robots.txt + sitemap + canonical host
        # =================================================================
        sitemap_urls, robot_parser = find_sitemaps(domain)
        # One shared budget per domain — caps total fetches, URLs collected,
        # and wall-clock time across the full sitemap tree so a pathological
        # site (100+ child sitemaps, giant news partitions) can't pin a worker.
        sm_budget = SitemapBudget.default()
        all_sitemap_pages: list[str] = []
        for sm_url in sitemap_urls:
            if sm_budget.exhausted():
                break
            all_sitemap_pages.extend(parse_sitemap(sm_url, budget=sm_budget))
        if sm_budget.exhaustion_reason:
            logger.info(
                "Sitemap budget exhausted for %s: %s (fetches=%d, urls=%d)",
                domain, sm_budget.exhaustion_reason,
                sm_budget.fetches_used, sm_budget.urls_collected,
            )
        sitemap_filtered = filter_sitemap_by_priority(all_sitemap_pages)
        task.sitemap_urls_found = len(all_sitemap_pages)

        # =================================================================
        # Stage 2: HTTP Fast Path — homepage
        # =================================================================
        # Check robots.txt before fetching homepage
        if _is_disallowed(base_url, robot_parser):
            logger.info("Homepage disallowed by robots.txt: %s", domain)
            _log_skipped(base_url, "disallowed by robots.txt")
            task.status = "blocked"
            task.failure_code = CrawlFailureCode.BLOCKED_BY_ROBOTS
            task.error_message = "robots.txt 禁止抓取首页"
            task.blocked_count = 1
            task.blocked_reason_summary = "robots.txt Disallow: /"
            task.last_crawled_at = datetime.utcnow()
            db.commit()
            return

        t0 = time.time()
        try:
            hp_result = _fetch_page(base_url, raise_on_fatal=True)
        except _DomainUnreachable as exc:
            logger.warning("域名不可达，跳过: %s — %s", domain, exc)
            _log_skipped(base_url, "unreachable")
            task.status = "failed"
            task.failure_code = CrawlFailureCode.DOMAIN_UNREACHABLE
            task.error_message = f"域名不可达: {exc}"
            task.last_crawled_at = datetime.utcnow()
            db.commit()
            return
        hp_elapsed = int((time.time() - t0) * 1000)

        # Homepage 429 — skip all further stages. Walking into Playwright or
        # target pages would just hit the same cooldown and waste time.
        if hp_result.rate_limited:
            logger.warning("Homepage 429 for %s — skipping remaining crawl stages", domain)
            _log_page(base_url, hp_result, was_blocked=True,
                      blocked_reason="rate_limited", duration_ms=hp_elapsed)
            task.pages_crawled = 0
            task.emails_found = 0
            task.blocked_count = 1
            task.blocked_reason_summary = "HTTP 429 on homepage"
            task.last_crawled_at = datetime.utcnow()
            task.status = "rate_limited"
            task.failure_code = CrawlFailureCode.RATE_LIMITED
            task.error_message = None
            db.commit()
            # Match the tail finalize path — domain still deserves AI fitness
            # research (it uses web search, not crawl data, so 429 is irrelevant).
            # The enqueue helper gates on prescreen_status=reject so Layer-2
            # rejects don't pointlessly enter the heavy research queue.
            from services.ai_research import enqueue_research
            enqueue_research(domain, db=db)
            return

        # Canonical host resolution
        canonical_host = _resolve_canonical_host(hp_result, domain)
        task.canonical_host = canonical_host
        if canonical_host != domain:
            base_url = f"https://{canonical_host}"

        # Classify homepage
        homepage_blocked = False
        nav_pages = []

        if hp_result.ok:
            pages_crawled += 1
            blocked, reason = _is_block_page(hp_result.html, hp_result.status_code)
            if blocked:
                homepage_blocked = True
                blocked_count += 1
                if reason:
                    blocked_reasons.append(f"homepage: {reason}")
                _log_page(base_url, hp_result, was_blocked=True, blocked_reason=reason,
                          page_type="homepage", duration_ms=hp_elapsed)
            else:
                meta = extract_page_metadata(hp_result.html)
                page_emails = len(_extract_emails_from_html(hp_result.html))
                _log_page(base_url, hp_result, page_type="homepage",
                          emails_found=page_emails, duration_ms=hp_elapsed)
                _process_page(hp_result.html, hp_result.final_url or base_url,
                              domain, email_data, all_contact_forms, all_social_links, "other")
                nav_pages = discover_nav_links(hp_result.html, hp_result.final_url or base_url)

                # AI fallback: if keyword-based discovery found few high-value
                # pages (common on non-English sites), ask AI to classify nav links
                p1p2_count = sum(1 for p in nav_pages if p.get("tier") in ("P1", "P2"))
                if p1p2_count < 2:
                    all_links = extract_all_nav_links(hp_result.html, hp_result.final_url or base_url)
                    if all_links:
                        ai_pages = analyze_nav_links(domain, all_links)
                        if ai_pages:
                            # Cap AI results by tier to avoid crawling dozens of blog pages
                            # P1: all, P2: max 3, P3: max 2, P4: discard. Total cap: 8
                            _tier_caps = {"P1": 999, "P2": 3, "P3": 2, "P4": 0}
                            _tier_counts: dict[str, int] = {}
                            capped: list[dict] = []
                            for ap in ai_pages:
                                tier = ap.get("tier", "P4")
                                cap = _tier_caps.get(tier, 0)
                                _tier_counts[tier] = _tier_counts.get(tier, 0) + 1
                                if _tier_counts[tier] <= cap and len(capped) < 8:
                                    capped.append(ap)
                            ai_pages = capped

                            logger.info("AI nav analysis enriched %s: +%d pages (capped from %d)",
                                        domain, len(ai_pages), sum(_tier_counts.values()))
                            # Merge AI results, preferring existing keyword matches
                            existing_urls = {p["url"] for p in nav_pages}
                            for ap in ai_pages:
                                if ap["url"] not in existing_urls:
                                    nav_pages.append(ap)
                                    existing_urls.add(ap["url"])
        else:
            # Homepage fetch failed — check if it's a block response (403, etc.)
            if hp_result.status_code and hp_result.status_code in _BLOCK_STATUS_CODES:
                homepage_blocked = True
                blocked_count += 1
                reason = f"HTTP {hp_result.status_code}"
                if hp_result.html:
                    _, kw_reason = _is_block_page(hp_result.html, hp_result.status_code)
                    if kw_reason:
                        reason = kw_reason
                blocked_reasons.append(f"homepage: {reason}")
                _log_page(base_url, hp_result, was_blocked=True, blocked_reason=reason,
                          duration_ms=hp_elapsed)
            else:
                _log_page(base_url, hp_result, duration_ms=hp_elapsed)

        # =================================================================
        # Stage 4 (early): Browser fallback if homepage was blocked
        # =================================================================
        browser_nav_results: list[FetchResult] = []
        if homepage_blocked or (hp_result.ok and not nav_pages and not email_data):
            logger.info("Homepage blocked or empty nav for %s, trying browser discovery", domain)
            browser_html, browser_nav, browser_results = _browser_discover_and_crawl(
                base_url, robot_parser
            )
            browser_nav_results = browser_results

            # If browser discovery hit a 429, raise the domain-wide flag so
            # subsequent stages (target pages, follow links, tier-2, retries)
            # all short-circuit. The cooldown itself is already set inside
            # _browser_discover_and_crawl.
            if any(br.rate_limited for br in browser_results):
                rate_limited = True
                logger.warning("Browser discovery hit 429 for %s — aborting domain", domain)

            # Log all browser fetch results
            for br in browser_results:
                br_url = br.final_url or base_url
                if br.ok:
                    br_blocked, br_reason = _is_block_page(br.html, br.status_code)
                    if br_blocked:
                        blocked_count += 1
                        if br_reason:
                            blocked_reasons.append(f"{br_url}: {br_reason}")
                        _log_page(br_url, br, was_blocked=True, blocked_reason=br_reason)
                    else:
                        meta = extract_page_metadata(br.html)
                        page_emails = len(_extract_emails_from_html(br.html))
                        _log_page(br_url, br, page_type=meta.get("page_type"),
                                  emails_found=page_emails)
                        _process_page(br.html, br_url, domain,
                                      email_data, all_contact_forms, all_social_links,
                                      meta.get("page_type", "other"), meta)
                        pages_crawled += 1
                else:
                    _log_page(br_url, br)

            # Use browser-discovered nav links if HTTP had none
            if browser_nav and not nav_pages:
                nav_pages = browser_nav

            # Use browser homepage if HTTP was blocked. Reuse the nav links
            # already discovered inside _browser_discover_and_crawl — those
            # were resolved against the browser's actual landed URL (post-
            # redirect), so example.com -> www.example.com keeps working.
            # The previous discover_nav_links(browser_html, base_url) call
            # here re-resolved against the original base_url, producing
            # wrong-host hrefs and re-triggering the same 403 wall.
            if browser_html and homepage_blocked and browser_nav:
                br_blocked, _ = _is_block_page(browser_html, 200)
                if not br_blocked:
                    nav_pages = browser_nav

            # If Playwright solved a JS challenge, bridge the challenge cookies
            # (cf_clearance, datadome, __cf_bm, ...) into the requests Session so
            # subsequent HTTP target/follow fetches can reuse that clearance
            # instead of hitting the same 403/503 wall.
            synced = _sync_pw_cookies_to_requests()
            if synced:
                logger.info("Bridged %d Playwright cookies to requests session for %s",
                            synced, domain)

        # =================================================================
        # Stage 2 (continued): Target pages via HTTP
        # =================================================================
        target_pages = merge_target_pages(sitemap_filtered, nav_pages)
        task.target_pages_found = len(target_pages)

        # seen_urls tracks URLs we should NOT refetch:
        # - homepage (already fetched)
        # - URLs that browser fallback already processed
        # - URLs queued as follow-links (populated during target loop below)
        # It must NOT pre-include target_pages, otherwise the target loop's
        # own `if url in seen_urls: continue` guard would skip every one.
        seen_urls: set[str] = set()
        for br in browser_nav_results:
            if br.final_url:
                seen_urls.add(br.final_url)
        seen_urls.add(base_url)
        if hp_result.final_url:
            seen_urls.add(hp_result.final_url)

        # Split target pages by tier. Tier-1 (P1-P3) are real contact / about /
        # partnership pages — high signal for emails. Tier-2 (P4-P5) are blog,
        # privacy, terms — low signal AND the most aggressively rate-limited.
        # We only touch tier 2 if tier 1 produced no emails.
        primary_tiers = ("P1", "P2", "P3")
        primary_target_pages = [p for p in target_pages if p.get("tier") in primary_tiers]
        fallback_target_pages = [p for p in target_pages if p.get("tier") not in primary_tiers]

        existing_target_urls = {p["url"] for p in target_pages}
        for path in CRAWL_CONTACT_PATHS_PRIMARY:
            fallback_url = urljoin(base_url + "/", path.lstrip("/"))
            if fallback_url not in existing_target_urls and fallback_url not in seen_urls:
                primary_target_pages.append({"url": fallback_url, "tier": "P1"})
                existing_target_urls.add(fallback_url)

        # Fetch target pages (with block detection)
        blocked_critical_urls: list[str] = []  # URLs blocked by HTTP, candidates for browser retry
        follow_candidates = []

        _BLOCK_BREAKER_THRESHOLD = 3

        for page_info in primary_target_pages[:page_limit]:
            # Domain-level 429 already tripped — stop immediately.
            if rate_limited:
                break
            # Circuit breaker: stop fetching if domain is rate-limiting us
            if consecutive_blocks >= _BLOCK_BREAKER_THRESHOLD:
                rate_limited = True
                logger.warning("Circuit breaker tripped for %s after %d consecutive blocks, "
                               "stopping HTTP crawl", domain, consecutive_blocks)
                break

            url = page_info["url"]
            if url in seen_urls:
                continue
            if url == base_url or url == hp_result.final_url:
                continue
            if _is_disallowed(url, robot_parser):
                _log_skipped(url, "disallowed")
                continue
            seen_urls.add(url)

            # Target pages are "navigated to" from the homepage
            html, was_blocked = _fetch_check_extract(
                url, referer=hp_result.final_url or base_url,
            )

            if was_blocked and page_info.get("tier") in ("P1", "P2"):
                blocked_critical_urls.append(url)

            if html and not was_blocked:
                follow_links = extract_follow_links(html, url)
                for fl in follow_links:
                    if fl["url"] not in seen_urls:
                        # Remember which page we followed this link from so
                        # the follow-link fetch sends the right Referer.
                        fl["_parent_url"] = url
                        follow_candidates.append(fl)
                        seen_urls.add(fl["url"])

        # Fetch follow links (skip if rate-limited or we already have emails).
        # Once tier-1 yielded a usable address, deeper follow-links rarely add
        # better contacts and just spend the domain's rate budget.
        if not rate_limited and not email_data:
            for fl in follow_candidates[:follow_limit]:
                if rate_limited or email_data:
                    break
                if consecutive_blocks >= _BLOCK_BREAKER_THRESHOLD:
                    rate_limited = True
                    logger.warning("Circuit breaker tripped for %s during follow links", domain)
                    break
                if _is_disallowed(fl["url"], robot_parser):
                    _log_skipped(fl["url"], "disallowed")
                    continue
                _fetch_check_extract(
                    fl["url"],
                    referer=fl.get("_parent_url") or hp_result.final_url or base_url,
                )

        # Tier 2 fallback — only when tier 1 came up empty. Privacy / terms
        # plus any P4/P5 sitemap entries we deferred. Capped tightly because
        # if tier 1 found nothing, the site likely doesn't expose contact info
        # at all and we shouldn't spend more 429-prone fetches confirming it.
        if not rate_limited and not email_data:
            tier2_candidates: list[dict] = list(fallback_target_pages)
            for path in CRAWL_CONTACT_PATHS_FALLBACK:
                tier2_url = urljoin(base_url + "/", path.lstrip("/"))
                if tier2_url not in existing_target_urls and tier2_url not in seen_urls:
                    tier2_candidates.append({"url": tier2_url, "tier": "P5"})
                    existing_target_urls.add(tier2_url)

            for page_info in tier2_candidates[:fallback_page_limit]:
                if rate_limited or email_data:
                    break
                if consecutive_blocks >= _BLOCK_BREAKER_THRESHOLD:
                    rate_limited = True
                    logger.warning("Circuit breaker tripped for %s during tier-2 fallback", domain)
                    break
                url = page_info["url"]
                if url in seen_urls:
                    continue
                if _is_disallowed(url, robot_parser):
                    _log_skipped(url, "disallowed")
                    continue
                seen_urls.add(url)
                _fetch_check_extract(
                    url, referer=hp_result.final_url or base_url,
                )

        # =================================================================
        # Stage 4 (targeted): Browser retry for blocked critical pages
        # =================================================================
        _PW_FAIL_THRESHOLD = 2

        if blocked_critical_urls and not rate_limited and not email_data:
            logger.info("Retrying %d blocked critical pages via Playwright for %s",
                        len(blocked_critical_urls), domain)
            for url in blocked_critical_urls[:5]:
                if pw_consecutive_fails >= _PW_FAIL_THRESHOLD:
                    logger.warning("Playwright breaker tripped for %s, skipping remaining retries", domain)
                    break
                if email_data:
                    break
                html, was_blocked = _fetch_check_extract(
                    url, method="playwright",
                    referer=hp_result.final_url or base_url,
                )
            # Any fresh challenge cookies earned during these retries should
            # feed the last-resort HTTP path as well.
            _sync_pw_cookies_to_requests()

        # =================================================================
        # Stage 4 (last resort): Browser fallback if still no emails
        # =================================================================
        if not email_data and not homepage_blocked and not rate_limited:
            if pw_consecutive_fails >= _PW_FAIL_THRESHOLD:
                logger.info("Skipping Playwright last-resort for %s (breaker tripped)", domain)
            else:
                logger.info("No emails found for %s, trying Playwright fallback", domain)
                fallback_urls = [base_url] + [
                    urljoin(base_url + "/", p.lstrip("/")) for p in CRAWL_CONTACT_PATHS[:3]
                ]
                for idx, url in enumerate(fallback_urls):
                    if pw_consecutive_fails >= _PW_FAIL_THRESHOLD:
                        logger.warning("Playwright breaker tripped for %s, stopping last-resort", domain)
                        break
                    # First URL is the homepage itself (no referer); subsequent
                    # URLs pretend to come from the homepage.
                    referer = None if idx == 0 else (hp_result.final_url or base_url)
                    html, was_blocked = _fetch_check_extract(
                        url, method="playwright", referer=referer,
                    )
                    if html and not was_blocked and email_data:
                        break

        # =================================================================
        # Finalize: aggregate results and create StagedContacts
        # =================================================================
        all_contact_forms = list(dict.fromkeys(all_contact_forms))
        all_social_links = list(dict.fromkeys(all_social_links))

        from services.email_validation import validate_email_full, apply_validation_to_staged

        for email, data in email_data.items():
            local_part = email.split("@")[0]
            role_tier = _classify_email_role(local_part)
            sources = list(data["sources"])
            best_metadata = data.get("metadata") or {}

            staged = StagedContact(
                crawl_task_id=task.id,
                email=email,
                domain=domain,
                source_url=", ".join(sources[:5]),
                discovery_count=len(sources),
                contact_form_url=data["forms"][0] if data["forms"] else (all_contact_forms[0] if all_contact_forms else None),
                social_links=json.dumps(data["social"][:10] or all_social_links[:10]) if (data["social"] or all_social_links) else None,
                page_type=best_metadata.get("page_type", "other"),
                page_title=best_metadata.get("title", ""),
                page_summary=best_metadata.get("meta_desc", ""),
                email_role_tier=role_tier,
            )

            try:
                validation = validate_email_full(email, domain)
                apply_validation_to_staged(staged, validation)
            except Exception as ve:
                logger.warning("Email validation failed for %s: %s", email, ve)

            db.add(staged)

        # Determine final task status
        task.pages_crawled = pages_crawled
        task.emails_found = len(email_data)
        task.blocked_count = blocked_count
        task.blocked_reason_summary = "; ".join(blocked_reasons[:5]) if blocked_reasons else None
        task.last_crawled_at = datetime.utcnow()
        task.error_message = None

        if rate_limited and not email_data:
            task.status = "rate_limited"
            task.failure_code = CrawlFailureCode.RATE_LIMITED
        elif blocked_count > 0 and not email_data:
            task.status = "blocked"
            task.failure_code = CrawlFailureCode.BLOCKED_BY_SITE
        elif email_data:
            # Success — crawled successfully and found usable emails.
            # blocked_count > 0 is OK: we pushed through some blocks and still
            # got emails, so the outcome is a win.
            task.status = "completed"
            task.failure_code = None
        else:
            # Clean crawl, no blocks, but zero emails — the site simply does
            # not expose a contact address the extractors can recognize.
            task.status = "completed"
            task.failure_code = CrawlFailureCode.NO_EMAIL_FOUND

    except Exception as exc:
        logger.exception("Error crawling %s", domain)
        task.status = "failed"
        task.failure_code = CrawlFailureCode.INTERNAL_ERROR
        task.error_message = str(exc)[:500]
        task.last_crawled_at = datetime.utcnow()

    db.commit()

    # --- Auto-trigger AI research for domain fitness screening ---
    # Enqueue to a single background worker thread (non-blocking, no
    # thread pile-up). enqueue_research gates on prescreen_status=reject
    # so Layer-2 rejects never reach the heavy web-search research flow
    # even if their CrawlTask somehow ends in a terminal state.
    if task.status in ("completed", "blocked", "rate_limited"):
        from services.ai_research import enqueue_research
        enqueue_research(domain, db=db)


def _process_page(
    html: str,
    url: str,
    domain: str,
    email_data: dict,
    all_contact_forms: list,
    all_social_links: list,
    page_type: str,
    metadata: dict | None = None,
):
    """Extract emails, forms, social links from a page and aggregate into email_data."""
    emails = _extract_emails_from_html(html)
    forms = _extract_contact_form_urls(html, url)
    social = _extract_social_links(html, url)

    all_contact_forms.extend(forms)
    all_social_links.extend(social)

    for email in emails:
        if email not in email_data:
            email_data[email] = {
                "sources": set(),
                "forms": [],
                "social": [],
                "metadata": metadata,
            }
        email_data[email]["sources"].add(url)
        email_data[email]["forms"].extend(forms)
        email_data[email]["social"].extend(social)
        if metadata and email_data[email]["metadata"]:
            current_type = email_data[email]["metadata"].get("page_type", "other")
            if page_type != "other" and current_type == "other":
                email_data[email]["metadata"] = metadata


# ---------------------------------------------------------------------------
# Run batch
# ---------------------------------------------------------------------------

# Cooperative pause registry. Keyed by batch_id; checked by workers before
# they pick up the next domain. Workers already mid-flight finish their
# current crawl_single_domain() call to avoid leaving partial page logs or
# leaked Playwright contexts behind. Cleared by run_batch once the batch
# transitions to "paused" status, or by start/delete handlers as a guard.
_paused_batches: set[int] = set()
_paused_lock = _threading.Lock()


def request_pause_batch(batch_id: int) -> None:
    with _paused_lock:
        _paused_batches.add(batch_id)


def is_batch_paused(batch_id: int) -> bool:
    with _paused_lock:
        return batch_id in _paused_batches


def _consume_pause_flag(batch_id: int) -> bool:
    with _paused_lock:
        if batch_id in _paused_batches:
            _paused_batches.discard(batch_id)
            return True
        return False


def clear_pause_flag(batch_id: int) -> None:
    with _paused_lock:
        _paused_batches.discard(batch_id)


def run_batch(db: Session, batch_id: int):
    """Run all pending tasks in a batch concurrently."""
    batch = db.query(CrawlBatch).get(batch_id)
    if batch is None:
        logger.error("CrawlBatch %d not found", batch_id)
        return

    batch.status = "running"
    db.commit()

    db.add(EventLog(
        event_type="crawl",
        entity_type="batch",
        entity_id=batch.id,
        message="Batch crawl started",
    ))
    db.commit()

    pending_tasks = (
        db.query(CrawlTask)
        .filter(CrawlTask.batch_id == batch_id, CrawlTask.status == "pending")
        .all()
    )
    task_ids = [t.id for t in pending_tasks]

    def _worker(tid: int):
        # Cooperative pause: skip task entirely if pause was requested
        # before this worker picked it up. Task remains in "pending" so a
        # later resume (POST /start) picks it up again.
        if is_batch_paused(batch_id):
            return
        worker_db = SessionLocal()
        try:
            crawl_single_domain(worker_db, tid)
        finally:
            worker_db.close()
            # Release Playwright resources for this thread to avoid OOM
            _cleanup_playwright_thread()

    with ThreadPoolExecutor(max_workers=CRAWL_CONCURRENCY) as pool:
        futures = {pool.submit(_worker, tid): tid for tid in task_ids}
        for future in as_completed(futures):
            tid = futures[future]
            try:
                future.result()
            except Exception as exc:
                logger.exception("Worker exception for task %d: %s", tid, exc)

    # Refresh batch stats
    db.refresh(batch)
    tasks = db.query(CrawlTask).filter(CrawlTask.batch_id == batch_id).all()

    # Pause path: workers exited early because pause was requested mid-batch.
    # Keep pending tasks pending and mark the batch paused; do not run the
    # completed/failed finalisation logic, since some tasks haven't even
    # been attempted yet.
    if _consume_pause_flag(batch_id):
        batch.status = "paused"
        db.commit()
        pending = sum(1 for t in tasks if t.status == "pending")
        completed_now = sum(1 for t in tasks if t.status == "completed")
        db.add(EventLog(
            event_type="crawl",
            entity_type="batch",
            entity_id=batch.id,
            message=f"Batch paused: {completed_now} completed, {pending} still pending",
        ))
        db.commit()
        logger.info("Batch %d paused: %d completed, %d pending", batch_id, completed_now, pending)
        return

    failed = sum(1 for t in tasks if t.status == "failed")
    completed = sum(1 for t in tasks if t.status == "completed")
    blocked = sum(1 for t in tasks if t.status == "blocked")
    rate_limited = sum(1 for t in tasks if t.status == "rate_limited")
    skipped = sum(1 for t in tasks if t.status == "skipped_prescreen")
    non_success = failed + blocked + rate_limited

    # Denominator: tasks that were actually attempted. Prescreen-skipped
    # tasks are intentional no-ops and shouldn't swing the batch verdict
    # (otherwise a batch where 8 of 10 got prescreen-rejected and 2
    # completed would never reach "completed" under the old failed ==
    # len(tasks) check).
    attempted = len(tasks) - skipped

    if attempted == 0:
        # All tasks were prescreen-skipped — batch still finishes cleanly.
        batch.status = "completed"
    elif non_success == attempted and rate_limited > 0:
        batch.status = "rate_limited"
    elif non_success == attempted and blocked > 0:
        batch.status = "blocked"
    elif failed == attempted:
        batch.status = "failed"
    elif blocked > 0 and completed == 0 and rate_limited == 0:
        batch.status = "blocked"
    else:
        batch.status = "completed"
    batch.finished_at = datetime.utcnow()
    db.commit()

    total_emails = sum(t.emails_found for t in tasks)
    parts = [f"{completed} completed", f"{failed} failed", f"{blocked} blocked"]
    if rate_limited:
        parts.append(f"{rate_limited} rate_limited")
    parts.append(f"{total_emails} emails")
    summary = ", ".join(parts)

    db.add(EventLog(
        event_type="crawl",
        entity_type="batch",
        entity_id=batch.id,
        message=f"Batch finished: {summary}",
    ))
    db.commit()
    logger.info("Batch %d finished: %s", batch_id, summary)
