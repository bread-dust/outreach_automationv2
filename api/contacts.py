"""FastAPI router for contacts library API endpoints."""

import csv
import io

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.database import get_db
from core.models import Template
from services import contacts as contacts_service

router = APIRouter()


# ---- Request / Response models ----

class ContactCreateRequest(BaseModel):
    email: str
    domain: str
    name: str | None = None
    position: str | None = None
    source_url: str | None = None
    contact_form_url: str | None = None
    social_links: str | None = None
    tags: str | None = None
    notes: str | None = None
    status: str = "未触达"


class ContactUpdateRequest(BaseModel):
    name: str | None = None
    position: str | None = None
    domain: str | None = None
    tags: str | None = None
    notes: str | None = None
    status: str | None = None
    contact_form_url: str | None = None
    social_links: str | None = None


class ManualSelectRequest(BaseModel):
    contact_id: int
    lock: bool = True


class DomainValidationRequest(BaseModel):
    domains: list[str]
    template_id: int | None = None


def _serialize_contact(c) -> dict:
    return {
        "id": c.id,
        "email": c.email,
        "domain": c.domain,
        "name": c.name,
        "position": c.position,
        "source_url": c.source_url,
        "discovery_count": c.discovery_count,
        "contact_form_url": c.contact_form_url,
        "social_links": c.social_links,
        "tags": c.tags,
        "notes": c.notes,
        "status": c.status,
        "last_sent_at": c.last_sent_at.isoformat() if c.last_sent_at else None,
        "last_replied_at": c.last_replied_at.isoformat() if c.last_replied_at else None,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        # Domain selection fields
        "outreach_fit_score": c.outreach_fit_score,
        "outreach_fit_level": c.outreach_fit_level,
        "outreach_role_guess": c.outreach_role_guess,
        "outreach_rank_in_domain": c.outreach_rank_in_domain,
        "is_domain_primary": c.is_domain_primary,
        "is_domain_backup": c.is_domain_backup,
        "selection_source": c.selection_source,
        "manual_priority_lock": c.manual_priority_lock,
    }


# ---- Endpoints ----

@router.get("/")
def list_contacts(
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    status: str | None = None,
    tag: str | None = None,
    db: Session = Depends(get_db),
):
    result = contacts_service.list_contacts(db, page, per_page, search, status, tag)
    return {
        "items": [_serialize_contact(c) for c in result["items"]],
        "total": result["total"],
        "page": result["page"],
        "per_page": result["per_page"],
        "total_pages": result["total_pages"],
    }


@router.get("/stats")
def contact_stats(db: Session = Depends(get_db)):
    return contacts_service.get_contact_stats(db)


@router.post("/")
def create_contact(body: ContactCreateRequest, db: Session = Depends(get_db)):
    try:
        contact = contacts_service.create_contact(db, body.model_dump())
        return _serialize_contact(contact)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/export")
def export_contacts(
    status: str | None = None,
    tag: str | None = None,
    search: str | None = None,
    db: Session = Depends(get_db),
):
    filters = {}
    if status:
        filters["status"] = status
    if tag:
        filters["tag"] = tag
    if search:
        filters["search"] = search

    rows = contacts_service.export_contacts(db, filters if filters else None)

    output = io.StringIO()
    output.write("\ufeff")  # BOM for Excel UTF-8 compatibility
    if rows:
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    else:
        writer = csv.writer(output)
        writer.writerow(["email", "domain", "name", "position", "tags", "status",
                         "submission_page", "submission_email", "notes",
                         "source_url", "discovery_count",
                         "last_sent_at", "last_replied_at", "created_at"])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=contacts_export.csv"},
    )


class BulkDeleteRequest(BaseModel):
    ids: list[int]


@router.post("/bulk-delete")
def bulk_delete_contacts(body: BulkDeleteRequest, db: Session = Depends(get_db)):
    """Soft-delete multiple contacts by ID list."""
    if not body.ids:
        raise HTTPException(status_code=400, detail="ID列表不能为空")
    count = contacts_service.bulk_soft_delete(db, body.ids)
    return {"ok": True, "deleted": count}


# ---------------------------------------------------------------------------
# Domain candidate endpoints
# ---------------------------------------------------------------------------

@router.get("/domain-candidates")
def api_domain_candidates(
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    status: str | None = None,
    template_id: int | None = None,
    exclude_planned: bool = True,
    db: Session = Depends(get_db),
):
    """List domains with primary contact, domain status, and backup count."""
    from services.domain_selection import list_domain_candidates
    ai_only = False
    if template_id:
        template = db.query(Template).get(template_id)
        ai_only = bool(template and template.template_type == "ai_outreach")
    return list_domain_candidates(
        db,
        page,
        per_page,
        search,
        status_filter=status,
        ai_only=ai_only,
        exclude_planned=exclude_planned,
    )


@router.get("/domain-candidates/{domain}")
def api_domain_candidates_detail(domain: str, db: Session = Depends(get_db)):
    """Full candidate list for a domain."""
    from services.domain_selection import get_domain_candidates_detail
    result = get_domain_candidates_detail(db, domain)
    if not result:
        raise HTTPException(status_code=404, detail="该域名没有联系人")
    return result


@router.post("/domain-candidates/validate")
def api_validate_domain_candidates(body: DomainValidationRequest, db: Session = Depends(get_db)):
    """Validate selected domains against current plannable status."""
    from services.domain_selection import validate_plannable_domains
    ai_only = False
    if body.template_id:
        template = db.query(Template).get(body.template_id)
        ai_only = bool(template and template.template_type == "ai_outreach")
    return validate_plannable_domains(db, body.domains, ai_only=ai_only, exclude_planned=True)


@router.post("/domain-candidates/{domain}/recompute")
def api_recompute_domain(domain: str, db: Session = Depends(get_db)):
    """Re-run rules + AI selection for a domain."""
    from services.domain_selection import recompute_domain_contacts
    return recompute_domain_contacts(db, domain)


@router.post("/domain-candidates/{domain}/manual-select")
def api_manual_select(
    domain: str,
    body: ManualSelectRequest,
    db: Session = Depends(get_db),
):
    """Manually designate primary contact for a domain."""
    from services.domain_selection import manual_select_primary
    try:
        return manual_select_primary(db, domain, body.contact_id, body.lock)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/domain-candidates/{domain}/unlock")
def api_unlock_domain(domain: str, db: Session = Depends(get_db)):
    """Remove manual lock and trigger recompute."""
    from services.domain_selection import unlock_domain
    return unlock_domain(db, domain)


# ---------------------------------------------------------------------------
# Dynamic path routes (must be AFTER all static paths to avoid conflicts)
# ---------------------------------------------------------------------------

@router.get("/{contact_id}")
def get_contact(contact_id: int, db: Session = Depends(get_db)):
    contact = contacts_service.get_contact(db, contact_id)
    if not contact:
        raise HTTPException(status_code=404, detail="未找到该联系人")
    return _serialize_contact(contact)


@router.put("/{contact_id}")
def update_contact(
    contact_id: int,
    body: ContactUpdateRequest,
    db: Session = Depends(get_db),
):
    data = body.model_dump(exclude_none=True)
    contact = contacts_service.update_contact(db, contact_id, data)
    if not contact:
        raise HTTPException(status_code=404, detail="未找到该联系人")
    return _serialize_contact(contact)


@router.delete("/{contact_id}")
def delete_contact(contact_id: int, db: Session = Depends(get_db)):
    ok = contacts_service.delete_contact(db, contact_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该联系人")
    return {"ok": True}
