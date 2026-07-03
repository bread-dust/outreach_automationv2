"""FastAPI router for staged contacts (review pool) API endpoints."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.database import get_db
from core.models import AiResearchCache
from services import review as review_service

router = APIRouter()


# ---- Request / Response models ----

class StagedUpdateRequest(BaseModel):
    notes: str | None = None
    name_guess: str | None = None
    contact_form_url: str | None = None
    social_links: str | None = None


class BulkIdsRequest(BaseModel):
    ids: list[int]


def _serialize_staged(s) -> dict:
    import json as _json
    reasons = []
    if s.validation_reasons:
        try:
            reasons = _json.loads(s.validation_reasons)
        except (ValueError, TypeError):
            pass
    return {
        "id": s.id,
        "crawl_task_id": s.crawl_task_id,
        "email": s.email,
        "domain": s.domain,
        "source_url": s.source_url,
        "discovery_count": s.discovery_count,
        "contact_form_url": s.contact_form_url,
        "social_links": s.social_links,
        "name_guess": s.name_guess,
        "notes": s.notes,
        "review_status": s.review_status,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        # Phase A: validation fields
        "normalized_email": s.normalized_email,
        "validation_status": s.validation_status,
        "validation_score": s.validation_score,
        "validation_reasons": reasons,
        "is_disposable": s.is_disposable,
        "is_free_provider": s.is_free_provider,
        "is_role_based": s.is_role_based,
        "has_mx_or_mail_dns": s.has_mx_or_mail_dns,
        "domain_mismatch_flag": s.domain_mismatch_flag,
        # Phase B: enrichment fields
        "page_type": s.page_type,
        "page_title": s.page_title,
        "email_role_tier": s.email_role_tier,
    }


# ---- Endpoints ----

@router.get("/")
def list_staged(
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    status: str | None = None,
    validation_status: str | None = None,
    fitness: str | None = None,
    db: Session = Depends(get_db),
):
    result = review_service.list_staged(
        db, page, per_page, search, status, validation_status,
        fitness_filter=fitness,
    )

    # Bulk-fetch domain fitness for all domains in this page
    domains = list({s.domain for s in result["items"]})
    fitness_map: dict[str, dict] = {}
    if domains:
        caches = db.query(AiResearchCache).filter(
            AiResearchCache.domain.in_(domains)
        ).all()
        for c in caches:
            fitness_map[c.domain] = {
                "domain_fitness": c.effective_fitness,
                "domain_fitness_reason": c.domain_fitness_reason,
                "fitness_override": c.fitness_override,
                "accepts_guest_post": c.accepts_guest_post,
                "guest_post_url": c.guest_post_url,
                "guest_post_email": c.guest_post_email,
            }

    items = []
    for s in result["items"]:
        d = _serialize_staged(s)
        d.update(fitness_map.get(s.domain, {
            "domain_fitness": None,
            "domain_fitness_reason": None,
            "fitness_override": None,
            "accepts_guest_post": None,
            "guest_post_url": None,
            "guest_post_email": None,
        }))
        items.append(d)

    return {
        "items": items,
        "total": result["total"],
        "page": result["page"],
        "per_page": result["per_page"],
        "total_pages": result["total_pages"],
    }


@router.put("/{staged_id}")
def update_staged(
    staged_id: int,
    body: StagedUpdateRequest,
    db: Session = Depends(get_db),
):
    data = body.model_dump(exclude_none=True)
    staged = review_service.update_staged(db, staged_id, data)
    if not staged:
        raise HTTPException(status_code=404, detail="未找到该记录")
    return _serialize_staged(staged)


@router.delete("/{staged_id}")
def delete_staged(staged_id: int, db: Session = Depends(get_db)):
    ok = review_service.delete_staged(db, staged_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该记录")
    return {"ok": True}


@router.post("/approve")
def approve_staged(body: BulkIdsRequest, db: Session = Depends(get_db)):
    result = review_service.approve_staged(db, body.ids)
    return result


@router.post("/reject")
def reject_staged(body: BulkIdsRequest, db: Session = Depends(get_db)):
    count = review_service.reject_staged(db, body.ids)
    return {"rejected": count}


@router.post("/{staged_id}/revalidate")
def revalidate_staged(staged_id: int, db: Session = Depends(get_db)):
    """Re-run email validation for a single staged contact."""
    from services.email_validation import revalidate_staged as _revalidate
    try:
        staged = _revalidate(db, staged_id)
        return _serialize_staged(staged)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/stats")
def staged_stats(db: Session = Depends(get_db)):
    return review_service.get_staged_stats(db)


@router.get("/research-status")
def research_status():
    """Domains with background AI research currently in flight."""
    from core.config import AI_RESEARCH_REQUEST_INTERVAL_SECONDS
    from services.ai_research import get_recent_research_failures
    in_flight = review_service.get_research_in_flight()
    return {
        "in_flight": in_flight,
        "active_records": in_flight,
        "count": len(in_flight),
        "record_count": len(in_flight),
        "request_interval_seconds": AI_RESEARCH_REQUEST_INTERVAL_SECONDS,
        "recent_failures": get_recent_research_failures(),
    }
