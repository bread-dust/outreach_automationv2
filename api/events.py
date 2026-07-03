"""FastAPI router for event log and dashboard statistics endpoints."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from core.database import get_db
from services import events as events_service

router = APIRouter()


def _serialize_event(e) -> dict:
    return {
        "id": e.id,
        "event_type": e.event_type,
        "entity_type": e.entity_type,
        "entity_id": e.entity_id,
        "message": e.message,
        "created_at": e.created_at.strftime("%Y-%m-%d %H:%M:%S") if e.created_at else None,
    }


def _events_to_html(events) -> str:
    """Build an HTML table fragment for HTMX consumption."""
    if not events:
        return '<div class="empty-state"><p>暂无事件记录</p></div>'

    rows = ['<table class="data-table"><thead><tr>'
            '<th>类型</th><th>对象</th><th>ID</th><th>消息</th><th>时间</th>'
            '</tr></thead><tbody>']
    for e in events:
        created = e.created_at.strftime("%m-%d %H:%M") if e.created_at else "-"
        rows.append(
            f"<tr>"
            f"<td><span class='badge'>{e.event_type or '-'}</span></td>"
            f"<td>{e.entity_type or '-'}</td>"
            f"<td>{e.entity_id if e.entity_id is not None else '-'}</td>"
            f"<td>{e.message or '-'}</td>"
            f"<td>{created}</td>"
            f"</tr>"
        )
    rows.append("</tbody></table>")
    return "\n".join(rows)


@router.get("/")
def list_events(
    request: Request,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """Return recent events as HTML fragment (HTMX) or JSON list."""
    events = events_service.get_recent_events(db, limit=limit)

    accept = request.headers.get("accept", "")
    if "text/html" in accept:
        return HTMLResponse(content=_events_to_html(events))

    return [_serialize_event(e) for e in events]


@router.get("/stats")
def dashboard_stats(db: Session = Depends(get_db)):
    """Return aggregated dashboard statistics."""
    return events_service.get_dashboard_stats(db)
