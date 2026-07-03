"""AI-powered navigation link analyzer for non-English sites.

When keyword-based discovery (``discover_nav_links``) fails to find
high-value pages — common on non-English sites — this module sends the
extracted navigation links to an LLM which classifies them by outreach
relevance, regardless of language.
"""

import json
import logging
from typing import Optional

from core.config import is_ai_configured
from core.ai_client import chat_completion, parse_ai_json

logger = logging.getLogger(__name__)

# Timeout for the AI call (seconds)
_AI_TIMEOUT = 30

_SYSTEM_PROMPT = """\
You are a web navigation analyst. Given a list of links from a website's \
navigation (header, footer, nav menus), classify each link by its value for \
email outreach / link-building purposes.

Assign each link one of these priority tiers:
- P1: Contact, About, Impressum — pages most likely to contain email addresses
- P2: Write-for-us, Contribute, Guest-post, Editorial, Team — partnership pages
- P3: Advertise, Sponsor, Media-kit, Partnerships — commercial collaboration
- P4: Resources, Blog, Articles — content pages that may have author contacts
- P5: Privacy, Terms — low-value legal pages
- SKIP: Navigation noise (homepage self-link, login, cart, search, language switchers, social media)

The website may be in ANY language (Chinese, Japanese, German, etc.). \
Translate the anchor text mentally and classify by meaning, not by language.

Return ONLY a JSON array of objects, each with "url" and "tier" fields.
Only include links classified P1-P4. Omit P5 and SKIP entirely.
Order by tier (P1 first, then P2, etc.).\
"""

_USER_TEMPLATE = """\
Website: {domain}
Navigation links:
{links_text}\
"""


def analyze_nav_links(
    domain: str,
    nav_links: list[dict],
) -> Optional[list[dict]]:
    """Send navigation links to AI for classification.

    Parameters
    ----------
    domain : str
        The website domain (for context).
    nav_links : list[dict]
        Raw link data, each item should have at least ``url`` and optionally
        ``text`` (anchor text).

    Returns
    -------
    list[dict] | None
        Classified links as ``[{url, tier}, ...]``, or *None* on failure.
    """
    if not is_ai_configured():
        logger.debug("AI not configured, skipping nav analysis for %s", domain)
        return None

    if not nav_links:
        return None

    # Build the link list text
    lines = []
    for i, link in enumerate(nav_links[:80], 1):  # cap at 80 links
        text = link.get("text", "").strip() or "(no text)"
        url = link.get("url", "")
        lines.append(f"{i}. [{text}]({url})")
    links_text = "\n".join(lines)

    user_msg = _USER_TEMPLATE.format(domain=domain, links_text=links_text)

    try:
        content = chat_completion(
            messages=[{"role": "user", "content": user_msg}],
            system=_SYSTEM_PROMPT,
            max_tokens=2000,
            temperature=0.1,
            timeout=_AI_TIMEOUT,
            max_retries=3,
        )
    except Exception as exc:
        logger.warning("AI nav analysis failed for %s: %s", domain, exc)
        return None

    try:
        results = parse_ai_json(content)
        if not isinstance(results, list):
            logger.warning("AI nav analysis returned non-list for %s", domain)
            return None

        # Validate and normalize
        valid = []
        for item in results:
            if not isinstance(item, dict):
                continue
            item_url = item.get("url", "")
            tier = item.get("tier", "")
            if item_url and tier in ("P1", "P2", "P3", "P4"):
                valid.append({"url": item_url, "tier": tier})

        logger.info("AI nav analysis for %s: %d links classified (%d P1, %d P2)",
                     domain, len(valid),
                     sum(1 for v in valid if v["tier"] == "P1"),
                     sum(1 for v in valid if v["tier"] == "P2"))
        return valid if valid else None

    except (json.JSONDecodeError, KeyError) as exc:
        logger.warning("AI nav analysis parse error for %s: %s", domain, exc)
        return None
    except Exception as exc:
        logger.warning("AI nav analysis failed for %s: %s", domain, exc)
        return None


def extract_all_nav_links(html: str, base_url: str) -> list[dict]:
    """Extract ALL navigation links (with anchor text) from header/footer/nav.

    Unlike ``discover_nav_links`` which filters by keyword, this extracts
    everything for AI classification.
    """
    import re
    from urllib.parse import urljoin, urlparse
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    results = []
    seen = set()
    base_host = urlparse(base_url).netloc.lower()

    # Target areas: header, footer, nav elements
    target_areas = []
    for tag in ["header", "footer", "nav"]:
        target_areas.extend(soup.find_all(tag))

    for attr in ["id", "class"]:
        for pattern in ["footer", "header", "nav", "menu", "sidebar", "bottom"]:
            for elem in soup.find_all(attrs={attr: re.compile(pattern, re.I)}):
                if elem not in target_areas:
                    target_areas.append(elem)

    for area in target_areas:
        for a_tag in area.find_all("a", href=True):
            href = a_tag["href"].strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            full_url = urljoin(base_url, href)
            parsed = urlparse(full_url)
            # Only same-domain links. Use removeprefix, NOT lstrip — lstrip
            # strips a character set and would mangle "web.example.com".
            base_host_bare = base_host.removeprefix("www.")
            if parsed.netloc.lower() not in (base_host, base_host_bare,
                                              "www." + base_host_bare):
                continue
            if full_url in seen:
                continue
            seen.add(full_url)

            text = a_tag.get_text(strip=True) or ""
            results.append({"url": full_url, "text": text})

    return results
