"""Plan service - lifecycle management for outreach email plans."""

import logging
from datetime import datetime

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from core.models import (
    Plan, PlanRecipient, Template, Site, SenderAccount,
    Contact, BlocklistEntry, EventLog, AiDraft, AiResearchCache,
)
from services.template import render_template_vars


_AI_DRAFTABLE_PLAYBOOKS = {"business_collab", "exploratory"}


def _resolve_ai_playbook(research: AiResearchCache | None) -> str | None:
    if not research:
        return None
    if research.email_playbook_type:
        return research.email_playbook_type
    if research.accepts_guest_post or research.guest_post_url:
        return "direct_submit"
    if research.has_business_page:
        return "business_collab"
    if research.effective_fitness == "unfit":
        return "reject"
    return "exploratory"


def _validate_ai_contacts(db: Session, contact_ids: list[int], contact_map: dict[int, Contact]) -> None:
    if not contact_ids:
        return

    domains = {contact.domain for contact in contact_map.values() if contact and contact.domain}
    research_rows = (
        db.query(AiResearchCache)
        .filter(AiResearchCache.domain.in_(list(domains)))
        .all()
    )
    research_map = {row.domain: row for row in research_rows}

    invalid: list[str] = []
    for cid in contact_ids:
        contact = contact_map.get(cid)
        if not contact:
            continue
        playbook = _resolve_ai_playbook(research_map.get(contact.domain))
        if playbook not in _AI_DRAFTABLE_PLAYBOOKS:
            invalid.append(f"{contact.email} ({playbook or 'no_research'})")

    if invalid:
        raise ValueError(
            "以下联系人不适合创建 AI 首封询问邮件计划，请改走直投/人工处理或先完成研究："
            + ", ".join(invalid[:10])
        )


def _retire_deleted_recipients(db: Session, plan_id: int) -> int:
    """Mark deleted contacts as failed so they no longer block plan state transitions."""
    rows = (
        db.query(PlanRecipient, Contact)
        .join(Contact, PlanRecipient.contact_id == Contact.id)
        .filter(
            PlanRecipient.plan_id == plan_id,
            Contact.is_deleted == True,  # noqa: E712
            PlanRecipient.status.in_(["pending", "approved"]),
        )
        .all()
    )

    retired = 0
    for recipient, contact in rows:
        recipient.status = "failed"
        recipient.error_message = "Contact deleted"
        recipient.delivery_reason = "Contact deleted"
        recipient.scheduled_at = None
        retired += 1
        db.add(EventLog(
            event_type="recipient_retire",
            entity_type="recipient",
            entity_id=recipient.id,
            message=f"收件人已失效: {contact.email}",
        ))

    if retired:
        db.commit()
    return retired


def _get_planned_contact_and_domain_sets(
    db: Session,
    *,
    exclude_plan_id: int | None = None,
) -> tuple[set[int], set[str]]:
    """Return contacts/domains that have ever been included in any plan."""
    query = (
        db.query(PlanRecipient.contact_id, Contact.domain)
        .join(Contact, PlanRecipient.contact_id == Contact.id)
    )
    if exclude_plan_id:
        query = query.filter(PlanRecipient.plan_id != exclude_plan_id)

    rows = query.all()
    planned_contact_ids = {row[0] for row in rows}
    planned_domains = {row[1].lower() for row in rows if row[1]}
    return planned_contact_ids, planned_domains


def is_ai_plan(db: Session, plan_id: int) -> bool:
    """Check if a plan's template is ai_outreach type."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        return False
    template = db.query(Template).get(plan.template_id)
    return template is not None and template.template_type == "ai_outreach"


def list_plans(
    db: Session,
    status_filter: str | None = None,
    include_archived: bool = False,
    archived_only: bool = False,
) -> list[Plan]:
    """List plans, optionally filtered by status and archive visibility."""
    query = db.query(Plan)
    if archived_only:
        query = query.filter(Plan.is_archived.is_(True))
    elif not include_archived:
        query = query.filter(or_(Plan.is_archived.is_(False), Plan.is_archived.is_(None)))
    if status_filter:
        query = query.filter(Plan.status == status_filter)
    return query.order_by(Plan.created_at.desc()).all()


def archive_plan(db: Session, plan_id: int) -> Plan:
    """Soft-archive a plan without deleting historical delivery/reply data."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if plan.status in ("运行中", "生成中"):
        raise ValueError("运行中或生成中的计划不能归档，请先暂停或停止")
    if plan.is_archived:
        return plan
    plan.is_archived = True
    plan.archived_at = datetime.utcnow()
    plan.updated_at = datetime.utcnow()
    db.add(EventLog(
        event_type="plan_archived",
        entity_type="plan",
        entity_id=plan.id,
        message=f"归档邮件计划「{plan.name}」",
    ))
    db.commit()
    db.refresh(plan)
    return plan


def unarchive_plan(db: Session, plan_id: int) -> Plan:
    """Restore a soft-archived plan to the normal list."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if not plan.is_archived:
        return plan
    plan.is_archived = False
    plan.archived_at = None
    plan.updated_at = datetime.utcnow()
    db.add(EventLog(
        event_type="plan_unarchived",
        entity_type="plan",
        entity_id=plan.id,
        message=f"取消归档邮件计划「{plan.name}」",
    ))
    db.commit()
    db.refresh(plan)
    return plan


def create_plan(
    db: Session,
    name: str,
    site_id: int,
    template_id: int,
    subject_override: str | None,
    body_override: str | None,
    interval_minutes: int,
    daily_limit: int,
    contact_ids: list[int],
    domain_targets: list[str] | None = None,
    fallback_timezone: str = "America/New_York",
) -> Plan:
    """Create a new plan with recipient snapshots.

    Supports two input modes:
      - ``contact_ids``: explicit contact list (domain-deduplicated server-side)
      - ``domain_targets``: list of domains; system picks primary contact per domain

    For static templates:
        - Snapshots template subject/body (uses overrides if provided)
        - Creates PlanRecipient for each contact with rendered variables, status='pending'
    For ai_outreach templates:
        - Leaves plan-level snapshots null
        - Creates PlanRecipient for each contact with null snapshots, status='pending'
    """
    site = db.query(Site).get(site_id)
    if not site:
        raise ValueError("站点不存在")
    if not site.sender_id:
        raise ValueError(f"站点「{site.name}」未绑定发件邮箱")

    template = db.query(Template).get(template_id)
    if not template:
        raise ValueError("模板不存在")

    sender = db.query(SenderAccount).get(site.sender_id)
    if not sender:
        raise ValueError("发件邮箱不存在")

    is_ai = template.template_type == "ai_outreach"

    # --- Resolve domain_targets into contact_ids ---
    if domain_targets:
        domain_contact_ids = []
        rejected = []
        for domain in domain_targets:
            primary = (
                db.query(Contact)
                .filter(
                    Contact.domain == domain,
                    Contact.is_domain_primary == True,
                    Contact.status == "未触达",
                    Contact.is_deleted == False,
                )
                .first()
            )
            if primary:
                domain_contact_ids.append(primary.id)
            else:
                rejected.append(domain)
        if rejected:
            raise ValueError(
                f"以下域名不可投（无可发送的主联系人）：{', '.join(rejected[:10])}"
            )
        # Merge with explicit contact_ids (domain_targets take precedence)
        contact_ids = domain_contact_ids + [
            cid for cid in contact_ids if cid not in domain_contact_ids
        ]

    # --- Domain dedup: ensure at most 1 contact per domain ---
    if contact_ids:
        seen_domains: set[str] = set()
        deduped: list[int] = []
        contacts_for_dedup = db.query(Contact).filter(Contact.id.in_(contact_ids)).all()
        cid_to_contact = {c.id: c for c in contacts_for_dedup}
        for cid in contact_ids:
            c = cid_to_contact.get(cid)
            if not c:
                continue
            d = c.domain.lower()
            if d in seen_domains:
                logger.info("Plan dedup: skipping %s (domain %s already included)", c.email, d)
                continue
            seen_domains.add(d)
            deduped.append(cid)
        contact_ids = deduped

    # For static templates: validate that subject and body are available
    if not is_ai:
        subject = subject_override or template.subject_template
        body = body_override or template.body_html
        if not subject or not subject.strip():
            raise ValueError("静态模板缺少邮件主题，请在模板或计划中提供")
        if not body or not body.strip():
            raise ValueError("静态模板缺少邮件正文，请在模板或计划中提供")

    # For static templates: use override if provided, else template's own subject/body
    if is_ai:
        base_subject = None
        base_body = None
    else:
        base_subject = subject_override if subject_override else template.subject_template
        base_body = body_override if body_override else template.body_html

    # Build contact lookup map (used by busy-check and eligibility filter below)
    contacts = db.query(Contact).filter(Contact.id.in_(contact_ids)).all()
    contact_map = {c.id: c for c in contacts}

    # Re-validate against historical plan usage to avoid re-selecting contacts
    # or domains that already entered an earlier draft/send workflow.
    already_busy_contacts, already_busy_domains = _get_planned_contact_and_domain_sets(db)

    contact_ids = [
        cid for cid in contact_ids
        if cid not in already_busy_contacts
        and (cid not in contact_map or contact_map[cid].domain.lower() not in already_busy_domains)
    ]

    # Server-side eligibility validation: status must be '未触达', not in blocklist
    blocked_values = {
        row[0] for row in db.query(BlocklistEntry.value).all()
    }

    # Filter out ineligible contacts
    contact_ids = [
        cid for cid in contact_ids
        if cid in contact_map
        and contact_map[cid].status == "未触达"
        and contact_map[cid].email not in blocked_values
        and contact_map[cid].domain not in blocked_values
    ]

    if is_ai:
        _validate_ai_contacts(db, contact_ids, contact_map)

    if not contact_ids:
        raise ValueError("没有可用于创建计划的联系人")

    plan = Plan(
        name=name,
        site_id=site_id,
        sender_id=site.sender_id,
        template_id=template_id,
        template_snapshot_subject=base_subject,
        template_snapshot_body=base_body,
        interval_minutes=interval_minutes,
        daily_limit=daily_limit,
        # AI plans still need an explicit draft-generation step after creation.
        # Marking them as "生成中" here creates a fake in-progress state with no
        # background worker, forcing users to cancel before they can generate.
        status="草稿",
        total_recipients=0,
        sent_count=0,
        sent_today=0,
        sent_today_date=None,
        preflight_status="pending",
        fallback_timezone=fallback_timezone,
    )
    db.add(plan)
    db.flush()

    sender_display = site.sender_name_override or sender.display_name or sender.email
    # Signature is baked into snapshot at write time so reviewers see exactly
    # what SMTP sends; resolved once before the loop since it's plan-level.
    signature_html = (
        site.sender_signature_override
        if site and site.sender_signature_override
        else (sender.default_signature if sender else "")
    ) or ""

    for cid in contact_ids:
        contact = contact_map.get(cid)
        if not contact:
            continue

        # Determine selection mode from contact's domain selection state
        sel_mode = "primary" if contact.is_domain_primary else "manual"

        if is_ai:
            # AI plans: leave snapshots null, status='pending' for draft generation later
            recipient = PlanRecipient(
                plan_id=plan.id,
                contact_id=cid,
                snapshot_subject=None,
                snapshot_body=None,
                status="pending",
                domain_key=contact.domain,
                selection_rank=contact.outreach_rank_in_domain or 1,
                selection_mode=sel_mode,
            )
        else:
            # Static plans: render variables into snapshot immediately.
            # Status is 'approved' because snapshots are already filled —
            # no draft review step needed, ready for outbox scheduling.
            variables = {
                "site_name": site.name,
                "site_url": site.url,
                "sender_name": sender_display,
                "contact_email": contact.email,
                "contact_name": contact.name or "",
                "contact_domain": contact.domain,
            }
            rendered_subject, rendered_body = render_template_vars(
                base_subject, base_body, variables
            )
            from services.delivery import apply_signature_to_html
            recipient = PlanRecipient(
                plan_id=plan.id,
                contact_id=cid,
                snapshot_subject=rendered_subject,
                snapshot_body=apply_signature_to_html(rendered_body, signature_html),
                status="approved",
                domain_key=contact.domain,
                selection_rank=contact.outreach_rank_in_domain or 1,
                selection_mode=sel_mode,
            )
        db.add(recipient)

    # Update actual recipient count (some contact_ids may have been invalid)
    plan.total_recipients = len([cid for cid in contact_ids if cid in contact_map])

    db.add(EventLog(
        event_type="create",
        entity_type="plan",
        entity_id=plan.id,
        message=f"创建邮件计划「{name}」, {plan.total_recipients} 个收件人, 模板类型: {template.template_type}",
    ))
    db.commit()
    db.refresh(plan)
    return plan


def pause_plan(db: Session, plan_id: int) -> Plan:
    """Pause a running plan."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if plan.status != "运行中":
        raise ValueError(f"当前状态「{plan.status}」不允许暂停")

    plan.status = "已暂停"
    db.add(EventLog(
        event_type="plan_pause",
        entity_type="plan",
        entity_id=plan.id,
        message=f"暂停邮件计划「{plan.name}」",
    ))
    db.commit()
    db.refresh(plan)
    return plan


def _build_outbox_respacing_stale(db: Session, plan: Plan) -> int:
    """(Re)build the outbox for a plan, re-spacing stale (past-due) schedules.

    A plan that sat paused/stopped long enough that its 'approved' recipients'
    scheduled_at fell into the past would, on (re)start, make the dispatcher
    treat them all as "due now" and fire them back-to-back (throttled only by
    the hourly cap) — the burst cadence that gets senders banned.

    So when ANY past-due approved recipient exists we rebuild the whole
    schedule (rebuild_all=True), which re-spaces every recipient into the
    FUTURE using the active safe send-pace profile (see services/outbox.py).
    When nothing is stale we keep the existing future schedule and only assign
    times to recipients that don't have one yet (rebuild_all=False).

    Hard-fails (rollback + ValueError) on build error so callers never flip a
    plan to 运行中 with a broken/empty schedule.
    """
    from services.outbox import build_outbox_for_plan

    now = datetime.utcnow()
    has_stale = (
        db.query(PlanRecipient)
        .filter(
            PlanRecipient.plan_id == plan.id,
            PlanRecipient.status == "approved",
            PlanRecipient.scheduled_at.isnot(None),
            PlanRecipient.scheduled_at <= now,
        )
        .first()
        is not None
    )
    try:
        scheduled = build_outbox_for_plan(db, plan.id, rebuild_all=has_stale)
    except Exception as exc:
        db.rollback()
        logger.exception("Outbox (re)build failed for plan %d", plan.id)
        raise ValueError(f"排程重建失败：{exc}") from exc

    if has_stale:
        db.add(EventLog(
            event_type="outbox",
            entity_type="plan",
            entity_id=plan.id,
            message=f"检测到过期排程，已按安全节奏重排 {scheduled} 个收件人的发送时间",
        ))
    elif scheduled > 0:
        db.add(EventLog(
            event_type="outbox",
            entity_type="plan",
            entity_id=plan.id,
            message=f"已为 {scheduled} 个收件人安排发送时间",
        ))
    return scheduled


def start_plan(db: Session, plan_id: int) -> Plan:
    """Start a plan after validating sender/site state and recipient readiness."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if plan.is_archived:
        raise ValueError("已归档计划不能启动，请先取消归档")

    ai = is_ai_plan(db, plan_id)

    if ai:
        if plan.status != "待审核":
            raise ValueError(
                f"AI计划当前状态「{plan.status}」不允许启动，需先完成草稿审核（待审核状态）"
            )
        _retire_deleted_recipients(db, plan.id)
        pending_review = (
            db.query(PlanRecipient)
            .join(Contact, PlanRecipient.contact_id == Contact.id)
            .filter(
                PlanRecipient.plan_id == plan.id,
                Contact.is_deleted == False,  # noqa: E712
                PlanRecipient.status == "pending",
            )
            .count()
        )
        if pending_review > 0:
            raise ValueError(f"仍有 {pending_review} 个收件人未审核通过，请先完成所有草稿审核")
        approved_count = (
            db.query(PlanRecipient)
            .join(Contact, PlanRecipient.contact_id == Contact.id)
            .filter(
                PlanRecipient.plan_id == plan.id,
                Contact.is_deleted == False,  # noqa: E712
                PlanRecipient.status == "approved",
            )
            .count()
        )
        if approved_count == 0:
            raise ValueError("没有可发送的已批准收件人，请先生成并批准至少一封邮件")
    else:
        if plan.status not in ("草稿", "已暂停"):
            raise ValueError(f"当前状态「{plan.status}」不允许启动")

    if plan.preflight_status != "passed":
        if plan.preflight_status == "failed":
            raise ValueError("预检未通过，请先解决预检问题后再启动")
        raise ValueError("请先运行预检（preflight）并确认通过后再启动计划")

    sender = db.query(SenderAccount).get(plan.sender_id)
    if not sender or not sender.is_active:
        raise ValueError("发件邮箱未激活或不存在")

    site = db.query(Site).get(plan.site_id)
    if not site or not site.is_active:
        raise ValueError("站点未激活或不存在")

    conflict = (
        db.query(Plan)
        .filter(
            Plan.sender_id == plan.sender_id,
            Plan.status == "运行中",
            Plan.id != plan.id,
        )
        .first()
    )
    if conflict:
        raise ValueError(f"该发件邮箱已有运行中的计划「{conflict.name}」，请先暂停或停止")

    # Build/refresh the schedule. Previously this was skipped entirely for
    # 已暂停 plans, so starting a long-paused plan kept its now-past-due
    # scheduled_at and burst-sent on resume. _build_outbox_respacing_stale
    # re-spaces stale schedules into the future (and is a no-op cost when the
    # schedule is already fresh).
    _build_outbox_respacing_stale(db, plan)

    plan.status = "运行中"
    db.add(EventLog(
        event_type="plan_start",
        entity_type="plan",
        entity_id=plan.id,
        message=f"启动邮件计划「{plan.name}」",
    ))
    db.commit()
    db.refresh(plan)
    return plan


def resume_plan(db: Session, plan_id: int) -> Plan:
    """Resume a paused plan after pruning deleted recipients and conflict checks."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if plan.is_archived:
        raise ValueError("已归档计划不能恢复，请先取消归档")
    if plan.status != "已暂停":
        raise ValueError(f"当前状态「{plan.status}」不允许恢复")

    if is_ai_plan(db, plan_id):
        _retire_deleted_recipients(db, plan.id)
        # Mirror start_plan's pending-recipient gate. Backup hot-swap
        # pauses an AI plan with status='pending' on the new recipient
        # (waiting for the user to approve the freshly generated draft).
        # Without this check, clicking 恢复 flips the plan back to
        # 运行中 with an unapproved pending recipient — outbox can't
        # schedule it (no snapshot), _check_plan_completion treats it
        # as outstanding work, and the plan sits in "运行中 but stuck"
        # forever.
        pending_review = (
            db.query(PlanRecipient)
            .join(Contact, PlanRecipient.contact_id == Contact.id)
            .filter(
                PlanRecipient.plan_id == plan.id,
                Contact.is_deleted == False,  # noqa: E712
                PlanRecipient.status == "pending",
            )
            .count()
        )
        if pending_review > 0:
            raise ValueError(
                f"仍有 {pending_review} 个备用联系人草稿未审核，请先到「AI 草稿」页面审核通过后再恢复"
            )

    sender = db.query(SenderAccount).get(plan.sender_id)
    if not sender or not sender.is_active:
        raise ValueError("发件邮箱未激活或不存在")

    conflict = (
        db.query(Plan)
        .filter(
            Plan.sender_id == plan.sender_id,
            Plan.status == "运行中",
            Plan.id != plan.id,
        )
        .first()
    )
    if conflict:
        raise ValueError(f"该发件邮箱已有运行中的计划「{conflict.name}」，请先暂停或停止")

    # Rebuild outbox: paused time may have expired all scheduled_at values.
    # _build_outbox_respacing_stale re-spaces any past-due 'approved'
    # recipients into the future with the safe send-pace profile, so resuming
    # a long-paused plan can no longer burst-send. Hard-fails on build error
    # so we never resume into "运行中" with a broken/empty schedule.
    _build_outbox_respacing_stale(db, plan)

    plan.status = "运行中"
    db.add(EventLog(
        event_type="plan_start",
        entity_type="plan",
        entity_id=plan.id,
        message=f"恢复邮件计划「{plan.name}」",
    ))
    db.commit()
    db.refresh(plan)
    return plan


def stop_plan(db: Session, plan_id: int) -> Plan:
    """Stop a plan permanently."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if plan.status not in ("运行中", "已暂停", "草稿", "生成中", "待审核"):
        raise ValueError(f"当前状态「{plan.status}」不允许停止")

    plan.status = "已停止"
    db.add(EventLog(
        event_type="plan_stop",
        entity_type="plan",
        entity_id=plan.id,
        message=f"停止邮件计划「{plan.name}」",
    ))
    db.commit()
    db.refresh(plan)
    return plan


def reset_plan_to_draft(db: Session, plan_id: int) -> Plan:
    """Reset a non-running, non-delivered plan back to draft state."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if plan.status in ("运行中", "生成中"):
        raise ValueError("运行中或生成中的计划不能回到草稿，请先暂停或停止")

    delivered_exists = (
        db.query(PlanRecipient.id)
        .filter(
            PlanRecipient.plan_id == plan_id,
            PlanRecipient.status.in_(["sent", "replied", "bounced"]),
        )
        .first()
    )
    if plan.sent_count > 0 or delivered_exists:
        raise ValueError("该计划已有实际发送记录，不能回退到草稿状态")

    # AI vs static plans need different recipient resets:
    #   AI plans     — recipient.status='pending' so the next generation
    #                  cycle picks them up; in-flight/approved AiDrafts get
    #                  discarded so ai_drafts.py's "skip if APPROVED draft
    #                  exists" guard doesn't strand the recipient.
    #   Static plans — recipient.status='approved' (matching create_plan),
    #                  because the rendered snapshot is already on the row
    #                  and outbox.build_outbox_for_plan ONLY schedules
    #                  approved recipients. Resetting to 'pending' would
    #                  leave the plan in a state where 启动 succeeds but
    #                  outbox builds zero schedules — the plan flips to
    #                  运行中 and silently sends nothing.
    is_ai = is_ai_plan(db, plan_id)
    recipients = (
        db.query(PlanRecipient)
        .filter(PlanRecipient.plan_id == plan_id)
        .all()
    )
    recipient_ids = [r.id for r in recipients]
    target_status = "pending" if is_ai else "approved"
    for recipient in recipients:
        recipient.scheduled_at = None
        recipient.next_retry_at = None
        recipient.last_attempt_at = None
        recipient.error_message = None
        recipient.delivery_reason = None
        recipient.failure_category = None
        recipient.smtp_code = None
        recipient.attempt_count = 0
        # The guard above already rejects plans with sent/replied/bounced,
        # so non-terminal statuses (pending/approved/sending/failed) are
        # all safe to overwrite.
        recipient.status = target_status

    # Discard any in-flight or approved AiDrafts so the next generation cycle
    # starts from a clean slate. Sent drafts cannot exist here — the guard
    # at the top of the function refuses to reset plans with any sent
    # recipients, so the only states we'd see are 待生成 / 已生成待审核 /
    # 已人工修改 / 已批准待发送. Only meaningful for AI plans (static plans
    # don't have drafts), but the filter below handles both cases cleanly.
    discarded_drafts = 0
    if recipient_ids:
        discarded_drafts = (
            db.query(AiDraft)
            .filter(
                AiDraft.recipient_id.in_(recipient_ids),
                AiDraft.status != "已发送",
            )
            .update({"status": "已废弃"}, synchronize_session=False)
        )

    plan.status = "草稿"
    plan.preflight_status = "pending"
    plan.last_paused_reason = None
    plan.sent_today = 0
    plan.sent_today_date = None

    msg = f"将计划《{plan.name}》回退到草稿状态"
    if discarded_drafts:
        msg += f"（清理 {discarded_drafts} 个未发送草稿）"
    db.add(EventLog(
        event_type="plan_reset_draft",
        entity_type="plan",
        entity_id=plan.id,
        message=msg,
    ))
    db.commit()
    db.refresh(plan)
    return plan


def switch_plan_sender(db: Session, plan_id: int, sender_id: int) -> Plan:
    """Switch the sender account for a plan without changing existing content."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")
    if plan.status == "运行中":
        raise ValueError("运行中的计划请先暂停，再切换发件邮箱")

    sender = db.query(SenderAccount).get(sender_id)
    if not sender or not sender.is_active:
        raise ValueError("目标发件邮箱未激活或不存在")

    if plan.sender_id == sender_id:
        raise ValueError("该计划已绑定此发件邮箱")

    conflict = (
        db.query(Plan)
        .filter(
            Plan.sender_id == sender_id,
            Plan.status == "运行中",
            Plan.id != plan.id,
        )
        .first()
    )
    if conflict:
        raise ValueError(f"目标发件邮箱当前已有运行中计划「{conflict.name}」")

    old_sender_id = plan.sender_id
    plan.sender_id = sender_id
    plan.updated_at = datetime.utcnow()

    db.add(EventLog(
        event_type="plan_sender_switch",
        entity_type="plan",
        entity_id=plan.id,
        message=f"切换发件邮箱: {old_sender_id} -> {sender_id}",
    ))
    db.commit()

    from services.outbox import build_outbox_for_plan

    build_outbox_for_plan(db, plan.id, rebuild_all=True)
    db.refresh(plan)
    return plan


def get_plan_detail(db: Session, plan_id: int) -> dict | None:
    """Return plan with its recipients list and template type info."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        return None

    template = db.query(Template).get(plan.template_id) if plan.template_id else None

    recipients = (
        db.query(PlanRecipient)
        .filter(PlanRecipient.plan_id == plan_id)
        .order_by(PlanRecipient.id)
        .all()
    )
    return {
        "plan": plan,
        "recipients": recipients,
        "template_type": template.template_type if template else "static",
    }


def get_plan_stats(db: Session, plan_id: int) -> dict:
    """Return counts grouped by recipient status for a given plan."""
    rows = (
        db.query(PlanRecipient.status, func.count(PlanRecipient.id))
        .filter(PlanRecipient.plan_id == plan_id)
        .group_by(PlanRecipient.status)
        .all()
    )
    stats = {"pending": 0, "approved": 0, "sent": 0, "replied": 0, "bounced": 0, "failed": 0}
    for status, cnt in rows:
        stats[status] = cnt
    stats["total"] = sum(stats.values())
    return stats


def get_draft_stats(db: Session, plan_id: int) -> dict:
    """Return counts of AI drafts grouped by status for a given AI plan."""
    rows = (
        db.query(AiDraft.status, func.count(AiDraft.id))
        .join(PlanRecipient, PlanRecipient.id == AiDraft.recipient_id)
        .filter(PlanRecipient.plan_id == plan_id)
        .group_by(AiDraft.status)
        .all()
    )
    stats = {}
    for status, cnt in rows:
        stats[status] = cnt
    stats["total"] = sum(stats.values())
    return stats


def get_eligible_contacts(
    db: Session,
    plan_id_or_none: int | None = None,
    search: str | None = None,
    ai_only: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[Contact], int]:
    """Get contacts eligible for a new plan.

    Eligible means:
    - status = '未触达'
    - not in blocklist (email or domain)
    - has never been included in any prior plan

    Returns ``(rows, total)``. ``total`` is the un-paginated count (for the
    non-AI path, an exact SQL COUNT; for the AI path, the size of the
    Python-filtered set since playbook resolution can't be expressed in
    one SQL clause). When ``limit`` is None the full set is returned;
    callers that want pagination should always pass an explicit limit.
    """
    # Push the busy-contact / busy-domain / blocklist filters into SQL
    # so we don't pull every '未触达' contact into memory just to drop
    # most of them. At ~50k contacts the previous implementation took
    # several seconds per modal open.
    busy_contact_q = db.query(PlanRecipient.contact_id).distinct()
    if plan_id_or_none:
        busy_contact_q = busy_contact_q.filter(
            PlanRecipient.plan_id != plan_id_or_none
        )

    # Busy domains: any domain attached to a contact that has been
    # included in any plan (excluding the current plan if scoped).
    busy_domain_q = (
        db.query(func.lower(Contact.domain).label("d"))
        .join(PlanRecipient, PlanRecipient.contact_id == Contact.id)
    )
    if plan_id_or_none:
        busy_domain_q = busy_domain_q.filter(
            PlanRecipient.plan_id != plan_id_or_none
        )
    busy_domain_q = busy_domain_q.distinct()

    blocklist_q = db.query(BlocklistEntry.value)

    query = (
        db.query(Contact)
        .filter(
            Contact.status == "未触达",
            Contact.is_deleted == False,  # noqa: E712
            ~Contact.id.in_(busy_contact_q),
            ~func.lower(Contact.domain).in_(busy_domain_q),
            ~Contact.email.in_(blocklist_q),
            ~Contact.domain.in_(blocklist_q),
        )
    )

    if search:
        pattern = f"%{search}%"
        query = query.filter(
            Contact.email.ilike(pattern)
            | Contact.domain.ilike(pattern)
            | Contact.name.ilike(pattern)
        )

    base_query = query.order_by(Contact.created_at.desc())

    if not ai_only:
        # Pure SQL path — exact COUNT then LIMIT/OFFSET. This is the case
        # that previously dragged on tens of thousands of rows.
        total = base_query.with_entities(func.count(Contact.id)).order_by(None).scalar() or 0
        page_query = base_query
        if limit is not None:
            page_query = page_query.limit(limit).offset(offset)
        return page_query.all(), int(total)

    # AI path: the playbook resolution combines several columns and a
    # null-cache fallback, so we filter in Python. We still apply the
    # SQL pagination AFTER the Python filter, which means at very large
    # scale this remains expensive — acceptable today because AI plans
    # already operate on a much smaller researched candidate pool, and
    # we keep the option of pushing the AI filter into SQL later.
    eligible = base_query.all()
    if not eligible:
        return [], 0

    domains = {c.domain for c in eligible if c.domain}
    research_rows = (
        db.query(AiResearchCache)
        .filter(AiResearchCache.domain.in_(list(domains)))
        .all()
    )
    research_map = {row.domain: row for row in research_rows}

    filtered = [
        c for c in eligible
        if _resolve_ai_playbook(research_map.get(c.domain)) in _AI_DRAFTABLE_PLAYBOOKS
    ]
    total = len(filtered)
    if limit is None:
        return filtered, total
    return filtered[offset : offset + limit], total
