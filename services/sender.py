"""Sender account service.

Supports two auth modes:
- password: SMTP/IMAP with password or app password
- microsoft_graph: OAuth2 device-code flow for Microsoft Graph
"""

from __future__ import annotations

import imaplib
import json
import smtplib
from datetime import datetime

import keyring
from fastapi import HTTPException
from sqlalchemy.orm import Session

from core.models import EventLog, Plan, SenderAccount


KEYRING_SERVICE_PREFIX = "outreach_sender_"
GRAPH_TOKEN_USERNAME = "__graph_tokens__"
GRAPH_REFRESH_TOKEN_USERNAME = "__graph_refresh_token__"
# Windows Credential Manager caps CredentialBlob at 2560 bytes (UTF-16LE,
# so ~1280 chars). MS Graph refresh tokens routinely exceed that, so we
# chunk them across multiple entries. 1000 chars/chunk leaves headroom for
# the UTF-16 encoding + Windows internal padding.
GRAPH_REFRESH_TOKEN_CHUNK_SIZE = 1000
GRAPH_REFRESH_TOKEN_CHUNK_PREFIX = "__graph_refresh_token_part_"

AUTH_PASSWORD = "password"
AUTH_MICROSOFT_GRAPH = "microsoft_graph"

DEFAULT_GRAPH_SCOPE = "offline_access openid profile User.Read Mail.Send Mail.Read"
DEFAULT_GRAPH_TENANT = "common"


def _keyring_service(email: str) -> str:
    return f"{KEYRING_SERVICE_PREFIX}{email}"


def _delete_keyring_value(service: str, username: str) -> None:
    try:
        keyring.delete_password(service, username)
    except keyring.errors.PasswordDeleteError:
        pass


def list_senders(db: Session) -> list[SenderAccount]:
    return db.query(SenderAccount).order_by(SenderAccount.id.desc()).all()


def _normalize_auth_method(auth_method: str | None) -> str:
    value = (auth_method or AUTH_PASSWORD).strip().lower()
    if value not in {AUTH_PASSWORD, AUTH_MICROSOFT_GRAPH}:
        raise HTTPException(status_code=400, detail=f"Unsupported auth method: {value}")
    return value


def _normalize_graph_config(data: dict) -> dict:
    if "oauth_provider" in data and data["oauth_provider"] is not None:
        data["oauth_provider"] = (data["oauth_provider"] or "").strip().lower() or "microsoft_graph"
    if "oauth_tenant_id" in data:
        data["oauth_tenant_id"] = (data["oauth_tenant_id"] or "").strip() or DEFAULT_GRAPH_TENANT
    if "oauth_client_id" in data and data["oauth_client_id"] is not None:
        data["oauth_client_id"] = (data["oauth_client_id"] or "").strip() or None
    if "oauth_scope" in data:
        data["oauth_scope"] = (data["oauth_scope"] or "").strip() or DEFAULT_GRAPH_SCOPE
    return data


def _validate_graph_requirements(auth_method: str, data: dict, is_create: bool) -> None:
    if auth_method != AUTH_MICROSOFT_GRAPH:
        return
    if is_create and not data.get("oauth_client_id"):
        raise HTTPException(status_code=400, detail="Microsoft Graph sender requires oauth_client_id")


# Microsoft 365 SMTP/IMAP defaults. Graph senders don't actually use SMTP/IMAP
# for delivery (Graph is HTTP), but the columns are NOT NULL with Gmail
# defaults from the model layer. Leaving Gmail values on a Graph row is a
# data-integrity hazard: any downstream logic that infers provider from the
# host (e.g. the replies-workbench mailbox-search button) will get the wrong
# answer. We snap Graph senders to M365 hosts so the row is internally
# consistent.
GRAPH_SMTP_HOST = "smtp.office365.com"
GRAPH_SMTP_PORT = 587
GRAPH_IMAP_HOST = "outlook.office365.com"
GRAPH_IMAP_PORT = 993


def _apply_graph_host_defaults(sender: SenderAccount) -> None:
    """Force a Graph sender's SMTP/IMAP fields to M365 values, unconditionally.

    Graph senders do not use SMTP/IMAP at all — delivery and inbox sync both
    go through the Graph HTTP API. Any value in those columns is meaningless
    for behavior but is still consumed by downstream provider-inference logic
    (e.g. the replies-workbench mailbox-search button), so the only consistent
    state for a Graph row is the M365 host pair. We overwrite whatever the
    form/caller sent — including user-edited non-Gmail values like
    smtp.zoho.com that would otherwise leak through and look authoritative.
    """
    sender.smtp_host = GRAPH_SMTP_HOST
    sender.smtp_port = GRAPH_SMTP_PORT
    sender.imap_host = GRAPH_IMAP_HOST
    sender.imap_port = GRAPH_IMAP_PORT


def create_sender(
    db: Session,
    email: str,
    display_name: str,
    app_password: str | None = None,
    smtp_host: str = "smtp.gmail.com",
    smtp_port: int = 587,
    imap_host: str = "imap.gmail.com",
    imap_port: int = 993,
    signature: str | None = None,
    auth_method: str = AUTH_PASSWORD,
    oauth_provider: str | None = None,
    oauth_tenant_id: str | None = None,
    oauth_client_id: str | None = None,
    oauth_scope: str | None = None,
) -> SenderAccount:
    existing = db.query(SenderAccount).filter(SenderAccount.email == email).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Sender {email} already exists")

    auth_method = _normalize_auth_method(auth_method)
    graph_data = _normalize_graph_config(
        {
            "oauth_provider": oauth_provider,
            "oauth_tenant_id": oauth_tenant_id,
            "oauth_client_id": oauth_client_id,
            "oauth_scope": oauth_scope,
        }
    )
    _validate_graph_requirements(auth_method, graph_data, is_create=True)

    credential_ref = _keyring_service(email)
    if auth_method == AUTH_PASSWORD:
        if not app_password:
            raise HTTPException(status_code=400, detail="Password/app password is required")
        keyring.set_password(credential_ref, email, app_password)

    sender = SenderAccount(
        email=email,
        display_name=display_name,
        auth_method=auth_method,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        imap_host=imap_host,
        imap_port=imap_port,
        credential_ref=credential_ref,
        default_signature=signature,
        oauth_provider=graph_data.get("oauth_provider"),
        oauth_tenant_id=graph_data.get("oauth_tenant_id"),
        oauth_client_id=graph_data.get("oauth_client_id"),
        oauth_scope=graph_data.get("oauth_scope"),
    )
    # Graph senders never use SMTP/IMAP — snap host fields to M365 so a row
    # never carries the contradictory "graph + gmail host" combination that
    # confuses downstream provider inference.
    if auth_method == AUTH_MICROSOFT_GRAPH:
        _apply_graph_host_defaults(sender)
    db.add(sender)
    db.commit()
    db.refresh(sender)

    db.add(
        EventLog(
            event_type="create",
            entity_type="sender",
            entity_id=sender.id,
            message=f"Created sender {email} ({auth_method})",
        )
    )
    db.commit()
    return sender


def _validate_sender_profile(data: dict) -> None:
    errors: list[str] = []

    j_min = data.get("jitter_seconds_min")
    j_max = data.get("jitter_seconds_max")
    if j_min is not None and j_max is not None and j_min > j_max:
        errors.append("jitter_seconds_min cannot be greater than jitter_seconds_max")

    ws = data.get("send_window_start")
    we = data.get("send_window_end")
    if ws is not None and we is not None:
        try:
            sh, sm = int(ws.split(":")[0]), int(ws.split(":")[1])
            eh, em = int(we.split(":")[0]), int(we.split(":")[1])
            if (sh, sm) >= (eh, em):
                errors.append("send_window_start must be earlier than send_window_end")
        except (ValueError, IndexError):
            errors.append("send window format must be HH:MM")

    wd = data.get("send_weekdays")
    if wd is not None:
        try:
            days = {int(d.strip()) for d in wd.split(",") if d.strip()}
            if not days:
                errors.append("at least one send weekday is required")
            elif not all(1 <= d <= 7 for d in days):
                errors.append("send weekdays must be in 1-7")
        except ValueError:
            errors.append("send weekdays format must be comma-separated integers")

    for field, low, high, label in [
        ("hourly_limit", 1, 200, "hourly_limit"),
        ("min_gap_seconds", 5, 3600, "min_gap_seconds"),
        ("same_domain_cooldown_minutes", 0, 1440, "same_domain_cooldown_minutes"),
        ("breaker_window_size", 10, 10000, "breaker_window_size"),
    ]:
        val = data.get(field)
        if val is not None and not (low <= val <= high):
            errors.append(f"{label} must be within {low}-{high}")

    for field, low, high, label in [
        ("breaker_bounce_threshold", 0.01, 1.0, "breaker_bounce_threshold"),
        ("breaker_failure_threshold", 0.01, 1.0, "breaker_failure_threshold"),
    ]:
        val = data.get(field)
        if val is not None and not (low <= val <= high):
            errors.append(f"{label} must be within {low}-{high}")

    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))


def update_sender(db: Session, sender_id: int, data: dict) -> SenderAccount:
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")

    _validate_sender_profile(data)
    auth_method = _normalize_auth_method(data.get("auth_method", sender.auth_method))
    graph_data = _normalize_graph_config(
        {
            "oauth_provider": data.get("oauth_provider", sender.oauth_provider),
            "oauth_tenant_id": data.get("oauth_tenant_id", sender.oauth_tenant_id),
            "oauth_client_id": data.get("oauth_client_id", sender.oauth_client_id),
            "oauth_scope": data.get("oauth_scope", sender.oauth_scope),
        }
    )
    _validate_graph_requirements(auth_method, graph_data, is_create=False)

    new_password = data.pop("app_password", None)
    if new_password:
        keyring.set_password(sender.credential_ref, sender.email, new_password)

    # Switching *away* from Microsoft Graph — wipe tokens so they don't
    # linger in keyring. The previous check compared the raw (un-normalized)
    # data.get("auth_method") string and only ran when both sides were
    # "password", so a graph→graph tenant change silently left stale tokens
    # and a case-variant input like "Password" would skip the cleanup.
    if sender.auth_method == AUTH_MICROSOFT_GRAPH and auth_method != AUTH_MICROSOFT_GRAPH:
        clear_graph_tokens(sender)
        sender.oauth_account_email = None
        sender.oauth_connected_at = None
        sender.oauth_token_expires_at = None

    for key, value in data.items():
        if hasattr(sender, key):
            setattr(sender, key, value)

    sender.auth_method = auth_method
    sender.oauth_provider = graph_data.get("oauth_provider")
    sender.oauth_tenant_id = graph_data.get("oauth_tenant_id")
    sender.oauth_client_id = graph_data.get("oauth_client_id")
    sender.oauth_scope = graph_data.get("oauth_scope")
    # If this update either flipped the row to Graph or kept it on Graph,
    # ensure SMTP/IMAP hosts aren't stale Gmail values from an earlier
    # password-mode incarnation.
    if auth_method == AUTH_MICROSOFT_GRAPH:
        _apply_graph_host_defaults(sender)
    sender.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(sender)
    return sender


def delete_sender(db: Session, sender_id: int) -> None:
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")

    active_plan = (
        db.query(Plan)
        .filter(Plan.sender_id == sender_id, Plan.status.in_(["running", "paused", "运行中", "已暂停"]))
        .first()
    )
    if active_plan:
        raise HTTPException(status_code=400, detail="Sender is referenced by active plans")

    _delete_keyring_value(sender.credential_ref, sender.email)
    clear_graph_tokens(sender)
    # Also flush the in-memory access_token cache keyed by sender.id so a
    # future row with the same id (possible on tools that recycle pks) can't
    # accidentally reuse this sender's short-lived token.
    from services.microsoft_graph import _access_token_cache
    _access_token_cache.pop(sender.id, None)

    db.add(
        EventLog(
            event_type="delete",
            entity_type="sender",
            entity_id=sender.id,
            message=f"Deleted sender {sender.email}",
        )
    )
    db.delete(sender)
    db.commit()


def toggle_sender(db: Session, sender_id: int) -> SenderAccount:
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")
    sender.is_active = not sender.is_active
    sender.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(sender)
    return sender


def get_password(sender: SenderAccount) -> str | None:
    if sender.auth_method != AUTH_PASSWORD:
        return None
    return keyring.get_password(sender.credential_ref, sender.email)


def _store_refresh_token(service: str, refresh_token: str) -> int:
    """Store refresh_token split into CredentialBlob-sized chunks.

    Returns the number of chunks written. Caller is expected to persist this
    count in the metadata entry so ``_load_refresh_token`` can reassemble.
    """
    # Clear any stale legacy single-entry token first so re-auth doesn't leave
    # a ghost credential hanging around.
    _delete_keyring_value(service, GRAPH_REFRESH_TOKEN_USERNAME)
    chunks = [
        refresh_token[i : i + GRAPH_REFRESH_TOKEN_CHUNK_SIZE]
        for i in range(0, len(refresh_token), GRAPH_REFRESH_TOKEN_CHUNK_SIZE)
    ] or [""]
    for idx, piece in enumerate(chunks):
        keyring.set_password(service, f"{GRAPH_REFRESH_TOKEN_CHUNK_PREFIX}{idx}", piece)
    return len(chunks)


def _load_refresh_token(service: str, chunk_count: int | None) -> str | None:
    """Reassemble refresh_token written by ``_store_refresh_token``.

    Falls back to the legacy single-entry layout when *chunk_count* is missing
    (tokens stored by older builds before chunking existed).
    """
    if chunk_count and chunk_count > 0:
        pieces: list[str] = []
        for idx in range(chunk_count):
            piece = keyring.get_password(service, f"{GRAPH_REFRESH_TOKEN_CHUNK_PREFIX}{idx}")
            if piece is None:
                return None
            pieces.append(piece)
        return "".join(pieces)
    # Legacy path — single entry under the old username.
    return keyring.get_password(service, GRAPH_REFRESH_TOKEN_USERNAME)


def _clear_refresh_token(service: str, chunk_count: int | None) -> None:
    _delete_keyring_value(service, GRAPH_REFRESH_TOKEN_USERNAME)  # legacy
    upper = chunk_count if (chunk_count and chunk_count > 0) else 16
    for idx in range(upper):
        _delete_keyring_value(service, f"{GRAPH_REFRESH_TOKEN_CHUNK_PREFIX}{idx}")


def store_graph_tokens(sender: SenderAccount, token_bundle: dict) -> None:
    refresh_token = token_bundle.get("refresh_token")
    # Write the refresh token first so we know the chunk count before the
    # metadata write — metadata carries the count so reads can reassemble.
    chunk_count = 0
    if refresh_token:
        chunk_count = _store_refresh_token(sender.credential_ref, refresh_token)
    else:
        # No new refresh token in this bundle — wipe any prior chunks so a
        # stale token can't linger after a re-auth that skipped offline_access.
        _clear_refresh_token(sender.credential_ref, None)
    metadata = {
        "token_type": token_bundle.get("token_type", "Bearer"),
        "scope": token_bundle.get("scope"),
        "expires_at": token_bundle.get("expires_at"),
        "refresh_chunks": chunk_count,
    }
    keyring.set_password(
        sender.credential_ref,
        GRAPH_TOKEN_USERNAME,
        json.dumps(metadata, ensure_ascii=True),
    )


def get_graph_tokens(sender: SenderAccount) -> dict | None:
    raw = keyring.get_password(sender.credential_ref, GRAPH_TOKEN_USERNAME)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    refresh_token = _load_refresh_token(
        sender.credential_ref, data.get("refresh_chunks")
    )
    if refresh_token:
        data["refresh_token"] = refresh_token
    return data


def clear_graph_tokens(sender: SenderAccount) -> None:
    chunk_count: int | None = None
    raw = keyring.get_password(sender.credential_ref, GRAPH_TOKEN_USERNAME)
    if raw:
        try:
            chunk_count = json.loads(raw).get("refresh_chunks")
        except json.JSONDecodeError:
            chunk_count = None
    _delete_keyring_value(sender.credential_ref, GRAPH_TOKEN_USERNAME)
    _clear_refresh_token(sender.credential_ref, chunk_count)


def test_smtp(db: Session, sender_id: int) -> dict:
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")
    if sender.auth_method != AUTH_PASSWORD:
        return {"success": False, "message": "SMTP test is only available for password-based senders"}

    password = get_password(sender)
    if not password:
        return {"success": False, "message": "Stored password not found"}

    try:
        with smtplib.SMTP(sender.smtp_host, sender.smtp_port, timeout=10) as server:
            server.starttls()
            server.login(sender.email, password)
        return {"success": True, "message": "SMTP connectivity OK"}
    except Exception as exc:
        return {"success": False, "message": f"SMTP connectivity failed: {exc}"}


def test_imap(db: Session, sender_id: int) -> dict:
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")
    if sender.auth_method != AUTH_PASSWORD:
        return {"success": False, "message": "IMAP test is only available for password-based senders"}

    password = get_password(sender)
    if not password:
        return {"success": False, "message": "Stored password not found"}

    try:
        with imaplib.IMAP4_SSL(sender.imap_host, sender.imap_port, timeout=20) as mail:
            mail.login(sender.email, password)
        return {"success": True, "message": "IMAP connectivity OK"}
    except Exception as exc:
        return {"success": False, "message": f"IMAP connectivity failed: {exc}"}
