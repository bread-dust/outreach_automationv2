"""Microsoft Graph OAuth2 helpers for sender accounts."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import requests
from fastapi import HTTPException
from sqlalchemy.orm import Session

from core.models import SenderAccount
from services.sender import (
    AUTH_MICROSOFT_GRAPH,
    DEFAULT_GRAPH_SCOPE,
    DEFAULT_GRAPH_TENANT,
    clear_graph_tokens,
    get_graph_tokens,
    store_graph_tokens,
)

logger = logging.getLogger(__name__)

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
LOGIN_BASE_URL = "https://login.microsoftonline.com"
TOKEN_SKEW_SECONDS = 120
# Page cap protects against a runaway / never-ending pagination loop;
# the per-sender persistent cursor (sender.graph_last_synced_at) is what
# actually keeps each call cheap. Bumping the cap lets one initial sync
# (or recovery after a long outage) clear the inbox without leaving
# messages stranded past the cap.
MAX_GRAPH_SYNC_PAGES = 25
# Re-overlap a small window before the persisted cursor to absorb clock
# skew and the (small) possibility that two messages share a
# receivedDateTime second. ge is inclusive on the API side so this means
# we may re-see the previous batch's last message — _save_reply_message
# is idempotent on internetMessageId.
GRAPH_CURSOR_BUFFER_SECONDS = 60
_access_token_cache: dict[int, dict] = {}

# Bounce / NDR detection patterns and predicate are imported from the
# shared module so sync.py (IMAP) and this file (Graph) can't drift.
from services.auto_reply_detection import is_auto_reply as _is_auto_reply_shared  # noqa: E402
from services.bounce_detection import (  # noqa: E402
    BOUNCE_BODY_MARKERS,
    BOUNCE_SENDERS,
    BOUNCE_SUBJECTS,
    classify_dsn,
    is_bounce as _is_bounce_shared,
)


def _ensure_graph_sender(sender: SenderAccount) -> None:
    if sender.auth_method != AUTH_MICROSOFT_GRAPH:
        raise HTTPException(status_code=400, detail="Sender is not configured for Microsoft Graph")
    if not sender.oauth_client_id:
        raise HTTPException(status_code=400, detail="oauth_client_id is required for Microsoft Graph")


def _tenant(sender: SenderAccount) -> str:
    return (sender.oauth_tenant_id or DEFAULT_GRAPH_TENANT).strip()


def _scope(sender: SenderAccount) -> str:
    return (sender.oauth_scope or DEFAULT_GRAPH_SCOPE).strip()


def _token_url(sender: SenderAccount) -> str:
    return f"{LOGIN_BASE_URL}/{_tenant(sender)}/oauth2/v2.0/token"


def _device_code_url(sender: SenderAccount) -> str:
    return f"{LOGIN_BASE_URL}/{_tenant(sender)}/oauth2/v2.0/devicecode"


def _parse_expiry(expires_at: str | None) -> datetime | None:
    if not expires_at:
        return None
    normalized = expires_at.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _store_token_response(db: Session, sender: SenderAccount, payload: dict, *, connected_at: datetime | None = None) -> None:
    token_bundle = get_graph_tokens(sender) or {}
    refresh_token = payload.get("refresh_token") or token_bundle.get("refresh_token")
    expires_in = int(payload.get("expires_in") or 3600)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

    token_bundle.update(
        {
            "token_type": payload.get("token_type", "Bearer"),
            "scope": payload.get("scope", _scope(sender)),
            "refresh_token": refresh_token,
            "expires_at": expires_at.isoformat(),
        }
    )
    store_graph_tokens(sender, token_bundle)
    _access_token_cache[sender.id] = {
        "access_token": payload.get("access_token"),
        "expires_at": expires_at,
    }

    sender.oauth_provider = "microsoft_graph"
    sender.oauth_scope = token_bundle["scope"]
    sender.oauth_token_expires_at = expires_at.replace(tzinfo=None)
    if connected_at:
        sender.oauth_connected_at = connected_at
    db.commit()


def _graph_request(
    db: Session,
    sender: SenderAccount,
    method: str,
    path_or_url: str,
    *,
    json: dict | None = None,
    params: dict | None = None,
    headers: dict | None = None,
    timeout: int = 30,
    retry_on_401: bool = True,
) -> requests.Response:
    access_token = ensure_access_token(db, sender)
    url = path_or_url if path_or_url.startswith("http") else f"{GRAPH_BASE_URL}{path_or_url}"
    req_headers = {"Authorization": f"Bearer {access_token}"}
    if headers:
        req_headers.update(headers)
    resp = requests.request(method, url, json=json, params=params, headers=req_headers, timeout=timeout)
    if resp.status_code == 401 and retry_on_401:
        access_token = ensure_access_token(db, sender, force_refresh=True)
        req_headers["Authorization"] = f"Bearer {access_token}"
        resp = requests.request(method, url, json=json, params=params, headers=req_headers, timeout=timeout)
    return resp


def start_device_flow(sender: SenderAccount) -> dict:
    _ensure_graph_sender(sender)
    resp = requests.post(
        _device_code_url(sender),
        data={"client_id": sender.oauth_client_id, "scope": _scope(sender)},
        timeout=30,
    )
    if resp.status_code >= 400:
        detail = resp.text
        try:
            detail = resp.json().get("error_description") or resp.json().get("error") or detail
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=f"Device code start failed: {detail}")
    payload = resp.json()
    return {
        "device_code": payload.get("device_code"),
        "user_code": payload.get("user_code"),
        "verification_uri": payload.get("verification_uri"),
        "verification_uri_complete": payload.get("verification_uri_complete"),
        "expires_in": payload.get("expires_in"),
        "interval": payload.get("interval", 5),
        "message": payload.get("message"),
    }


def poll_device_flow(db: Session, sender: SenderAccount, device_code: str) -> dict:
    _ensure_graph_sender(sender)
    resp = requests.post(
        _token_url(sender),
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": sender.oauth_client_id,
            "device_code": device_code,
        },
        timeout=30,
    )

    if resp.status_code >= 400:
        payload = {}
        try:
            payload = resp.json()
        except Exception:
            pass
        error = payload.get("error")
        if error in {"authorization_pending", "slow_down"}:
            return {"status": "pending", "error": error, "message": payload.get("error_description", error)}
        if error in {"expired_token", "authorization_declined", "bad_verification_code"}:
            return {"status": "failed", "error": error, "message": payload.get("error_description", error)}
        raise HTTPException(status_code=400, detail=payload.get("error_description") or resp.text)

    payload = resp.json()
    connected_at = datetime.utcnow()

    # Validate the OAuth'd mailbox matches the sender row *before* persisting
    # anything. Previously the tokens were written first and then clawed back
    # via disconnect_sender_oauth on mismatch — a brief window where keyring
    # held a foreign user's refresh token and the audit log showed a
    # connect→disconnect pair for a failure that never "connected".
    profile = get_profile_with_token(payload.get("access_token"))
    email = profile.get("mail") or profile.get("userPrincipalName") or sender.email
    if email and email.lower() != sender.email.lower():
        raise HTTPException(
            status_code=400,
            detail=f"OAuth account mismatch: connected {email}, expected {sender.email}",
        )

    _store_token_response(db, sender, payload, connected_at=connected_at)
    sender.oauth_account_email = email
    sender.oauth_connected_at = connected_at
    db.commit()
    return {
        "status": "connected",
        "account_email": email,
        "display_name": profile.get("displayName") or "",
        "expires_at": sender.oauth_token_expires_at.isoformat() if sender.oauth_token_expires_at else None,
    }


def disconnect_sender_oauth(db: Session, sender: SenderAccount) -> None:
    clear_graph_tokens(sender)
    _access_token_cache.pop(sender.id, None)
    sender.oauth_account_email = None
    sender.oauth_connected_at = None
    sender.oauth_token_expires_at = None
    db.commit()


def ensure_access_token(db: Session, sender: SenderAccount, force_refresh: bool = False) -> str:
    _ensure_graph_sender(sender)
    cached = _access_token_cache.get(sender.id)
    if not force_refresh and cached:
        cached_expiry = cached.get("expires_at")
        if cached.get("access_token") and isinstance(cached_expiry, datetime):
            if cached_expiry > datetime.now(timezone.utc) + timedelta(seconds=TOKEN_SKEW_SECONDS):
                return cached["access_token"]

    token_bundle = get_graph_tokens(sender)
    if not token_bundle:
        raise HTTPException(status_code=400, detail="Microsoft Graph is not connected for this sender")

    # access_token itself is never persisted (short-lived, stays in-memory
    # only), so a cold start MUST refresh. The disk-side expires_at is still
    # used by callers for UI display via sender.oauth_token_expires_at.
    refresh_token = token_bundle.get("refresh_token")
    if not refresh_token:
        raise HTTPException(status_code=400, detail="Graph refresh token is missing, reconnect required")

    resp = requests.post(
        _token_url(sender),
        data={
            "grant_type": "refresh_token",
            "client_id": sender.oauth_client_id,
            "refresh_token": refresh_token,
            "scope": _scope(sender),
        },
        timeout=30,
    )
    if resp.status_code >= 400:
        logger.warning("Graph token refresh failed for sender %s: %s", sender.email, resp.text)
        disconnect_sender_oauth(db, sender)
        raise HTTPException(status_code=400, detail="Graph token refresh failed, reconnect required")

    payload = resp.json()
    _store_token_response(db, sender, payload)
    cached = _access_token_cache.get(sender.id) or {}
    return cached.get("access_token") or ""


def get_profile(db: Session, sender: SenderAccount) -> dict:
    resp = _graph_request(db, sender, "GET", "/me?$select=id,displayName,mail,userPrincipalName")
    if resp.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Graph profile request failed: {resp.text}")
    return resp.json()


def get_profile_with_token(access_token: str | None) -> dict:
    if not access_token:
        raise HTTPException(status_code=400, detail="Graph access token missing after OAuth")
    resp = requests.get(
        f"{GRAPH_BASE_URL}/me?$select=id,displayName,mail,userPrincipalName",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if resp.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Graph profile request failed: {resp.text}")
    return resp.json()


def check_graph_send_connectivity(db: Session, sender: SenderAccount) -> dict:
    try:
        profile = get_profile(db, sender)
        identity = profile.get("mail") or profile.get("userPrincipalName") or sender.email
        return {"ok": True, "message": f"Graph token valid for {identity}"}
    except HTTPException as exc:
        return {"ok": False, "message": str(exc.detail)}
    except Exception as exc:
        return {"ok": False, "message": f"Graph connectivity failed: {exc}"}


def check_graph_inbox_connectivity(db: Session, sender: SenderAccount) -> dict:
    try:
        resp = _graph_request(
            db,
            sender,
            "GET",
            "/me/mailFolders/inbox/messages",
            params={"$top": 1, "$select": "id"},
        )
        if resp.status_code >= 400:
            return {"ok": False, "message": f"Graph inbox access failed: {resp.text}"}
        return {"ok": True, "message": "Graph inbox access OK"}
    except HTTPException as exc:
        return {"ok": False, "message": str(exc.detail)}
    except Exception as exc:
        return {"ok": False, "message": f"Graph inbox access failed: {exc}"}


def send_mail(
    db: Session,
    sender: SenderAccount,
    recipient_email: str,
    subject: str,
    body_html: str,
    sender_name: str,
    message_id: str,
) -> dict:
    """Send via Graph using create-draft + send so we can capture the RFC
    internetMessageId before send.

    /me/sendMail is fire-and-forget — it returns 202 with no body, so there
    is no way to learn the Message-ID Outlook assigned. Without that ID
    sync.py can only fall back to from_email matching, which misses replies
    that come from aliases / assistants / forwarders.

    Two-step flow:
      1. POST /me/messages           → create draft, response includes
                                       both `id` (mailbox-local) and
                                       `internetMessageId` (RFC 5322).
      2. POST /me/messages/{id}/send → send it (returns 202).

    We persist `internetMessageId` so it can be looked up against incoming
    replies' In-Reply-To / References headers.
    """
    del sender_name, message_id
    draft_payload = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": body_html},
        "toRecipients": [{"emailAddress": {"address": recipient_email}}],
        "replyTo": [{"emailAddress": {"address": sender.email}}],
    }

    # Step 1: create the draft.
    try:
        draft_resp = _graph_request(db, sender, "POST", "/me/messages", json=draft_payload)
    except HTTPException as exc:
        return {
            "success": False,
            "message_id": None,
            "error": f"Graph draft create failed: {exc.detail}",
            "smtp_code": "",
            "failure_category": "temporary",
        }
    except Exception as exc:
        return {
            "success": False,
            "message_id": None,
            "error": f"Graph draft create failed: {exc}",
            "smtp_code": "",
            "failure_category": "temporary",
        }

    if draft_resp.status_code >= 400:
        failure_category = (
            "temporary" if draft_resp.status_code in {429, 500, 502, 503, 504} else "permanent"
        )
        return {
            "success": False,
            "message_id": None,
            "error": f"Graph draft create failed: {draft_resp.status_code} {draft_resp.text}",
            "smtp_code": str(draft_resp.status_code),
            "failure_category": failure_category,
        }

    try:
        draft = draft_resp.json()
    except Exception:
        draft = {}

    draft_id = draft.get("id")
    internet_message_id = draft.get("internetMessageId")
    if not draft_id:
        return {
            "success": False,
            "message_id": None,
            "error": "Graph draft missing id in response",
            "smtp_code": "",
            "failure_category": "temporary",
        }

    # Step 2: send the draft. /send returns 202 with empty body.
    try:
        send_resp = _graph_request(db, sender, "POST", f"/me/messages/{draft_id}/send")
    except HTTPException as exc:
        # Best-effort cleanup: try to delete the orphaned draft so the user's
        # Drafts folder doesn't accumulate. Failure here is non-fatal.
        _try_delete_draft(db, sender, draft_id)
        return {
            "success": False,
            "message_id": None,
            "error": f"Graph send failed: {exc.detail}",
            "smtp_code": "",
            "failure_category": "temporary",
        }
    except Exception as exc:
        _try_delete_draft(db, sender, draft_id)
        return {
            "success": False,
            "message_id": None,
            "error": f"Graph send failed: {exc}",
            "smtp_code": "",
            "failure_category": "temporary",
        }

    if send_resp.status_code in {200, 202}:
        return {
            "success": True,
            "message_id": internet_message_id,
            "error": None,
            "smtp_code": "202",
            "failure_category": None,
        }

    _try_delete_draft(db, sender, draft_id)
    failure_category = (
        "temporary" if send_resp.status_code in {429, 500, 502, 503, 504} else "permanent"
    )
    return {
        "success": False,
        "message_id": None,
        "error": f"Graph send failed: {send_resp.status_code} {send_resp.text}",
        "smtp_code": str(send_resp.status_code),
        "failure_category": failure_category,
    }


def _try_delete_draft(db: Session, sender: SenderAccount, draft_id: str) -> None:
    """Best-effort: remove an orphan draft after a failed /send. Silent on error."""
    try:
        _graph_request(db, sender, "DELETE", f"/me/messages/{draft_id}")
    except Exception:
        pass


def _extract_in_reply_to(headers: list[dict] | None) -> str:
    """Return RFC 5322 In-Reply-To from Graph internetMessageHeaders."""
    for header in headers or []:
        name = str((header or {}).get("name") or "").strip().lower()
        if name == "in-reply-to":
            return str((header or {}).get("value") or "").strip()
    return ""


def _parse_received_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _persist_graph_cursor(
    db: Session, sender: SenderAccount, max_received: datetime | None
) -> None:
    """Advance sender.graph_last_synced_at if the new watermark is later.

    Uses a conditional UPDATE to stay safe under concurrent syncs (e.g.
    a manual /sync click while the scheduler tick is mid-fetch). Stored
    naive UTC to match the rest of the schema.
    """
    if max_received is None:
        return
    naive_utc = max_received.astimezone(timezone.utc).replace(tzinfo=None)
    cursor_db = SessionLocal()
    try:
        cursor_db.query(SenderAccount).filter(
            SenderAccount.id == sender.id,
            (SenderAccount.graph_last_synced_at < naive_utc)
            | (SenderAccount.graph_last_synced_at.is_(None)),
        ).update(
            {"graph_last_synced_at": naive_utc},
            synchronize_session=False,
        )
        cursor_db.commit()
        sender.graph_last_synced_at = naive_utc
    except Exception as exc:  # pragma: no cover — never let cursor write fail the sync
        logger.warning("Graph cursor update failed for %s: %s", sender.email, exc)
        try:
            cursor_db.rollback()
        except Exception:
            pass
    finally:
        cursor_db.close()


# Late import: SessionLocal is here in core.database. Imported at module
# scope would cycle through services that import this file at startup.
from core.database import SessionLocal  # noqa: E402


def fetch_inbox_messages(db: Session, sender: SenderAccount, since_date: datetime) -> list[dict]:
    # Use the persisted cursor as a floor on since_date so a busy inbox
    # can't silently drop replies past the page cap. The cursor records
    # the latest receivedDateTime we've already processed; we step back
    # by GRAPH_CURSOR_BUFFER_SECONDS to absorb clock skew. The dedup
    # checks downstream (_save_reply_message by internetMessageId, and
    # the auto-reply branch's existence check) make re-seeing recent
    # messages harmless.
    cursor = sender.graph_last_synced_at
    if cursor is not None:
        cursor_floor = cursor - timedelta(seconds=GRAPH_CURSOR_BUFFER_SECONDS)
        if since_date is None or cursor_floor > since_date:
            since_date = cursor_floor

    filter_since = since_date.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # ASC ordering is critical for cap-resilient progress. With desc, a
    # busy inbox (>MAX_GRAPH_SYNC_PAGES*100 msgs in window) would always
    # re-scan the same newest 2500 messages each cycle and starve the
    # older replies/bounces forever. With asc + advance-cursor-to-last-
    # processed, every cycle moves the floor forward by up to one page-
    # cap window, so eventually the whole backlog is processed.
    next_url = (
        f"{GRAPH_BASE_URL}/me/mailFolders/inbox/messages"
        f"?$top=100&$orderby=receivedDateTime asc"
        f"&$select=id,subject,from,receivedDateTime,internetMessageId,internetMessageHeaders,bodyPreview,body"
        f"&$filter=receivedDateTime ge {filter_since}"
    )

    headers = {"Prefer": 'outlook.body-content-type="text"'}
    messages: list[dict] = []
    max_received: datetime | None = None
    pages = 0
    hit_cap = False
    while next_url and pages < MAX_GRAPH_SYNC_PAGES:
        resp = _graph_request(db, sender, "GET", next_url, headers=headers, retry_on_401=True)
        if resp.status_code >= 400:
            logger.warning("Graph inbox fetch failed for %s: %s", sender.email, resp.text)
            break
        payload = resp.json()
        page_messages = payload.get("value", [])
        messages.extend(page_messages)
        for m in page_messages:
            received = _parse_received_dt(m.get("receivedDateTime"))
            if received and (max_received is None or received > max_received):
                max_received = received
        next_url = payload.get("@odata.nextLink")
        pages += 1
        if next_url and pages >= MAX_GRAPH_SYNC_PAGES:
            hit_cap = True

    # Always advance the cursor to the last receivedDateTime we processed.
    # With asc ordering, max_received IS the boundary of "fully scanned"
    # — anything newer simply hasn't been pulled yet and will be caught
    # by a subsequent cycle.
    _persist_graph_cursor(db, sender, max_received)

    if hit_cap:
        logger.warning(
            "Graph sync hit MAX_GRAPH_SYNC_PAGES=%d for %s; "
            "cursor advanced to %s — next cycle will continue from there",
            MAX_GRAPH_SYNC_PAGES, sender.email, max_received,
        )

    return messages


def check_replies_graph(db: Session, sender: SenderAccount, since_date: datetime) -> list[dict]:
    results: list[dict] = []
    for msg in fetch_inbox_messages(db, sender, since_date):
        from_email = ((msg.get("from") or {}).get("emailAddress") or {}).get("address", "")
        subject = msg.get("subject") or ""
        body_text = ((msg.get("body") or {}).get("content") or msg.get("bodyPreview") or "").strip()
        headers = msg.get("internetMessageHeaders")
        is_bounce = _is_bounce_shared(from_email, subject, body_text)
        in_reply_to = _extract_in_reply_to(headers)

        # Refine hard/soft using the DSN code embedded in the body when
        # present (e.g. "5.4.316 Message expired" → hard; "4.7.0 ..." →
        # soft). Without this Graph-side classification, every bounce
        # was tagged hard, which over-eagerly added recipients to the
        # blocklist for transient failures.
        bounce_type = None
        dsn_status = ""
        if is_bounce:
            bounce_type, dsn_status = classify_dsn(body_text)
            if bounce_type is None:
                # Default to hard when no DSN code was found — safer for
                # the majority case (M365 NDRs almost always include one).
                bounce_type = "hard"

        # Auto-reply detection mirrors the IMAP path. Headers are passed
        # in Graph's list-of-{name,value} format; the detector handles
        # both shapes.
        is_auto = (not is_bounce) and _is_auto_reply_shared(
            from_email, subject, body_text, headers
        )

        results.append(
            {
                "message_id": msg.get("internetMessageId") or msg.get("id"),
                "from_email": from_email,
                "subject": subject,
                "is_bounce": is_bounce,
                "is_auto_reply": is_auto,
                "in_reply_to": in_reply_to,
                "bounce_type": bounce_type,
                "dsn_status": dsn_status,
                "body_text": body_text,
            }
        )
    return results
