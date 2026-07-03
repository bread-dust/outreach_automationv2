"""Event logging and dashboard statistics service."""

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import EventLog, Contact, StagedContact, Plan, PlanRecipient


def log_event(
    db: Session,
    event_type: str,
    entity_type: str | None = None,
    entity_id: int | None = None,
    message: str | None = None,
    commit: bool = True,
) -> EventLog:
    """Create an EventLog record.

    When *commit* is True (default) the session is committed immediately.
    Pass ``commit=False`` when the caller manages the transaction boundary
    itself — e.g. inside ``generate_drafts_for_plan`` where multiple
    changes should be committed atomically.
    """
    entry = EventLog(
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        message=message,
    )
    db.add(entry)
    if commit:
        db.commit()
        db.refresh(entry)
    return entry


def get_recent_events(db: Session, limit: int = 50) -> list[EventLog]:
    """Return the most recent events ordered by created_at descending."""
    return (
        db.query(EventLog)
        .order_by(EventLog.created_at.desc())
        .limit(limit)
        .all()
    )


def get_dashboard_stats(db: Session) -> dict:
    """Aggregate dashboard statistics from multiple tables."""
    total_contacts = db.query(func.count(Contact.id)).scalar() or 0
    staged_count = (
        db.query(func.count(StagedContact.id))
        .filter(StagedContact.review_status == "pending")
        .scalar() or 0
    )
    plans_running = (
        db.query(func.count(Plan.id))
        .filter(Plan.status == "运行中")
        .scalar() or 0
    )
    sent_total = (
        db.query(func.count(PlanRecipient.id))
        .filter(PlanRecipient.status == "sent")
        .scalar() or 0
    )
    replied_total = (
        db.query(func.count(PlanRecipient.id))
        .filter(PlanRecipient.status == "replied")
        .scalar() or 0
    )
    sent_success_domain_total = (
        db.query(func.count(func.distinct(Contact.domain)))
        .join(PlanRecipient, PlanRecipient.contact_id == Contact.id)
        .filter(PlanRecipient.status.in_(["sent", "replied"]))
        .scalar() or 0
    )

    return {
        "total_contacts": total_contacts,
        "staged_count": staged_count,
        "plans_running": plans_running,
        "sent_total": sent_total,
        "replied_total": replied_total,
        "sent_success_domain_total": sent_success_domain_total,
    }
