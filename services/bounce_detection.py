"""Shared bounce / NDR / delivery-failure detection.

Single source of truth for both transports:
  - services/sync.py        (IMAP fetch path)
  - services/microsoft_graph.py  (Graph fetch path)

Adding a new bounce signature should only require editing this file —
keeping two parallel lists in sync drifted in practice (Microsoft 365 NDRs
with subject "Delivery has failed to these recipients or groups:" went
undetected for months because that wording wasn't in either copy).

Detection is intentionally substring-based on lower-cased text so it works
on both plain-text and HTML bodies without HTML-stripping first.
"""

import re

# Substring matches against the From: header (case-insensitive).
BOUNCE_SENDERS = {
    "mailer-daemon",
    "postmaster",
    "microsoftexchange",  # M365 NDR pattern: MicrosoftExchange<guid>@tenant.onmicrosoft.com
}

# Substring matches against the Subject line (case-insensitive).
BOUNCE_SUBJECTS = {
    # English — generic SMTP NDRs
    "delivery failure",
    "undeliverable",
    "delivery status notification",
    "mail delivery failed",
    "returned mail",
    "undelivered mail",
    # M365 / Outlook standard NDR subjects
    "delivery has failed",        # "Delivery has failed to these recipients or groups:"
    "delivery has been delayed",  # delayed-delivery notification (soft warning)
    # Chinese variants — Outlook web in zh locales
    "未送达",
    "无法投递",
    "无法送达",
    "投递状态通知",
}

# Substring matches against the message body (case-insensitive). All
# phrases here appear verbatim in the HTML AND text alternatives of the
# corresponding NDR formats, so we don't need HTML-to-text conversion.
BOUNCE_BODY_MARKERS = {
    # Generic
    "couldn't be delivered",
    "could not be delivered",
    "wasn't delivered",                          # "Your message wasn't delivered." — M365 default
    "wasn't found at",
    "recipient unknown",
    "unknown to address",
    "mailbox is unavailable",
    "action required",
    "not authorized to relay",
    "relay access denied",
    "sender not authorized for relay",
    # M365-specific stable section / status markers
    "diagnostic information for administrators",  # always present in M365 NDR
    "message expired",                            # 5.4.316 / 4.4.316 timeout
}

# DSN status code patterns. We don't use these as standalone bounce
# triggers (false-positive risk on prose like "Python 5.4.3 release
# notes") — they're used to refine hard vs soft once a bounce is already
# confirmed by one of the markers above.
DSN_PERMANENT_PATTERN = re.compile(r"\b5\.\d+\.\d+\b")
DSN_TEMPORARY_PATTERN = re.compile(r"\b4\.\d+\.\d+\b")


def is_bounce(
    from_email: str | None,
    subject: str | None,
    body_text: str | None = "",
) -> bool:
    """Return True if the message looks like a bounce / NDR / delivery failure."""
    from_lower = (from_email or "").lower()
    subject_lower = (subject or "").lower()
    body_lower = (body_text or "").lower()

    if any(part in from_lower for part in BOUNCE_SENDERS):
        return True
    if any(part in subject_lower for part in BOUNCE_SUBJECTS):
        return True
    if any(part in body_lower for part in BOUNCE_BODY_MARKERS):
        return True
    return False


def classify_dsn(body_text: str | None) -> tuple[str | None, str]:
    """Best-effort hard/soft classification from a DSN code in the body.

    Returns ``(bounce_type, dsn_status)`` where bounce_type is "hard",
    "soft", or None when no DSN code was found. Caller should default
    to "hard" for safety when None is returned and the message is
    already known to be a bounce.
    """
    if not body_text:
        return None, ""
    perm = DSN_PERMANENT_PATTERN.search(body_text)
    if perm:
        return "hard", perm.group(0)
    temp = DSN_TEMPORARY_PATTERN.search(body_text)
    if temp:
        return "soft", temp.group(0)
    return None, ""
