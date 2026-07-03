"""FastAPI router for cooperation tracking — backlinks per Contact +
domain-level SEO metrics."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from core.database import get_db
from services import cooperations as svc

router = APIRouter()


# ---------------------------------------------------------------------------
# CooperationRecord CRUD
# ---------------------------------------------------------------------------

@router.get("/contact/{contact_id}")
def list_for_contact(contact_id: int, db: Session = Depends(get_db)):
    return {"items": svc.list_cooperations_for_contact(db, contact_id)}


@router.post("/contact/{contact_id}")
def create_for_contact(contact_id: int, body: dict, db: Session = Depends(get_db)):
    try:
        rec = svc.create_cooperation(db, contact_id, body or {})
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return svc.serialize_record(rec)


@router.put("/{record_id}")
def update_record(record_id: int, body: dict, db: Session = Depends(get_db)):
    try:
        rec = svc.update_cooperation(db, record_id, body or {})
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return svc.serialize_record(rec)


@router.delete("/{record_id}")
def delete_record(record_id: int, db: Session = Depends(get_db)):
    deleted = svc.delete_cooperation(db, record_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="合作记录不存在")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# DomainMetric upsert (keyed by domain string)
# ---------------------------------------------------------------------------

@router.get("/domain-metrics/{domain}")
def get_domain_metrics(domain: str, db: Session = Depends(get_db)):
    m = svc.get_domain_metric(db, domain)
    return svc.serialize_domain_metric(m, domain=domain)


@router.put("/domain-metrics/{domain}")
def put_domain_metrics(domain: str, body: dict, db: Session = Depends(get_db)):
    try:
        m = svc.upsert_domain_metric(db, domain, body or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return svc.serialize_domain_metric(m)
