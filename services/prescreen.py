"""Domain prescreen — cheap triage before we spend crawl budget.

Layer 1 (rules, 0 tokens) runs at import time. Layer 2 (light homepage
fetch + batched AI classification) runs after import when the user opts
in. See docs/update.md for the full design.

Status semantics:
    pass    → candidate for deep crawl (Layer 2 may re-label)
    review  → partial signals; deep crawl with reduced budget
    reject  → do not create a CrawlTask

All three are written to AiResearchCache.prescreen_status and are cheap
to override manually later.
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from core.ai_client import chat_completion
from core.config import BLACKLISTED_TLDS
from core.models import AiResearchCache
from services.crawler import _is_platform_blacklisted, _fetch_page

logger = logging.getLogger(__name__)

# How many domains to fetch in parallel during Layer-2 light crawl. Each
# worker makes one HTTP request to a different host; the crawler's per-host
# cooldown is already process-global so collisions between workers on the
# same domain are handled automatically.
LIGHT_FETCH_CONCURRENCY = 12

# ---------------------------------------------------------------------------
# Word lists
# ---------------------------------------------------------------------------

# Our own brand domains — never let a rule knock these out, even accidentally
# (e.g. curtain/blind substring match against nicetown.com would otherwise
# flag it as a competitor).
OWN_BRAND_DOMAINS: frozenset[str] = frozenset({
    "kgorge.com", "nicetown.com", "thehues.com",
})

# High-confidence UGC / aggregator substrings. Most of these also appear in
# platform_blacklist.txt as exact domains, but the substring layer catches
# variant hosts (fooreddit.io, reddit-mirror.com, etc.) that the exact list
# doesn't cover.
UGC_AGGREGATOR_KEYWORDS: tuple[str, ...] = (
    "reddit", "quora", "fandom", "wikia", "stackexchange",
    "scribd", "slideshare",
)

# Directory / coupon / listing sites — high confidence reject.
LOW_VALUE_KEYWORDS: tuple[str, ...] = (
    "coupon", "deals-", "-deals", "directory", "listing",
    "promo-", "-promo", "couponcodes",
)

# Competitor hints (curtain/blind retailers). Deliberately `review` not
# `reject` — some vertical e-commerce sites run editorial blogs worth
# reaching out to, and our own-brand whitelist above already protects us
# from hitting our own sites here.
COMPETITOR_HINT_KEYWORDS: tuple[str, ...] = (
    "curtain", "curtains", "blind", "blinds", "shade", "shades",
    "drapery", "draperies", "window-treatment",
)

# How long an AI_UNFIT verdict is trusted before we re-evaluate. Default 14d
# balances duplicate-research cost against the chance a previously-rejected
# domain is now workable (e.g. niche change, new business page). Drop to 7
# only if observed false-rejection rate stays high.
AI_UNFIT_REUSE_DAYS = 14


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------

@dataclass
class PrescreenResult:
    status: str                       # pass / review / reject
    reason: str                       # rule name or short explanation
    stage: str = "rule"               # rule / ai / manual
    site_guess: str | None = None     # editorial / ecommerce / competitor / marketplace / ugc / unknown
    confidence: float = 1.0           # 0.0-1.0; rule hits are high confidence by construction


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------

def _host_matches(domain: str, candidate: str) -> bool:
    """True if domain equals candidate or is a subdomain of it."""
    return domain == candidate or domain.endswith("." + candidate)


def prescreen_rules(db: Session, domain: str) -> PrescreenResult:
    """Run Layer-1 rule triage on a single domain.

    Order matters — the first rule that fires wins. Placed so that:
    - own-brand whitelist beats *all* other rejects (belt-and-suspenders
      against a keyword collision),
    - high-confidence rejects (TLD, platform list, historical unfit) come
      before the softer keyword heuristics,
    - competitor hints come last and only produce `review`, never `reject`.

    Returns a PrescreenResult. Caller is responsible for persisting to
    AiResearchCache.
    """
    if not domain:
        return PrescreenResult("reject", "empty_domain", confidence=1.0)

    d = domain.lower().strip()

    # 1. Own-brand whitelist — absolute override.
    for own in OWN_BRAND_DOMAINS:
        if _host_matches(d, own):
            return PrescreenResult(
                "pass", "own_brand_whitelist",
                site_guess="own_brand", confidence=1.0,
            )

    # 2. TLD blacklist (.gov / .edu / .mil).
    for tld in BLACKLISTED_TLDS:
        if d.endswith(tld):
            return PrescreenResult(
                "reject", f"blacklisted_tld:{tld}",
                site_guess="government", confidence=1.0,
            )

    # 3. Platform blacklist (exact domain or subdomain of a listed host).
    if _is_platform_blacklisted(d):
        return PrescreenResult(
            "reject", "platform_blacklist",
            site_guess="marketplace", confidence=1.0,
        )

    # 4. Historical AI_UNFIT reuse — trust a recent deep-research verdict
    #    unless a human has overridden it via fitness_override.
    cache = (
        db.query(AiResearchCache)
        .filter(AiResearchCache.domain == d)
        .first()
    )
    if cache is not None:
        # If a human explicitly marked fit / maybe via fitness_override,
        # respect that and don't reject even if the AI originally said unfit.
        verdict = cache.effective_fitness
        if verdict == "unfit":
            # Two sources can produce verdict="unfit":
            #   (a) cache.fitness_override == "unfit" — set by a human in the
            #       review UI; trust it without further check.
            #   (b) cache.domain_fitness == "unfit" — written by AI deep
            #       research. Only honor it when the cached row carries
            #       auditable evidence (URL or structural quote). Legacy
            #       rows predating domain_fitness_evidence, or rows written
            #       by paths bypassing research_domain()'s evidence guard,
            #       fall through and get re-evaluated normally.
            from services.ai_research import _evidence_is_strong
            human_unfit = cache.fitness_override == "unfit"
            evidence_ok = _evidence_is_strong(cache.domain_fitness_evidence)
            if human_unfit or evidence_ok:
                # Use domain_fitness_at (the instant the fitness verdict was
                # actually written), NOT updated_at which advances on any
                # row write and would let unrelated prescreen updates
                # indefinitely extend the historical-unfit window. Fall
                # back to created_at only for legacy rows predating the
                # domain_fitness_at column.
                stamp = cache.domain_fitness_at or cache.created_at
                if stamp and (datetime.utcnow() - stamp) < timedelta(days=AI_UNFIT_REUSE_DAYS):
                    return PrescreenResult(
                        "reject", "historical_ai_unfit",
                        site_guess=cache.prescreen_site_guess, confidence=0.95,
                    )

        # If we already prescreened this domain recently, reuse the verdict.
        # This is separate from the AI_UNFIT check above so that a previously
        # passed domain also short-circuits (saves Layer 2 tokens on repeat
        # imports).
        if (
            cache.prescreen_status
            and cache.prescreened_at
            and not cache.prescreen_needs_refresh
            and (datetime.utcnow() - cache.prescreened_at)
            < timedelta(days=AI_UNFIT_REUSE_DAYS)
        ):
            return PrescreenResult(
                status=cache.prescreen_status,
                reason=f"cached:{cache.prescreen_reason or 'prior_prescreen'}",
                stage=cache.prescreen_stage or "rule",
                site_guess=cache.prescreen_site_guess,
                confidence=cache.prescreen_confidence or 0.8,
            )

    # 5. UGC / aggregator substring — high confidence reject.
    for kw in UGC_AGGREGATOR_KEYWORDS:
        if kw in d:
            return PrescreenResult(
                "reject", f"ugc_aggregator:{kw}",
                site_guess="ugc", confidence=0.9,
            )

    # 6. Low-value directory / coupon / listing substring.
    for kw in LOW_VALUE_KEYWORDS:
        if kw in d:
            return PrescreenResult(
                "reject", f"low_value:{kw}",
                site_guess="marketplace", confidence=0.85,
            )

    # 7. Competitor hint — review only, never reject. Some vertical e-com
    #    sites run editorial blogs worth outreach.
    for kw in COMPETITOR_HINT_KEYWORDS:
        if kw in d:
            return PrescreenResult(
                "review", f"competitor_hint:{kw}",
                site_guess="competitor", confidence=0.5,
            )

    # 8. Default — no rule fired. Let the Layer-2 AI (or the full crawler,
    #    in MVP mode) decide. Confidence is low by design: this is "unknown,
    #    worth a closer look", not "confirmed good".
    return PrescreenResult(
        "pass", "no_rule_hit",
        site_guess="unknown", confidence=0.3,
    )


# ---------------------------------------------------------------------------
# Cache write helper
# ---------------------------------------------------------------------------

def record_prescreen(db: Session, domain: str, result: PrescreenResult) -> AiResearchCache:
    """Upsert ``result`` into AiResearchCache.

    Does NOT commit — caller is expected to commit as part of the surrounding
    import transaction so a prescreen write and its corresponding CrawlTask
    decision land atomically.
    """
    d = domain.lower().strip()
    cache = db.query(AiResearchCache).filter(AiResearchCache.domain == d).first()
    now = datetime.utcnow()
    if cache is None:
        cache = AiResearchCache(domain=d)
        db.add(cache)

    cache.prescreen_status = result.status
    cache.prescreen_reason = result.reason
    cache.prescreen_stage = result.stage
    cache.prescreen_site_guess = result.site_guess
    cache.prescreen_confidence = result.confidence
    cache.prescreened_at = now
    cache.prescreen_needs_refresh = False
    return cache


# ===========================================================================
# Layer 2 — light fetch + batched AI classification
# ===========================================================================

MAX_TITLE_LEN = 200
MAX_META_LEN = 300
MAX_NAV_LEN = 400
MAX_FOOTER_LEN = 300
MAX_H1_LEN = 200

DEFAULT_AI_BATCH_SIZE = 30

VALID_STATUSES = {"pass", "review", "reject"}
VALID_SITE_GUESSES = {
    "editorial", "ecommerce", "competitor", "marketplace",
    "ugc", "government", "parked", "brand", "unknown",
}


@dataclass
class DomainProfile:
    """Compact signal bundle we hand to the AI classifier.

    Kept deliberately small — only the text that actually distinguishes
    site types. We do *not* send full HTML, body copy, or scripts; the
    idea is ~500 chars per domain so we can pack 20-30 per prompt.
    """
    domain: str
    title: str = ""
    meta_description: str = ""
    nav_text: str = ""
    footer_text: str = ""
    h1: str = ""
    fetch_ok: bool = False
    fetch_status: int | None = None
    fetch_error: str = ""


def _clean_whitespace(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def fetch_profile(domain: str) -> DomainProfile:
    """Single-page fetch of the homepage, extract classification signals.

    Uses the crawler's existing ``_fetch_page`` so domain cooldown,
    Retry-After handling, Playwright fallback, and our custom
    user-agent are all reused without duplicating that infrastructure.
    """
    base_url = f"https://{domain}"
    try:
        result = _fetch_page(base_url)
    except Exception as exc:  # noqa: BLE001 — _fetch_page swallows most, this is defensive
        logger.warning("prescreen fetch_profile error for %s: %s", domain, exc)
        return DomainProfile(domain=domain, fetch_ok=False, fetch_error=str(exc)[:200])

    if not result.ok or not result.html:
        return DomainProfile(
            domain=domain,
            fetch_ok=False,
            fetch_status=result.status_code,
            fetch_error=("rate_limited" if result.rate_limited else ""),
        )

    try:
        soup = BeautifulSoup(result.html, "lxml")
    except Exception as exc:  # noqa: BLE001
        logger.warning("prescreen parse error for %s: %s", domain, exc)
        return DomainProfile(
            domain=domain, fetch_ok=False, fetch_error=f"parse_error:{exc}"[:200],
        )

    # Title
    title = ""
    if soup.title and soup.title.string:
        title = _clean_whitespace(soup.title.string)[:MAX_TITLE_LEN]

    # Meta description (name= then og: fallback)
    meta_desc = ""
    for finder in (
        {"name": "description"},
        {"property": "og:description"},
        {"name": "twitter:description"},
    ):
        tag = soup.find("meta", attrs=finder)
        if tag and tag.get("content"):
            meta_desc = _clean_whitespace(tag["content"])[:MAX_META_LEN]
            break

    # Nav / footer / h1 — visible text only, squashed.
    nav_parts = [t.get_text(" ", strip=True) for t in soup.find_all("nav")]
    nav_text = _clean_whitespace(" | ".join(nav_parts))[:MAX_NAV_LEN]

    footer_parts = [t.get_text(" ", strip=True) for t in soup.find_all("footer")]
    footer_text = _clean_whitespace(" | ".join(footer_parts))[:MAX_FOOTER_LEN]

    h1_tag = soup.find("h1")
    h1 = _clean_whitespace(h1_tag.get_text(" ", strip=True))[:MAX_H1_LEN] if h1_tag else ""

    return DomainProfile(
        domain=domain,
        title=title,
        meta_description=meta_desc,
        nav_text=nav_text,
        footer_text=footer_text,
        h1=h1,
        fetch_ok=True,
        fetch_status=result.status_code,
    )


# ---------------------------------------------------------------------------
# AI prompt
# ---------------------------------------------------------------------------

_AI_SYSTEM_PROMPT = """You classify websites for outreach fitness.

For each site I describe, decide one of:
  - "pass":   editorial / blog / media / brand content site / industry publication.
              Worth spending crawl budget on.
  - "reject": HIGH CONFIDENCE ONLY. Only if the site clearly falls in these
              categories AND you see explicit evidence:
              * direct competitor selling curtains / blinds / shades / window
                treatments, with no editorial or content assets visible
              * marketplace / coupon aggregator / UGC forum
              * parked domain / error page / cloudflare challenge wall
              * gov / edu / mil (if you somehow missed the TLD filter)
  - "review": unclear, partial signals, or a mostly-commercial site that
              might still have a useful /blog or /partners section.

Default to "review" when uncertain. Judge non-English sites on the same bar
as English sites — don't mark a Japanese blog as reject just because the text
isn't English.

Respond with a JSON object of this exact shape:

{
  "results": [
    {
      "domain": "...",
      "status": "pass" | "review" | "reject",
      "reason": "<one short clause, <=120 chars>",
      "site_guess": "editorial" | "ecommerce" | "competitor" | "marketplace" | "ugc" | "government" | "parked" | "brand" | "unknown",
      "confidence": <float 0.0-1.0>
    },
    ...
  ]
}

Return exactly one entry per input domain, in the same order. No extra prose,
no markdown fences — pure JSON object."""


def _format_profile_for_ai(p: DomainProfile) -> str:
    """Render a single profile as a compact text block for the prompt."""
    lines = [f"Domain: {p.domain}"]
    if not p.fetch_ok:
        reason = p.fetch_error or f"http_status_{p.fetch_status}"
        lines.append(f"Fetch: FAILED ({reason})")
        return "\n".join(lines)
    if p.title:
        lines.append(f"Title: {p.title}")
    if p.meta_description:
        lines.append(f"Meta: {p.meta_description}")
    if p.h1:
        lines.append(f"H1: {p.h1}")
    if p.nav_text:
        lines.append(f"Nav: {p.nav_text}")
    if p.footer_text:
        lines.append(f"Footer: {p.footer_text}")
    return "\n".join(lines)


def _parse_ai_batch_response(raw: str, expected_domains: list[str]) -> dict[str, PrescreenResult]:
    """Parse the AI's JSON response into a domain→PrescreenResult map.

    Defensive against: bad JSON, missing entries, extra entries, invalid
    enum values. Any domain the AI fails to classify stays missing from
    the returned dict — caller falls back to ``review``.
    """
    out: dict[str, PrescreenResult] = {}

    text = raw.strip()
    # Strip markdown fences if the model decided to add them anyway.
    fence = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("prescreen AI response JSON parse failed: %s; raw=%r", exc, text[:500])
        return out

    items = data.get("results") if isinstance(data, dict) else data
    if not isinstance(items, list):
        logger.warning("prescreen AI response missing 'results' list: %r", text[:500])
        return out

    expected = {d.lower() for d in expected_domains}
    for item in items:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain", "")).strip().lower()
        if not domain or domain not in expected:
            continue
        status = str(item.get("status", "")).strip().lower()
        if status not in VALID_STATUSES:
            continue
        reason = str(item.get("reason", "") or "")[:500]
        site_guess = str(item.get("site_guess", "") or "").strip().lower() or None
        if site_guess and site_guess not in VALID_SITE_GUESSES:
            site_guess = "unknown"
        try:
            confidence = float(item.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))

        out[domain] = PrescreenResult(
            status=status,
            reason=reason or "ai_classification",
            stage="ai",
            site_guess=site_guess,
            confidence=confidence,
        )
    return out


def _classify_batch_with_ai(profiles: list[DomainProfile]) -> dict[str, PrescreenResult]:
    """One AI call for a batch of profiles. Returns domain→result map.

    On any failure (API error, malformed response) returns an empty dict;
    caller marks everything as ``review + needs_refresh``.
    """
    if not profiles:
        return {}

    blocks = ["=== BEGIN SITES ==="]
    for idx, p in enumerate(profiles, 1):
        blocks.append(f"\n[{idx}] " + _format_profile_for_ai(p))
    blocks.append("\n=== END SITES ===")

    user_message = (
        "Classify each of the following sites. "
        f"Return exactly {len(profiles)} entries in the results array, "
        "in the same order as listed.\n\n" + "\n".join(blocks)
    )

    try:
        raw = chat_completion(
            messages=[{"role": "user", "content": user_message}],
            system=_AI_SYSTEM_PROMPT,
            temperature=0.2,           # low — classification, not creative
            max_tokens=4096,
            json_mode=True,
            timeout=60,
            max_retries=2,
        )
    except Exception as exc:           # noqa: BLE001
        logger.error("prescreen AI call failed for batch of %d: %s", len(profiles), exc)
        return {}

    return _parse_ai_batch_response(raw, [p.domain for p in profiles])


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def prescreen_batch(
    db: Session,
    domains: list[str],
    *,
    batch_size: int = DEFAULT_AI_BATCH_SIZE,
    skip_if_recent: bool = True,
) -> dict[str, PrescreenResult]:
    """Run Layer-2 AI prescreen on a list of domains.

    For each domain:
      1. If ``skip_if_recent`` and a Layer-2 verdict exists within TTL
         without ``needs_refresh`` set, reuse it (0 fetch, 0 token).
      2. Fetch homepage via ``fetch_profile``.
      3. Batch into groups of ``batch_size`` and call the AI classifier.
      4. Fetch failures and AI-missing domains become ``review`` + mark
         ``needs_refresh=True`` so a future run retries them.
      5. Write each verdict to AiResearchCache and commit.

    Returns a dict mapping domain → PrescreenResult for observability /
    testing. Does not raise on individual failures.
    """
    results: dict[str, PrescreenResult] = {}
    to_fetch: list[str] = []

    # --- Step 1: TTL-based skip ---
    for raw in domains:
        d = (raw or "").strip().lower()
        if not d:
            continue
        if skip_if_recent:
            cache = (
                db.query(AiResearchCache)
                .filter(AiResearchCache.domain == d)
                .first()
            )
            if (
                cache
                and cache.prescreen_stage == "ai"
                and cache.prescreened_at
                and not cache.prescreen_needs_refresh
                and (datetime.utcnow() - cache.prescreened_at)
                < timedelta(days=AI_UNFIT_REUSE_DAYS)
            ):
                results[d] = PrescreenResult(
                    status=cache.prescreen_status or "review",
                    reason=f"cached:{cache.prescreen_reason or 'prior_ai'}",
                    stage="ai",
                    site_guess=cache.prescreen_site_guess,
                    confidence=cache.prescreen_confidence or 0.8,
                )
                continue
        to_fetch.append(d)

    if not to_fetch:
        return results

    # --- Step 2: light fetch, parallel.
    # ThreadPoolExecutor with LIGHT_FETCH_CONCURRENCY workers — each worker
    # handles one domain end-to-end. Fan-out stays bounded regardless of
    # input size, and the per-host cooldown in _fetch_page is process-wide
    # so two workers hitting the same host (shouldn't happen post-dedup but
    # defensive) still cooperate.
    profiles: list[DomainProfile] = []
    if to_fetch:
        with ThreadPoolExecutor(
            max_workers=min(LIGHT_FETCH_CONCURRENCY, len(to_fetch)),
            thread_name_prefix="prescreen-fetch",
        ) as pool:
            futures = {pool.submit(fetch_profile, d): d for d in to_fetch}
            for fut in as_completed(futures):
                d = futures[fut]
                try:
                    profiles.append(fut.result())
                except Exception as exc:  # noqa: BLE001
                    logger.warning("prescreen fetch worker raised for %s: %s", d, exc)
                    profiles.append(DomainProfile(
                        domain=d, fetch_ok=False, fetch_error=f"worker_exc:{exc}"[:200],
                    ))

    # Partition: failed fetches don't consume AI budget.
    fetched_ok = [p for p in profiles if p.fetch_ok]
    fetched_fail = [p for p in profiles if not p.fetch_ok]

    for p in fetched_fail:
        result = PrescreenResult(
            status="review",
            reason=f"fetch_failed:{p.fetch_error or p.fetch_status or 'unknown'}"[:500],
            stage="ai",
            site_guess="unknown",
            confidence=0.2,
        )
        results[p.domain] = result
        cache = record_prescreen(db, p.domain, result)
        # Force a retry on next import — the verdict here is provisional.
        cache.prescreen_needs_refresh = True

    # --- Step 3: batch AI calls ---
    for i in range(0, len(fetched_ok), batch_size):
        chunk = fetched_ok[i : i + batch_size]
        verdict_map = _classify_batch_with_ai(chunk)

        for p in chunk:
            verdict = verdict_map.get(p.domain)
            if verdict is None:
                # AI didn't classify this domain — default to review so the
                # crawl still runs at reduced budget, and flag for retry.
                verdict = PrescreenResult(
                    status="review",
                    reason="ai_missing_entry",
                    stage="ai",
                    site_guess="unknown",
                    confidence=0.2,
                )
                cache = record_prescreen(db, p.domain, verdict)
                cache.prescreen_needs_refresh = True
            else:
                record_prescreen(db, p.domain, verdict)
            results[p.domain] = verdict

    db.commit()
    logger.info(
        "Layer-2 prescreen done: %d domains (%d reused, %d fetched, %d AI-classified, %d fetch-fail)",
        len(domains), len(domains) - len(to_fetch), len(to_fetch),
        len(fetched_ok), len(fetched_fail),
    )
    return results
