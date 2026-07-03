"""Reply workbench service.

Uses existing IMAP sync results (PlanRecipient.status == "replied") and stores
human triage state as lightweight Contact tags, avoiding a schema migration.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime

from sqlalchemy import case, distinct, exists, func, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from core.models import Contact, CooperationRecord, DomainMetric, EventLog, Plan, PlanRecipient, ReplyMessage


REPLY_OUTCOME_TAGS = {
    "valid": "reply_valid",
    "invalid": "reply_invalid",
    "follow_up": "reply_follow_up",
    "pricing": "reply_pricing",
    "rejected": "reply_rejected",
}

REPLY_OUTCOME_LABELS = {
    "valid": "有效回复",
    "invalid": "无效回复",
    "follow_up": "待跟进",
    "pricing": "询价/报价",
    "rejected": "拒绝/不合作",
}


def _split_tags(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _join_tags(tags: list[str]) -> str:
    seen: set[str] = set()
    cleaned: list[str] = []
    for tag in tags:
        key = tag.strip()
        if not key or key.lower() in seen:
            continue
        seen.add(key.lower())
        cleaned.append(key)
    return ", ".join(cleaned)


def _reply_outcome(contact: Contact | None) -> str:
    if not contact:
        return "unknown"
    tags = {tag.lower() for tag in _split_tags(contact.tags)}
    for outcome, tag in REPLY_OUTCOME_TAGS.items():
        if tag.lower() in tags:
            return outcome
    return "unprocessed"


def _reply_outcome_label(outcome: str) -> str:
    if outcome == "unprocessed":
        return "未处理"
    if outcome == "unknown":
        return "未知"
    return REPLY_OUTCOME_LABELS.get(outcome, outcome)


def _cooperation_label(contact: Contact | None) -> str:
    if not contact:
        return "未合作"
    count = contact.cooperation_count or 0
    return f"已合作 {count} 次" if count > 0 else "未合作"


def _base_replied_query(db: Session):
    return (
        db.query(PlanRecipient)
        .join(Contact, Contact.id == PlanRecipient.contact_id)
        .join(Plan, Plan.id == PlanRecipient.plan_id)
        .filter(
            PlanRecipient.status == "replied",
            Contact.is_deleted == False,  # noqa: E712
        )
    )


def _apply_filters(
    query,
    search: str | None,
    outcome: str | None,
    owner_reply: str | None = None,
    cooperation: str | None = None,
    coop_status: str | None = None,
    metric: str | None = None,
    min_dr: int | None = None,
    min_as: int | None = None,
    has_body: str | None = None,
):
    if search:
        pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Contact.email.ilike(pattern),
                Contact.domain.ilike(pattern),
                Contact.name.ilike(pattern),
                Plan.name.ilike(pattern),
            )
        )

    if outcome and outcome != "all":
        if outcome == "unprocessed":
            for tag in REPLY_OUTCOME_TAGS.values():
                query = query.filter(
                    or_(Contact.tags.is_(None), ~Contact.tags.ilike(f"%{tag}%"))
                )
        elif outcome in REPLY_OUTCOME_TAGS:
            query = query.filter(Contact.tags.ilike(f"%{REPLY_OUTCOME_TAGS[outcome]}%"))

    if owner_reply == "replied":
        query = query.filter(func.coalesce(PlanRecipient.owner_reply_count, 0) > 0)
    elif owner_reply == "unreplied":
        query = query.filter(func.coalesce(PlanRecipient.owner_reply_count, 0) == 0)

    if cooperation == "has":
        query = query.filter(func.coalesce(Contact.cooperation_count, 0) > 0)
    elif cooperation == "none":
        query = query.filter(func.coalesce(Contact.cooperation_count, 0) == 0)

    if coop_status in {"live", "pending", "removed", "expired"}:
        query = query.filter(
            exists().where(
                CooperationRecord.contact_id == Contact.id,
                CooperationRecord.status == coop_status,
            )
        )

    metric_exists = exists().where(func.lower(DomainMetric.domain) == func.lower(Contact.domain))
    if metric == "has":
        query = query.filter(metric_exists)
    elif metric == "missing":
        query = query.filter(~metric_exists)

    if min_dr is not None:
        query = query.filter(
            exists().where(
                func.lower(DomainMetric.domain) == func.lower(Contact.domain),
                DomainMetric.ahrefs_dr >= min_dr,
            )
        )
    if min_as is not None:
        query = query.filter(
            exists().where(
                func.lower(DomainMetric.domain) == func.lower(Contact.domain),
                DomainMetric.semrush_as >= min_as,
            )
        )

    # "has body" filter must ignore auto-reply markers — otherwise a
    # recipient whose only saved message is an OOO would falsely match
    # "有正文" even though the human hasn't actually replied yet.
    reply_body_exists = exists().where(
        ReplyMessage.recipient_id == PlanRecipient.id,
        ReplyMessage.body_text.isnot(None),
        ReplyMessage.body_text != "",
        ReplyMessage.is_auto_reply == False,  # noqa: E712
    )
    if has_body == "yes":
        query = query.filter(reply_body_exists)
    elif has_body == "no":
        query = query.filter(~reply_body_exists)

    return query


def _serialize_reply(
    recipient: PlanRecipient,
    *,
    domain_metric: dict | None = None,
    latest_cooperation: dict | None = None,
) -> dict:
    contact = recipient.contact
    plan = recipient.plan
    outcome = _reply_outcome(contact)
    sender_email = recipient.sender_snapshot_email or (plan.sender.email if plan and plan.sender else None)
    sender_auth_method = recipient.sender_snapshot_auth_method or (plan.sender.auth_method if plan and plan.sender else None)
    sender_smtp_host = recipient.sender_snapshot_smtp_host or (plan.sender.smtp_host if plan and plan.sender else None)
    sender_imap_host = recipient.sender_snapshot_imap_host or (plan.sender.imap_host if plan and plan.sender else None)
    # Filter auto-replies (OOO / ticket-acks) out of the workbench preview.
    # They're persisted only as a dedup marker — surfacing them as
    # "latest reply" would show "I'm currently out of the office" instead
    # of the real human follow-up that came in afterwards.
    reply_messages = [
        r for r in (getattr(recipient, "reply_messages", []) or [])
        if not getattr(r, "is_auto_reply", False)
    ]
    latest_reply = (
        sorted(reply_messages, key=lambda r: r.received_at or r.created_at, reverse=True)[0]
        if reply_messages else None
    )
    return {
        "recipient_id": recipient.id,
        "plan_id": plan.id if plan else None,
        "plan_name": plan.name if plan else None,
        "sender_email": sender_email,
        "sender_auth_method": sender_auth_method,
        # smtp/imap host let the UI route the "open mailbox" link correctly
        # for custom-domain Microsoft 365 senders that still use password auth
        # (e.g. user@company.com via smtp.office365.com), where the email
        # domain alone doesn't reveal the provider.
        "sender_smtp_host": sender_smtp_host,
        "sender_imap_host": sender_imap_host,
        "contact_id": contact.id if contact else None,
        "email": contact.email if contact else None,
        "domain": contact.domain if contact else recipient.domain_key,
        "name": contact.name if contact else None,
        "tags": contact.tags if contact else None,
        "notes": contact.notes if contact else None,
        "outcome": outcome,
        "outcome_label": _reply_outcome_label(outcome),
        "cooperation_count": contact.cooperation_count if contact else 0,
        "cooperation_label": _cooperation_label(contact),
        "last_cooperated_at": (
            contact.last_cooperated_at.isoformat()
            if contact and contact.last_cooperated_at else None
        ),
        # Domain metric (DR / AS / etc) — same for every contact on the
        # same domain. NULL `domain_metric` means the user hasn't filled
        # the metrics yet; UI shows an "uninitialized" placeholder.
        "domain_metric": domain_metric,
        # One-line summary of the most recent cooperation (URL, anchor,
        # type, status) — lets the list row show "已合作" + a quick
        # snapshot without expanding the panel. None when no cooperation
        # logged yet.
        "latest_cooperation": latest_cooperation,
        "sent_at": recipient.sent_at.isoformat() if recipient.sent_at else None,
        "replied_at": recipient.replied_at.isoformat() if recipient.replied_at else None,
        "subject": recipient.snapshot_subject,
        "reply_subject": latest_reply.subject if latest_reply else None,
        "reply_snippet": latest_reply.snippet if latest_reply else None,
        "reply_body": latest_reply.body_text if latest_reply else None,
        "reply_from": latest_reply.from_email if latest_reply else None,
        "owner_reply_count": recipient.owner_reply_count or 0,
        "owner_last_replied_at": (
            recipient.owner_last_replied_at.isoformat()
            if recipient.owner_last_replied_at else None
        ),
        "reply_message_count": len(reply_messages),
    }


def _serialize_reply_message(message: ReplyMessage) -> dict:
    return {
        "id": message.id,
        "message_id": message.message_id,
        "from_email": message.from_email,
        "subject": message.subject,
        "snippet": message.snippet,
        "body_text": message.body_text,
        "received_at": message.received_at.isoformat() if message.received_at else None,
        "created_at": message.created_at.isoformat() if message.created_at else None,
    }


def list_reply_messages(
    db: Session,
    recipient_id: int,
    *,
    include_auto: bool = False,
) -> dict:
    """Return all stored inbound reply messages for one workbench recipient."""
    recipient = (
        db.query(PlanRecipient)
        .options(joinedload(PlanRecipient.contact), joinedload(PlanRecipient.plan))
        .get(recipient_id)
    )
    if not recipient or recipient.status != "replied" or not recipient.contact:
        raise ValueError("Reply recipient not found")

    query = db.query(ReplyMessage).filter(ReplyMessage.recipient_id == recipient.id)
    if not include_auto:
        query = query.filter(ReplyMessage.is_auto_reply == False)  # noqa: E712
    messages = (
        query.order_by(
            ReplyMessage.received_at.asc(),
            ReplyMessage.id.asc(),
        )
        .all()
    )
    return {
        "recipient_id": recipient.id,
        "plan_id": recipient.plan_id,
        "plan_name": recipient.plan.name if recipient.plan else None,
        "contact_id": recipient.contact_id,
        "email": recipient.contact.email,
        "domain": recipient.contact.domain,
        "total": len(messages),
        "messages": [_serialize_reply_message(message) for message in messages],
    }


def list_replies(
    db: Session,
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    outcome: str | None = None,
    owner_reply: str | None = None,
    cooperation: str | None = None,
    coop_status: str | None = None,
    metric: str | None = None,
    min_dr: int | None = None,
    min_as: int | None = None,
    has_body: str | None = None,
) -> dict:
    from services.cooperations import serialize_domain_metric

    query = _apply_filters(
        _base_replied_query(db),
        search,
        outcome,
        owner_reply,
        cooperation,
        coop_status,
        metric,
        min_dr,
        min_as,
        has_body,
    )
    total = query.count()
    # Eager-load every relationship _serialize_reply() touches. Without
    # these, each of the 20 page rows triggered 4 lazy SELECTs (contact,
    # plan, plan.sender, reply_messages) — ~80 extra queries per filter
    # switch, which is what made "切换为有效回复" feel frozen.
    items = (
        query.options(
            joinedload(PlanRecipient.contact),
            joinedload(PlanRecipient.plan).joinedload(Plan.sender),
            selectinload(PlanRecipient.reply_messages),
        )
        .order_by(PlanRecipient.replied_at.desc(), PlanRecipient.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    # Bulk-fetch domain metrics + latest cooperation summaries for all
    # contacts on this page in two extra queries, instead of 2N lazy
    # lookups inside _serialize_reply.
    contact_ids = [it.contact_id for it in items if it.contact_id]
    domains = sorted({(it.contact.domain or "").lower()
                      for it in items if it.contact and it.contact.domain})

    metrics_by_domain: dict[str, dict] = {}
    if domains:
        for m in db.query(DomainMetric).filter(DomainMetric.domain.in_(domains)).all():
            metrics_by_domain[m.domain] = serialize_domain_metric(m)

    latest_by_contact: dict[int, dict] = {}
    if contact_ids:
        # Window function would be ideal but SQLite gates that behind a
        # version flag — the per-contact MAX(id) trick works everywhere
        # and avoids touching every CooperationRecord row.
        latest_id_subq = (
            db.query(
                CooperationRecord.contact_id,
                func.max(CooperationRecord.id).label("max_id"),
            )
            .filter(CooperationRecord.contact_id.in_(contact_ids))
            .group_by(CooperationRecord.contact_id)
            .subquery()
        )
        latest_rows = (
            db.query(CooperationRecord)
            .join(latest_id_subq, CooperationRecord.id == latest_id_subq.c.max_id)
            .all()
        )
        for r in latest_rows:
            latest_by_contact[r.contact_id] = {
                "id": r.id,
                "url": r.url,
                "anchor_text": r.anchor_text,
                "cooperation_type": r.cooperation_type,
                "link_type": r.link_type,
                "status": r.status,
                "cooperated_at": r.cooperated_at.isoformat() if r.cooperated_at else None,
            }

    serialized_items = []
    for it in items:
        domain_key = (it.contact.domain or "").lower() if it.contact else ""
        serialized_items.append(_serialize_reply(
            it,
            domain_metric=metrics_by_domain.get(domain_key),
            latest_cooperation=latest_by_contact.get(it.contact_id),
        ))

    return {
        "items": serialized_items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    }


def get_reply_stats(db: Session) -> dict:
    """Stats for the replies workbench header.

    Old version did `_base_replied_query(db).all()` — loading every replied
    row + lazy-loading each contact — and counted in Python. With many
    replies that becomes the dominant cost on every page open and after
    every mark/unmark. This version pushes everything into a single SQL
    aggregate using CASE expressions over Contact.tags, plus one DISTINCT
    count for unique domains.
    """
    valid_tag = REPLY_OUTCOME_TAGS["valid"]
    invalid_tag = REPLY_OUTCOME_TAGS["invalid"]
    follow_up_tag = REPLY_OUTCOME_TAGS["follow_up"]
    pricing_tag = REPLY_OUTCOME_TAGS["pricing"]
    rejected_tag = REPLY_OUTCOME_TAGS["rejected"]

    # SQLite ILIKE is just LIKE under the hood (case-insensitive ASCII).
    # Tag column stores comma-separated lowercase identifiers, so a
    # straight LIKE %tag% is correct here.
    def _has(tag: str):
        return Contact.tags.ilike(f"%{tag}%")

    def _tagged(tag: str):
        return func.coalesce(func.sum(case((_has(tag), 1), else_=0)), 0)

    untagged = (
        Contact.tags.is_(None)
        | (
            ~_has(valid_tag)
            & ~_has(invalid_tag)
            & ~_has(follow_up_tag)
            & ~_has(pricing_tag)
            & ~_has(rejected_tag)
        )
    )

    base = _base_replied_query(db)
    row = (
        base.with_entities(
            func.count(PlanRecipient.id).label("total"),
            _tagged(valid_tag).label("valid"),
            _tagged(invalid_tag).label("invalid"),
            _tagged(follow_up_tag).label("follow_up"),
            _tagged(pricing_tag).label("pricing"),
            _tagged(rejected_tag).label("rejected"),
            func.coalesce(func.sum(case((untagged, 1), else_=0)), 0).label("unprocessed"),
            func.coalesce(
                func.sum(case((PlanRecipient.owner_reply_count > 0, 1), else_=0)), 0
            ).label("owner_replied"),
            func.coalesce(func.sum(PlanRecipient.owner_reply_count), 0).label("owner_reply_total"),
            func.coalesce(
                func.sum(case((Contact.cooperation_count > 0, 1), else_=0)), 0
            ).label("cooperated_contacts"),
            func.coalesce(func.sum(Contact.cooperation_count), 0).label("cooperation_total"),
        ).one()
    )
    domain_total = (
        base.with_entities(func.count(distinct(Contact.domain))).scalar() or 0
    )

    return {
        "total": int(row.total or 0),
        "domain_total": int(domain_total),
        "unprocessed": int(row.unprocessed or 0),
        "valid": int(row.valid or 0),
        "invalid": int(row.invalid or 0),
        "follow_up": int(row.follow_up or 0),
        "pricing": int(row.pricing or 0),
        "rejected": int(row.rejected or 0),
        "owner_replied": int(row.owner_replied or 0),
        "owner_reply_total": int(row.owner_reply_total or 0),
        "cooperated_contacts": int(row.cooperated_contacts or 0),
        "cooperation_total": int(row.cooperation_total or 0),
    }


def mark_reply(
    db: Session,
    recipient_id: int,
    outcome: str,
    notes: str | None = None,
) -> PlanRecipient:
    if outcome not in REPLY_OUTCOME_TAGS:
        raise ValueError(f"Unsupported reply outcome: {outcome}")

    recipient = db.query(PlanRecipient).get(recipient_id)
    if not recipient or recipient.status != "replied" or not recipient.contact:
        raise ValueError("Reply recipient not found")

    contact = recipient.contact
    current_tags = _split_tags(contact.tags)
    current_tags = [
        tag for tag in current_tags
        if tag.lower() not in {v.lower() for v in REPLY_OUTCOME_TAGS.values()}
    ]
    current_tags.append(REPLY_OUTCOME_TAGS[outcome])
    contact.tags = _join_tags(current_tags)
    if notes is not None:
        contact.notes = notes.strip() or None

    db.add(EventLog(
        event_type="reply",
        entity_type="recipient",
        entity_id=recipient.id,
        message=f"Reply marked as {outcome} for {contact.email} ({contact.domain})",
    ))
    db.commit()
    db.refresh(recipient)
    return recipient


def mark_owner_reply(db: Session, recipient_id: int, delta: int = 1) -> PlanRecipient:
    if delta not in (1, -1):
        raise ValueError("Unsupported owner reply delta")

    recipient = db.query(PlanRecipient).get(recipient_id)
    if not recipient or recipient.status != "replied" or not recipient.contact:
        raise ValueError("Reply recipient not found")

    current = recipient.owner_reply_count or 0
    if delta < 0 and current <= 0:
        raise ValueError("No owner reply mark to undo")

    recipient.owner_reply_count = max(0, current + delta)
    if delta > 0:
        recipient.owner_last_replied_at = datetime.utcnow()
    elif recipient.owner_reply_count == 0:
        recipient.owner_last_replied_at = None

    action = "marked" if delta > 0 else "undone"
    db.add(EventLog(
        event_type="reply_owner",
        entity_type="recipient",
        entity_id=recipient.id,
        message=(
            f"Owner reply {action} for {recipient.contact.email} "
            f"({recipient.contact.domain}), count={recipient.owner_reply_count}"
        ),
    ))
    db.commit()
    db.refresh(recipient)
    return recipient


def mark_cooperation(db: Session, recipient_id: int, delta: int = 1) -> PlanRecipient:
    """+1 / -1 cooperation marker.

    Implementation note — what +1/-1 actually does:
      delta=+1  →  Create a placeholder CooperationRecord (status='live',
                   cooperated_at=today, url/anchor empty so the user can
                   edit them in the cooperation panel later). The count
                   on Contact is recomputed by services.cooperations.
      delta=-1  →  Delete the most recent CooperationRecord for the
                   contact. Symmetric undo.

    Keeping this as a separate "quick toggle" entry point alongside the
    full /api/cooperations CRUD lets the user log a cooperation in one
    click and fill the details (URL, anchor, type, link_type) afterwards.
    """
    from datetime import date as _date
    from services.cooperations import (
        create_cooperation,
        delete_cooperation,
        _recompute_contact_cooperation,
    )
    from core.models import CooperationRecord

    if delta not in (1, -1):
        raise ValueError("Unsupported cooperation delta")

    recipient = db.query(PlanRecipient).get(recipient_id)
    if not recipient or recipient.status != "replied" or not recipient.contact:
        raise ValueError("Reply recipient not found")

    contact = recipient.contact

    if delta > 0:
        # Create an empty cooperation record. recompute_contact_cooperation
        # inside create_cooperation will refresh contact.cooperation_count.
        create_cooperation(
            db,
            contact.id,
            {"cooperated_at": _date.today().isoformat()},
            recipient_id=recipient.id,
        )
    else:
        latest = (
            db.query(CooperationRecord)
            .filter(CooperationRecord.contact_id == contact.id)
            .order_by(
                CooperationRecord.cooperated_at.desc().nullslast(),
                CooperationRecord.id.desc(),
            )
            .first()
        )
        if latest is None:
            raise ValueError("No cooperation mark to undo")
        delete_cooperation(db, latest.id)

    db.refresh(recipient)
    return recipient


def export_replies(
    db: Session,
    search: str | None = None,
    outcome: str | None = None,
    domains_only: bool = False,
    owner_reply: str | None = None,
    cooperation: str | None = None,
    coop_status: str | None = None,
    metric: str | None = None,
    min_dr: int | None = None,
    min_as: int | None = None,
    has_body: str | None = None,
) -> str:
    query = _apply_filters(
        _base_replied_query(db),
        search,
        outcome,
        owner_reply,
        cooperation,
        coop_status,
        metric,
        min_dr,
        min_as,
        has_body,
    )
    recipients = query.order_by(PlanRecipient.replied_at.desc(), PlanRecipient.id.desc()).all()

    output = io.StringIO()
    output.write("\ufeff")
    if domains_only:
        writer = csv.writer(output)
        writer.writerow(["domain"])
        seen: set[str] = set()
        for recipient in recipients:
            domain = recipient.contact.domain if recipient.contact else recipient.domain_key
            if domain and domain not in seen:
                writer.writerow([domain])
                seen.add(domain)
    else:
        writer = csv.DictWriter(
            output,
            fieldnames=[
                "domain", "email", "name", "outcome", "plan", "sender",
                "sent_at", "replied_at", "subject", "reply_subject",
                "reply_snippet", "owner_reply_count", "owner_last_replied_at",
                "cooperation_count", "last_cooperated_at",
                "tags", "notes",
            ],
        )
        writer.writeheader()
        for recipient in recipients:
            row = _serialize_reply(recipient)
            writer.writerow({
                "domain": row["domain"],
                "email": row["email"],
                "name": row["name"],
                "outcome": row["outcome_label"],
                "plan": row["plan_name"],
                "sender": row["sender_email"],
                "sent_at": row["sent_at"],
                "replied_at": row["replied_at"],
                "subject": row["subject"],
                "reply_subject": row["reply_subject"],
                "reply_snippet": row["reply_snippet"],
                "owner_reply_count": row["owner_reply_count"],
                "owner_last_replied_at": row["owner_last_replied_at"],
                "cooperation_count": row["cooperation_count"],
                "last_cooperated_at": row["last_cooperated_at"],
                "tags": row["tags"],
                "notes": row["notes"],
            })

    return output.getvalue()
