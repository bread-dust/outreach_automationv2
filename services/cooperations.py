"""Cooperation tracking — backlinks earned per Contact, plus SEO metrics
per target domain.

Two independent tables backing the replies-workbench cooperation panel:

  - CooperationRecord: one row per cooperated link. Multiple per Contact.
  - DomainMetric: one row per domain (Ahrefs DR / Semrush AS / etc).
    Reused across every Contact whose `domain` matches.

`Contact.cooperation_count` is kept as a cached counter — every CRUD on
CooperationRecord recomputes it so the existing badges and stats queries
stay correct without joining cooperation_record on every render.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import Contact, CooperationRecord, DomainMetric, EventLog


VALID_COOPERATION_TYPES = {
    "guest_post",
    "link_insertion",
    "paid_placement",
    "link_exchange",
    "mention",
    "other",
}
VALID_LINK_TYPES = {"dofollow", "nofollow", "sponsored", "ugc"}
VALID_STATUSES = {"pending", "live", "removed", "expired"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_date(value: Any) -> date | None:
    """Accept ISO date string or None; return date or None."""
    if not value:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    s = str(value).strip()
    if not s:
        return None
    # Accept either "2026-05-04" or full ISO datetime.
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _clean_choice(value: Any, allowed: set[str]) -> str | None:
    if not value:
        return None
    s = str(value).strip().lower()
    return s if s in allowed else None


def _normalize_domain(domain: str | None) -> str:
    return (domain or "").strip().lower()


def _recompute_contact_cooperation(db: Session, contact_id: int) -> None:
    """Refresh the cached ``cooperation_count`` and ``last_cooperated_at`` on
    Contact from the underlying CooperationRecord rows.

    Counts only records whose status is "live" — pending placeholders and
    removed links don't represent active cooperations. Adjust the filter
    here if the semantics ever need to change.
    """
    contact = db.query(Contact).filter(Contact.id == contact_id).first()
    if contact is None:
        return
    rows = (
        db.query(CooperationRecord.cooperated_at)
        .filter(
            CooperationRecord.contact_id == contact_id,
            CooperationRecord.status == "live",
        )
        .all()
    )
    contact.cooperation_count = len(rows)
    dates = [r.cooperated_at for r in rows if r.cooperated_at]
    if dates:
        contact.last_cooperated_at = datetime.combine(max(dates), datetime.min.time())
    else:
        contact.last_cooperated_at = None


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

def serialize_record(rec: CooperationRecord) -> dict:
    return {
        "id": rec.id,
        "contact_id": rec.contact_id,
        "recipient_id": rec.recipient_id,
        "url": rec.url,
        "anchor_text": rec.anchor_text,
        "target_url": rec.target_url,
        "cooperation_type": rec.cooperation_type,
        "link_type": rec.link_type,
        "cooperated_at": rec.cooperated_at.isoformat() if rec.cooperated_at else None,
        "last_verified_at": rec.last_verified_at.isoformat() if rec.last_verified_at else None,
        "status": rec.status,
        "cost": rec.cost,
        "notes": rec.notes,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


def serialize_domain_metric(m: DomainMetric | None, domain: str | None = None) -> dict:
    if m is None:
        return {
            "domain": domain or "",
            "ahrefs_dr": None,
            "semrush_as": None,
            "ahrefs_traffic": None,
            "language": None,
            "country": None,
            "niche": None,
            "notes": None,
            "metrics_updated_at": None,
            "exists": False,
        }
    return {
        "domain": m.domain,
        "ahrefs_dr": m.ahrefs_dr,
        "semrush_as": m.semrush_as,
        "ahrefs_traffic": m.ahrefs_traffic,
        "language": m.language,
        "country": m.country,
        "niche": m.niche,
        "notes": m.notes,
        "metrics_updated_at": m.metrics_updated_at.isoformat() if m.metrics_updated_at else None,
        "updated_at": m.updated_at.isoformat() if m.updated_at else None,
        "exists": True,
    }


# ---------------------------------------------------------------------------
# CooperationRecord CRUD
# ---------------------------------------------------------------------------

def list_cooperations_for_contact(db: Session, contact_id: int) -> list[dict]:
    rows = (
        db.query(CooperationRecord)
        .filter(CooperationRecord.contact_id == contact_id)
        .order_by(
            CooperationRecord.cooperated_at.desc().nullslast(),
            CooperationRecord.id.desc(),
        )
        .all()
    )
    return [serialize_record(r) for r in rows]


def _apply_record_fields(rec: CooperationRecord, body: dict) -> None:
    """Patch updatable fields onto an existing or new CooperationRecord."""
    if "url" in body:
        url = (body.get("url") or "").strip()
        rec.url = url or None
    if "anchor_text" in body:
        rec.anchor_text = (body.get("anchor_text") or "").strip() or None
    if "target_url" in body:
        rec.target_url = (body.get("target_url") or "").strip() or None
    if "cooperation_type" in body:
        rec.cooperation_type = _clean_choice(body.get("cooperation_type"), VALID_COOPERATION_TYPES)
    if "link_type" in body:
        rec.link_type = _clean_choice(body.get("link_type"), VALID_LINK_TYPES)
    if "cooperated_at" in body:
        rec.cooperated_at = _parse_date(body.get("cooperated_at"))
    if "last_verified_at" in body:
        rec.last_verified_at = _parse_date(body.get("last_verified_at"))
    if "status" in body:
        status = _clean_choice(body.get("status"), VALID_STATUSES)
        if status:
            rec.status = status
    if "cost" in body:
        cost = body.get("cost")
        try:
            rec.cost = float(cost) if cost not in (None, "") else None
        except (TypeError, ValueError):
            rec.cost = None
    if "notes" in body:
        rec.notes = (body.get("notes") or "").strip() or None


def create_cooperation(
    db: Session, contact_id: int, body: dict, *, recipient_id: int | None = None,
) -> CooperationRecord:
    contact = db.query(Contact).filter(Contact.id == contact_id).first()
    if contact is None:
        raise ValueError(f"Contact {contact_id} not found")

    rec = CooperationRecord(
        contact_id=contact_id,
        recipient_id=recipient_id if recipient_id is not None else body.get("recipient_id"),
        # Default cooperated_at to today if caller didn't supply one — most
        # cooperations are logged the day they happen.
        cooperated_at=_parse_date(body.get("cooperated_at")) or date.today(),
        status="live",
    )
    _apply_record_fields(rec, body)
    db.add(rec)
    db.flush()  # populate rec.id

    db.add(EventLog(
        event_type="cooperation",
        entity_type="contact",
        entity_id=contact_id,
        message=f"Cooperation logged for {contact.email} ({contact.domain}): "
                f"url={rec.url or '-'}, type={rec.cooperation_type or '-'}",
    ))
    _recompute_contact_cooperation(db, contact_id)
    db.commit()
    db.refresh(rec)
    return rec


def update_cooperation(db: Session, record_id: int, body: dict) -> CooperationRecord:
    rec = db.query(CooperationRecord).filter(CooperationRecord.id == record_id).first()
    if rec is None:
        raise ValueError(f"CooperationRecord {record_id} not found")
    old_status = rec.status
    _apply_record_fields(rec, body)
    # If status flipped between live and not-live, the contact's count needs
    # to be recomputed.
    if rec.status != old_status:
        _recompute_contact_cooperation(db, rec.contact_id)
    else:
        # Date might have changed, refresh last_cooperated_at too.
        _recompute_contact_cooperation(db, rec.contact_id)
    db.commit()
    db.refresh(rec)
    return rec


def delete_cooperation(db: Session, record_id: int) -> int:
    rec = db.query(CooperationRecord).filter(CooperationRecord.id == record_id).first()
    if rec is None:
        return 0
    contact_id = rec.contact_id
    db.delete(rec)
    db.flush()
    _recompute_contact_cooperation(db, contact_id)
    db.commit()
    return 1


def get_latest_cooperation_summary(db: Session, contact_id: int) -> dict | None:
    """Return a small summary of the most recent cooperation for a contact,
    used in the replies workbench list-row display.
    """
    rec = (
        db.query(CooperationRecord)
        .filter(CooperationRecord.contact_id == contact_id)
        .order_by(
            CooperationRecord.cooperated_at.desc().nullslast(),
            CooperationRecord.id.desc(),
        )
        .first()
    )
    if rec is None:
        return None
    return {
        "id": rec.id,
        "url": rec.url,
        "anchor_text": rec.anchor_text,
        "cooperation_type": rec.cooperation_type,
        "link_type": rec.link_type,
        "status": rec.status,
        "cooperated_at": rec.cooperated_at.isoformat() if rec.cooperated_at else None,
    }


# ---------------------------------------------------------------------------
# DomainMetric upsert
# ---------------------------------------------------------------------------

def get_domain_metric(db: Session, domain: str) -> DomainMetric | None:
    d = _normalize_domain(domain)
    if not d:
        return None
    return db.query(DomainMetric).filter(DomainMetric.domain == d).first()


def upsert_domain_metric(db: Session, domain: str, body: dict) -> DomainMetric:
    d = _normalize_domain(domain)
    if not d:
        raise ValueError("domain is required")
    m = db.query(DomainMetric).filter(DomainMetric.domain == d).first()
    created = False
    if m is None:
        m = DomainMetric(domain=d)
        db.add(m)
        created = True

    def _to_int(v):
        if v in (None, ""):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    metrics_changed = False
    if "ahrefs_dr" in body:
        new = _to_int(body.get("ahrefs_dr"))
        if new != m.ahrefs_dr:
            m.ahrefs_dr = new
            metrics_changed = True
    if "semrush_as" in body:
        new = _to_int(body.get("semrush_as"))
        if new != m.semrush_as:
            m.semrush_as = new
            metrics_changed = True
    if "ahrefs_traffic" in body:
        m.ahrefs_traffic = _to_int(body.get("ahrefs_traffic"))
    if "language" in body:
        m.language = (body.get("language") or "").strip().lower() or None
    if "country" in body:
        m.country = (body.get("country") or "").strip().upper() or None
    if "niche" in body:
        m.niche = (body.get("niche") or "").strip() or None
    if "notes" in body:
        m.notes = (body.get("notes") or "").strip() or None

    # Touch metrics_updated_at whenever DR/AS actually changed, so the UI
    # can show how stale the metrics are without a full audit log.
    if metrics_changed or created:
        m.metrics_updated_at = date.today()

    db.commit()
    db.refresh(m)
    return m
