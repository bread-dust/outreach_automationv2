"""FastAPI router for email plan management."""

import csv
import io

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.database import get_db
from core.models import Plan as PlanModel, PlanRecipient, Contact, AiDraft, Template
from services.plan import (
    list_plans, create_plan, start_plan, pause_plan,
    resume_plan, stop_plan, get_plan_detail, get_eligible_contacts,
    is_ai_plan, get_plan_stats, get_draft_stats, switch_plan_sender, reset_plan_to_draft,
    archive_plan, unarchive_plan,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class PlanCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    site_id: int = Field(..., gt=0)
    template_id: int = Field(..., gt=0)
    subject_override: str | None = Field(None, max_length=500)
    body_override: str | None = Field(None, max_length=200_000)
    interval_minutes: int = Field(5, gt=0, le=1440)
    daily_limit: int = Field(50, gt=0, le=10_000)
    contact_ids: list[int] = Field(default_factory=list, max_length=10_000)
    domain_targets: list[str] = Field(default_factory=list, max_length=10_000)  # alternative: specify domains, system picks primary contacts
    fallback_timezone: str = Field("America/New_York", max_length=64)


class PlanSenderSwitch(BaseModel):
    sender_id: int = Field(..., gt=0)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/")
def api_list_plans(
    status: str | None = None,
    include_archived: bool = False,
    archived_only: bool = False,
    db: Session = Depends(get_db),
):
    plans = list_plans(
        db,
        status_filter=status,
        include_archived=include_archived,
        archived_only=archived_only,
    )
    return [
        {
            "id": p.id,
            "name": p.name,
            "site_id": p.site_id,
            "site_name": p.site.name if p.site else None,
            "sender_id": p.sender_id,
            "sender_email": p.sender.email if p.sender else None,
            "template_id": p.template_id,
            "template_type": p.template.template_type if p.template else "static",
            "template_snapshot_subject": p.template_snapshot_subject,
            "interval_minutes": p.interval_minutes,
            "daily_limit": p.daily_limit,
            "status": p.status,
            "total_recipients": p.total_recipients,
            "sent_count": p.sent_count,
            "sent_today": p.sent_today,
            "preflight_status": p.preflight_status,
            "last_paused_reason": p.last_paused_reason,
            "is_archived": bool(p.is_archived),
            "archived_at": p.archived_at.isoformat() if p.archived_at else None,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        }
        for p in plans
    ]


@router.get("/eligible-contacts")
def api_eligible_contacts(
    search: str = "",
    template_id: int | None = None,
    limit: int = 200,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """Paginated eligible-contacts list for the new-plan modal.

    The previous implementation returned every eligible contact (could be
    tens of thousands), which could freeze the dialog. Default page is
    200 — the UI should show pagination or "refine search" guidance when
    `total > items.length`.
    """
    ai_only = False
    if template_id:
        template = db.query(Template).get(template_id)
        ai_only = bool(template and template.template_type == "ai_outreach")

    # Clamp to defensive bounds — limit=0 or negative falls back to 200,
    # absurd values capped to 1000 so a buggy client can't extract the
    # whole table in one request.
    if limit <= 0:
        limit = 200
    limit = min(limit, 1000)
    if offset < 0:
        offset = 0

    contacts, total = get_eligible_contacts(
        db,
        search=search or None,
        ai_only=ai_only,
        limit=limit,
        offset=offset,
    )
    return {
        "items": [
            {
                "id": c.id,
                "email": c.email,
                "domain": c.domain,
                "name": c.name,
                "status": c.status,
                "is_domain_primary": c.is_domain_primary,
                "outreach_fit_level": c.outreach_fit_level,
                "outreach_rank_in_domain": c.outreach_rank_in_domain,
            }
            for c in contacts
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/")
def api_create_plan(body: PlanCreate, db: Session = Depends(get_db)):
    try:
        plan = create_plan(
            db,
            name=body.name,
            site_id=body.site_id,
            template_id=body.template_id,
            subject_override=body.subject_override,
            body_override=body.body_override,
            interval_minutes=body.interval_minutes,
            daily_limit=body.daily_limit,
            contact_ids=body.contact_ids,
            domain_targets=body.domain_targets,
            fallback_timezone=body.fallback_timezone,
        )
        return {"id": plan.id, "name": plan.name, "message": "创建成功"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{plan_id}")
def api_plan_detail(plan_id: int, db: Session = Depends(get_db)):
    data = get_plan_detail(db, plan_id)
    if not data:
        raise HTTPException(status_code=404, detail="计划不存在")
    plan = data["plan"]
    recipients = data["recipients"]
    template_type = data["template_type"]

    result = {
        "id": plan.id,
        "name": plan.name,
        "site_name": plan.site.name if plan.site else None,
        "sender_id": plan.sender_id,
        "sender_email": plan.sender.email if plan.sender else None,
        "template_id": plan.template_id,
        "template_type": template_type,
        "template_snapshot_subject": plan.template_snapshot_subject,
        "template_snapshot_body": plan.template_snapshot_body,
        "interval_minutes": plan.interval_minutes,
        "daily_limit": plan.daily_limit,
        "status": plan.status,
        "total_recipients": plan.total_recipients,
        "sent_count": plan.sent_count,
        "sent_today": plan.sent_today,
        "preflight_status": plan.preflight_status,
        "last_paused_reason": plan.last_paused_reason,
        "is_archived": bool(plan.is_archived),
        "archived_at": plan.archived_at.isoformat() if plan.archived_at else None,
        "recipients": [
            {
                "id": r.id,
                "contact_email": r.contact.email if r.contact else None,
                "contact_name": r.contact.name if r.contact else None,
                "status": r.status,
                "attempt_count": r.attempt_count,
                "error_message": r.error_message,
                "scheduled_at": r.scheduled_at.isoformat() if r.scheduled_at else None,
                "sent_at": r.sent_at.isoformat() if r.sent_at else None,
                "replied_at": r.replied_at.isoformat() if r.replied_at else None,
                "bounced_at": r.bounced_at.isoformat() if r.bounced_at else None,
                "failure_category": r.failure_category,
                "domain_key": r.domain_key,
                "selection_mode": r.selection_mode,
                "selection_rank": r.selection_rank,
            }
            for r in recipients
        ],
    }

    # For AI plans, include draft stats
    if template_type == "ai_outreach":
        result["draft_stats"] = get_draft_stats(db, plan_id)

    return result


@router.get("/{plan_id}/draft-stats")
def api_draft_stats(plan_id: int, db: Session = Depends(get_db)):
    """Return counts of AI drafts grouped by status for an AI plan."""
    if not is_ai_plan(db, plan_id):
        raise HTTPException(status_code=400, detail="该计划不是AI模板类型")
    stats = get_draft_stats(db, plan_id)
    return stats


@router.post("/{plan_id}/start")
def api_start_plan(plan_id: int, db: Session = Depends(get_db)):
    try:
        start_plan(db, plan_id)
        return {"message": "计划已启动"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/pause")
def api_pause_plan(plan_id: int, db: Session = Depends(get_db)):
    try:
        pause_plan(db, plan_id)
        return {"message": "计划已暂停"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/resume")
def api_resume_plan(plan_id: int, db: Session = Depends(get_db)):
    try:
        resume_plan(db, plan_id)
        return {"message": "计划已恢复"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/stop")
def api_stop_plan(plan_id: int, db: Session = Depends(get_db)):
    try:
        stop_plan(db, plan_id)
        return {"message": "计划已停止"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/reset-draft")
def api_reset_plan_to_draft(plan_id: int, db: Session = Depends(get_db)):
    try:
        reset_plan_to_draft(db, plan_id)
        return {"message": "计划已回到草稿状态"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/archive")
def api_archive_plan(plan_id: int, db: Session = Depends(get_db)):
    try:
        archive_plan(db, plan_id)
        return {"message": "计划已归档"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/unarchive")
def api_unarchive_plan(plan_id: int, db: Session = Depends(get_db)):
    try:
        unarchive_plan(db, plan_id)
        return {"message": "计划已取消归档"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{plan_id}/export")
def api_export_plan(plan_id: int, db: Session = Depends(get_db)):
    """Export all emails for a plan as a CSV file.

    For static plans: exports the rendered snapshot from PlanRecipient.
    For AI plans: exports the latest non-discarded AiDraft per recipient.
    Includes: contact_email, contact_name, domain, subject, body, status.
    """
    plan = db.query(PlanModel).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")

    recipients = (
        db.query(PlanRecipient, Contact)
        .join(Contact, PlanRecipient.contact_id == Contact.id)
        .filter(PlanRecipient.plan_id == plan_id)
        .order_by(PlanRecipient.id)
        .all()
    )

    ai = is_ai_plan(db, plan_id)

    # For AI plans, build a map: recipient_id -> latest non-discarded draft
    draft_map: dict[int, AiDraft] = {}
    if ai:
        drafts = (
            db.query(AiDraft)
            .filter(
                AiDraft.recipient_id.in_([r.id for r, _ in recipients]),
                AiDraft.status != "已废弃",
            )
            .order_by(AiDraft.version.desc())
            .all()
        )
        for d in drafts:
            if d.recipient_id not in draft_map:
                draft_map[d.recipient_id] = d

    output = io.StringIO()
    # Write BOM for Excel compatibility with Chinese characters
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow([
        "收件人邮箱", "收件人姓名", "域名", "邮件主题", "邮件正文(HTML)",
        "收件人状态", "草稿状态", "发送时间",
    ])

    for recipient, contact in recipients:
        if ai:
            # Prefer snapshot (what actually gets sent); fall back to latest draft
            if recipient.snapshot_subject or recipient.snapshot_body:
                subject = recipient.snapshot_subject or ""
                body = recipient.snapshot_body or ""
                draft = draft_map.get(recipient.id)
                draft_status = f"快照({draft.status})" if draft else "已快照"
            else:
                draft = draft_map.get(recipient.id)
                subject = draft.subject if draft else ""
                body = draft.body_html if draft else ""
                draft_status = draft.status if draft else "无草稿"
        else:
            subject = recipient.snapshot_subject or ""
            body = recipient.snapshot_body or ""
            draft_status = "-"

        writer.writerow([
            contact.email,
            contact.name or "",
            contact.domain,
            subject,
            body,
            recipient.status,
            draft_status,
            recipient.sent_at.isoformat() if recipient.sent_at else "",
        ])

    output.seek(0)
    filename = f"plan_{plan_id}_{plan.name}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{plan_id}/delivery-preview")
def api_delivery_preview(plan_id: int, db: Session = Depends(get_db)):
    """Preview the delivery schedule for a plan."""
    from services.outbox import preview_delivery_schedule
    plan = db.query(PlanModel).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")
    return preview_delivery_schedule(db, plan_id)


@router.post("/{plan_id}/rebuild-outbox")
def api_rebuild_outbox(plan_id: int, db: Session = Depends(get_db)):
    """Rebuild the outbox queue (reschedule all approved recipients)."""
    from services.outbox import build_outbox_for_plan
    plan = db.query(PlanModel).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")
    if plan.status not in ("草稿", "已暂停", "待审核"):
        raise HTTPException(status_code=400, detail="只能在草稿/已暂停/待审核状态下重建发送队列")
    try:
        count = build_outbox_for_plan(db, plan_id, rebuild_all=True)
        return {"message": f"已为 {count} 个收件人重新安排发送时间", "scheduled": count}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/switch-sender")
def api_switch_plan_sender(plan_id: int, body: PlanSenderSwitch, db: Session = Depends(get_db)):
    try:
        plan = switch_plan_sender(db, plan_id, body.sender_id)
        return {
            "message": "发件邮箱已切换并重建排程",
            "plan_id": plan.id,
            "sender_id": plan.sender_id,
            "sender_email": plan.sender.email if plan.sender else None,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{plan_id}/preflight")
def api_plan_preflight(plan_id: int, db: Session = Depends(get_db)):
    """Run preflight checks for a plan."""
    from services.preflight import run_preflight
    plan = db.query(PlanModel).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")
    try:
        report = run_preflight(db, plan_id)
        return report
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{plan_id}")
def api_delete_plan(plan_id: int, db: Session = Depends(get_db)):
    from core.models import Plan
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")
    if plan.status in ("运行中", "生成中"):
        raise HTTPException(status_code=400, detail="运行中或生成中的计划不能直接删除，请先暂停或停止")
    db.delete(plan)
    db.commit()
    return {"message": "删除成功"}
