"""IMAP sync service - checks for replies and bounces, called by APScheduler.

Enhanced with DSN structure parsing for hard/soft bounce distinction,
hard bounce → BlocklistEntry suppression, and reply → withdraw from other plans.
"""

import email
import imaplib
import logging
import re
from datetime import datetime, timedelta
from email.header import decode_header
from typing import Iterable

from core.database import SessionLocal
from core.models import (
    Plan, PlanRecipient, Contact, SenderAccount,
    EventLog, BlocklistEntry, ReplyMessage,
)
from services.auto_reply_detection import is_auto_reply as _is_auto_reply_shared
from services.bounce_detection import (
    BOUNCE_BODY_MARKERS,
    BOUNCE_SENDERS,
    BOUNCE_SUBJECTS,
    DSN_PERMANENT_PATTERN,
    DSN_TEMPORARY_PATTERN,
    is_bounce as _is_bounce_shared,
)
from services.microsoft_graph import check_replies_graph
from services.sender import get_password

logger = logging.getLogger(__name__)

# Plans that may have already-sent recipients capable of receiving replies/bounces.
# Crucially this includes 已停止 / 异常 — emails sent before a plan was stopped
# or errored can still get replies and NDRs days/weeks later, and dropping
# those plans here meant their recipients never got reconciled and the
# real reply/bounce signal was silently lost.
ACTIVE_SYNC_PLAN_STATUSES = ["运行中", "已暂停", "已完成", "已停止", "异常"]
SYNC_REPLY_RECIPIENT_STATUSES = ["sent", "replied"]


def run_sync_cycle():
    """Main function called by the scheduler to sync replies and bounces."""
    db = SessionLocal()
    summary = {"plans": 0, "senders": 0, "messages": 0, "replies": 0, "bounces": 0, "corrected": 0}
    try:
        plans = (
            db.query(Plan)
            .filter(Plan.status.in_(ACTIVE_SYNC_PLAN_STATUSES))
            .all()
        )
        summary["plans"] = len(plans)

        if not plans:
            return summary

        recipients = (
            db.query(PlanRecipient)
            .filter(
                PlanRecipient.plan_id.in_([plan.id for plan in plans]),
                PlanRecipient.status.in_(SYNC_REPLY_RECIPIENT_STATUSES),
            )
            .all()
        )
        sender_recipient_groups = _group_recipients_by_sender(db, recipients)
        plan_sender_ids = _get_plan_sender_ids(db, recipients)
        # Only scan inboxes that could plausibly hold replies for the
        # current pending recipients, not every active sender on file.
        # See _get_relevant_senders() for why.
        relevant_senders = _get_relevant_senders(db, recipients, plan_sender_ids)
        by_message_id, by_email = _build_recipient_indexes(recipients)

        summary["senders"] = len(relevant_senders)
        for sender in relevant_senders:
            if not sender or not sender.is_active:
                continue

            try:
                hint_recipients = sender_recipient_groups.get(sender.id, {}).get("recipients", [])
                sender_summary = _sync_sender(
                    db,
                    sender,
                    recipients,
                    hint_recipients,
                    by_message_id,
                    by_email,
                    plan_sender_ids,
                )
                for key in ("messages", "replies", "bounces", "corrected"):
                    summary[key] += sender_summary.get(key, 0)
            except Exception as e:
                # Label the failure by actual transport so Graph/OAuth issues
                # don't get triaged as IMAP/SMTP problems.
                transport = "Graph" if sender.auth_method == "microsoft_graph" else "IMAP"
                logger.error("%s sync error for sender %s: %s", transport, sender.email, e)

    except Exception as e:
        logger.error("Sync cycle error: %s", e)
    finally:
        db.close()
    return summary


def _normalize_sender_email(value: str | None) -> str:
    return (value or "").strip().lower()


def _resolve_recipient_sender(
    recipient: PlanRecipient,
    active_senders_by_email: dict[str, SenderAccount],
    active_senders_by_id: dict[int, SenderAccount],
    plan_sender_ids: dict[int, int],
) -> SenderAccount | None:
    # Priority order is intentional:
    #   1. snapshot_id  — stable FK, survives later edits to email/host
    #   2. snapshot_email — legacy rows pre-snapshot_id, OR snapshot_id
    #                      points to a sender that's been hard-deleted
    #   3. plan.sender_id — recipient never sent yet (no snapshot exists)
    snapshot_id = getattr(recipient, "sender_snapshot_id", None)
    if snapshot_id:
        sender = active_senders_by_id.get(snapshot_id)
        if sender:
            return sender

    snapshot_email = _normalize_sender_email(recipient.sender_snapshot_email)
    if snapshot_email:
        sender = active_senders_by_email.get(snapshot_email)
        if sender:
            return sender

    plan_sender_id = plan_sender_ids.get(recipient.plan_id)
    if plan_sender_id:
        sender = active_senders_by_id.get(plan_sender_id)
        if sender:
            return sender
    return None


def _get_plan_sender_ids(db, recipients: Iterable[PlanRecipient]) -> dict[int, int]:
    recipient_list = list(recipients)
    if not recipient_list:
        return {}
    return {
        plan_id: sender_id
        for plan_id, sender_id in (
            db.query(Plan.id, Plan.sender_id)
            .filter(Plan.id.in_({recipient.plan_id for recipient in recipient_list}))
            .all()
        )
    }


def _get_relevant_senders(
    db, recipients: Iterable[PlanRecipient], plan_sender_ids: dict[int, int]
) -> list[SenderAccount]:
    """Active senders that could plausibly hold replies for these recipients.

    Replaces the previous "scan every active SenderAccount" approach. The
    full scan was added to catch the case where a recipient's plan was
    switched to a different sender after the original send (the reply
    lands on the snapshot sender, not the current plan sender) — but it
    paid for that correction by IMAP-handshaking every active inbox on
    every cycle, regardless of whether they actually hold any pending
    replies. That cost grows linearly with sender count and amplifies
    Gmail/Outlook connection flakiness.

    The snapshot+plan union here covers the same correction case (every
    sender ever recorded for these recipients, plus their current plan
    sender) without touching unrelated mailboxes.
    """
    recipient_list = list(recipients)
    if not recipient_list:
        return []

    snapshot_emails = {
        _normalize_sender_email(r.sender_snapshot_email)
        for r in recipient_list
        if r.sender_snapshot_email
    }
    snapshot_emails.discard("")
    snapshot_ids = {
        r.sender_snapshot_id for r in recipient_list
        if getattr(r, "sender_snapshot_id", None)
    }
    plan_sender_id_set = {sid for sid in plan_sender_ids.values() if sid}
    all_id_set = plan_sender_id_set | snapshot_ids

    if not snapshot_emails and not all_id_set:
        return []

    from sqlalchemy import func, or_
    conditions = []
    if all_id_set:
        conditions.append(SenderAccount.id.in_(all_id_set))
    if snapshot_emails:
        conditions.append(func.lower(SenderAccount.email).in_(snapshot_emails))

    return (
        db.query(SenderAccount)
        .filter(SenderAccount.is_active == True, or_(*conditions))  # noqa: E712
        .all()
    )


def _group_recipients_by_sender(db, recipients: Iterable[PlanRecipient]) -> dict[int, dict]:
    recipient_list = list(recipients)
    if not recipient_list:
        return {}

    active_senders = (
        db.query(SenderAccount)
        .filter(SenderAccount.is_active == True)  # noqa: E712
        .all()
    )
    active_senders_by_email = {_normalize_sender_email(sender.email): sender for sender in active_senders}
    active_senders_by_id = {sender.id: sender for sender in active_senders}
    plan_sender_ids = _get_plan_sender_ids(db, recipient_list)
    groups: dict[int, dict] = {}

    for recipient in recipient_list:
        sender = _resolve_recipient_sender(
            recipient,
            active_senders_by_email,
            active_senders_by_id,
            plan_sender_ids,
        )
        if not sender:
            continue
        bucket = groups.setdefault(sender.id, {"sender": sender, "recipients": []})
        bucket["recipients"].append(recipient)

    return groups


def _recipient_activity_marker(recipient: PlanRecipient) -> datetime | None:
    return recipient.replied_at or recipient.sent_at


def _build_recipient_indexes(
    recipients: Iterable[PlanRecipient],
) -> tuple[dict[str, PlanRecipient], dict[str, list[PlanRecipient]]]:
    by_message_id: dict[str, PlanRecipient] = {}
    by_email: dict[str, list[PlanRecipient]] = {}

    for recipient in recipients:
        if recipient.gmail_message_id:
            by_message_id[recipient.gmail_message_id] = recipient
        contact = recipient.contact
        if contact and contact.email:
            by_email.setdefault(contact.email.lower(), []).append(recipient)

    for candidates in by_email.values():
        candidates.sort(key=lambda item: _recipient_activity_marker(item) or datetime.min, reverse=True)

    return by_message_id, by_email


def _select_recipient_for_sender(
    candidates: list[PlanRecipient],
    sender: SenderAccount,
    plan_sender_ids: dict[int, int],
) -> PlanRecipient | None:
    if not candidates:
        return None

    sender_email = _normalize_sender_email(sender.email)
    preferred = [
        recipient
        for recipient in candidates
        if _normalize_sender_email(recipient.sender_snapshot_email) == sender_email
        or plan_sender_ids.get(recipient.plan_id) == sender.id
    ]
    if preferred:
        return preferred[0]
    return candidates[0]


def _maybe_correct_sender_snapshot(db, recipient: PlanRecipient, sender: SenderAccount) -> bool:
    changed = False
    if recipient.sender_snapshot_id != sender.id:
        recipient.sender_snapshot_id = sender.id
        changed = True
    if recipient.sender_snapshot_email != sender.email:
        recipient.sender_snapshot_email = sender.email
        changed = True
    if recipient.sender_snapshot_auth_method != sender.auth_method:
        recipient.sender_snapshot_auth_method = sender.auth_method
        changed = True
    if recipient.sender_snapshot_smtp_host != sender.smtp_host:
        recipient.sender_snapshot_smtp_host = sender.smtp_host
        changed = True
    if recipient.sender_snapshot_imap_host != sender.imap_host:
        recipient.sender_snapshot_imap_host = sender.imap_host
        changed = True

    if changed:
        db.add(EventLog(
            event_type="sync",
            entity_type="recipient",
            entity_id=recipient.id,
            message=f"校正历史发件箱快照为 {sender.email}",
        ))
    return changed


def _sync_sender(
    db,
    sender: SenderAccount,
    recipients: list[PlanRecipient],
    hint_recipients: list[PlanRecipient],
    by_message_id: dict[str, PlanRecipient],
    by_email: dict[str, list[PlanRecipient]],
    plan_sender_ids: dict[int, int],
):
    """Sync replies/bounces for a single sender across all historical recipients."""
    summary = {"messages": 0, "replies": 0, "bounces": 0, "corrected": 0}
    since_date = datetime.utcnow() - timedelta(days=7)
    since_recipients = hint_recipients or recipients
    for recipient in since_recipients:
        for dt in (recipient.sent_at, recipient.replied_at):
            if dt and dt < since_date:
                since_date = dt

    messages = check_replies(sender, since_date)
    if not messages:
        return summary
    summary["messages"] = len(messages)

    now = datetime.utcnow()
    # Hard-bounce → backup-promotion candidates. Collected during the
    # message loop and run AFTER the loop's batched commit so we don't
    # interleave promote_backup_for_domain's internal commit with the
    # in-flight bounce updates that the loop is still building up.
    pending_hot_swaps: list[tuple[str, int, int, str]] = []  # (domain, plan_id, contact_id, reason)

    for msg_info in messages:
        matched_recipients = []

        in_reply_to = msg_info.get("in_reply_to", "")
        if in_reply_to and in_reply_to in by_message_id:
            matched_recipients = [by_message_id[in_reply_to]]
        else:
            from_email = msg_info.get("from_email", "").lower()
            matched = _select_recipient_for_sender(by_email.get(from_email, []), sender, plan_sender_ids)
            if matched:
                matched_recipients = [matched]

        for recipient in matched_recipients:
            if _maybe_correct_sender_snapshot(db, recipient, sender):
                summary["corrected"] += 1

            if msg_info["is_bounce"]:
                if recipient.status == "sent":
                    is_hard = msg_info.get("bounce_type") == "hard"
                    recipient.status = "bounced"
                    recipient.bounced_at = now
                    recipient.failure_category = "permanent" if is_hard else "temporary"
                    recipient.delivery_reason = msg_info.get("dsn_status", "bounce detected")
                    summary["bounces"] += 1

                    contact = recipient.contact
                    if contact:
                        contact.status = "退信"

                    db.add(EventLog(
                        event_type="sync", entity_type="recipient",
                        entity_id=recipient.id,
                        message=f"检测到{'硬' if is_hard else '软'}退信: {contact.email if contact else 'unknown'}",
                    ))

                    # Hard bounce: blocklist the email + queue a backup
                    # swap. We only swap on hard (permanent) bounces;
                    # soft bounces typically clear up on their own and a
                    # backup burn would be wasteful.
                    if is_hard and contact:
                        _add_hard_bounce_blocklist(db, contact)
                        if contact.is_domain_primary:
                            pending_hot_swaps.append((
                                contact.domain,
                                recipient.plan_id,
                                contact.id,
                                f"hard bounce: {msg_info.get('dsn_status', '')}",
                            ))

            elif msg_info.get("is_auto_reply"):
                # OOO / ticket-ack / autoresponder. The recipient is still
                # reachable, so we keep status="sent" and let any later
                # human reply flow through normally. We persist a
                # ReplyMessage row tagged is_auto_reply=True so the
                # message_id dedup short-circuits subsequent sync cycles
                # (without it, the Graph cursor's 60s overlap and IMAP
                # UID rescans would re-detect the same OOO every cycle
                # and spam EventLog). The workbench filters by
                # PlanRecipient.status == "replied", so these rows on
                # status=="sent" recipients never reach the human queue.
                saved = _save_reply_message(db, recipient, msg_info, now, is_auto_reply=True)
                if saved:
                    contact = recipient.contact
                    db.add(EventLog(
                        event_type="sync", entity_type="recipient",
                        entity_id=recipient.id,
                        message=f"忽略自动回复/OOO: {contact.email if contact else 'unknown'} ({(msg_info.get('subject') or '')[:80]})",
                    ))

            else:
                if recipient.status in {"sent", "replied"}:
                    _save_reply_message(db, recipient, msg_info, now)

                if recipient.status == "sent":
                    recipient.status = "replied"
                    recipient.replied_at = now
                    summary["replies"] += 1
                    contact = recipient.contact
                    if contact:
                        contact.status = "已回复"
                        contact.last_replied_at = now

                    db.add(EventLog(
                        event_type="sync", entity_type="recipient",
                        entity_id=recipient.id,
                        message=f"检测到回复: {contact.email if contact else 'unknown'}",
                    ))

                    # Withdraw contact from other pending plans
                    if contact:
                        _withdraw_from_other_plans(db, contact.id, recipient.plan_id)

    db.commit()

    # After the bounce/reply state changes are durable, walk the queued
    # hot-swap list. Each call promotes the next backup contact for the
    # affected domain (creating a fresh PlanRecipient, re-opening 已完成
    # plans if needed, and rebuilding the outbox / triggering AI draft
    # generation). We dedupe by (domain, plan_id) — a single bounce
    # arriving twice in the same sync cycle should still only swap once.
    if pending_hot_swaps:
        try:
            from services.domain_selection import promote_backup_for_domain
            seen: set[tuple[str, int]] = set()
            for domain, plan_id, contact_id, reason in pending_hot_swaps:
                key = (domain, plan_id)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    promote_backup_for_domain(
                        db,
                        domain=domain,
                        plan_id=plan_id,
                        prior_contact_id=contact_id,
                        reason=reason,
                    )
                except Exception as exc:
                    logger.warning(
                        "Backup promotion failed for %s after hard bounce: %s",
                        domain, exc,
                    )
        except ImportError:
            logger.warning("Could not import domain_selection for hard-bounce hot swap")

    return summary


def _save_reply_message(
    db,
    recipient: PlanRecipient,
    msg_info: dict,
    received_at: datetime,
    *,
    is_auto_reply: bool = False,
) -> bool:
    """Persist reply subject/body so the workbench can be reviewed in-app.

    Returns False when a row with the same message_id is already stored
    (i.e. we've already processed this message in a prior sync cycle).
    Callers in the auto-reply path use this return to skip re-logging
    EventLog for messages we've already acknowledged.
    """
    message_id = (msg_info.get("message_id") or "").strip() or None
    if message_id:
        existing = db.query(ReplyMessage).filter(ReplyMessage.message_id == message_id).first()
        if existing:
            return False

    body_text = _normalize_body_text(msg_info.get("body_text") or "")
    db.add(ReplyMessage(
        recipient_id=recipient.id,
        message_id=message_id,
        from_email=msg_info.get("from_email"),
        subject=msg_info.get("subject"),
        body_text=body_text[:10000],
        snippet=body_text[:500],
        received_at=received_at,
        is_auto_reply=is_auto_reply,
    ))
    return True


def _add_hard_bounce_blocklist(db, contact: Contact):
    """Suppress this email address after a hard bounce.

    We block the address only — the domain may still have other
    legitimate contacts (info@, editor@, role-based aliases) that the
    backup-promotion path will swap to next. Blocking the whole domain
    on a single hard bounce would also strand any reply-workbench follow-
    up the user is in the middle of with the same domain.
    """
    existing_email = (
        db.query(BlocklistEntry)
        .filter(BlocklistEntry.value == contact.email)
        .first()
    )
    if not existing_email:
        db.add(BlocklistEntry(
            value=contact.email,
            reason=f"硬退信自动加入 ({contact.domain})",
            source="hard_bounce",
        ))
        logger.info("Hard bounce: added %s to blocklist", contact.email)


def _withdraw_from_other_plans(db, contact_id: int, current_plan_id: int):
    """Withdraw a contact from other pending plans when they reply.

    Sets status to 'withdrawn' for pending/approved recipients in other plans.
    """
    other_recipients = (
        db.query(PlanRecipient)
        .filter(
            PlanRecipient.contact_id == contact_id,
            PlanRecipient.plan_id != current_plan_id,
            PlanRecipient.status.in_(["pending", "approved"]),
        )
        .all()
    )
    for r in other_recipients:
        r.status = "withdrawn"
        db.add(EventLog(
            event_type="sync", entity_type="recipient",
            entity_id=r.id,
            message=f"联系人已在计划{current_plan_id}中回复，自动撤回",
        ))
    if other_recipients:
        logger.info("Withdrew contact %d from %d other plan recipients", contact_id, len(other_recipients))


def check_replies(
    sender: SenderAccount,
    since_date: datetime,
    force_full_scan: bool = False,
) -> list[dict]:
    """Connect to IMAP and search for replies/bounces incrementally.

    Uses UID-based incremental fetch when possible (skips already-processed
    messages). Falls back to SINCE date search on first run or after restart.

    Returns a list of dicts with keys:
        message_id, from_email, subject, is_bounce, in_reply_to,
        bounce_type ('hard'/'soft'/None), dsn_status
    """
    if sender.auth_method == "microsoft_graph":
        graph_db = SessionLocal()
        try:
            graph_sender = graph_db.query(SenderAccount).get(sender.id)
            if not graph_sender:
                return []
            return check_replies_graph(graph_db, graph_sender, since_date)
        finally:
            graph_db.close()

    password = get_password(sender)
    if not password:
        logger.error("No password for sender %s", sender.email)
        return []

    results = []
    stored_last_uid = int(sender.imap_last_uid or 0)
    last_uid = 0 if force_full_scan else stored_last_uid
    max_uid_seen = last_uid

    try:
        with imaplib.IMAP4_SSL(sender.imap_host, sender.imap_port, timeout=20) as mail:
            mail.login(sender.email, password)
            mail.select("INBOX")

            # Use UID SEARCH for incremental sync when we have a high-water mark
            if last_uid > 0:
                status, data = mail.uid("search", None, f"(UID {last_uid + 1}:*)")
            else:
                since_str = since_date.strftime("%d-%b-%Y")
                status, data = mail.uid("search", None, f'(SINCE "{since_str}")')

            if status != "OK" or not data[0]:
                return []

            uid_list = data[0].split()

            for uid in uid_list:
                try:
                    uid_int = int(uid)
                    # Skip UIDs at or below last processed (IMAP ranges are inclusive)
                    if uid_int <= last_uid:
                        continue

                    status, msg_data = mail.uid("fetch", uid, "(RFC822)")
                    if status != "OK":
                        continue

                    raw = msg_data[0][1]
                    msg = email.message_from_bytes(raw)

                    from_addr = _extract_email(msg.get("From", ""))
                    subject = _decode_header_value(msg.get("Subject", ""))
                    message_id_val = msg.get("Message-ID", "")
                    in_reply_to = msg.get("In-Reply-To", "").strip()

                    is_bounce = _is_bounce(from_addr, subject)
                    bounce_type = None
                    dsn_status = ""

                    if is_bounce:
                        bounce_type, dsn_status = _parse_dsn(msg)

                    body_text = _extract_message_body(msg)
                    if not is_bounce:
                        is_bounce = _is_bounce(from_addr, subject, body_text)
                        if is_bounce:
                            bounce_type, dsn_status = _parse_dsn(msg)

                    # Auto-reply / OOO / ticket-ack detection. Bounces win
                    # the priority race because they need blocklist handling;
                    # auto-replies just need to be kept out of the human
                    # workbench by skipping the status flip.
                    is_auto = (not is_bounce) and _is_auto_reply_shared(
                        from_addr, subject, body_text, msg
                    )

                    results.append({
                        "message_id": message_id_val,
                        "from_email": from_addr,
                        "subject": subject,
                        "is_bounce": is_bounce,
                        "is_auto_reply": is_auto,
                        "in_reply_to": in_reply_to,
                        "bounce_type": bounce_type,
                        "dsn_status": dsn_status,
                        "body_text": body_text,
                    })

                    if uid_int > max_uid_seen:
                        max_uid_seen = uid_int

                except Exception as e:
                    logger.warning("Error parsing IMAP message UID %s: %s", uid, e)
                    continue

    except imaplib.IMAP4.error as e:
        logger.error("IMAP error for %s: %s", sender.email, e)
    except Exception as e:
        logger.error("IMAP connection error for %s: %s", sender.email, e)

    # Update high-water mark — persist to DB so a process restart doesn't
    # fall back to the 7-day SINCE scan on every reboot.
    if max_uid_seen > stored_last_uid:
        uid_db = SessionLocal()
        try:
            uid_db.query(SenderAccount).filter(
                SenderAccount.id == sender.id,
                # Only advance forward — guard against a fetch that overlaps
                # another worker's sync from overwriting a newer cursor.
                (SenderAccount.imap_last_uid < max_uid_seen)
                | (SenderAccount.imap_last_uid.is_(None)),
            ).update(
                {"imap_last_uid": max_uid_seen},
                synchronize_session=False,
            )
            uid_db.commit()
            sender.imap_last_uid = max_uid_seen
        finally:
            uid_db.close()

    return results


def backfill_reply_bodies(db) -> dict:
    """Fetch recent replied messages again and save missing reply bodies."""
    replied_recipients = (
        db.query(PlanRecipient)
        .filter(PlanRecipient.status == "replied")
        .all()
    )
    if not replied_recipients:
        return {"checked": 0, "saved": 0, "senders": 0, "corrected": 0}

    by_sender = _group_recipients_by_sender(db, replied_recipients)
    plan_sender_ids = _get_plan_sender_ids(db, replied_recipients)
    # Same scoping as run_sync_cycle: skip inboxes that don't relate to
    # any of the recipients we're trying to backfill bodies for.
    relevant_senders = _get_relevant_senders(db, replied_recipients, plan_sender_ids)
    by_message_id, by_email = _build_recipient_indexes(replied_recipients)

    checked = 0
    saved = 0
    corrected = 0
    now = datetime.utcnow()

    for sender in relevant_senders:
        recipients = by_sender.get(sender.id, {}).get("recipients", [])
        if not sender or not sender.is_active:
            continue

        since_candidates = [
            dt for r in recipients for dt in (r.sent_at, r.replied_at) if dt is not None
        ]
        since_date = (min(since_candidates) - timedelta(days=1)) if since_candidates else (now - timedelta(days=30))

        messages = check_replies(sender, since_date, force_full_scan=True)
        if not messages:
            continue

        for msg_info in messages:
            if msg_info.get("is_bounce"):
                continue
            is_auto = bool(msg_info.get("is_auto_reply"))
            checked += 1
            matched = None
            in_reply_to = msg_info.get("in_reply_to", "")
            if in_reply_to and in_reply_to in by_message_id:
                matched = by_message_id[in_reply_to]
            else:
                from_email = (msg_info.get("from_email") or "").lower()
                matched = _select_recipient_for_sender(by_email.get(from_email, []), sender, plan_sender_ids)
            if matched:
                if _maybe_correct_sender_snapshot(db, matched, sender):
                    corrected += 1
                # Auto-replies still get persisted (with is_auto_reply=True)
                # so the message_id dedup works for subsequent live syncs,
                # but they don't count toward the "补全正文" saved tally —
                # the user clicked that to recover real reply bodies, not
                # OOO acknowledgements.
                stored = _save_reply_message(
                    db, matched, msg_info, matched.replied_at or now,
                    is_auto_reply=is_auto,
                )
                if stored and not is_auto:
                    saved += 1

    db.commit()
    return {"checked": checked, "saved": saved, "senders": len(relevant_senders), "corrected": corrected}


def _parse_dsn(msg) -> tuple[str, str]:
    """Parse DSN (Delivery Status Notification) from a bounce message.

    Returns: (bounce_type, dsn_status) where bounce_type is 'hard' or 'soft'.
    """
    dsn_status = ""
    bounce_type = "soft"  # default to soft if we can't determine

    # Look for DSN parts (multipart/report with message/delivery-status)
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()

            if content_type == "message/delivery-status":
                # Parse the delivery status fields
                payload = part.get_payload()
                if isinstance(payload, list):
                    for sub in payload:
                        text = str(sub)
                        status_match = re.search(r"Status:\s*(\d\.\d+\.\d+)", text, re.I)
                        if status_match:
                            dsn_status = status_match.group(1)
                            break
                elif isinstance(payload, str):
                    status_match = re.search(r"Status:\s*(\d\.\d+\.\d+)", payload, re.I)
                    if status_match:
                        dsn_status = status_match.group(1)

            elif content_type == "text/plain":
                # Fallback: scan text body for DSN status codes
                text = part.get_payload(decode=True)
                if isinstance(text, bytes):
                    text = text.decode("utf-8", errors="replace")
                if text and not dsn_status:
                    status_match = re.search(r"(\d\.\d+\.\d+)", text)
                    if status_match:
                        dsn_status = status_match.group(1)

    # If no DSN part found, scan the full message body
    if not dsn_status and not msg.is_multipart():
        body = msg.get_payload(decode=True)
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        if body:
            status_match = re.search(r"(\d\.\d+\.\d+)", body)
            if status_match:
                dsn_status = status_match.group(1)

    # Classify based on DSN status
    if dsn_status:
        if DSN_PERMANENT_PATTERN.match(dsn_status):
            bounce_type = "hard"
        elif DSN_TEMPORARY_PATTERN.match(dsn_status):
            bounce_type = "soft"

    # Also check subject for permanent indicators
    if not dsn_status:
        subject = _decode_header_value(msg.get("Subject", "")).lower()
        if any(kw in subject for kw in ["permanent", "user unknown", "does not exist",
                                          "no such user", "invalid address", "rejected"]):
            bounce_type = "hard"

    return bounce_type, dsn_status


def _is_bounce(from_email: str, subject: str, body_text: str = "") -> bool:
    """Check if a message is a bounce based on sender and subject.

    Thin wrapper around services.bounce_detection.is_bounce — the actual
    pattern lists live there so the IMAP path here and the Graph path in
    services/microsoft_graph.py can't drift apart.
    """
    return _is_bounce_shared(from_email, subject, body_text)


def _decode_part_payload(part) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    charset = part.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace")


def _html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    try:
        from html import unescape
        text = unescape(text)
    except Exception:
        pass
    return text


def _normalize_body_text(text: str) -> str:
    lines = []
    for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if stripped.startswith(">"):
            continue
        if lowered.startswith(("on ", "发件人:", "from:", "sent:", "to:", "subject:")):
            continue
        if "wrote:" in lowered or "写道：" in stripped:
            continue
        if lowered.startswith(("--", "best regards", "kind regards")):
            break
        lines.append(stripped)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _extract_message_body(msg) -> str:
    """Extract a readable reply body, preferring text/plain over HTML."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            disposition = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            if content_type == "text/plain":
                plain_parts.append(_decode_part_payload(part))
            elif content_type == "text/html":
                html_parts.append(_html_to_text(_decode_part_payload(part)))
    else:
        content_type = msg.get_content_type()
        raw = _decode_part_payload(msg)
        if content_type == "text/html":
            html_parts.append(_html_to_text(raw))
        else:
            plain_parts.append(raw)

    return _normalize_body_text("\n".join(plain_parts or html_parts))


def _extract_email(from_header: str) -> str:
    """Extract email address from a From header value."""
    if "<" in from_header and ">" in from_header:
        start = from_header.index("<") + 1
        end = from_header.index(">")
        return from_header[start:end].strip()
    return from_header.strip()


def _decode_header_value(value: str) -> str:
    """Decode an email header value that may be encoded."""
    if not value:
        return ""
    decoded_parts = decode_header(value)
    result = []
    for part, charset in decoded_parts:
        if isinstance(part, bytes):
            result.append(part.decode(charset or "utf-8", errors="replace"))
        else:
            result.append(part)
    return "".join(result)
