"""FastAPI router for sender account management."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session

from core.database import get_db
from core.models import SenderAccount
from services.delivery import test_send
from services.microsoft_graph import (
    check_graph_inbox_connectivity,
    check_graph_send_connectivity,
    disconnect_sender_oauth,
    poll_device_flow,
    start_device_flow,
)
from services.preflight import (
    check_dkim,
    check_dmarc,
    check_imap_connectivity,
    check_spf,
    check_smtp_connectivity,
)
from services.sender import (
    AUTH_MICROSOFT_GRAPH,
    create_sender,
    delete_sender,
    list_senders,
    test_imap,
    test_smtp,
    toggle_sender,
    update_sender,
)

router = APIRouter()


def _serialize_sender(sender: SenderAccount) -> dict:
    return {
        "id": sender.id,
        "email": sender.email,
        "display_name": sender.display_name,
        "auth_method": sender.auth_method,
        "smtp_host": sender.smtp_host,
        "smtp_port": sender.smtp_port,
        "imap_host": sender.imap_host,
        "imap_port": sender.imap_port,
        "default_signature": sender.default_signature,
        "is_active": sender.is_active,
        "created_at": sender.created_at.isoformat() if sender.created_at else None,
        "updated_at": sender.updated_at.isoformat() if sender.updated_at else None,
        "hourly_limit": sender.hourly_limit,
        "min_gap_seconds": sender.min_gap_seconds,
        "jitter_seconds_min": sender.jitter_seconds_min,
        "jitter_seconds_max": sender.jitter_seconds_max,
        "send_weekdays": sender.send_weekdays,
        "send_window_start": sender.send_window_start,
        "send_window_end": sender.send_window_end,
        "same_domain_cooldown_minutes": sender.same_domain_cooldown_minutes,
        "breaker_window_size": sender.breaker_window_size,
        "breaker_bounce_threshold": sender.breaker_bounce_threshold,
        "breaker_failure_threshold": sender.breaker_failure_threshold,
        "oauth_provider": sender.oauth_provider,
        "oauth_tenant_id": sender.oauth_tenant_id,
        "oauth_client_id": sender.oauth_client_id,
        "oauth_scope": sender.oauth_scope,
        "oauth_token_expires_at": sender.oauth_token_expires_at.isoformat() if sender.oauth_token_expires_at else None,
        "oauth_connected_at": sender.oauth_connected_at.isoformat() if sender.oauth_connected_at else None,
        "oauth_account_email": sender.oauth_account_email,
        "oauth_connected": bool(sender.oauth_connected_at and sender.oauth_account_email),
    }


class SenderCreate(BaseModel):
    email: EmailStr
    display_name: str = Field("", max_length=255)
    auth_method: str = Field("password", max_length=50)
    app_password: str | None = Field(None, max_length=512)
    smtp_host: str = Field("smtp.gmail.com", max_length=255)
    smtp_port: int = Field(587, gt=0, le=65535)
    imap_host: str = Field("imap.gmail.com", max_length=255)
    imap_port: int = Field(993, gt=0, le=65535)
    signature: str | None = Field(None, max_length=8000)
    oauth_provider: str | None = Field(None, max_length=50)
    oauth_tenant_id: str | None = Field("common", max_length=255)
    oauth_client_id: str | None = Field(None, max_length=255)
    oauth_scope: str | None = Field(None, max_length=2000)


class SenderUpdate(BaseModel):
    email: EmailStr | None = None
    display_name: str | None = Field(None, max_length=255)
    auth_method: str | None = Field(None, max_length=50)
    app_password: str | None = Field(None, max_length=512)
    smtp_host: str | None = Field(None, max_length=255)
    smtp_port: int | None = Field(None, gt=0, le=65535)
    imap_host: str | None = Field(None, max_length=255)
    imap_port: int | None = Field(None, gt=0, le=65535)
    default_signature: str | None = Field(None, max_length=8000)
    hourly_limit: int | None = Field(None, gt=0)
    min_gap_seconds: int | None = Field(None, ge=0)
    jitter_seconds_min: int | None = Field(None, ge=0)
    jitter_seconds_max: int | None = Field(None, ge=0)
    send_weekdays: str | None = Field(None, max_length=50)
    send_window_start: str | None = Field(None, max_length=10)
    send_window_end: str | None = Field(None, max_length=10)
    same_domain_cooldown_minutes: int | None = Field(None, ge=0)
    breaker_window_size: int | None = Field(None, gt=0)
    breaker_bounce_threshold: float | None = Field(None, ge=0.0, le=1.0)
    breaker_failure_threshold: float | None = Field(None, ge=0.0, le=1.0)
    oauth_provider: str | None = Field(None, max_length=50)
    oauth_tenant_id: str | None = Field(None, max_length=255)
    oauth_client_id: str | None = Field(None, max_length=255)
    oauth_scope: str | None = Field(None, max_length=2000)


class TestSendRequest(BaseModel):
    to_email: EmailStr
    subject: str = Field("Test email", max_length=500)
    body_html: str = Field("<p>This is a test email.</p>", max_length=200_000)


class DevicePollRequest(BaseModel):
    # Azure device_codes are opaque URL-safe strings; typical length ~300 chars.
    # The floor catches obviously bogus input without being restrictive.
    device_code: str = Field(..., min_length=20, max_length=4096)


@router.get("/")
def api_list_senders(db: Session = Depends(get_db)):
    return [_serialize_sender(sender) for sender in list_senders(db)]


@router.post("/")
def api_create_sender(body: SenderCreate, db: Session = Depends(get_db)):
    sender = create_sender(
        db,
        email=body.email,
        display_name=body.display_name,
        app_password=body.app_password,
        smtp_host=body.smtp_host,
        smtp_port=body.smtp_port,
        imap_host=body.imap_host,
        imap_port=body.imap_port,
        signature=body.signature,
        auth_method=body.auth_method,
        oauth_provider=body.oauth_provider,
        oauth_tenant_id=body.oauth_tenant_id,
        oauth_client_id=body.oauth_client_id,
        oauth_scope=body.oauth_scope,
    )
    return {"id": sender.id, "email": sender.email, "message": "Created"}


@router.put("/{sender_id}")
def api_update_sender(sender_id: int, body: SenderUpdate, db: Session = Depends(get_db)):
    sender = update_sender(db, sender_id, body.model_dump(exclude_none=True))
    return {"id": sender.id, "email": sender.email, "message": "Updated"}


@router.delete("/{sender_id}")
def api_delete_sender(sender_id: int, db: Session = Depends(get_db)):
    delete_sender(db, sender_id)
    return {"message": "Deleted"}


@router.post("/{sender_id}/toggle")
def api_toggle_sender(sender_id: int, db: Session = Depends(get_db)):
    sender = toggle_sender(db, sender_id)
    return {"id": sender.id, "is_active": sender.is_active, "message": "Toggled"}


@router.post("/{sender_id}/test-smtp")
def api_test_smtp(sender_id: int, db: Session = Depends(get_db)):
    return test_smtp(db, sender_id)


@router.post("/{sender_id}/test-imap")
def api_test_imap(sender_id: int, db: Session = Depends(get_db)):
    return test_imap(db, sender_id)


@router.post("/{sender_id}/oauth/device-start")
def api_start_device_flow(sender_id: int, db: Session = Depends(get_db)):
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")
    return start_device_flow(sender)


@router.post("/{sender_id}/oauth/device-poll")
def api_poll_device_flow(sender_id: int, body: DevicePollRequest, db: Session = Depends(get_db)):
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")
    return poll_device_flow(db, sender, body.device_code)


@router.post("/{sender_id}/oauth/disconnect")
def api_disconnect_oauth(sender_id: int, db: Session = Depends(get_db)):
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")
    disconnect_sender_oauth(db, sender)
    return {"message": "Disconnected"}


@router.post("/{sender_id}/preflight")
def api_preflight(sender_id: int, db: Session = Depends(get_db)):
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        raise HTTPException(status_code=404, detail="Sender not found")

    domain = sender.email.split("@")[1]
    checks = []
    if sender.auth_method == AUTH_MICROSOFT_GRAPH:
        checks.append({"name": "Graph send", **check_graph_send_connectivity(db, sender)})
        checks.append({"name": "Graph inbox", **check_graph_inbox_connectivity(db, sender)})
    else:
        checks.append({"name": "SMTP", **check_smtp_connectivity(sender)})
        checks.append({"name": "IMAP", **check_imap_connectivity(sender)})
    checks.append({"name": "SPF", **check_spf(domain)})
    checks.append({"name": "DKIM", **check_dkim(domain)})
    checks.append({"name": "DMARC", **check_dmarc(domain)})

    overall = "passed" if all(item.get("ok") for item in checks) else "warning"
    critical = [item for item in checks if not item.get("ok") and item["name"] in {"SMTP", "IMAP", "Graph send", "Graph inbox"}]
    if critical:
        overall = "failed"
    return {"status": overall, "checks": checks}


@router.post("/{sender_id}/test-send")
def api_test_send(sender_id: int, body: TestSendRequest, db: Session = Depends(get_db)):
    try:
        return test_send(db, sender_id, body.to_email, body.subject, body.body_html)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
