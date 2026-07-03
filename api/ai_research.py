"""FastAPI router for AI domain research endpoints."""

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.database import get_db, SessionLocal
from core.models import AiResearchCache
from services import ai_research as ai_svc

logger = logging.getLogger(__name__)

router = APIRouter()

# Bounded executor so repeated POSTs to /batch-research don't spawn unbounded
# daemon threads. Keep batch research single-file; the underlying AI calls are
# also serialised and throttled by services.ai_research.
#
# Created lazily so a prior lifespan shutdown (which sets the slot back to
# None) doesn't permanently break the next /batch-research call. Without this,
# any flow that re-enters the FastAPI lifespan in the same Python process
# (test harnesses, embedded servers, ASGI reloads) would hit
# "cannot schedule new futures after shutdown" on the second call.
_BATCH_RESEARCH_EXECUTOR: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def _get_batch_research_executor() -> ThreadPoolExecutor:
    """Return a live executor, (re)creating it if the previous one was shut down."""
    global _BATCH_RESEARCH_EXECUTOR
    if _BATCH_RESEARCH_EXECUTOR is None:
        with _executor_lock:
            if _BATCH_RESEARCH_EXECUTOR is None:
                _BATCH_RESEARCH_EXECUTOR = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="batch-research"
                )
    return _BATCH_RESEARCH_EXECUTOR


def shutdown_batch_research_executor(wait: bool = False) -> None:
    """Stop accepting new batch-research jobs and clear the slot for re-creation.

    Called from main.py's lifespan shutdown so the process can exit cleanly.
    Without this, an in-flight batch-research thread keeps the interpreter
    alive past the FastAPI shutdown, slowing restarts.

    Setting the slot back to None lets the next /batch-research call rebuild
    a fresh executor instead of erroring out — important for test harnesses /
    embedded ASGI reloads that share a single Python process.
    """
    global _BATCH_RESEARCH_EXECUTOR
    with _executor_lock:
        executor = _BATCH_RESEARCH_EXECUTOR
        _BATCH_RESEARCH_EXECUTOR = None
    if executor is None:
        return
    # cancel_futures=True drops queued (not-yet-started) tasks; a still-running
    # AI call will be allowed to finish only if wait=True. We default to
    # wait=False so a single hung HTTP call can't block process shutdown.
    executor.shutdown(wait=wait, cancel_futures=True)


# ---- Request / Response models ----

class ResearchRequest(BaseModel):
    domain: str = Field(..., min_length=1, max_length=255)
    force_refresh: bool = False


class BatchResearchRequest(BaseModel):
    # Cap on list size guards against accidental 100k-domain submits that
    # would lock the executor for hours.
    domains: list[str] = Field(..., max_length=100)
    force_refresh: bool = False


def _serialize_cache(c: AiResearchCache) -> dict:
    """Serialize an AiResearchCache record to a JSON-safe dict."""
    def _parse_json(raw, default):
        if not raw:
            return default
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return default

    angles = _parse_json(c.cooperation_angles, [])
    key_pages = _parse_json(c.key_pages, [])
    source_urls = _parse_json(c.source_urls, [])
    suggested_soft_angles = _parse_json(c.suggested_soft_angles, [])

    return {
        "id": c.id,
        "domain": c.domain,
        "language": c.language,
        "site_summary": c.site_summary,
        "cooperation_angles": angles,
        "key_pages": key_pages,
        "source_urls": source_urls,
        "model_used": c.model_used,
        "needs_refresh": c.needs_refresh,
        "domain_fitness": c.domain_fitness,
        "domain_fitness_reason": c.domain_fitness_reason,
        "domain_fitness_evidence": c.domain_fitness_evidence,
        "fitness_override": c.fitness_override,
        "effective_fitness": c.effective_fitness,
        "accepts_guest_post": c.accepts_guest_post,
        "guest_post_url": c.guest_post_url,
        "guest_post_email": c.guest_post_email,
        "site_intent_type": c.site_intent_type,
        "site_intent_confidence": c.site_intent_confidence,
        "site_intent_evidence_url": c.site_intent_evidence_url,
        "has_business_page": c.has_business_page,
        "has_submission_page": c.has_submission_page,
        "has_pricing_signal": c.has_pricing_signal,
        "email_playbook_type": c.email_playbook_type,
        "money_explicit": c.money_explicit,
        "guest_post_explicit": c.guest_post_explicit,
        "backlink_explicit": c.backlink_explicit,
        "observation_anchor": c.observation_anchor,
        "recommended_cta": c.recommended_cta,
        "suggested_soft_angles": suggested_soft_angles,
        "tone_profile": c.tone_profile,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


# ---- Endpoints ----

@router.get("/")
def list_research_cache(
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    fitness: str | None = None,
    db: Session = Depends(get_db),
):
    """Paginated list of AI research cache entries."""
    items, total = ai_svc.list_cache(db, page=page, per_page=per_page, search=search, fitness=fitness)
    return {
        "items": [_serialize_cache(c) for c in items],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    }


@router.get("/stats")
def research_stats(db: Session = Depends(get_db)):
    """Global aggregate counts for the AI research cache."""
    return ai_svc.get_research_stats(db)


@router.get("/health")
def ai_health_check(db: Session = Depends(get_db)):
    """Check Sub2API + gpt-5.4 availability."""
    return ai_svc.check_ai_health(db)


@router.post("/research")
def research_single_domain(body: ResearchRequest, db: Session = Depends(get_db)):
    """Research a single domain via AI."""
    domain = body.domain.strip()
    if not domain:
        raise HTTPException(status_code=400, detail="域名不能为空")

    try:
        result = ai_svc.research_domain(db, domain, force_refresh=body.force_refresh)
        return _serialize_cache(result)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


def _run_batch_in_background(domains: list[str], force_refresh: bool):
    """Run batch research in a separate thread with its own DB session."""
    db = SessionLocal()
    try:
        ai_svc.batch_research(db, domains, force_refresh=force_refresh)
    except Exception:
        # Executor swallows worker exceptions silently; log so failures don't
        # vanish (no user-facing status surface for batch jobs yet).
        logger.exception("batch_research worker failed for %d domains", len(domains))
    finally:
        db.close()


@router.post("/batch-research")
def batch_research_domains(body: BatchResearchRequest, db: Session = Depends(get_db)):
    """Queue batch research records for the throttled background worker."""
    domains = list(dict.fromkeys(d.strip().lower() for d in body.domains if d.strip()))
    if not domains:
        raise HTTPException(status_code=400, detail="域名列表不能为空")

    queued = 0
    for domain in domains:
        if ai_svc.enqueue_research(
            domain,
            db=db,
            force_refresh=body.force_refresh,
            source="batch_research",
        ):
            queued += 1

    skipped = len(domains) - queued
    return {
        "message": f"已加入AI研究队列 {queued} 条记录，跳过重复/拦截 {skipped} 条",
        "count": queued,
        "skipped": skipped,
    }


@router.get("/queue/status")
def queue_status():
    """Snapshot of the background research queue (post-crawl auto-research)."""
    return ai_svc.get_research_queue_status()


@router.get("/{cache_id}")
def get_research_cache(cache_id: int, db: Session = Depends(get_db)):
    """Get a single AI research cache entry."""
    entry = db.query(AiResearchCache).get(cache_id)
    if not entry:
        raise HTTPException(status_code=404, detail="未找到该研究缓存")
    return _serialize_cache(entry)


@router.post("/{cache_id}/refresh")
def refresh_cache_entry(cache_id: int, db: Session = Depends(get_db)):
    """Mark a cache entry for refresh and immediately re-research."""
    entry = db.query(AiResearchCache).get(cache_id)
    if not entry:
        raise HTTPException(status_code=404, detail="未找到该研究缓存")

    try:
        ai_svc.mark_refresh(db, cache_id)
        result = ai_svc.research_domain(db, entry.domain, force_refresh=True)
        return _serialize_cache(result)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


class FitnessOverrideRequest(BaseModel):
    fitness_override: str | None = None  # fit / maybe / unfit / null (clear)


@router.put("/{cache_id}/fitness-override")
def set_fitness_override(cache_id: int, body: FitnessOverrideRequest, db: Session = Depends(get_db)):
    """Manually override the AI fitness judgment for a domain."""
    entry = db.query(AiResearchCache).get(cache_id)
    if not entry:
        raise HTTPException(status_code=404, detail="未找到该研究缓存")

    if body.fitness_override is not None and body.fitness_override not in ("fit", "maybe", "unfit"):
        raise HTTPException(status_code=400, detail="fitness_override must be fit/maybe/unfit or null")

    from datetime import datetime
    entry.fitness_override = body.fitness_override
    entry.fitness_override_by = "admin"
    entry.fitness_override_at = datetime.utcnow() if body.fitness_override else None
    db.commit()
    db.refresh(entry)
    return _serialize_cache(entry)


@router.delete("/{cache_id}")
def delete_cache_entry(cache_id: int, db: Session = Depends(get_db)):
    """Delete an AI research cache entry."""
    try:
        ai_svc.delete_cache(db, cache_id)
        return {"ok": True}
    except ValueError:
        raise HTTPException(status_code=404, detail="未找到该研究缓存")
