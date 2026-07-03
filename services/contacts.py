"""Contacts library service - manages the approved contacts."""

import logging
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import Contact, BlocklistEntry, EventLog, PlanRecipient

logger = logging.getLogger(__name__)

# Base filter for all "active" contact queries
_ACTIVE = Contact.is_deleted == False  # noqa: E712

# PlanRecipient statuses that mean "not yet sent"
_UNSENT_STATUSES = {"pending", "approved"}


def _cancel_unsent_recipients(db: Session, contact_ids: list[int]) -> int:
    """Cancel all unsent plan_recipients for the given contact IDs.

    Prevents soft-deleted contacts from continuing through draft/send pipeline.
    Returns count of cancelled recipients.
    """
    unsent = (
        db.query(PlanRecipient)
        .filter(
            PlanRecipient.contact_id.in_(contact_ids),
            PlanRecipient.status.in_(_UNSENT_STATUSES),
        )
        .all()
    )
    for r in unsent:
        r.status = "failed"
        r.error_message = "Contact soft-deleted"
    return len(unsent)


def _trigger_domain_recompute(db: Session, domain: str) -> None:
    """Recompute domain primary/backup after a contact change."""
    try:
        from services.domain_selection import recompute_domain_contacts
        recompute_domain_contacts(db, domain)
    except Exception as exc:
        logger.warning("Domain recompute failed for %s: %s", domain, exc)


def list_contacts(
    db: Session,
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    status_filter: str | None = None,
    tag_filter: str | None = None,
) -> dict:
    """Paginated list of contacts with optional search, status, and tag filtering."""
    query = db.query(Contact).filter(_ACTIVE)

    if search:
        pattern = f"%{search}%"
        query = query.filter(
            Contact.email.ilike(pattern)
            | Contact.domain.ilike(pattern)
            | Contact.name.ilike(pattern)
        )

    if status_filter:
        query = query.filter(Contact.status == status_filter)

    if tag_filter:
        query = query.filter(Contact.tags.ilike(f"%{tag_filter}%"))

    total = query.count()
    items = (
        query.order_by(Contact.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    }


def get_contact(db: Session, contact_id: int) -> Contact | None:
    """Get a single active contact by ID. Soft-deleted contacts return None."""
    return (
        db.query(Contact)
        .filter(Contact.id == contact_id, _ACTIVE)
        .first()
    )


def create_contact(db: Session, data: dict) -> Contact:
    """Manually add a contact. Raises ValueError if blocklisted or duplicate."""
    email = data.get("email", "").strip().lower()
    domain = data.get("domain", "").strip().lower()

    # Blocklist check
    blocked = db.query(BlocklistEntry).filter(
        (BlocklistEntry.value == email) | (BlocklistEntry.value == domain)
    ).first()
    if blocked:
        raise ValueError(f"该邮箱或域名已在忽略名单中: {blocked.value}")

    # Unique email check (only among active contacts)
    existing = db.query(Contact).filter(Contact.email == email, _ACTIVE).first()
    if existing:
        raise ValueError(f"该邮箱已存在: {email}")

    # If a soft-deleted contact has this email, restore it instead of inserting
    # (the DB UNIQUE constraint on email would block a new insert anyway)
    deleted = db.query(Contact).filter(Contact.email == email, Contact.is_deleted == True).first()  # noqa: E712
    if deleted:
        deleted.is_deleted = False
        deleted.deleted_at = None
        deleted.domain = domain
        deleted.name = data.get("name")
        deleted.position = data.get("position")
        deleted.source_url = data.get("source_url")
        deleted.contact_form_url = data.get("contact_form_url")
        deleted.social_links = data.get("social_links")
        deleted.tags = data.get("tags")
        deleted.notes = data.get("notes")
        deleted.status = data.get("status", "未触达")
        contact = deleted
    else:
        contact = Contact(
            email=email,
            domain=domain,
            name=data.get("name"),
            position=data.get("position"),
            source_url=data.get("source_url"),
            contact_form_url=data.get("contact_form_url"),
            social_links=data.get("social_links"),
            tags=data.get("tags"),
            notes=data.get("notes"),
            status=data.get("status", "未触达"),
        )
        db.add(contact)
    db.flush()

    db.add(EventLog(
        event_type="approve",
        entity_type="contact",
        entity_id=contact.id,
        message=f"Manually created contact {email}",
    ))
    db.commit()
    db.refresh(contact)
    _trigger_domain_recompute(db, domain)
    return contact


def update_contact(db: Session, contact_id: int, data: dict) -> Contact | None:
    """Update contact fields. Soft-deleted contacts are not updatable."""
    contact = (
        db.query(Contact)
        .filter(Contact.id == contact_id, _ACTIVE)
        .first()
    )
    if not contact:
        return None

    old_domain = contact.domain
    allowed = {
        "name", "position", "tags", "notes", "status",
        "contact_form_url", "social_links", "domain",
    }
    for key, value in data.items():
        if key in allowed:
            setattr(contact, key, value)

    db.commit()
    db.refresh(contact)

    # Recompute domain rankings if domain or status changed
    domains_to_recompute = {contact.domain}
    if old_domain and old_domain != contact.domain:
        domains_to_recompute.add(old_domain)
    if "domain" in data or "status" in data:
        for d in domains_to_recompute:
            _trigger_domain_recompute(db, d)

    return contact


def delete_contact(db: Session, contact_id: int) -> bool:
    """Soft-delete a single contact and cancel its unsent plan recipients."""
    contact = db.query(Contact).get(contact_id)
    if not contact or contact.is_deleted:
        return False
    domain = contact.domain
    contact.is_deleted = True
    contact.deleted_at = datetime.utcnow()
    _cancel_unsent_recipients(db, [contact_id])
    db.commit()
    _trigger_domain_recompute(db, domain)
    return True


def bulk_soft_delete(db: Session, contact_ids: list[int]) -> int:
    """Soft-delete contacts by a list of IDs. Returns count actually deleted."""
    contacts = (
        db.query(Contact)
        .filter(Contact.id.in_(contact_ids), _ACTIVE)
        .all()
    )
    if not contacts:
        return 0

    domains = set()
    deleted_ids = []
    now = datetime.utcnow()
    for c in contacts:
        c.is_deleted = True
        c.deleted_at = now
        domains.add(c.domain)
        deleted_ids.append(c.id)

    cancelled = _cancel_unsent_recipients(db, deleted_ids)

    msg = f"Bulk soft-deleted {len(contacts)} contacts"
    if cancelled:
        msg += f", cancelled {cancelled} unsent recipients"
    db.add(EventLog(
        event_type="delete",
        entity_type="contact",
        entity_id=0,
        message=msg,
    ))
    db.commit()

    for d in domains:
        _trigger_domain_recompute(db, d)

    return len(contacts)


def export_contacts(
    db: Session,
    filters: dict | None = None,
) -> list[dict]:
    """Return a list of dicts suitable for CSV/Excel export."""
    query = db.query(Contact).filter(_ACTIVE)

    if filters:
        if filters.get("status"):
            query = query.filter(Contact.status == filters["status"])
        if filters.get("tag"):
            query = query.filter(Contact.tags.ilike(f"%{filters['tag']}%"))
        if filters.get("search"):
            pattern = f"%{filters['search']}%"
            query = query.filter(
                Contact.email.ilike(pattern) | Contact.domain.ilike(pattern)
            )

    contacts = query.order_by(Contact.created_at.desc()).all()

    rows = []
    for c in contacts:
        submission_page = ""
        submission_email = ""
        other_notes = ""
        if c.notes:
            parts = [p.strip() for p in c.notes.split("|")]
            remaining = []
            for part in parts:
                if part.startswith("投稿页:"):
                    submission_page = part[len("投稿页:"):].strip()
                elif part.startswith("投稿页："):
                    submission_page = part[len("投稿页："):].strip()
                elif part.startswith("投稿邮箱:"):
                    submission_email = part[len("投稿邮箱:"):].strip()
                elif part.startswith("投稿邮箱："):
                    submission_email = part[len("投稿邮箱："):].strip()
                else:
                    remaining.append(part)
            other_notes = " | ".join(remaining)
        rows.append({
            "email": c.email,
            "domain": c.domain,
            "name": c.name or "",
            "position": c.position or "",
            "tags": c.tags or "",
            "status": c.status,
            "submission_page": submission_page,
            "submission_email": submission_email,
            "notes": other_notes,
            "source_url": c.source_url or "",
            "discovery_count": c.discovery_count,
            "last_sent_at": c.last_sent_at.isoformat() if c.last_sent_at else "",
            "last_replied_at": c.last_replied_at.isoformat() if c.last_replied_at else "",
            "created_at": c.created_at.isoformat() if c.created_at else "",
        })
    return rows


def get_contact_stats(db: Session) -> dict:
    """Return counts grouped by status (active contacts only)."""
    rows = (
        db.query(Contact.status, func.count(Contact.id))
        .filter(_ACTIVE)
        .group_by(Contact.status)
        .all()
    )
    stats = {
        "未触达": 0,
        "已发送": 0,
        "已回复": 0,
        "退信": 0,
        "无效": 0,
        "忽略": 0,
        "直投": 0,
    }
    for status, cnt in rows:
        stats[status] = cnt
    stats["total"] = sum(stats.values())
    stats["domain_total"] = (
        db.query(func.count(func.distinct(Contact.domain)))
        .filter(_ACTIVE)
        .scalar()
    ) or 0
    stats["unreached_domain_total"] = (
        db.query(func.count(func.distinct(Contact.domain)))
        .filter(_ACTIVE, Contact.status == "未触达")
        .scalar()
    ) or 0
    stats["sent_email_total"] = (
        stats["已发送"] + stats["已回复"] + stats["退信"]
    )
    stats["sent_domain_total"] = (
        db.query(func.count(func.distinct(Contact.domain)))
        .filter(_ACTIVE, Contact.status.in_(["已发送", "已回复", "退信"]))
        .scalar()
    ) or 0
    stats["replied_domain_total"] = (
        db.query(func.count(func.distinct(Contact.domain)))
        .filter(_ACTIVE, Contact.status == "已回复")
        .scalar()
    ) or 0
    stats["direct_submit_domain_total"] = (
        db.query(func.count(func.distinct(Contact.domain)))
        .filter(_ACTIVE, Contact.status == "直投")
        .scalar()
    ) or 0
    return stats
