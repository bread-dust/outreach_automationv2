"""AI research service for domain-level outreach strategy.

The research step does two jobs:
1. Gather site context for personalization.
2. Classify the domain into an outreach playbook that downstream draft
   generation can trust.

The implementation intentionally uses both AI output and deterministic
fallback heuristics so older cache rows and partial AI responses still
produce usable strategy fields.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.ai_client import parse_ai_json, responses_with_search
from core.config import AI_RESEARCH_REQUEST_INTERVAL_SECONDS, AI_RESEARCH_TIMEOUT, get_ai_model
from core.database import SessionLocal
from core.models import AiResearchCache
from services.events import log_event

logger = logging.getLogger(__name__)


VALID_FITNESS = {"fit", "maybe", "unfit"}

# Structural evidence prefix accepted as proof for an "unfit" verdict, e.g.
# `nav: curtains`, `footer: advertise with us`. Keeps the check pattern-based
# instead of depending on an arbitrary length cutoff.
_EVIDENCE_PREFIX_RE = re.compile(
    r"^(nav|menu|header|footer|title|h1|h2|h3|page|url|breadcrumb|cta|button|link)\s*:\s*\S",
    re.IGNORECASE,
)


def _evidence_is_strong(text: str | None) -> bool:
    """Return True if the evidence string is auditable.

    Accepts:
      - any value containing a URL (http/https) — verifiable by clicking
      - a structural quote prefix like `nav: curtains` / `h1: write for us`
        (the model is told to use this format in SYSTEM_PROMPT_TEMPLATE)

    Free-text descriptions like `"looks like a competitor ecommerce store"`
    are intentionally rejected even when long: they sound confident but
    can't be audited, and the whole point of demote-on-weak-evidence is
    to force the model to cite, not to narrate.
    """
    if not text:
        return False
    s = text.strip()
    if not s:
        return False
    if "http://" in s or "https://" in s:
        return True
    if _EVIDENCE_PREFIX_RE.match(s):
        return True
    return False
VALID_SITE_INTENTS = {
    "direct_submit",
    "business_collab",
    "exploratory",
    "reject",
    "manual_review",
}
VALID_PLAYBOOKS = VALID_SITE_INTENTS
VALID_CTAS = {"ask_pricing", "ask_formats", "ask_accepts_collab", "direct_submit"}
VALID_TONES = {
    "business_direct",
    "media_formal",
    "blogger_warm",
    "intl_bilingual",
    "neutral",
}

SUBMISSION_KEYWORDS = (
    "write-for-us",
    "writeforus",
    "contribute",
    "contributor",
    "submit",
    "submission",
    "guest-post",
    "guestpost",
    "guest-posting",
    "editorial-guidelines",
    "submission-guidelines",
    "become-a-contributor",
)
BUSINESS_KEYWORDS = (
    "advertise",
    "advertising",
    "media-kit",
    "mediakit",
    "sponsor",
    "sponsored",
    "partner",
    "partnership",
    "collaborate",
    "collaboration",
    "work-with-us",
    "brand-partnership",
    "brands",
)
PRICING_KEYWORDS = (
    "pricing",
    "prices",
    "rates",
    "rate-card",
    "ratecard",
    "media-kit",
    "advertise",
    "advertising",
)
MEDIA_STYLE_KEYWORDS = (
    "magazine",
    "media",
    "news",
    "editorial",
    "journal",
    "publication",
)
AIISH_PHRASE_HINTS = (
    "no unsolicited pitches",
    "unsolicited pitches",
    "do not pitch us",
    "do not contact us about guest posts",
)

# Serialize and throttle AI API calls when called from parallel workers.
_ai_call_lock = threading.Lock()
_last_ai_request_started_at = 0.0
_recent_research_failures: deque[dict] = deque(maxlen=50)
_failure_lock = threading.Lock()


def _wait_for_ai_request_slot() -> None:
    """Throttle AI research starts so queued work does not burst provider calls."""
    global _last_ai_request_started_at
    if AI_RESEARCH_REQUEST_INTERVAL_SECONDS <= 0:
        _last_ai_request_started_at = time.monotonic()
        return

    now = time.monotonic()
    elapsed = now - _last_ai_request_started_at
    wait_seconds = AI_RESEARCH_REQUEST_INTERVAL_SECONDS - elapsed
    if wait_seconds > 0:
        logger.info("AI research throttle sleeping %.1fs before next request", wait_seconds)
        time.sleep(wait_seconds)
    _last_ai_request_started_at = time.monotonic()


def record_ai_research_failure(record: str, exc: Exception | str, *, source: str) -> None:
    """Keep recent background AI research failures visible to the UI."""
    message = str(exc)
    item = {
        "record": record,
        "source": source,
        "message": message[:500],
        "at": datetime.utcnow().isoformat(),
    }
    with _failure_lock:
        _recent_research_failures.appendleft(item)


def get_recent_research_failures() -> list[dict]:
    """Return newest-first recent failures for queue diagnostics."""
    with _failure_lock:
        return list(_recent_research_failures)

# Background research queue: single worker thread avoids thread pile-up.
# A side `_in_queue` set + `_queue_lock` deduplicates pending domains so
# repeated triggers from the UI / batch-research / crawl post-hooks don't
# stack the same domain N times and waste tokens. Reads of the set use
# the same lock; the worker removes from the set right before processing
# so a re-enqueue while research is *running* still goes through.
_research_queue: queue.Queue[dict] = queue.Queue()
_in_queue: set[str] = set()
_active_record: str | None = None
_queue_lock = threading.Lock()
_worker_started = False
_worker_start_lock = threading.Lock()

_SHOP_PROFILES_PATH = (
    Path(__file__).resolve().parent.parent.parent / "session_config" / "shop_profiles.json"
)


def _research_worker_loop():
    """Single background thread that drains the research queue sequentially."""
    global _active_record
    while True:
        item = _research_queue.get()
        if isinstance(item, dict):
            domain = item["record"]
            force_refresh = bool(item.get("force_refresh"))
            source = item.get("source") or "queue"
        else:
            domain = item
            force_refresh = False
            source = "queue"
        # Drop from the dedup set right before work begins so re-enqueues
        # while a domain is mid-research are still accepted (the cache
        # check inside research_domain will short-circuit if fresh).
        with _queue_lock:
            _in_queue.discard(domain)
            _active_record = domain
        db = SessionLocal()
        try:
            research_domain(db, domain, force_refresh=force_refresh)
            logger.info("Background AI research completed for %s", domain)
        except Exception as exc:  # pragma: no cover - background thread
            record_ai_research_failure(domain, exc, source=source)
            logger.warning("Background AI research failed for %s: %s", domain, exc)
        finally:
            with _queue_lock:
                if _active_record == domain:
                    _active_record = None
            db.close()
            _research_queue.task_done()


def get_research_queue_status() -> dict:
    """Snapshot of the background research queue for UI/diagnostics."""
    with _queue_lock:
        pending = sorted(_in_queue)
        active_record = _active_record
        active = [active_record] if active_record else []
    record_count = _research_queue.qsize() + len(active)
    return {
        "queue_size": _research_queue.qsize(),
        "record_count": record_count,
        "pending_domains": pending,
        "pending_records": pending,
        "active_record": active_record,
        "active_records": active,
        "worker_running": _worker_started,
        "request_interval_seconds": AI_RESEARCH_REQUEST_INTERVAL_SECONDS,
        "recent_failures": get_recent_research_failures(),
    }


def enqueue_research(
    domain: str,
    *,
    db: Session | None = None,
    force_refresh: bool = False,
    source: str = "queue",
) -> bool:
    """Add a domain to the background research queue.

    Returns True if the domain was enqueued, False if it was gated out.
    When ``db`` is provided, the prescreen verdict is consulted: domains
    flagged ``reject`` by Layer-1 or Layer-2 are *not* enqueued, since the
    heavy ``research_domain()`` web-search flow would just spend tokens
    re-confirming a verdict we already made and marked. Pass ``db=None``
    from legacy / test callers to bypass the gate.
    """
    if db is not None:
        try:
            cache = (
                db.query(AiResearchCache)
                .filter(AiResearchCache.domain == domain)
                .first()
            )
            if cache and cache.prescreen_status == "reject":
                logger.info(
                    "enqueue_research skipped for %s (prescreen=reject, reason=%s)",
                    domain, cache.prescreen_reason,
                )
                return False
        except Exception as exc:       # noqa: BLE001 — never block enqueue on a query error
            logger.warning("enqueue_research prescreen check failed for %s: %s", domain, exc)

    global _worker_started
    with _worker_start_lock:
        if not _worker_started:
            threading.Thread(target=_research_worker_loop, daemon=True).start()
            _worker_started = True
    # Dedup: skip enqueue if this exact domain is already pending.
    with _queue_lock:
        if domain in _in_queue:
            logger.debug("enqueue_research dedup: %s already pending", domain)
            return False
        _in_queue.add(domain)
    _research_queue.put({
        "record": domain,
        "force_refresh": force_refresh,
        "source": source,
    })
    return True


def _load_brand_context() -> str:
    """Load a compact brand summary from shop_profiles.json."""
    if not _SHOP_PROFILES_PATH.exists():
        return "(brand profiles not available)"
    try:
        data = json.loads(_SHOP_PROFILES_PATH.read_text("utf-8"))
    except (json.JSONDecodeError, OSError):
        return "(brand profiles not available)"

    lines = []
    for key, profile in data.items():
        name = profile.get("brand_name", key)
        info = (profile.get("brand_info") or "")[:220]
        product_types = ", ".join(profile.get("product_types", []))
        lines.append(f"- {name}: {info} Products: {product_types}")
    return "\n".join(lines)


SYSTEM_PROMPT_TEMPLATE = """\
You are an outreach research assistant with web search capability.
Your task is to research a target domain and produce a structured JSON report
used for high-quality first-touch outreach emails.

Our brands:
{brand_context}

For the given domain you MUST:
1. Identify the primary language.
2. Write a concise site summary (2-4 sentences): niche, audience, and content style.
3. Find 2-5 realistic cooperation angles for editorial/content/brand collaboration.
4. Identify key pages: about, blog/articles, contact, submissions, and business/advertising pages.
5. Cite the source URLs you used.
6. Judge the domain's outreach fitness. We outreach in many languages —
   non-English alone is NEVER a reason to mark unfit. Only mark "unfit"
   when there is concrete on-site evidence of one of these specific signals:
   - "competitor_window_treatments": directly sells curtains/blinds/shades/drapes
   - "marketplace": Amazon-like marketplace or product aggregator
   - "ugc_forum": UGC/forum platform (Reddit-like, Q&A, comment-driven)
   - "gov_edu": government (.gov) or education (.edu) entity
   - "coupon_aggregator": coupon/deal aggregator site
   - "explicit_no_collab": page explicitly refusing pitches/sponsored/guest posts
   Otherwise use:
   - "fit": clearly relevant editorial/content site for our brands.
   - "maybe": uncertain, mixed signals, or weak evidence.
   When choosing "unfit" you MUST also fill `domain_fitness_evidence` with
   a citable URL or a short structural quote of the form `<source>: <text>`,
   e.g. `nav: curtains > blackout`, `footer: advertise with us`,
   `title: blackout blinds`, `h1: write for us`. If you cannot produce
   such evidence, return "maybe" instead of "unfit".
7. Detect whether the site explicitly accepts guest posts or contributions.
8. Classify the site's outreach intent:
   - "direct_submit": public submission/contributor guidelines exist; do not send inquiry email.
   - "business_collab": clear advertise/media kit/sponsor/pricing/business partnership path exists.
   - "exploratory": relevant site but no explicit business/submission path.
   - "reject": should not be contacted.
   - "manual_review": signals conflict or evidence is weak.
9. Choose the email playbook type using the same value set as site_intent_type.
10. Decide whether a first-touch email should mention paid collaboration explicitly,
    mention guest posts explicitly, or mention backlinks explicitly.
11. Provide one concrete observation anchor that a writer can use in the first paragraph.
12. Provide one recommended CTA:
    - "ask_pricing"
    - "ask_formats"
    - "ask_accepts_collab"
    - "direct_submit"
13. Provide 1-2 soft collaboration directions for exploratory emails only.
14. Choose a tone profile:
    - "business_direct"
    - "media_formal"
    - "blogger_warm"
    - "intl_bilingual"
    - "neutral"

Return ONLY valid JSON with this exact structure:
{{
  "language": "en",
  "site_summary": "...",
  "cooperation_angles": [
    {{"angle": "...", "reasoning": "..."}}
  ],
  "key_pages": ["https://..."],
  "source_urls": ["https://..."],
  "domain_fitness": "fit",
  "domain_fitness_reason": "Brief explanation",
  "domain_fitness_evidence": "",
  "accepts_guest_post": false,
  "guest_post_url": null,
  "guest_post_email": null,
  "site_intent_type": "business_collab",
  "site_intent_confidence": 0.92,
  "site_intent_evidence_url": "https://example.com/advertise",
  "email_playbook_type": "business_collab",
  "money_explicit": true,
  "guest_post_explicit": false,
  "backlink_explicit": false,
  "observation_anchor": "I saw your advertising page...",
  "recommended_cta": "ask_pricing",
  "suggested_soft_angles": [],
  "tone_profile": "business_direct"
}}

Rules:
- domain_fitness must be exactly one of: fit / maybe / unfit
- site_intent_type and email_playbook_type must be one of:
  direct_submit / business_collab / exploratory / reject / manual_review
- recommended_cta must be one of:
  ask_pricing / ask_formats / ask_accepts_collab / direct_submit
- suggested_soft_angles must be an array of short strings
- observation_anchor must be concrete, not generic praise
"""

USER_PROMPT_TEMPLATE = "Research the following domain for outreach purposes: {domain}"


def _extract_responses_text(resp_data: dict) -> str:
    """Extract text content from Responses API output format."""
    texts = []
    for item in resp_data.get("output", []):
        if item.get("type") != "message":
            continue
        for part in item.get("content", []):
            if part.get("type") == "output_text" and part.get("text"):
                texts.append(part["text"])
    if texts:
        return "\n".join(texts).strip()

    choices = resp_data.get("choices", [])
    if choices:
        return choices[0].get("message", {}).get("content", "")
    raise ValueError("No text content found in AI response")


def _extract_web_sources(resp_data: dict) -> list[str]:
    """Extract source URLs from Responses API web_search_call actions."""
    urls = []
    seen = set()
    for item in resp_data.get("output", []):
        if item.get("type") != "web_search_call":
            continue
        for source in item.get("action", {}).get("sources", []):
            url = source.get("url", "")
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def _cache_is_fresh(cached: AiResearchCache | None) -> bool:
    """A cache row is fresh only if screening already produced a verdict."""
    if cached is None or cached.needs_refresh:
        return False
    has_strategy = bool(
        cached.email_playbook_type
        and cached.recommended_cta
        and cached.observation_anchor
    )
    return bool(cached.effective_fitness and has_strategy)


def _as_list(raw: str | list | None) -> list:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except (json.JSONDecodeError, TypeError):
            return []
    return []


def _as_bool(value, default: bool | None = None) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    return default


def _clean_choice(value: str | None, valid: set[str]) -> str | None:
    if not value:
        return None
    lowered = value.strip().lower()
    return lowered if lowered in valid else None


def _collect_urls(*groups: list[str]) -> list[str]:
    seen = set()
    results = []
    for group in groups:
        for url in group:
            if not isinstance(url, str):
                continue
            cleaned = url.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                results.append(cleaned)
    return results


def _first_matching_url(urls: list[str], keywords: tuple[str, ...]) -> str | None:
    for url in urls:
        lowered = url.lower()
        if any(keyword in lowered for keyword in keywords):
            return url
    return None


def _infer_tone_profile(site_summary: str | None, playbook: str, language: str | None) -> str:
    if language and language.lower() not in {"en", "en-us", "en-gb"}:
        return "intl_bilingual"
    if playbook == "business_collab":
        return "business_direct"
    lowered = (site_summary or "").lower()
    if any(keyword in lowered for keyword in MEDIA_STYLE_KEYWORDS):
        return "media_formal"
    if playbook == "exploratory":
        return "blogger_warm"
    return "neutral"


def _default_observation_anchor(
    site_intent: str,
    evidence_url: str | None,
    domain: str,
    key_pages: list[str],
) -> str:
    if site_intent == "business_collab" and evidence_url:
        path = urlparse(evidence_url).path.strip("/") or "collaboration"
        return f"I saw your {path} page on {domain}."
    if site_intent == "direct_submit" and evidence_url:
        path = urlparse(evidence_url).path.strip("/") or "submission"
        return f"I found your {path} page on {domain}."
    if key_pages:
        page_url = key_pages[0]
        path = urlparse(page_url).path.strip("/") or "content"
        return f"I was looking through your {path} section on {domain}."
    return f"I spent some time looking through {domain}."


def _derive_strategy(
    parsed: dict,
    domain: str,
    language: str | None,
    site_summary: str | None,
    cooperation_angles_data: list,
    key_pages_data: list[str],
    source_urls_data: list[str],
    domain_fitness: str,
    accepts_guest_post: bool,
    guest_post_url: str | None,
) -> dict:
    """Derive strategy fields from AI output with deterministic fallbacks."""
    all_urls = _collect_urls(key_pages_data, source_urls_data, [guest_post_url] if guest_post_url else [])
    submission_url = guest_post_url or _first_matching_url(all_urls, SUBMISSION_KEYWORDS)
    business_url = _first_matching_url(all_urls, BUSINESS_KEYWORDS)
    pricing_url = _first_matching_url(all_urls, PRICING_KEYWORDS)

    has_submission_page = bool(submission_url or accepts_guest_post)
    has_business_page = bool(business_url)
    has_pricing_signal = bool(pricing_url)

    site_intent = _clean_choice(parsed.get("site_intent_type"), VALID_SITE_INTENTS)
    if site_intent is None:
        if domain_fitness == "unfit":
            site_intent = "reject"
        elif has_submission_page:
            site_intent = "direct_submit"
        elif has_business_page:
            site_intent = "business_collab"
        elif domain_fitness == "maybe":
            site_intent = "manual_review"
        else:
            site_intent = "exploratory"

    playbook = _clean_choice(parsed.get("email_playbook_type"), VALID_PLAYBOOKS) or site_intent

    evidence_url = parsed.get("site_intent_evidence_url") or submission_url or pricing_url or business_url
    if not evidence_url and all_urls:
        evidence_url = all_urls[0]

    site_intent_confidence = parsed.get("site_intent_confidence")
    try:
        site_intent_confidence = float(site_intent_confidence)
    except (TypeError, ValueError):
        if site_intent in {"direct_submit", "business_collab"}:
            site_intent_confidence = 0.9
        elif site_intent == "reject":
            site_intent_confidence = 0.8
        elif site_intent == "manual_review":
            site_intent_confidence = 0.35
        else:
            site_intent_confidence = 0.65
    site_intent_confidence = max(0.0, min(1.0, site_intent_confidence))

    money_explicit = _as_bool(parsed.get("money_explicit"))
    if money_explicit is None:
        money_explicit = playbook == "business_collab"

    guest_post_explicit = _as_bool(parsed.get("guest_post_explicit"))
    if guest_post_explicit is None:
        guest_post_explicit = playbook == "direct_submit"

    backlink_explicit = _as_bool(parsed.get("backlink_explicit"))
    if backlink_explicit is None:
        backlink_explicit = False

    observation_anchor = (parsed.get("observation_anchor") or "").strip()
    if not observation_anchor:
        observation_anchor = _default_observation_anchor(site_intent, evidence_url, domain, key_pages_data)

    recommended_cta = _clean_choice(parsed.get("recommended_cta"), VALID_CTAS)
    if recommended_cta is None:
        if playbook == "business_collab":
            recommended_cta = "ask_pricing" if has_pricing_signal else "ask_formats"
        elif playbook == "direct_submit":
            recommended_cta = "direct_submit"
        else:
            recommended_cta = "ask_accepts_collab"

    suggested_soft_angles = parsed.get("suggested_soft_angles")
    if not isinstance(suggested_soft_angles, list):
        suggested_soft_angles = []
    suggested_soft_angles = [str(item).strip() for item in suggested_soft_angles if str(item).strip()]
    if not suggested_soft_angles and playbook == "exploratory":
        for item in cooperation_angles_data[:2]:
            if isinstance(item, dict):
                label = str(item.get("angle", "")).strip()
                if label:
                    suggested_soft_angles.append(label)

    tone_profile = _clean_choice(parsed.get("tone_profile"), VALID_TONES)
    if tone_profile is None:
        tone_profile = _infer_tone_profile(site_summary, playbook, language)

    if playbook == "reject":
        money_explicit = False
        guest_post_explicit = False
        backlink_explicit = False
    elif playbook == "direct_submit":
        money_explicit = False
        backlink_explicit = False

    return {
        "site_intent_type": site_intent,
        "site_intent_confidence": site_intent_confidence,
        "site_intent_evidence_url": evidence_url,
        "has_business_page": has_business_page,
        "has_submission_page": has_submission_page,
        "has_pricing_signal": has_pricing_signal,
        "email_playbook_type": playbook,
        "money_explicit": money_explicit,
        "guest_post_explicit": guest_post_explicit,
        "backlink_explicit": backlink_explicit,
        "observation_anchor": observation_anchor,
        "recommended_cta": recommended_cta,
        "suggested_soft_angles": suggested_soft_angles,
        "tone_profile": tone_profile,
    }


def research_domain(db: Session, domain: str, force_refresh: bool = False) -> AiResearchCache:
    """Research a single domain via AI. Returns cached result if fresh."""
    domain = domain.strip().lower()
    cached = db.query(AiResearchCache).filter(AiResearchCache.domain == domain).first()
    if _cache_is_fresh(cached) and not force_refresh:
        return cached

    brand_context = _load_brand_context()
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(brand_context=brand_context)
    user_msg = USER_PROMPT_TEMPLATE.format(domain=domain)

    with _ai_call_lock:
        cached = db.query(AiResearchCache).filter(AiResearchCache.domain == domain).first()
        if _cache_is_fresh(cached) and not force_refresh:
            return cached

        try:
            _wait_for_ai_request_slot()
            resp_data = responses_with_search(
                messages=[{"role": "user", "content": user_msg}],
                system=system_prompt,
                temperature=0.4,
                timeout=AI_RESEARCH_TIMEOUT,
                max_retries=3,
            )
        except Exception as exc:
            logger.error("AI research request failed for domain %s: %s", domain, exc)
            raise RuntimeError(f"AI research request failed: {exc}") from exc

    raw_content = _extract_responses_text(resp_data)
    parsed = parse_ai_json(raw_content)

    web_sources = _extract_web_sources(resp_data)
    ai_reported_sources = _as_list(parsed.get("source_urls"))
    key_pages_data = [str(item).strip() for item in _as_list(parsed.get("key_pages")) if str(item).strip()]
    all_sources = _collect_urls(web_sources, ai_reported_sources)

    language = (parsed.get("language") or "").strip() or None
    site_summary = (parsed.get("site_summary") or "").strip() or None
    cooperation_angles_data = _as_list(parsed.get("cooperation_angles"))

    domain_fitness = _clean_choice(parsed.get("domain_fitness"), VALID_FITNESS) or "maybe"
    domain_fitness_reason = (parsed.get("domain_fitness_reason") or "").strip()
    domain_fitness_evidence = (parsed.get("domain_fitness_evidence") or "").strip() or None

    # Hard-gate guard: an "unfit" verdict feeds prescreen reuse (14d) and
    # review hard-reject. Demote to "maybe" when the model can't produce a
    # citable URL or structural quote, so a low-confidence rejection doesn't
    # quietly lock the domain out for two weeks.
    if domain_fitness == "unfit" and not _evidence_is_strong(domain_fitness_evidence):
        logger.warning(
            "Demoting unfit -> maybe for %s: weak/missing evidence (reason=%r, evidence=%r)",
            domain, domain_fitness_reason, domain_fitness_evidence,
        )
        domain_fitness = "maybe"

    accepts_guest_post = bool(parsed.get("accepts_guest_post"))
    guest_post_url = (parsed.get("guest_post_url") or "").strip() or None
    guest_post_email = (parsed.get("guest_post_email") or "").strip() or None

    strategy = _derive_strategy(
        parsed=parsed,
        domain=domain,
        language=language,
        site_summary=site_summary,
        cooperation_angles_data=cooperation_angles_data,
        key_pages_data=key_pages_data,
        source_urls_data=all_sources,
        domain_fitness=domain_fitness,
        accepts_guest_post=accepts_guest_post,
        guest_post_url=guest_post_url,
    )

    # Audit-only warning for high-impact playbooks lacking an evidence URL.
    # We don't downgrade these — the strategy layer is allowed to be wrong —
    # but the log gives a paper trail when first-touch quality regresses.
    if (
        strategy["site_intent_type"] in ("direct_submit", "business_collab")
        and not (strategy["site_intent_evidence_url"] or "").strip()
    ):
        logger.warning(
            "AI research for %s set site_intent_type=%s without evidence_url",
            domain, strategy["site_intent_type"],
        )

    cooperation_angles = json.dumps(cooperation_angles_data, ensure_ascii=False)
    key_pages = json.dumps(key_pages_data, ensure_ascii=False)
    source_urls = json.dumps(all_sources, ensure_ascii=False)
    suggested_soft_angles = json.dumps(strategy["suggested_soft_angles"], ensure_ascii=False)

    if cached:
        cached.language = language
        cached.site_summary = site_summary
        cached.cooperation_angles = cooperation_angles
        cached.key_pages = key_pages
        cached.source_urls = source_urls
        cached.raw_response = raw_content
        cached.model_used = get_ai_model()
        cached.needs_refresh = False
        cached.updated_at = datetime.utcnow()
        cached.domain_fitness = domain_fitness
        cached.domain_fitness_reason = domain_fitness_reason
        cached.domain_fitness_evidence = domain_fitness_evidence
        cached.domain_fitness_at = datetime.utcnow()
        cached.accepts_guest_post = accepts_guest_post
        cached.guest_post_url = guest_post_url
        cached.guest_post_email = guest_post_email
        cached.site_intent_type = strategy["site_intent_type"]
        cached.site_intent_confidence = strategy["site_intent_confidence"]
        cached.site_intent_evidence_url = strategy["site_intent_evidence_url"]
        cached.has_business_page = strategy["has_business_page"]
        cached.has_submission_page = strategy["has_submission_page"]
        cached.has_pricing_signal = strategy["has_pricing_signal"]
        cached.email_playbook_type = strategy["email_playbook_type"]
        cached.money_explicit = strategy["money_explicit"]
        cached.guest_post_explicit = strategy["guest_post_explicit"]
        cached.backlink_explicit = strategy["backlink_explicit"]
        cached.observation_anchor = strategy["observation_anchor"]
        cached.recommended_cta = strategy["recommended_cta"]
        cached.suggested_soft_angles = suggested_soft_angles
        cached.tone_profile = strategy["tone_profile"]
    else:
        cached = AiResearchCache(
            domain=domain,
            language=language,
            site_summary=site_summary,
            cooperation_angles=cooperation_angles,
            key_pages=key_pages,
            source_urls=source_urls,
            raw_response=raw_content,
            model_used=get_ai_model(),
            needs_refresh=False,
            domain_fitness=domain_fitness,
            domain_fitness_reason=domain_fitness_reason,
            domain_fitness_evidence=domain_fitness_evidence,
            domain_fitness_at=datetime.utcnow(),
            accepts_guest_post=accepts_guest_post,
            guest_post_url=guest_post_url,
            guest_post_email=guest_post_email,
            site_intent_type=strategy["site_intent_type"],
            site_intent_confidence=strategy["site_intent_confidence"],
            site_intent_evidence_url=strategy["site_intent_evidence_url"],
            has_business_page=strategy["has_business_page"],
            has_submission_page=strategy["has_submission_page"],
            has_pricing_signal=strategy["has_pricing_signal"],
            email_playbook_type=strategy["email_playbook_type"],
            money_explicit=strategy["money_explicit"],
            guest_post_explicit=strategy["guest_post_explicit"],
            backlink_explicit=strategy["backlink_explicit"],
            observation_anchor=strategy["observation_anchor"],
            recommended_cta=strategy["recommended_cta"],
            suggested_soft_angles=suggested_soft_angles,
            tone_profile=strategy["tone_profile"],
        )
        db.add(cached)

    db.commit()
    db.refresh(cached)

    log_event(
        db,
        event_type="ai_research",
        entity_type="ai_research_cache",
        entity_id=cached.id,
        message=f"AI researched domain: {domain}",
    )
    return cached


def batch_research(
    db: Session, domains: list[str], force_refresh: bool = False
) -> list[AiResearchCache]:
    """Research multiple domains sequentially."""
    results = []
    for domain in domains:
        cleaned = domain.strip().lower()
        if not cleaned:
            continue

        if not force_refresh:
            cached = db.query(AiResearchCache).filter(AiResearchCache.domain == cleaned).first()
            if _cache_is_fresh(cached):
                results.append(cached)
                continue

        try:
            results.append(research_domain(db, cleaned, force_refresh=force_refresh))
        except Exception as exc:
            record_ai_research_failure(cleaned, exc, source="batch_research")
            logger.error("Batch research failed for %s: %s", cleaned, exc)
            continue
    return results


def get_cache(db: Session, domain: str) -> AiResearchCache | None:
    """Get cached research for a domain."""
    return (
        db.query(AiResearchCache)
        .filter(AiResearchCache.domain == domain.strip().lower())
        .first()
    )


def get_research_stats(db: Session) -> dict:
    """Return global aggregate counts for the AI research cache."""
    total = db.query(func.count(AiResearchCache.id)).scalar() or 0
    needs_refresh = (
        db.query(func.count(AiResearchCache.id))
        .filter(AiResearchCache.needs_refresh == True)  # noqa: E712
        .scalar()
    ) or 0
    business_collab = (
        db.query(func.count(AiResearchCache.id))
        .filter(AiResearchCache.email_playbook_type == "business_collab")
        .scalar()
    ) or 0
    direct_submit = (
        db.query(func.count(AiResearchCache.id))
        .filter(AiResearchCache.email_playbook_type == "direct_submit")
        .scalar()
    ) or 0
    return {
        "total": total,
        "needs_refresh": needs_refresh,
        "business_collab": business_collab,
        "direct_submit": direct_submit,
    }


def list_cache(
    db: Session,
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    fitness: str | None = None,
) -> tuple[list[AiResearchCache], int]:
    """Paginated list of cached research with optional search/filter."""
    query = db.query(AiResearchCache)

    if search:
        pattern = f"%{search}%"
        query = query.filter(
            AiResearchCache.domain.ilike(pattern)
            | AiResearchCache.site_summary.ilike(pattern)
            | AiResearchCache.observation_anchor.ilike(pattern)
        )

    if fitness:
        if fitness == "guest_post":
            query = query.filter(AiResearchCache.accepts_guest_post == True)  # noqa: E712
        else:
            query = query.filter(
                func.coalesce(
                    AiResearchCache.fitness_override,
                    AiResearchCache.domain_fitness,
                ) == fitness
            )

    total = query.count()
    items = (
        query.order_by(AiResearchCache.updated_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return items, total


def mark_refresh(db: Session, cache_id: int) -> AiResearchCache:
    """Mark a cache entry as needing refresh."""
    entry = db.query(AiResearchCache).get(cache_id)
    if not entry:
        raise ValueError(f"Cache entry {cache_id} not found")
    entry.needs_refresh = True
    entry.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(entry)
    return entry


def delete_cache(db: Session, cache_id: int) -> None:
    """Delete a cache entry."""
    entry = db.query(AiResearchCache).get(cache_id)
    if not entry:
        raise ValueError(f"Cache entry {cache_id} not found")
    db.delete(entry)
    db.commit()


def check_ai_health(db: Session) -> dict:  # noqa: ARG001 - kept for API signature stability
    """Test AI connectivity. For OpenAI provider, also test web search."""
    from core.config import get_ai_model, get_ai_provider

    provider = get_ai_provider()
    model = get_ai_model()

    try:
        if provider == "openai":
            data = responses_with_search(
                messages=[{"role": "user", "content": "ping"}],
                timeout=15,
                max_retries=2,
            )
            has_output = bool(data.get("output"))
            web_sources = _extract_web_sources(data)
            web_search_ok = len(web_sources) > 0
            if has_output and web_search_ok:
                message = f"{model} Responses API + web_search OK"
            elif has_output:
                message = f"{model} Responses API OK, but web_search returned no sources"
            else:
                message = f"{model} Responses API returned empty output"
            return {"available": has_output, "web_search": web_search_ok, "message": message}

        from core.ai_client import chat_completion

        reply = chat_completion(
            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
            max_tokens=256,
            timeout=30,
            max_retries=2,
        )
        return {
            "available": bool(reply),
            "web_search": False,
            "message": f"{provider}/{model} connected (reply: {reply[:50]})",
        }
    except Exception as exc:  # pragma: no cover - external dependency
        return {"available": False, "web_search": False, "message": f"AI unavailable: {exc}"}
