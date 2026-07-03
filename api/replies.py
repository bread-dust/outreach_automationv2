"""FastAPI router for the reply workbench."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.database import get_db
from services import replies as replies_service

router = APIRouter()


class ReplyMarkRequest(BaseModel):
    outcome: str
    notes: str | None = None


class OwnerReplyRequest(BaseModel):
    delta: int = 1


class CooperationRequest(BaseModel):
    delta: int = 1


@router.get("/")
def list_replies(
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    outcome: str | None = None,
    owner_reply: str | None = None,
    cooperation: str | None = None,
    coop_status: str | None = None,
    metric: str | None = None,
    min_dr: int | None = None,
    min_as: int | None = None,
    has_body: str | None = None,
    db: Session = Depends(get_db),
):
    return replies_service.list_replies(
        db,
        page,
        per_page,
        search,
        outcome,
        owner_reply,
        cooperation,
        coop_status,
        metric,
        min_dr,
        min_as,
        has_body,
    )


@router.get("/stats")
def reply_stats(db: Session = Depends(get_db)):
    return replies_service.get_reply_stats(db)


@router.post("/sync-now")
def sync_replies_now():
    from services.sync import run_sync_cycle

    return run_sync_cycle()


@router.post("/backfill-bodies")
def backfill_reply_bodies(db: Session = Depends(get_db)):
    from services.sync import backfill_reply_bodies as _backfill

    return _backfill(db)


@router.get("/{recipient_id}/messages")
def list_reply_messages(
    recipient_id: int,
    include_auto: bool = False,
    db: Session = Depends(get_db),
):
    try:
        return replies_service.list_reply_messages(
            db,
            recipient_id,
            include_auto=include_auto,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{recipient_id}/mark")
def mark_reply(
    recipient_id: int,
    body: ReplyMarkRequest,
    db: Session = Depends(get_db),
):
    try:
        recipient = replies_service.mark_reply(
            db,
            recipient_id,
            body.outcome,
            body.notes,
        )
        return replies_service._serialize_reply(recipient)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{recipient_id}/owner-reply")
def mark_owner_reply(
    recipient_id: int,
    body: OwnerReplyRequest,
    db: Session = Depends(get_db),
):
    try:
        recipient = replies_service.mark_owner_reply(db, recipient_id, body.delta)
        return replies_service._serialize_reply(recipient)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{recipient_id}/cooperation")
def mark_cooperation(
    recipient_id: int,
    body: CooperationRequest,
    db: Session = Depends(get_db),
):
    try:
        recipient = replies_service.mark_cooperation(db, recipient_id, body.delta)
        return replies_service._serialize_reply(recipient)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/export")
def export_replies(
    search: str | None = None,
    outcome: str | None = None,
    domains_only: bool = False,
    owner_reply: str | None = None,
    cooperation: str | None = None,
    coop_status: str | None = None,
    metric: str | None = None,
    min_dr: int | None = None,
    min_as: int | None = None,
    has_body: str | None = None,
    db: Session = Depends(get_db),
):
    content = replies_service.export_replies(
        db,
        search,
        outcome,
        domains_only,
        owner_reply,
        cooperation,
        coop_status,
        metric,
        min_dr,
        min_as,
        has_body,
    )
    filename = "reply_domains.csv" if domains_only else "replies_export.csv"
    return StreamingResponse(
        iter([content]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
