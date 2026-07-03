"""Auto-reply / OOO / ticket-acknowledgement detection.

Single source of truth for both transports (IMAP and Microsoft Graph).
The reply workbench filters by ``PlanRecipient.status == "replied"``, so
flipping a recipient to "replied" on every non-bounce message also lets
mailing-list confirmations, helpdesk auto-responders, and "I'm out until
Friday" notices into the human review queue. We saw real examples like
"RICS Automatic Reply", "Ticket Received", "Acknowledgement of receipt
of ticket" sitting in workbench, polluting reply rate metrics.

We do NOT mark these as bounces — the recipient is still reachable and
may answer for real later, so we keep ``status == "sent"`` and let the
next sync evaluate the eventual human reply normally.
"""

from __future__ import annotations

import re

# Subject substrings (case-insensitive). Be conservative: prefer phrases
# that almost never appear in legitimate human replies.
AUTO_REPLY_SUBJECTS = {
    "out of office",
    "out-of-office",
    "out of the office",
    "ooo",                      # rare in real prose; safe enough
    "automatic reply",
    "auto-reply",
    "auto reply",
    "autoreply",
    "auto response",
    "auto-response",
    "vacation reply",
    "currently away",
    "currently out",
    "on vacation",
    "on holiday",
    "on leave",
    "on parental leave",
    # Helpdesk / ticket acknowledgements
    "ticket received",
    "ticket created",
    "ticket #",
    "case received",
    "case created",
    "case #",
    "support request received",
    "support request #",
    "support ticket",
    "your request has been received",
    "we have received your",
    "thanks for contacting",
    "thank you for contacting",
    "thanks for your message",
    "thank you for your email",
    "thank you for your message",
    "thank you for reaching out",
    "acknowledgement of receipt",
    "acknowledgment of receipt",
    "your inquiry has been received",
    # Chinese variants seen in practice
    "自动回复",
    "自动答复",
    "已收到您的",
    "感谢您的咨询",
    "感谢联系",
}

# Body substrings. Case-insensitive, substring match. Designed to fire
# on the typical OOO / autoresponder body even when the subject was
# mangled or absent.
AUTO_REPLY_BODY_MARKERS = {
    "i am currently out of the office",
    "i'm currently out of the office",
    "i am out of the office",
    "i'm out of the office",
    "currently away from the office",
    "currently on vacation",
    "currently on holiday",
    "currently on leave",
    "this is an automatic reply",
    "this is an automated response",
    "this is an automated message",
    "automated response",
    "do not reply to this email",
    "please do not reply to this email",
    "your ticket has been received",
    "your ticket has been created",
    "we have received your message and will",
    "we have received your inquiry",
    "thank you for contacting us",
    "thank you for your inquiry",
    "your request has been logged",
    "your request has been opened",
    "请勿回复此邮件",
    "本邮件为系统自动",
}

# From-address substrings — only the most unambiguous markers. We avoid
# generic role addresses like ``support@`` here because real outreach
# replies often come from those mailboxes.
AUTO_REPLY_FROM = {
    "no-reply@",
    "noreply@",
    "donotreply@",
    "do-not-reply@",
    "mailer@",
}

# Header values. Auto-Submitted is the RFC 3834 standard signal; the
# others are widely deployed proprietary equivalents.
_AUTO_SUBMITTED_VALUES = {"auto-replied", "auto-generated", "auto-notified"}
_PRECEDENCE_VALUES = {"auto_reply", "auto-reply", "bulk", "list", "junk"}


def _normalize_headers(headers: object) -> dict[str, str]:
    """Accept either an ``email.message.Message`` or a Graph-style list of
    ``[{"name": ..., "value": ...}, ...]`` and return a lower-cased name→
    value dict (last-wins on duplicates, which is fine for these checks).
    """
    if headers is None:
        return {}

    out: dict[str, str] = {}
    # Graph: list of {name, value}
    if isinstance(headers, list):
        for item in headers:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip().lower()
            value = str(item.get("value") or "").strip()
            if name:
                out[name] = value
        return out

    # email.message.Message-like: items() yields (name, value)
    items_attr = getattr(headers, "items", None)
    if callable(items_attr):
        try:
            for name, value in items_attr():
                key = str(name or "").strip().lower()
                if key:
                    out[key] = str(value or "").strip()
        except Exception:
            pass
        return out

    # Plain dict
    if isinstance(headers, dict):
        for name, value in headers.items():
            key = str(name or "").strip().lower()
            if key:
                out[key] = str(value or "").strip()
    return out


def is_auto_reply(
    from_email: str | None,
    subject: str | None,
    body_text: str | None = "",
    headers: object = None,
) -> bool:
    """Return True if the message is an auto-reply / OOO / ticket ack.

    Header-based signals (Auto-Submitted, Precedence, X-Auto-Response-
    Suppress, X-Autorespond) take precedence — they're the cleanest. Subject
    and body matches catch the rest.
    """
    header_map = _normalize_headers(headers)

    auto_submitted = header_map.get("auto-submitted", "").lower()
    if auto_submitted and auto_submitted not in {"no", "none", ""}:
        # Any non-"no" value (including unknown future values) means the
        # sender flagged the message as automated.
        for marker in _AUTO_SUBMITTED_VALUES:
            if marker in auto_submitted:
                return True
        # RFC 3834 says any value other than "no" is automated.
        if auto_submitted != "no":
            return True

    precedence = header_map.get("precedence", "").lower()
    if precedence in _PRECEDENCE_VALUES:
        return True

    if header_map.get("x-autoreply") or header_map.get("x-autorespond"):
        return True
    if header_map.get("x-auto-response-suppress"):
        return True

    from_lower = (from_email or "").lower()
    if any(marker in from_lower for marker in AUTO_REPLY_FROM):
        return True

    subject_lower = (subject or "").lower()
    if any(marker in subject_lower for marker in AUTO_REPLY_SUBJECTS):
        return True

    body_lower = (body_text or "").lower()
    if any(marker in body_lower for marker in AUTO_REPLY_BODY_MARKERS):
        return True

    return False
