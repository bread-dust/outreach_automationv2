"""Delivery service - sends emails via SMTP, called by APScheduler.

Rewritten to use the outbox queue model. The delivery cycle iterates active
senders, pulls the next due entry from the outbox, sends multipart/alternative
emails, records DeliveryAttempt, classifies errors, handles retry/fail, and
checks the circuit breaker after each send.
"""

import logging
import re
import smtplib
import time
import uuid
from datetime import datetime, date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate

from bs4 import BeautifulSoup

from core.config import SEND_MAX_RETRIES
from core.database import SessionLocal
from core.models import (
    Plan, PlanRecipient, Contact, SenderAccount, EventLog,
    AiDraft, DeliveryAttempt, Site, BlocklistEntry,
)
from services.microsoft_graph import send_mail as graph_send_mail
from services.sender import AUTH_MICROSOFT_GRAPH, get_password
from services.outbox import get_next_sendable, reschedule_retry
from services.circuit_breaker import auto_pause_if_needed


def apply_signature_to_html(body_html: str, signature_html: str | None) -> str:
    """Inject signature_html into body_html before </body> or </html>.

    Used at snapshot-write time (draft approval, static plan creation,
    backup promotion) so the signature is baked into what reviewers see and
    what SMTP sends. Returns body_html unchanged when signature_html is empty.
    """
    if not signature_html or not body_html:
        return body_html or ""
    lower = body_html.lower()
    idx = lower.rfind("</body>")
    if idx == -1:
        idx = lower.rfind("</html>")
    if idx != -1:
        return body_html[:idx] + signature_html + body_html[idx:]
    return body_html + signature_html


def resolve_signature_for_plan(db, plan) -> str:
    """Resolve the active signature for a plan: site override > sender default."""
    if not plan:
        return ""
    site = db.query(Site).get(plan.site_id) if plan.site_id else None
    sender = db.query(SenderAccount).get(plan.sender_id) if plan.sender_id else None
    if site and site.sender_signature_override:
        return site.sender_signature_override
    if sender and sender.default_signature:
        return sender.default_signature
    return ""

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SMTP error classification
# ---------------------------------------------------------------------------

# Permanent failure SMTP codes (5xx) - do not retry
PERMANENT_CODES = {
    "500", "501", "502", "503", "504",
    "550", "551", "552", "553", "554", "555", "556",
}

# Temporary failure SMTP codes (4xx) - can retry
TEMPORARY_CODES = {
    "421", "450", "451", "452",
}


def _classify_smtp_error(exception: Exception, smtp_code: str | None = None) -> tuple[str, str]:
    """Classify an SMTP error into (category, smtp_code).

    Returns: (category, code) where category is 'permanent' or 'temporary'.
    """
    code = smtp_code or ""

    if isinstance(exception, smtplib.SMTPRecipientsRefused):
        # Extract code from the refused dict
        for addr, (c, _msg) in exception.recipients.items():
            code = str(c)
            break
    elif isinstance(exception, smtplib.SMTPResponseException):
        code = str(exception.smtp_code)
    elif isinstance(exception, smtplib.SMTPAuthenticationError):
        return "permanent", "535"

    if code and code[:1] == "5":
        return "permanent", code
    if code and code[:1] == "4":
        return "temporary", code

    # Default: treat unknown errors as temporary (allow retry)
    return "temporary", code or "000"


# RFC 3463 enhanced status codes that unambiguously fault the recipient
# address (mailbox unavailable / no such user / address syntax bad).
# Used to distinguish "the email address is bad" from "our SMTP setup
# is bad" so backup-promotion only burns a contact when it's actually
# the contact that's broken.
_RECIPIENT_INVALID_DSN_PREFIXES = (
    "5.1.1",  # bad destination mailbox address
    "5.1.2",  # bad destination system address
    "5.1.3",  # bad destination mailbox address syntax
    "5.1.6",  # destination mailbox has moved (no forwarding)
    "5.1.10", # recipient address has null MX
    "5.4.1",  # no answer from host (often deliverability dead-end)
    "5.4.4",  # unable to route to destination
)
# 5.7.x is sender-side policy (DKIM/DMARC/SPF/relay denied) even when
# the wire-level SMTP reply is 550. If we see *any* 5.7.x marker in the
# body text, the failure is the sender's fault, not the contact's.
_SENDER_SIDE_DSN_PREFIXES = (
    "5.5.",
    "5.7.",
)
_SENDER_SIDE_KEYWORDS = (
    "authentication required",
    "auth failed",
    "blocked by sender policy",
    "spf",
    "dkim",
    "dmarc",
    "relay denied",
    "relay access denied",
    "relaying denied",
    "not authorized to relay",
    "sender not authorized",
    "sender address rejected",
    "insufficient privilege",
)
_RECIPIENT_INVALID_KEYWORDS = (
    "user unknown",
    "no such user",
    "mailbox unavailable",
    "mailbox not found",
    "no mailbox",
    "address rejected",
    "recipient address rejected",
    "recipient not found",
    "invalid recipient",
    "user not found",
    "does not exist",
)


def _is_recipient_invalid_error(
    exception: Exception | None,
    smtp_code: str,
    error_text: str,
) -> bool:
    """Return True when a permanent failure is unambiguously recipient-side.

    Used to gate backup-contact promotion. We deliberately err on the side
    of False: a sender-side issue (535 auth, Graph 400 config, missing
    password, 5.7.x policy block) flagged True would burn through every
    backup at the same domain without solving anything.

    Detected as recipient-invalid:
      - SMTPRecipientsRefused exception (any code)
      - SMTP code starting with 550 / 551 / 553 — UNLESS body text
        contains a sender-side marker (5.7.x, "auth", "spf", etc.)
      - DSN code 5.1.x / 5.4.1 / 5.4.4 in the error text
      - Plain-language markers ("user unknown", "mailbox unavailable", ...)
    NOT recipient-invalid (intentionally):
      - 535 SMTP auth (sender)
      - Graph 400/401/403 generic (sender config / scope)
      - 5.7.x sender policy / DKIM / DMARC / relay denied
      - 5.5.x protocol / data errors
    """
    text_lower = (error_text or "").lower()

    # Sender-side override wins. A 550 5.7.1 (sender blocked) shows up
    # with code=550 but the 5.7.1 body text marks it as our fault.
    for prefix in _SENDER_SIDE_DSN_PREFIXES:
        if prefix in text_lower:
            return False
    for kw in _SENDER_SIDE_KEYWORDS:
        if kw in text_lower:
            return False

    if isinstance(exception, smtplib.SMTPRecipientsRefused):
        return True

    code = (smtp_code or "").strip()
    if code.startswith(("550", "551", "553")):
        return True

    for prefix in _RECIPIENT_INVALID_DSN_PREFIXES:
        if prefix in text_lower:
            return True
    for kw in _RECIPIENT_INVALID_KEYWORDS:
        if kw in text_lower:
            return True

    return False


# ---------------------------------------------------------------------------
# HTML to plaintext conversion
# ---------------------------------------------------------------------------

def _html_to_plaintext(html: str) -> str:
    """Generate a text/plain version from HTML content.

    Uses BeautifulSoup to strip <style>/<script>/<head> entirely first —
    otherwise their contents (CSS, JS, meta tags) would leak into the
    plaintext part after the tag-stripping regex runs, and recipients
    would see raw CSS above the actual message body.
    """
    # Step 1 — remove non-visible elements completely
    try:
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["style", "script", "head", "meta", "link", "title"]):
            tag.decompose()
        cleaned = str(soup)
    except Exception:
        # Fall back to raw html if parsing fails — still better than crashing
        cleaned = html

    text = cleaned
    # Convert <br> and </p> to newlines
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    text = re.sub(r"</div>", "\n", text, flags=re.I)
    text = re.sub(r"</li>", "\n", text, flags=re.I)
    # Convert links: <a href="url">text</a> → text (url)
    text = re.sub(r'<a\s[^>]*href=["\']([^"\']*)["\'][^>]*>(.*?)</a>',
                  r"\2 (\1)", text, flags=re.I | re.S)
    # Strip remaining tags
    text = re.sub(r"<[^>]+>", "", text)
    # Decode common HTML entities
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&nbsp;", " ").replace("&quot;", '"')
    # Clean up whitespace
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Delivery cycle
# ---------------------------------------------------------------------------

def run_delivery_cycle():
    """Main function called by the scheduler every N minutes.

    Iterates all active senders with running plans, pulls the next due
    outbox entry, sends the email, records the attempt, and checks the
    circuit breaker.
    """
    db = SessionLocal()
    try:
        # Find all active senders that have running plans
        senders = (
            db.query(SenderAccount)
            .filter(SenderAccount.is_active == True)
            .all()
        )

        for sender in senders:
            # Check if this sender has any running plans
            has_running = (
                db.query(Plan)
                .filter(Plan.sender_id == sender.id, Plan.status == "运行中")
                .count()
            )
            if not has_running:
                continue

            try:
                _process_sender(db, sender)
            except Exception as e:
                logger.error("Sender %s delivery error: %s", sender.email, e)

    except Exception as e:
        logger.error("Delivery cycle error: %s", e)
    finally:
        db.close()


def _process_sender(db, sender: SenderAccount):
    """Process sendable entries for a sender.

    Sends multiple emails per cycle up to what the sender profile allows
    within the current scheduler tick window (sender's min_gap_seconds
    controls how many fit in one cycle).
    """
    password = None
    if sender.auth_method != AUTH_MICROSOFT_GRAPH:
        password = get_password(sender)
    if sender.auth_method != AUTH_MICROSOFT_GRAPH and not password:
        logger.error("No password for sender %s", sender.email)
        # Mark all running plans for this sender as abnormal
        for plan in db.query(Plan).filter(Plan.sender_id == sender.id, Plan.status == "运行中").all():
            plan.status = "异常"
            db.add(EventLog(
                event_type="error", entity_type="plan", entity_id=plan.id,
                message=f"发件邮箱 {sender.email} 未找到密码",
            ))
        db.commit()
        return

    # Determine how many emails we can send this cycle.
    # The scheduler runs every ~1 min; we send as many as fit within
    # min_gap_seconds, capped by hourly_limit headroom.
    min_gap = sender.min_gap_seconds or 60
    hourly_limit = sender.hourly_limit or 20

    # Count ALL SMTP attempts in the current hour (not just successes)
    # to protect sender reputation — failed attempts still hit the
    # sending IP's rate with the receiving server.
    now = datetime.utcnow()
    hour_start = now.replace(minute=0, second=0, microsecond=0)
    attempts_this_hour = (
        db.query(DeliveryAttempt)
        .join(PlanRecipient, PlanRecipient.id == DeliveryAttempt.recipient_id)
        .join(Plan, Plan.id == PlanRecipient.plan_id)
        .filter(
            Plan.sender_id == sender.id,
            DeliveryAttempt.attempted_at >= hour_start,
        )
        .count()
    )
    remaining_hourly = max(0, hourly_limit - attempts_this_hour)

    # How many can fit in ~60s (one scheduler tick)?
    # At minimum gap of N seconds, we can fit floor(60/N) sends.
    max_per_tick = max(1, 60 // max(min_gap, 1))
    batch_limit = min(max_per_tick, remaining_hourly)

    if batch_limit <= 0:
        return

    sent_count = 0
    for i in range(batch_limit):
        recipient = get_next_sendable(db, sender.id)
        if not recipient:
            break

        plan = db.query(Plan).get(recipient.plan_id)
        if not plan:
            continue

        # Resolve sender display name
        site = plan.site
        sender_name = (
            site.sender_name_override
            or sender.display_name
            or sender.email
        ) if site else sender.display_name or sender.email

        # Signature is baked into snapshot_body at draft-approval / plan-
        # creation time (see apply_signature_to_html), so the SMTP layer
        # sends snapshot_body verbatim.
        start_ms = time.monotonic()
        result = send_single_email(
            db,
            sender=sender,
            recipient_email=recipient.contact.email,
            subject=recipient.snapshot_subject,
            body_html=recipient.snapshot_body,
            sender_name=sender_name,
            password=password,
        )
        duration_ms = int((time.monotonic() - start_ms) * 1000)

        send_time = datetime.utcnow()
        recipient.attempt_count += 1
        recipient.last_attempt_at = send_time

        # Record DeliveryAttempt
        attempt = DeliveryAttempt(
            recipient_id=recipient.id,
            attempt_number=recipient.attempt_count,
            attempted_at=send_time,
            smtp_code=result.get("smtp_code", ""),
            smtp_response=result.get("error", "") if not result["success"] else "OK",
            category="success" if result["success"] else result.get("failure_category", "temporary"),
            message_id=result.get("message_id", ""),
            duration_ms=duration_ms,
        )
        db.add(attempt)

        if result["success"]:
            recipient.status = "sent"
            recipient.sent_at = send_time
            recipient.gmail_message_id = result.get("message_id")
            # Freeze sender identity at send time so later plan/site/sender
            # edits do not rewrite historical "who sent this" views.
            # `sender_snapshot_id` is the stable anchor — email/host can be
            # edited on the SenderAccount row later, but the FK survives.
            recipient.sender_snapshot_id = sender.id
            recipient.sender_snapshot_email = sender.email
            recipient.sender_snapshot_auth_method = sender.auth_method
            recipient.sender_snapshot_smtp_host = sender.smtp_host
            recipient.sender_snapshot_imap_host = sender.imap_host

            today_str = date.today().isoformat()
            if plan.sent_today_date != today_str:
                plan.sent_today = 0
                plan.sent_today_date = today_str
            plan.sent_count += 1
            plan.sent_today += 1

            contact = recipient.contact
            if contact:
                contact.status = "已发送"
                contact.last_sent_at = send_time

            approved_draft = (
                db.query(AiDraft)
                .filter(
                    AiDraft.recipient_id == recipient.id,
                    AiDraft.status == "已批准待发送",
                )
                .first()
            )
            if approved_draft:
                approved_draft.status = "已发送"

            db.add(EventLog(
                event_type="send", entity_type="recipient", entity_id=recipient.id,
                message=f"已发送至 {contact.email if contact else 'unknown'}",
            ))
            sent_count += 1
        else:
            error_msg = result.get("error", "未知错误")
            category = result.get("failure_category", "temporary")
            smtp_code = result.get("smtp_code", "")

            recipient.error_message = error_msg
            recipient.smtp_code = smtp_code
            recipient.failure_category = category
            recipient.delivery_reason = error_msg

            if category == "permanent" or recipient.attempt_count >= SEND_MAX_RETRIES:
                recipient.status = "failed"
                db.add(EventLog(
                    event_type="error", entity_type="recipient", entity_id=recipient.id,
                    message=f"发送{'永久' if category == 'permanent' else ''}失败 (尝试{recipient.attempt_count}次): {error_msg}",
                ))
                # Decide whether the failure is the *recipient address*
                # being bad (550 5.1.x, SMTPRecipientsRefused) vs a
                # *sender-side* permanent (535 auth, Graph 400 config,
                # missing password). Only the former should burn a
                # backup contact at this domain — sender-side issues
                # would chain-fail every contact identically.
                recipient_invalid = (
                    category == "permanent"
                    and _is_recipient_invalid_error(None, smtp_code, error_msg)
                )
                if recipient_invalid:
                    contact = recipient.contact
                    if contact:
                        # Mirror the sync-side hard-bounce treatment:
                        # mark the contact as 退信 and add the email
                        # to the blocklist so domain re-ranking won't
                        # surface it again.
                        contact.status = "退信"
                        existing_block = (
                            db.query(BlocklistEntry)
                            .filter(BlocklistEntry.value == contact.email)
                            .first()
                        )
                        if not existing_block:
                            db.add(BlocklistEntry(
                                value=contact.email,
                                reason=f"发送时收件人地址无效: {smtp_code} ({contact.domain})",
                                source="send_invalid_recipient",
                            ))

                        if contact.is_domain_primary:
                            try:
                                from services.domain_selection import promote_backup_for_domain
                                # Commit current state before promote
                                # (the helper does its own commit).
                                db.commit()
                                promoted = promote_backup_for_domain(
                                    db,
                                    domain=contact.domain,
                                    plan_id=recipient.plan_id,
                                    prior_contact_id=contact.id,
                                    reason=f"send-time invalid recipient: {smtp_code} {error_msg[:80]}",
                                )
                                if promoted:
                                    logger.info(
                                        "Hot-swap: promoted backup for %s after invalid recipient",
                                        contact.domain,
                                    )
                            except Exception as exc:
                                logger.warning(
                                    "Backup promotion failed for %s after invalid recipient: %s",
                                    contact.domain, exc,
                                )
            else:
                # Temporary failure — put it back in the approved pool so the
                # next cycle can retry. Without this revert the row would
                # stay in 'sending' (set by get_next_sendable) and never be
                # picked up again.
                #
                # Status revert + retry rescheduling must land in a single
                # transaction. If reschedule_retry threw between two separate
                # commits, the recipient would be back in 'approved' but
                # without the backoff-shifted scheduled_at — the next cycle
                # would resend immediately.
                recipient.status = "approved"
                try:
                    reschedule_retry(db, recipient.id, commit=False)
                except Exception:
                    db.rollback()
                    raise
                logger.warning(
                    "Recipient %d attempt %d temporary failure: %s",
                    recipient.id, recipient.attempt_count, error_msg,
                )

        db.commit()

        # Check circuit breaker after each send
        paused = auto_pause_if_needed(db, sender.id, plan.id)
        if paused:
            break  # Stop sending if circuit breaker tripped

        # No sleep between sends — the outbox scheduling (scheduled_at
        # timestamps) already enforces min_gap + jitter spacing between
        # recipients.  Sleeping here would block the APScheduler thread
        # and prevent sync_cycle / other jobs from running on time.

    # Check plan completion after processing batch
    _check_plan_completion(db, sender.id)


def _check_plan_completion(db, sender_id: int):
    """Check if any running plans for this sender are fully processed."""
    running_plans = (
        db.query(Plan)
        .filter(Plan.sender_id == sender_id, Plan.status == "运行中")
        .all()
    )
    for plan in running_plans:
        remaining = (
            db.query(PlanRecipient)
            .filter(
                PlanRecipient.plan_id == plan.id,
                PlanRecipient.status.in_(["pending", "approved", "sending"]),
            )
            .count()
        )
        if remaining == 0:
            # If every recipient ended up withdrawn/failed (none actually sent),
            # mark as stopped rather than completed.
            sent_any = (
                db.query(PlanRecipient)
                .filter(
                    PlanRecipient.plan_id == plan.id,
                    PlanRecipient.status.in_(["sent", "replied"]),
                )
                .count()
            )
            if sent_any > 0:
                plan.status = "已完成"
                msg = f"邮件计划「{plan.name}」所有收件人已处理完毕"
            else:
                plan.status = "已停止"
                msg = f"邮件计划「{plan.name}」无成功发送的收件人，自动停止"
            db.add(EventLog(
                event_type="plan_stop", entity_type="plan", entity_id=plan.id,
                message=msg,
            ))
            db.commit()


# ---------------------------------------------------------------------------
# Send a single email (multipart/alternative)
# ---------------------------------------------------------------------------

def send_single_email(
    db,
    sender,
    recipient_email: str,
    subject: str,
    body_html: str,
    sender_name: str,
    password: str | None = None,
) -> dict:
    """Send a single email via SMTP with STARTTLS.

    Sends multipart/alternative with both text/plain and text/html parts.
    body_html is sent verbatim — callers must pre-apply any signature via
    apply_signature_to_html() so reviewers see exactly what goes on the wire.

    Returns dict with keys: success, message_id, error, smtp_code, failure_category.
    """
    if sender.auth_method == AUTH_MICROSOFT_GRAPH:
        domain = sender.email.split("@")[-1]
        message_id = f"<{uuid.uuid4().hex}@{domain}>"
        return graph_send_mail(
            db,
            sender=sender,
            recipient_email=recipient_email,
            subject=subject,
            body_html=body_html,
            sender_name=sender_name,
            message_id=message_id,
        )
    if password is None:
        password = get_password(sender)
        if not password:
            return {"success": False, "message_id": None, "error": "未找到发件邮箱密码",
                    "smtp_code": "", "failure_category": "permanent"}

    domain = sender.email.split("@")[-1]
    message_id = f"<{uuid.uuid4().hex}@{domain}>"

    msg = MIMEMultipart("alternative")
    msg["From"] = formataddr((sender_name, sender.email))
    msg["To"] = recipient_email
    msg["Reply-To"] = sender.email
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg["Date"] = formatdate(localtime=True)

    # text/plain part (must be added first per RFC 2046)
    plaintext = _html_to_plaintext(body_html)
    msg.attach(MIMEText(plaintext, "plain", "utf-8"))

    # text/html part
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    try:
        with smtplib.SMTP(sender.smtp_host, sender.smtp_port, timeout=30) as server:
            server.starttls()
            server.login(sender.email, password)
            server.sendmail(sender.email, [recipient_email], msg.as_string())

        return {"success": True, "message_id": message_id, "error": None,
                "smtp_code": "250", "failure_category": None}

    except smtplib.SMTPAuthenticationError as e:
        cat, code = _classify_smtp_error(e)
        return {"success": False, "message_id": None, "error": f"SMTP认证失败: {e}",
                "smtp_code": code, "failure_category": cat}
    except smtplib.SMTPRecipientsRefused as e:
        cat, code = _classify_smtp_error(e)
        return {"success": False, "message_id": None, "error": f"收件人被拒绝: {e}",
                "smtp_code": code, "failure_category": cat}
    except smtplib.SMTPResponseException as e:
        cat, code = _classify_smtp_error(e)
        return {"success": False, "message_id": None, "error": str(e),
                "smtp_code": code, "failure_category": cat}
    except Exception as e:
        return {"success": False, "message_id": None, "error": str(e),
                "smtp_code": "", "failure_category": "temporary"}


# ---------------------------------------------------------------------------
# Test send (does not affect plan stats)
# ---------------------------------------------------------------------------

def test_send(
    db, sender_id: int, to_email: str, subject: str, body_html: str,
) -> dict:
    """Send a test email without affecting any plan or recipient stats."""
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise ValueError("发件邮箱不存在")

    password = None
    if sender.auth_method != AUTH_MICROSOFT_GRAPH:
        password = get_password(sender)
    if sender.auth_method != AUTH_MICROSOFT_GRAPH and not password:
        raise ValueError("未找到发件邮箱密码")

    sender_name = sender.display_name or sender.email
    body_with_sig = apply_signature_to_html(body_html, sender.default_signature)
    result = send_single_email(
        db,
        sender=sender,
        recipient_email=to_email,
        subject=subject,
        body_html=body_with_sig,
        sender_name=sender_name,
        password=password,
    )
    return result
