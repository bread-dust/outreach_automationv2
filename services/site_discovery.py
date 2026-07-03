"""Site discovery service.

Discovers high-value pages on a target domain using:
  robots.txt → sitemap → homepage nav/footer → priority keyword filtering

Returns a prioritized list of URLs most likely to contain contact information.
"""

import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from core.config import (
    CRAWL_TIMEOUT,
    CRAWL_USER_AGENT,
    PAGE_PRIORITY_KEYWORDS,
    SITEMAP_DEADLINE_SECONDS,
    SITEMAP_FALLBACK_PATHS,
    SITEMAP_MAX_FETCHES,
    SITEMAP_MAX_URLS,
)

logger = logging.getLogger(__name__)

HEADERS = {"User-Agent": CRAWL_USER_AGENT}

# Sitemap XML namespaces
SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


# ---------------------------------------------------------------------------
# robots.txt parsing (using stdlib RobotFileParser for correct semantics)
# ---------------------------------------------------------------------------

def fetch_robots_txt(domain: str) -> dict:
    """Fetch and parse robots.txt for a domain.

    Returns: {sitemaps: [url, ...], robot_parser: RobotFileParser|None}

    Uses stdlib ``urllib.robotparser`` which correctly handles:
      - User-agent scoping (matches ``*`` and our bot name)
      - Allow / Disallow precedence (most-specific wins)
      - Wildcards (``*``, ``$``)
    """
    robots_url = f"https://{domain}/robots.txt"
    result: dict = {"sitemaps": [], "robot_parser": None}
    try:
        resp = requests.get(robots_url, headers=HEADERS, timeout=CRAWL_TIMEOUT, allow_redirects=True)
        if resp.status_code != 200:
            return result

        # Extract Sitemap directives (RobotFileParser exposes them but only via site_maps())
        for line in resp.text.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("sitemap:"):
                sitemap_url = stripped.split(":", 1)[1].strip()
                if sitemap_url:
                    result["sitemaps"].append(sitemap_url)

        # Build a proper parser
        rp = RobotFileParser()
        rp.set_url(robots_url)
        rp.parse(resp.text.splitlines())
        result["robot_parser"] = rp

    except requests.RequestException as e:
        logger.debug("robots.txt fetch failed for %s: %s", domain, e)
    return result


def is_allowed_by_robots(robot_parser: RobotFileParser | None, url: str) -> bool:
    """Check if our bot is allowed to fetch *url* according to robots.txt.

    Returns True (allowed) when there is no parser or the parser permits access.
    ``can_fetch`` already falls back to ``*`` rules when no bot-specific rule
    matches, so we must NOT ``or`` with ``can_fetch("*")`` — that would let the
    wildcard override a specific Disallow for our UA.
    """
    if robot_parser is None:
        return True
    return robot_parser.can_fetch(CRAWL_USER_AGENT, url)


# ---------------------------------------------------------------------------
# Sitemap discovery and parsing
# ---------------------------------------------------------------------------

def find_sitemaps(domain: str) -> tuple[list[str], RobotFileParser | None]:
    """Find sitemap URLs and a robots.txt parser for the domain.

    Returns: (sitemap_urls, robot_parser_or_None)
    """
    robots = fetch_robots_txt(domain)
    robot_parser = robots["robot_parser"]

    if robots["sitemaps"]:
        return robots["sitemaps"], robot_parser

    # Try fallback paths
    base = f"https://{domain}"
    found = []
    for path in SITEMAP_FALLBACK_PATHS:
        url = base + path
        try:
            resp = requests.head(url, headers=HEADERS, timeout=CRAWL_TIMEOUT, allow_redirects=True)
            if resp.status_code == 200:
                content_type = resp.headers.get("Content-Type", "")
                if "xml" in content_type or "text" in content_type:
                    found.append(url)
                    break
        except requests.RequestException:
            continue
    return found, robot_parser


@dataclass
class SitemapBudget:
    """Shared traversal budget for a single domain's sitemap tree.

    Pathological sites (e.g. news publishers with 100+ monthly sitemap
    partitions) can otherwise pin a worker for minutes. ``parse_sitemap``
    checks this before every HTTP fetch and before each URL append, and
    returns whatever it has accumulated once any limit is hit.

    One instance per ``find_sitemaps → parse_sitemap(...)`` cycle; pass the
    same instance to every recursive call so counters are shared.
    """
    max_fetches: int = SITEMAP_MAX_FETCHES
    max_urls: int = SITEMAP_MAX_URLS
    deadline: float = 0.0  # monotonic epoch; 0 = no deadline

    fetches_used: int = 0
    urls_collected: int = 0
    # First reason we stopped, for logging / diagnostics
    exhaustion_reason: str | None = None

    @classmethod
    def default(cls) -> "SitemapBudget":
        return cls(
            max_fetches=SITEMAP_MAX_FETCHES,
            max_urls=SITEMAP_MAX_URLS,
            deadline=time.monotonic() + SITEMAP_DEADLINE_SECONDS,
        )

    def exhausted(self) -> bool:
        if self.fetches_used >= self.max_fetches:
            if self.exhaustion_reason is None:
                self.exhaustion_reason = f"max_fetches={self.max_fetches}"
            return True
        if self.urls_collected >= self.max_urls:
            if self.exhaustion_reason is None:
                self.exhaustion_reason = f"max_urls={self.max_urls}"
            return True
        if self.deadline and time.monotonic() > self.deadline:
            if self.exhaustion_reason is None:
                self.exhaustion_reason = "deadline"
            return True
        return False

    def remaining_urls(self) -> int:
        return max(0, self.max_urls - self.urls_collected)


def parse_sitemap(
    url: str,
    max_depth: int = 3,
    budget: SitemapBudget | None = None,
) -> list[str]:
    """Parse a sitemap (or sitemap index) and return all page URLs.

    Recursively expands sitemap index files up to ``max_depth`` levels.
    Respects a shared ``SitemapBudget`` across the whole traversal — callers
    should create one budget per domain and pass it to every top-level call
    so per-domain limits are enforced. If ``budget`` is None, a default
    budget is created on first entry.
    """
    if budget is None:
        budget = SitemapBudget.default()

    if max_depth <= 0 or budget.exhausted():
        return []

    # Count the fetch attempt BEFORE the request, so a hanging/timeout fetch
    # still costs us a slot. Otherwise a sitemap with 50 timing-out children
    # would exhaust our real wall-clock budget while leaving max_fetches
    # untouched.
    budget.fetches_used += 1
    try:
        resp = requests.get(url, headers=HEADERS, timeout=CRAWL_TIMEOUT, allow_redirects=True)
        if resp.status_code != 200:
            return []
    except requests.RequestException as e:
        logger.debug("Sitemap fetch failed for %s: %s", url, e)
        return []

    content = resp.text.strip()

    # Use the final URL after redirects as the base for resolving relative <loc>
    base_for_join = resp.url or url

    # Handle plain text sitemaps (one URL per line)
    if not content.startswith("<?xml") and not content.startswith("<"):
        out: list[str] = []
        for line in content.splitlines():
            if budget.exhausted():
                break
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            resolved = urljoin(base_for_join, line)
            if resolved.startswith("http"):
                out.append(resolved)
                budget.urls_collected += 1
        return out

    # Parse XML
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        logger.debug("Sitemap XML parse error for %s: %s", url, e)
        return []

    # Strip namespace for simpler tag matching
    tag = root.tag.split("}")[-1] if "}" in root.tag else root.tag

    if tag == "sitemapindex":
        # Sitemap index: recursively parse child sitemaps. Budget-check BEFORE
        # each recursive call so an index with dozens of partitions stops
        # cleanly once we've seen enough.
        urls: list[str] = []
        seen_children: set[str] = set()

        def _iter_child_urls():
            # Union of namespaced and bare <loc> elements, deduped by URL.
            for elem in root.findall("sm:sitemap/sm:loc", SITEMAP_NS):
                yield elem
            for elem in root.findall(".//loc"):
                yield elem

        for sitemap_elem in _iter_child_urls():
            if budget.exhausted():
                break
            raw = sitemap_elem.text.strip() if sitemap_elem.text else ""
            if not raw:
                continue
            child_url = urljoin(base_for_join, raw)
            if child_url in seen_children:
                continue
            seen_children.add(child_url)
            urls.extend(parse_sitemap(child_url, max_depth - 1, budget))
        return urls
    elif tag == "urlset":
        # Regular sitemap: extract <loc> URLs up to the remaining URL budget.
        urls = []
        seen_pages: set[str] = set()

        def _iter_loc_elems():
            for elem in root.findall("sm:url/sm:loc", SITEMAP_NS):
                yield elem
            for elem in root.findall(".//loc"):
                yield elem

        for loc in _iter_loc_elems():
            if budget.exhausted():
                break
            raw = loc.text.strip() if loc.text else ""
            if not raw:
                continue
            page_url = urljoin(base_for_join, raw)
            if page_url not in seen_pages:
                seen_pages.add(page_url)
                urls.append(page_url)
                budget.urls_collected += 1
        return urls

    return []


def _url_matches_priority(url: str) -> str | None:
    """Check if a URL path matches any priority keyword tier.

    Returns the tier (P1-P5) if matched, or None.
    """
    path = urlparse(url).path.lower().strip("/")
    segments = re.split(r"[/\-_]", path)

    for tier, keywords in PAGE_PRIORITY_KEYWORDS.items():
        for kw in keywords:
            # Match as path segment or full path
            if kw in segments or kw == path or path.endswith(kw):
                return tier
    return None


def filter_sitemap_by_priority(urls: list[str]) -> list[dict]:
    """Filter sitemap URLs by priority keywords.

    Returns list of {url, tier} sorted by tier (P1 first), deduped.
    """
    results = []
    seen = set()
    for url in urls:
        if url in seen:
            continue
        tier = _url_matches_priority(url)
        if tier:
            results.append({"url": url, "tier": tier})
            seen.add(url)

    # Sort by tier
    tier_order = {"P1": 0, "P2": 1, "P3": 2, "P4": 3, "P5": 4}
    results.sort(key=lambda x: tier_order.get(x["tier"], 99))
    return results


# ---------------------------------------------------------------------------
# Homepage nav/footer link discovery
# ---------------------------------------------------------------------------

def discover_nav_links(homepage_html: str, base_url: str) -> list[dict]:
    """Parse header, footer, and nav areas for high-value links.

    Returns list of {url, tier} sorted by priority.
    """
    soup = BeautifulSoup(homepage_html, "lxml")
    results = []
    seen = set()

    # Target areas: header, footer, nav elements
    target_areas = []
    for tag in ["header", "footer", "nav"]:
        target_areas.extend(soup.find_all(tag))

    # Also look for common ID/class patterns
    for attr in ["id", "class"]:
        for pattern in ["footer", "header", "nav", "menu", "sidebar", "bottom"]:
            for elem in soup.find_all(attrs={attr: re.compile(pattern, re.I)}):
                if elem not in target_areas:
                    target_areas.append(elem)

    # If no structured areas found, fall back to all links
    if not target_areas:
        target_areas = [soup]

    for area in target_areas:
        for a_tag in area.find_all("a", href=True):
            href = a_tag["href"]
            # Skip anchors, javascript, tel, mailto
            if href.startswith(("#", "javascript:", "tel:", "mailto:")):
                continue

            full_url = urljoin(base_url, href)

            # Only keep same-domain links
            parsed = urlparse(full_url)
            base_domain = urlparse(base_url).netloc.lower()
            link_domain = parsed.netloc.lower()
            if link_domain and link_domain != base_domain and not link_domain.endswith("." + base_domain):
                continue

            if full_url in seen:
                continue

            tier = _url_matches_priority(full_url)
            if tier:
                results.append({"url": full_url, "tier": tier})
                seen.add(full_url)

            # Also check link text for keywords
            if not tier:
                link_text = (a_tag.get_text() or "").lower().strip()
                for t, keywords in PAGE_PRIORITY_KEYWORDS.items():
                    if any(kw in link_text for kw in keywords):
                        results.append({"url": full_url, "tier": t})
                        seen.add(full_url)
                        break

    # Sort by tier
    tier_order = {"P1": 0, "P2": 1, "P3": 2, "P4": 3, "P5": 4}
    results.sort(key=lambda x: tier_order.get(x["tier"], 99))
    return results


# ---------------------------------------------------------------------------
# Merge and deduplicate
# ---------------------------------------------------------------------------

def merge_target_pages(sitemap_pages: list[dict], nav_pages: list[dict]) -> list[dict]:
    """Merge sitemap-discovered and nav-discovered pages.

    Deduplicates by URL, keeps the highest priority tier if duplicate.
    Returns sorted by tier.
    """
    url_map: dict[str, str] = {}  # url -> best tier
    tier_order = {"P1": 0, "P2": 1, "P3": 2, "P4": 3, "P5": 4}

    for page in sitemap_pages + nav_pages:
        url = page["url"]
        tier = page["tier"]
        existing = url_map.get(url)
        if existing is None or tier_order.get(tier, 99) < tier_order.get(existing, 99):
            url_map[url] = tier

    results = [{"url": url, "tier": tier} for url, tier in url_map.items()]
    results.sort(key=lambda x: tier_order.get(x["tier"], 99))
    return results


def extract_follow_links(html: str, base_url: str) -> list[dict]:
    """From a target page, find 1-level follow links that match high-value keywords.

    Only returns P1-P3 tier matches to avoid infinite crawling.
    """
    soup = BeautifulSoup(html, "lxml")
    results = []
    seen = set()
    base_domain = urlparse(base_url).netloc.lower()

    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        if href.startswith(("#", "javascript:", "tel:", "mailto:")):
            continue

        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        link_domain = parsed.netloc.lower()

        # Same domain only
        if link_domain and link_domain != base_domain and not link_domain.endswith("." + base_domain):
            continue

        if full_url in seen:
            continue

        tier = _url_matches_priority(full_url)
        if tier and tier in ("P1", "P2", "P3"):
            results.append({"url": full_url, "tier": tier})
            seen.add(full_url)

    return results


def extract_page_metadata(html: str) -> dict:
    """Extract page title, meta description, H1, and classify page type."""
    soup = BeautifulSoup(html, "lxml")

    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()

    meta_desc = ""
    meta_tag = soup.find("meta", attrs={"name": "description"})
    if meta_tag and meta_tag.get("content"):
        meta_desc = meta_tag["content"].strip()

    h1 = ""
    h1_tag = soup.find("h1")
    if h1_tag:
        h1 = h1_tag.get_text(strip=True)

    # Classify page type from URL + content signals
    page_type = "other"
    text_lower = (title + " " + h1 + " " + meta_desc).lower()

    type_signals = {
        "contact": ["contact", "get in touch", "reach us", "kontakt"],
        "about": ["about", "who we are", "our story", "our team"],
        "write-for-us": ["write for us", "contribute", "guest post", "submit", "editorial guidelines"],
        "advertise": ["advertise", "advertising", "sponsor", "media kit", "partner"],
        "blog": ["blog", "articles", "news", "magazine", "resources"],
    }
    for ptype, signals in type_signals.items():
        if any(s in text_lower for s in signals):
            page_type = ptype
            break

    return {
        "title": title[:500],
        "meta_desc": meta_desc[:500],
        "h1": h1[:500],
        "page_type": page_type,
    }
