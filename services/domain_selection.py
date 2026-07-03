"""Domain-level primary contact selection service.

Implements the "one domain, one send slot" strategy:
  1. Rule-based scoring — hard exclusions + weighted scoring from existing fields
  2. AI recommendation — for top-N candidates, asks LLM to rank by outreach fit
  3. Result persistence — writes outreach_* fields on Contact rows

The recompute entry point is ``recompute_domain_contacts(db, domain)``.
"""

import json
import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from core.config import is_ai_configured
from core.ai_client import chat_completion, parse_ai_json
from core.models import (
    AiResearchCache,
    Contact,
    EventLog,
    Plan,
    PlanRecipient,
    SenderAccount,
    Site,
    Template,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

AI_TOP_N = 5  # max candidates sent to AI per domain
AI_TIMEOUT = 30

# Hard-exclude local-part prefixes — these roles are never suitable for outreach
_EXCLUDE_LOCAL_PARTS = {
    "support", "service", "billing", "privacy", "legal",
    "jobs", "careers", "recruitment", "hr", "abuse",
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "postmaster", "mailer-daemon", "webmaster",
}

# High-value local-part keywords (ordered by weight)
_HIGH_VALUE_LOCAL = {
    "editor": 25, "editorial": 25,
    "partnership": 22, "partnerships": 22,
    "advertising": 20, "marketing": 20,
    "contact": 15, "hello": 12, "info": 12,
    "team": 10, "press": 10, "media": 10,
    "content": 8, "outreach": 8, "collab": 8,
}

# High-value page types (source_url / page_type based)
_HIGH_VALUE_PAGE_TYPES = {
    "contact": 20, "about": 15, "about-us": 15,
    "write-for-us": 25, "contribute": 25, "guest-post": 25,
    "advertise": 20, "sponsor": 18, "partnerships": 18,
    "team": 15, "editorial": 15, "authors": 12,
}


# ---------------------------------------------------------------------------
# Rule-based scoring
# ---------------------------------------------------------------------------

def _rule_score(contact: Contact) -> tuple[int, bool]:
    """Compute a rule-based outreach fitness score for a contact.

    Returns (score 0-100, is_excluded).
    Excluded contacts get score=0 and should not be primary.
    """
    local_part_raw = contact.email.split("@")[0].lower()
    local_part = local_part_raw.replace(".", "").replace("-", "").replace("_", "")

    # Hard exclusion. Match exactly on the normalized form (so "no-reply" ==
    # "noreply"), or as a boundary-aware prefix on the raw form (so "support."
    # and "hr-manager" match, but "hristina" and "supportive" do not).
    for prefix in _EXCLUDE_LOCAL_PARTS:
        normalized = prefix.replace("-", "").replace("_", "")
        if local_part == normalized:
            return 0, True
        if local_part_raw.startswith(prefix):
            rest = local_part_raw[len(prefix):]
            if rest and (rest[0] in ".-_" or rest[0].isdigit()):
                return 0, True

    score = 50  # baseline

    # Local-part keyword bonus (same boundary-aware matching as exclusion)
    for keyword, bonus in _HIGH_VALUE_LOCAL.items():
        normalized_kw = keyword.replace("-", "").replace("_", "")
        matched = False
        if local_part == normalized_kw:
            matched = True
        elif local_part_raw.startswith(keyword):
            rest = local_part_raw[len(keyword):]
            if not rest or rest[0] in ".-_" or rest[0].isdigit():
                matched = True
        if matched:
            score += bonus
            break  # take best match only

    # Page type bonus (from source_url or any discovery metadata)
    if hasattr(contact, "source_url") and contact.source_url:
        url_lower = contact.source_url.lower()
        for page_kw, bonus in _HIGH_VALUE_PAGE_TYPES.items():
            if page_kw in url_lower:
                score += bonus
                break

    # Discovery count bonus (found on multiple pages = more prominent)
    if contact.discovery_count and contact.discovery_count > 1:
        score += min(contact.discovery_count * 3, 15)

    # Penalty: free email provider
    email_domain = contact.email.split("@")[1].lower() if "@" in contact.email else ""
    from core.config import FREE_EMAIL_PROVIDERS
    if email_domain in FREE_EMAIL_PROVIDERS:
        score -= 15

    # Penalty: domain mismatch (email domain != target domain)
    if email_domain and contact.domain:
        # NOTE: use removeprefix, NOT lstrip — lstrip strips a *character set*
        # and would mangle "web.example.com" → "b.example.com".
        target = contact.domain.lower().removeprefix("www.")
        if email_domain != target and not email_domain.endswith("." + target):
            # Allow subdomain match (e.g. mail.example.com for example.com)
            if target not in email_domain:
                score -= 10

    # Cap
    return max(0, min(100, score)), False


def _score_to_level(score: int) -> str:
    if score >= 70:
        return "high"
    if score >= 45:
        return "medium"
    return "low"


def _guess_role(local_part: str) -> str:
    """Guess the role from the email local part."""
    lp = local_part.lower()
    role_map = {
        "editor": "editor", "editorial": "editor",
        "marketing": "marketing", "advertising": "advertising",
        "partnership": "partnerships", "partnerships": "partnerships",
        "contact": "general contact", "hello": "general contact",
        "info": "general contact", "team": "team",
        "press": "press/media", "media": "press/media",
        "content": "content", "outreach": "outreach",
    }
    for keyword, role in role_map.items():
        if keyword in lp:
            return role
    return "unknown"


# ---------------------------------------------------------------------------
# AI recommendation
# ---------------------------------------------------------------------------

_AI_SYSTEM_PROMPT = """\
You are a link-building outreach specialist. Given a list of email contacts \
discovered on a target website, rank them by suitability for outreach \
(guest post proposals, link exchange, content collaboration).

Consider:
- Email local part (editor@ > info@ > support@)
- Source page type (contact/about/write-for-us pages are strong signals)
- Page title and summary context
- Whether the email seems like a decision-maker vs. generic inbox

Return ONLY a JSON object with these fields:
{
  "recommended_email": "the best email for outreach",
  "backup_emails": ["2nd best", "3rd best", ...],
  "fit_level": "high|medium|low",
  "role_guess": "editor / marketing manager / general contact / ...",
  "reasoning": "1-2 sentence explanation",
  "confidence": 0.0-1.0,
  "do_not_send": false
}

Set do_not_send=true ONLY if none of the candidates are suitable for \
link-building outreach (e.g., all are support/billing/noreply).\
"""


def _build_ai_context(contacts: list[Contact], domain: str, db: Session) -> str:
    """Build the user prompt with rich context for AI."""
    lines = [f"Target domain: {domain}", ""]

    # Include AI research cache if available
    cache = db.query(AiResearchCache).filter(AiResearchCache.domain == domain).first()
    if cache and cache.site_summary:
        lines.append(f"Site summary: {cache.site_summary}")
        lines.append("")

    lines.append("Contacts found:")
    for i, c in enumerate(contacts, 1):
        parts = [f"{i}. {c.email}"]
        if c.source_url:
            parts.append(f"   Source: {c.source_url}")
        if c.position:
            parts.append(f"   Position: {c.position}")
        if c.name:
            parts.append(f"   Name: {c.name}")
        if c.contact_form_url:
            parts.append(f"   Contact form: {c.contact_form_url}")
        # Include discovery metadata if stored in notes
        if c.discovery_count and c.discovery_count > 1:
            parts.append(f"   Found on {c.discovery_count} pages")
        lines.append("\n".join(parts))

    return "\n".join(lines)


def _ai_recommend(
    contacts: list[Contact],
    domain: str,
    db: Session,
) -> Optional[dict]:
    """Call AI to rank contacts for outreach suitability.

    Returns the parsed AI response dict, or None on failure.
    """
    if not is_ai_configured():
        return None

    if not contacts:
        return None

    user_msg = _build_ai_context(contacts, domain, db)

    try:
        content = chat_completion(
            messages=[{"role": "user", "content": user_msg}],
            system=_AI_SYSTEM_PROMPT,
            max_tokens=1000,
            temperature=0.1,
            timeout=AI_TIMEOUT,
            max_retries=3,
        )
    except Exception as exc:
        logger.warning("AI domain selection failed for %s: %s", domain, exc)
        return None

    try:
        result = parse_ai_json(content)
        if not isinstance(result, dict) or "recommended_email" not in result:
            logger.warning("AI domain selection returned invalid structure for %s", domain)
            return None

        logger.info("AI domain selection for %s: recommended=%s, confidence=%.2f",
                     domain, result.get("recommended_email"), result.get("confidence", 0))
        return result

    except (json.JSONDecodeError, KeyError) as exc:
        logger.warning("AI domain selection parse error for %s: %s", domain, exc)
        return None
    except Exception as exc:
        logger.warning("AI domain selection error for %s: %s", domain, exc)
        return None


# ---------------------------------------------------------------------------
# Core: recompute domain contacts
# ---------------------------------------------------------------------------

def recompute_domain_contacts(db: Session, domain: str) -> dict:
    """Recompute primary/backup contact ranking for a domain.

    Steps:
      1. Load all contacts for this domain
      2. Skip manually locked domains (unless force=True via manual-select API)
      3. Rule-score each contact
      4. If AI is configured and top candidates are close, call AI for final ranking
      5. Persist outreach_* fields; set is_domain_primary / is_domain_backup

    Returns summary dict.
    """
    contacts = (
        db.query(Contact)
        .filter(Contact.domain == domain, Contact.status != "忽略", Contact.is_deleted == False)  # noqa: E712
        .all()
    )

    if not contacts:
        return {"domain": domain, "total": 0, "primary": None}

    # Check for manual lock — if any contact is locked as primary, skip recompute
    locked = [c for c in contacts if c.manual_priority_lock and c.is_domain_primary]
    if locked:
        logger.debug("Domain %s has manual lock on %s, skipping recompute", domain, locked[0].email)
        return {
            "domain": domain,
            "total": len(contacts),
            "primary": locked[0].email,
            "skipped": "manual_lock",
        }

    # Step 1: Rule-based scoring
    scored: list[tuple[Contact, int, bool]] = []
    for c in contacts:
        score, excluded = _rule_score(c)
        scored.append((c, score, excluded))

    # Sort by score descending (excluded contacts go to bottom)
    scored.sort(key=lambda x: (not x[2], x[1]), reverse=True)

    # Step 2: AI recommendation for top-N non-excluded candidates
    non_excluded = [(c, s) for c, s, ex in scored if not ex]
    ai_result = None

    if len(non_excluded) >= 2 and is_ai_configured():
        top_candidates = [c for c, s in non_excluded[:AI_TOP_N]]
        ai_result = _ai_recommend(top_candidates, domain, db)

    # Step 3: Determine final ranking
    if ai_result and not ai_result.get("do_not_send"):
        # AI-driven ranking
        recommended = ai_result.get("recommended_email", "").lower()
        backups = [e.lower() for e in ai_result.get("backup_emails", [])]
        ai_emails_ordered = [recommended] + backups

        # Build final order: AI-recommended first, then rule-scored remainder
        email_to_contact = {c.email.lower(): c for c in contacts}
        ordered = []
        for email in ai_emails_ordered:
            if email in email_to_contact:
                ordered.append(email_to_contact.pop(email))
        # Add remaining by rule score
        remaining_scored = [(c, s) for c, s, ex in scored if c.email.lower() in email_to_contact]
        remaining_scored.sort(key=lambda x: x[1], reverse=True)
        for c, s in remaining_scored:
            ordered.append(c)

        source = "ai"
        ai_reasoning = ai_result.get("reasoning", "")
        ai_role = ai_result.get("role_guess", "")
        ai_confidence = ai_result.get("confidence", 0.0)
        ai_fit_level = ai_result.get("fit_level", "medium")
    else:
        # Pure rule-based ranking
        ordered = [c for c, s, ex in scored]
        source = "rules"
        ai_reasoning = None
        ai_role = None
        ai_confidence = None
        ai_fit_level = None

    # Step 4: Persist results
    primary_email = None
    for rank, contact in enumerate(ordered, 1):
        rule_score_val = next((s for c, s, _ in scored if c.id == contact.id), 50)
        excluded = next((ex for c, _, ex in scored if c.id == contact.id), False)

        contact.outreach_fit_score = rule_score_val
        contact.outreach_rank_in_domain = rank

        if rank == 1 and not excluded:
            contact.is_domain_primary = True
            contact.is_domain_backup = False
            primary_email = contact.email

            if source == "ai":
                contact.outreach_fit_level = ai_fit_level
                contact.outreach_role_guess = ai_role
                contact.outreach_reasoning = ai_reasoning
                contact.outreach_confidence = ai_confidence
            else:
                local = contact.email.split("@")[0]
                contact.outreach_fit_level = _score_to_level(rule_score_val)
                contact.outreach_role_guess = _guess_role(local)
                contact.outreach_reasoning = f"Rule score: {rule_score_val}"
                contact.outreach_confidence = None
        elif not excluded:
            contact.is_domain_primary = False
            contact.is_domain_backup = True
            local = contact.email.split("@")[0]
            contact.outreach_fit_level = _score_to_level(rule_score_val)
            contact.outreach_role_guess = _guess_role(local)
            contact.outreach_reasoning = f"Rule score: {rule_score_val}"
            contact.outreach_confidence = None
        else:
            # Excluded
            contact.is_domain_primary = False
            contact.is_domain_backup = False
            contact.outreach_fit_level = "low"
            contact.outreach_role_guess = "excluded"
            contact.outreach_reasoning = "Excluded by role filter"
            contact.outreach_confidence = None

        contact.selection_source = source

    db.add(EventLog(
        event_type="domain_recompute",
        entity_type="contact",
        message=f"Domain {domain}: recomputed {len(ordered)} contacts, primary={primary_email}, source={source}",
    ))
    db.commit()

    return {
        "domain": domain,
        "total": len(ordered),
        "primary": primary_email,
        "source": source,
    }


# ---------------------------------------------------------------------------
# Manual select
# ---------------------------------------------------------------------------

def manual_select_primary(
    db: Session,
    domain: str,
    primary_contact_id: int,
    lock: bool = True,
) -> dict:
    """Manually designate a contact as the domain primary.

    If lock=True, sets manual_priority_lock so auto-recompute won't override.
    """
    contacts = (
        db.query(Contact)
        .filter(Contact.domain == domain, Contact.is_deleted == False)  # noqa: E712
        .all()
    )
    if not contacts:
        raise ValueError(f"域名 {domain} 没有联系人")

    target = next((c for c in contacts if c.id == primary_contact_id), None)
    if not target:
        raise ValueError(f"联系人 {primary_contact_id} 不属于域名 {domain}")

    # Order backups by fit score (desc, nulls last) so promote_backup_contacts
    # picks the genuinely next-best contact when the manual primary bounces —
    # not whatever order the DB happened to return rows in.
    backups = [c for c in contacts if c.id != primary_contact_id]
    backups.sort(
        key=lambda c: (
            0 if c.outreach_fit_score is None else 1,   # nulls last
            -(c.outreach_fit_score or 0),               # higher score first
            c.id,                                       # stable tiebreak
        )
    )

    target.is_domain_primary = True
    target.is_domain_backup = False
    target.outreach_rank_in_domain = 1
    target.selection_source = "manual"
    target.manual_priority_lock = lock

    for rank, c in enumerate(backups, start=2):
        c.is_domain_primary = False
        c.is_domain_backup = True
        c.outreach_rank_in_domain = rank
        if not c.manual_priority_lock:
            c.selection_source = "manual"

    db.add(EventLog(
        event_type="manual_override",
        entity_type="contact",
        entity_id=primary_contact_id,
        message=f"Manual primary for {domain}: {target.email}, lock={lock}",
    ))
    db.commit()

    return {"domain": domain, "primary": target.email, "locked": lock}


def unlock_domain(db: Session, domain: str) -> dict:
    """Remove manual lock and trigger recompute."""
    contacts = db.query(Contact).filter(Contact.domain == domain, Contact.is_deleted == False).all()  # noqa: E712
    for c in contacts:
        c.manual_priority_lock = False
    db.commit()

    return recompute_domain_contacts(db, domain)


# ---------------------------------------------------------------------------
# Backup auto-promotion (called by scheduler)
# ---------------------------------------------------------------------------

BACKUP_WAIT_DAYS = 7


def promote_backup_for_domain(
    db: Session,
    *,
    domain: str,
    plan_id: int,
    prior_contact_id: int,
    reason: str,
) -> bool:
    """Promote the next backup contact for ``domain`` in ``plan_id``.

    Used by:
      - The 7-day silence cron (``promote_backup_contacts``)
      - Send-time permanent failure (``services/delivery.py``)
      - Hard-bounce sync (``services/sync.py``)

    Idempotent: returns False without changing anything if (a) another
    active recipient already covers this domain, (b) no eligible backup
    contact exists. Commits on success and triggers the appropriate
    follow-up (build outbox for static plans, generate AI draft for AI
    plans). Returns True on a real promotion, False otherwise.
    """
    from services.template import render_template_vars

    plan = db.query(Plan).get(plan_id)
    if not plan:
        return False
    prior_contact = db.query(Contact).get(prior_contact_id)
    if not prior_contact:
        return False

    # Conflict check: don't promote if this domain already has an
    # active recipient anywhere — we'd otherwise create duplicate work
    # and possibly send to two contacts at the same domain. "sending"
    # is the transient state outbox.get_next_sendable() flips to while
    # a row is mid-delivery; missing it here means a hot-swap firing
    # during that window would race past the check and add a duplicate
    # backup recipient.
    active_for_domain = (
        db.query(PlanRecipient)
        .join(Contact, PlanRecipient.contact_id == Contact.id)
        .join(Plan, PlanRecipient.plan_id == Plan.id)
        .filter(
            Contact.domain == domain,
            Plan.status.in_(["运行中", "已暂停", "已完成"]),
            PlanRecipient.status.in_(["pending", "approved", "sending"]),
        )
        .first()
    )
    if active_for_domain:
        return False

    next_backup = (
        db.query(Contact)
        .filter(
            Contact.domain == domain,
            Contact.is_domain_backup == True,
            Contact.is_deleted == False,
            Contact.status == "未触达",
            Contact.outreach_rank_in_domain != None,
        )
        .order_by(Contact.outreach_rank_in_domain)
        .first()
    )
    if not next_backup:
        return False

    # 1) Contact-level flag swap
    prior_contact.is_domain_primary = False
    prior_contact.is_domain_backup = False  # already used / unrecoverable
    next_backup.is_domain_primary = True
    next_backup.is_domain_backup = False
    next_backup.outreach_rank_in_domain = 1

    # 2) Build the replacement PlanRecipient
    template = db.query(Template).get(plan.template_id)
    is_ai = bool(template and template.template_type == "ai_outreach")

    if is_ai:
        new_recipient = PlanRecipient(
            plan_id=plan.id,
            contact_id=next_backup.id,
            status="pending",
            domain_key=domain,
            selection_rank=1,
            selection_mode="backup",
            promoted_from_contact_id=prior_contact.id,
        )
    else:
        site = db.query(Site).get(plan.site_id)
        sender = db.query(SenderAccount).get(plan.sender_id)
        sender_display = ""
        if site and sender:
            sender_display = site.sender_name_override or sender.display_name or sender.email
        base_subject = plan.template_snapshot_subject or (template.subject_template if template else "")
        base_body = plan.template_snapshot_body or (template.body_html if template else "")
        variables = {
            "site_name": site.name if site else "",
            "site_url": site.url if site else "",
            "sender_name": sender_display,
            "contact_email": next_backup.email,
            "contact_name": next_backup.name or "",
            "contact_domain": next_backup.domain,
        }
        rendered_subject, rendered_body = render_template_vars(
            base_subject, base_body, variables
        )
        from services.delivery import apply_signature_to_html, resolve_signature_for_plan
        signature_html = resolve_signature_for_plan(db, plan)
        new_recipient = PlanRecipient(
            plan_id=plan.id,
            contact_id=next_backup.id,
            snapshot_subject=rendered_subject,
            snapshot_body=apply_signature_to_html(rendered_body, signature_html),
            status="approved",
            domain_key=domain,
            selection_rank=1,
            selection_mode="backup",
            promoted_from_contact_id=prior_contact.id,
        )

    db.add(new_recipient)
    plan.total_recipients = (plan.total_recipients or 0) + 1

    # 3) Re-open 已完成 plans so the new recipient is actually sendable.
    #    Sender-conflict gate: only one running plan per sender.
    if plan.status == "已完成":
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
            plan.status = "已暂停"
            plan.last_paused_reason = (
                f"备选晋升需重开，但发件箱已有运行中计划「{conflict.name}」，"
                f"已暂停等待手动恢复"
            )
            db.add(EventLog(
                event_type="plan_reopen",
                entity_type="plan",
                entity_id=plan.id,
                message=f"备选晋升：因发件箱冲突设为已暂停 (冲突计划: {conflict.name})",
            ))
        else:
            plan.status = "运行中"
            db.add(EventLog(
                event_type="plan_reopen",
                entity_type="plan",
                entity_id=plan.id,
                message=f"计划因备选联系人晋升而重新开启 (domain: {domain})",
            ))

    db.add(EventLog(
        event_type="backup_promote",
        entity_type="contact",
        entity_id=next_backup.id,
        message=(
            f"Auto-promoted {next_backup.email} as primary for {domain} "
            f"in plan「{plan.name}」(previous: {prior_contact.email}, reason: {reason})"
        ),
    ))

    # AI plans land the new recipient as status='pending' awaiting human
    # draft approval. The delivery loop's `_check_plan_completion` treats
    # 'pending' as outstanding work, so a still-running plan whose only
    # remaining recipient is a pending-review backup looks "stuck" — the
    # send loop never picks it up, and the plan never auto-completes.
    # Pause the plan with an explicit reason so the user notices and can
    # approve the draft, then manually resume.
    if is_ai and plan.status == "运行中":
        plan.status = "已暂停"
        plan.last_paused_reason = (
            f"备用联系人 {next_backup.email} 草稿待审核 (domain: {domain})"
        )
        db.add(EventLog(
            event_type="plan_pause",
            entity_type="plan",
            entity_id=plan.id,
            message=f"备选晋升：AI 草稿生成后暂停等待人工审核 ({next_backup.email})",
        ))

    db.commit()
    db.refresh(new_recipient)

    # 4) Follow-up: build outbox or trigger AI draft. Failures here are
    #    logged but don't unwind the promotion — the cron's next pass
    #    can pick up unscheduled approved recipients.
    try:
        _post_promote_one(db, plan, new_recipient.id, is_ai)
    except Exception as exc:
        logger.warning(
            "Post-promote follow-up failed for %s in plan %d: %s",
            domain, plan.id, exc,
        )

    logger.info(
        "Auto-promoted %s for %s in plan %d (was: %s, reason: %s)",
        next_backup.email, domain, plan.id, prior_contact.email, reason,
    )
    return True


def promote_backup_contacts(db: Session) -> int:
    """7-day-silence cron: promote backups for domains where the primary
    sent and never replied, and (since the bounced_at filter was removed)
    also where the primary bounced but the event-driven path missed the
    swap for any reason.

    Returns number of promotions made this run.
    """
    cutoff = datetime.utcnow() - timedelta(days=BACKUP_WAIT_DAYS)

    # Two paths into the cron:
    #   silent-sent: status='sent' for ≥ BACKUP_WAIT_DAYS with no reply
    #                — the original "they didn't answer in 7 days, try
    #                  the next contact" semantics.
    #   bounced: status='bounced' regardless of sent_at — if the
    #                event-driven hot-swap (delivery.py / sync.py)
    #                couldn't run for any reason, we don't want to wait
    #                7 more days before recovering. Bounced primaries
    #                are unrecoverable signals, period.
    silent_sent_clause = and_(
        PlanRecipient.status == "sent",
        PlanRecipient.sent_at != None,
        PlanRecipient.sent_at <= cutoff,
        PlanRecipient.replied_at == None,
    )
    bounced_clause = PlanRecipient.status == "bounced"

    sent_recipients = (
        db.query(PlanRecipient, Contact, Plan)
        .join(Contact, PlanRecipient.contact_id == Contact.id)
        .join(Plan, PlanRecipient.plan_id == Plan.id)
        .filter(
            Contact.is_domain_primary == True,
            or_(silent_sent_clause, bounced_clause),
            Plan.status.in_(["运行中", "已暂停", "已完成"]),
        )
        .all()
    )

    seen_domains: set[str] = set()
    promoted = 0
    for recipient, primary_contact, plan in sent_recipients:
        domain = primary_contact.domain
        if domain in seen_domains:
            continue
        seen_domains.add(domain)

        was_bounced = recipient.status == "bounced"
        reason = (
            f"primary bounced (cron backstop), sent {recipient.sent_at}"
            if was_bounced else
            f"sent {recipient.sent_at}, no reply after {BACKUP_WAIT_DAYS}d"
        )
        if promote_backup_for_domain(
            db,
            domain=domain,
            plan_id=plan.id,
            prior_contact_id=primary_contact.id,
            reason=reason,
        ):
            promoted += 1

    return promoted


def _post_promote_one(db: Session, plan: Plan, new_recipient_id: int, is_ai: bool):
    """Follow-up after a single backup promotion.

    AI plans: call generate_draft_for_recipient() directly. We don't go
    through generate_drafts_for_plan() because that requires the plan to
    be in '生成中', but the plan here is '运行中' / '已暂停' / '已完成'.
    Static plans: rebuild the outbox so the new approved recipient gets
    a scheduled_at and the delivery loop picks it up.
    """
    if is_ai:
        try:
            from core.models import AiDraft
            from services.ai_drafts import generate_draft_for_recipient

            has_active = (
                db.query(AiDraft)
                .filter(
                    AiDraft.recipient_id == new_recipient_id,
                    AiDraft.status.in_([
                        "已生成待审核",
                        "已人工修改",
                        "已批准待发送",
                    ]),
                )
                .first()
            )
            if has_active:
                return

            try:
                generate_draft_for_recipient(db, new_recipient_id)
                logger.info(
                    "Generated AI draft for promoted recipient %d in plan %d",
                    new_recipient_id, plan.id,
                )
            except Exception as exc:
                reason_msg = f"AI draft generation failed after backup promotion: {exc}"
                recipient = db.query(PlanRecipient).get(new_recipient_id)
                if recipient:
                    recipient.status = "failed"
                    recipient.error_message = reason_msg
                    recipient.delivery_reason = reason_msg
                    recipient.scheduled_at = None
                    db.add(EventLog(
                        event_type="error",
                        entity_type="recipient",
                        entity_id=new_recipient_id,
                        message=reason_msg,
                    ))
                    db.commit()
                logger.error(
                    "Failed AI draft for promoted recipient %d: %s",
                    new_recipient_id, exc,
                )
        except ImportError:
            logger.warning("Could not import ai_drafts for backup promotion")
        return

    try:
        from services.outbox import build_outbox_for_plan
        build_outbox_for_plan(db, plan.id)
        logger.info("Built outbox for promoted backup in plan %d", plan.id)
    except Exception as exc:
        logger.error(
            "Failed to build outbox for promoted backup in plan %d: %s",
            plan.id, exc,
        )



# ---------------------------------------------------------------------------
# Domain candidates query helpers
# ---------------------------------------------------------------------------

def _classify_domain(contacts: list[Contact]) -> tuple[str, str]:
    """Classify a domain into one of 5 statuses.

    Returns (domain_status, domain_status_reason).

    Order (first match wins):
      1. no_contacts   — no usable contacts at all
      2. ready         — has is_domain_primary AND that contact is 未触达
      3. direct_submit_only — all contacts are "直投"
      4. excluded_only — all contacts excluded by role filter
      5. manual_review — has candidates but no sendable primary
    """
    # Note: in list_domain_candidates this branch is unreachable (domains come
    # from Contact grouping), but kept for direct callers / future reuse.
    if not contacts:
        return "no_contacts", "无联系人"

    primary = next((c for c in contacts if c.is_domain_primary), None)
    if primary and primary.status == "未触达":
        return "ready", "已选主联系人"

    # Check if all contacts are "直投"
    if all(c.status == "直投" for c in contacts):
        return "direct_submit_only", "仅直投"

    # Check if all contacts are excluded by role rules.
    # Use stored outreach_role_guess when available; fall back to _rule_score.
    all_excluded = True
    for c in contacts:
        if c.outreach_role_guess == "excluded":
            continue
        if c.outreach_role_guess is not None:
            # Has been scored and is NOT excluded
            all_excluded = False
            break
        # Not scored yet — run rule check inline
        _, excluded = _rule_score(c)
        if not excluded:
            all_excluded = False
            break

    if all_excluded:
        return "excluded_only", "仅排除型邮箱"

    return "manual_review", "待人工指定"


# Domain statuses that are eligible for plan creation
_PLANNABLE_STATUSES = {"ready"}
_AI_DRAFTABLE_PLAYBOOKS = {"business_collab", "exploratory"}


def _resolve_research_playbook(research: AiResearchCache | None) -> str | None:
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


def _apply_ai_gate(
    domain_status: str,
    domain_status_reason: str,
    research: AiResearchCache | None,
    *,
    ai_only: bool,
) -> tuple[str, str]:
    if not ai_only:
        return domain_status, domain_status_reason

    playbook = _resolve_research_playbook(research)
    if playbook in _AI_DRAFTABLE_PLAYBOOKS:
        return domain_status, domain_status_reason
    if playbook == "direct_submit":
        return "direct_submit_only", "仅直投"
    if playbook == "manual_review":
        return "manual_review", "待人工指定"
    if playbook == "reject":
        return "excluded_only", "AI判定不适合首封邮件"
    return "manual_review", "待补充AI研究"


def _get_planned_domains(
    db: Session,
) -> set[str]:
    rows = (
        db.query(Contact.domain)
        .join(PlanRecipient, PlanRecipient.contact_id == Contact.id)
        .all()
    )
    return {row[0].lower() for row in rows if row[0]}


def list_domain_candidates(
    db: Session,
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    status_filter: str | None = None,
    ai_only: bool = False,
    exclude_planned: bool = True,
) -> dict:
    """Return one row per domain with primary contact info and domain status.

    ``status_filter`` can be ``"ready"`` (default frontend view) or any of the
    5 domain statuses to narrow results.
    """
    # Base: group contacts by domain (exclude soft-deleted and ignored)
    query = (
        db.query(Contact.domain)
        .filter(Contact.status != "忽略", Contact.is_deleted == False)  # noqa: E712
    )
    planned_domains = _get_planned_domains(db) if exclude_planned else set()
    if planned_domains:
        query = query.filter(~Contact.domain.in_(list(planned_domains)))

    if search:
        pattern = f"%{search}%"
        query = query.filter(Contact.domain.ilike(pattern) | Contact.email.ilike(pattern))

    domains_total_q = query.group_by(Contact.domain)

    # We need to classify all domains before pagination when filtering by status,
    # but that would be expensive. Instead, fetch a wider window and filter in Python.
    # For unfiltered queries we paginate directly.
    if status_filter:
        # Fetch all domains, classify, filter, then paginate in Python
        all_domain_rows = domains_total_q.order_by(Contact.domain).all()
        filtered_items = []
        for (domain,) in all_domain_rows:
            contacts = (
                db.query(Contact)
                .filter(Contact.domain == domain, Contact.status != "忽略", Contact.is_deleted == False)  # noqa: E712
                .order_by(Contact.outreach_rank_in_domain.asc().nullslast())
                .all()
            )
            ds, reason = _classify_domain(contacts)
            research = db.query(AiResearchCache).filter(AiResearchCache.domain == domain).first() if ai_only else None
            ds, reason = _apply_ai_gate(ds, reason, research, ai_only=ai_only)
            if ds != status_filter:
                continue
            filtered_items.append(_build_domain_row(domain, contacts, ds, reason))

        total = len(filtered_items)
        start = (page - 1) * per_page
        items = filtered_items[start:start + per_page]
        return {
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": (total + per_page - 1) // per_page if total else 0,
        }

    # No status filter: paginate at DB level (fast path)
    domains_total = domains_total_q.count()
    domain_rows = (
        domains_total_q
        .order_by(Contact.domain)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    result = []
    for (domain,) in domain_rows:
        contacts = (
            db.query(Contact)
            .filter(Contact.domain == domain, Contact.status != "忽略", Contact.is_deleted == False)  # noqa: E712
            .order_by(Contact.outreach_rank_in_domain.asc().nullslast())
            .all()
        )
        ds, reason = _classify_domain(contacts)
        research = db.query(AiResearchCache).filter(AiResearchCache.domain == domain).first() if ai_only else None
        ds, reason = _apply_ai_gate(ds, reason, research, ai_only=ai_only)
        result.append(_build_domain_row(domain, contacts, ds, reason))

    return {
        "items": result,
        "total": domains_total,
        "page": page,
        "per_page": per_page,
        "total_pages": (domains_total + per_page - 1) // per_page if domains_total else 0,
    }


def _build_domain_row(
    domain: str,
    contacts: list[Contact],
    domain_status: str,
    domain_status_reason: str,
) -> dict:
    primary = next((c for c in contacts if c.is_domain_primary), None)
    backup_count = sum(1 for c in contacts if c.is_domain_backup)
    return {
        "domain": domain,
        "total_contacts": len(contacts),
        "domain_status": domain_status,
        "domain_status_reason": domain_status_reason,
        "can_plan_send": domain_status in _PLANNABLE_STATUSES,
        "primary_contact": {
            "id": primary.id,
            "email": primary.email,
            "name": primary.name,
            "fit_level": primary.outreach_fit_level,
            "fit_score": primary.outreach_fit_score,
            "role_guess": primary.outreach_role_guess,
            "reasoning": primary.outreach_reasoning,
            "selection_source": primary.selection_source,
        } if primary else None,
        "backup_count": backup_count,
        "manual_lock": primary.manual_priority_lock if primary else False,
    }


def get_domain_candidates_detail(db: Session, domain: str) -> list[dict]:
    """Return full candidate list for a domain, sorted by rank."""
    contacts = (
        db.query(Contact)
        .filter(Contact.domain == domain, Contact.is_deleted == False)  # noqa: E712
        .order_by(Contact.outreach_rank_in_domain.asc().nullslast())
        .all()
    )
    return [
        {
            "id": c.id,
            "email": c.email,
            "name": c.name,
            "status": c.status,
            "outreach_fit_score": c.outreach_fit_score,
            "outreach_fit_level": c.outreach_fit_level,
            "outreach_role_guess": c.outreach_role_guess,
            "outreach_reasoning": c.outreach_reasoning,
            "outreach_confidence": c.outreach_confidence,
            "outreach_rank_in_domain": c.outreach_rank_in_domain,
            "is_domain_primary": c.is_domain_primary,
            "is_domain_backup": c.is_domain_backup,
            "selection_source": c.selection_source,
            "manual_priority_lock": c.manual_priority_lock,
            "source_url": c.source_url,
            "discovery_count": c.discovery_count,
        }
        for c in contacts
    ]


def validate_plannable_domains(
    db: Session,
    domains: list[str],
    ai_only: bool = False,
    exclude_planned: bool = True,
) -> dict:
    """Validate a set of selected domains against the latest domain status."""
    valid_domains: list[str] = []
    invalid_domains: list[dict] = []
    planned_domains = _get_planned_domains(db) if exclude_planned else set()

    seen = set()
    for raw_domain in domains:
        domain = (raw_domain or "").strip().lower()
        if not domain or domain in seen:
            continue
        seen.add(domain)

        if domain in planned_domains:
            invalid_domains.append({
                "domain": domain,
                "domain_status": "already_planned",
                "domain_status_reason": "已在邮件计划中",
            })
            continue

        contacts = (
            db.query(Contact)
            .filter(
                Contact.domain == domain,
                Contact.status != "忽略",
                Contact.is_deleted == False,  # noqa: E712
            )
            .order_by(Contact.outreach_rank_in_domain.asc().nullslast())
            .all()
        )
        domain_status, domain_status_reason = _classify_domain(contacts)
        research = db.query(AiResearchCache).filter(AiResearchCache.domain == domain).first() if ai_only else None
        domain_status, domain_status_reason = _apply_ai_gate(
            domain_status,
            domain_status_reason,
            research,
            ai_only=ai_only,
        )
        if domain_status in _PLANNABLE_STATUSES:
            valid_domains.append(domain)
            continue

        invalid_domains.append({
            "domain": domain,
            "domain_status": domain_status,
            "domain_status_reason": domain_status_reason,
        })

    return {
        "valid_domains": valid_domains,
        "invalid_domains": invalid_domains,
    }
