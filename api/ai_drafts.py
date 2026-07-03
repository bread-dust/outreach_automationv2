"""FastAPI router for AI draft generation and management."""

from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.database import SessionLocal, get_db
from core.models import AiDraft, Plan, Template
from services.ai_drafts import (
    PLAN_STATUS_ERROR,
    PLAN_STATUS_GENERATING,
    approve_all_drafts,
    approve_draft,
    bulk_delete_domains_for_unapprovable_drafts,
    delete_domain_for_unapprovable_draft,
    edit_draft,
    generate_drafts_for_plan,
    get_draft_detail,
    get_draft_versions,
    get_drafts_for_plan,
    regenerate_draft,
)
from services.events import log_event

logger = logging.getLogger(__name__)

router = APIRouter()

# Guard against concurrent generation for the same plan.
# The set holds plan IDs currently being generated; the lock serialises
# check-and-add so two requests cannot both pass the guard.
_generating_plans: set[int] = set()
_generating_lock = threading.Lock()


class DraftEdit(BaseModel):
    subject: str
    body_html: str


class BulkDraftDeleteRequest(BaseModel):
    draft_ids: list[int]


@router.get("/plan/{plan_id}")
def api_list_drafts(plan_id: int, status: str | None = None, db: Session = Depends(get_db)):
    """List drafts for a plan, optionally filtered by status."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")
    return get_drafts_for_plan(db, plan_id, status_filter=status)


@router.post("/plan/{plan_id}/generate")
def api_generate_drafts(plan_id: int, db: Session = Depends(get_db)):
    """Trigger AI draft generation for all eligible recipients in a plan."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")

    template = db.query(Template).get(plan.template_id)
    if not template or template.template_type != "ai_outreach":
        raise HTTPException(
            status_code=400,
            detail="仅 AI 外联模板支持草稿生成，静态模板请直接启动计划",
        )

    allowed_statuses = {"草稿", "待审核", "异常"}
    if plan.status not in allowed_statuses:
        raise HTTPException(
            status_code=400,
            detail=f"当前状态 '{plan.status}' 不允许生成草稿",
        )

    # Prevent double-fire: reject if another thread is already generating
    with _generating_lock:
        if plan_id in _generating_plans:
            raise HTTPException(
                status_code=409,
                detail="该计划正在生成草稿中，请勿重复触发",
            )
        _generating_plans.add(plan_id)

    plan.status = PLAN_STATUS_GENERATING
    # Bump generation_token so any straggler workers from a previous run
    # (e.g. after a prior cancel that released the in-process lock without
    # killing the thread) will see the mismatch in their pre-commit
    # check and roll back instead of writing into this fresh run.
    plan.generation_token = (plan.generation_token or 0) + 1
    db.commit()

    log_event(
        db,
        event_type="ai_draft",
        entity_type="plan",
        entity_id=plan_id,
        message="开始生成 AI 草稿",
    )

    def _run():
        session = SessionLocal()
        try:
            generate_drafts_for_plan(session, plan_id)
        except Exception as exc:
            # The previous call may have left the session in a failed-
            # transaction state (e.g. OperationalError from a commit).
            # We MUST rollback before using the session again, otherwise
            # SQLAlchemy raises PendingRollbackError and the plan stays
            # stuck in "生成中" forever.
            try:
                session.rollback()
                plan_row = session.query(Plan).get(plan_id)
                if plan_row:
                    plan_row.status = PLAN_STATUS_ERROR
                    session.commit()
            except Exception as inner:
                logger.error(
                    "Failed to recover plan %d status after error: %s "
                    "(original error: %s)", plan_id, inner, exc,
                )
            try:
                log_event(
                    session,
                    event_type="error",
                    entity_type="plan",
                    entity_id=plan_id,
                    message=f"草稿生成异常: {exc}",
                )
            except Exception:
                logger.error("Failed to log generation error for plan %d", plan_id)
        finally:
            with _generating_lock:
                _generating_plans.discard(plan_id)
            session.close()

    threading.Thread(target=_run, daemon=True).start()
    return {"message": "草稿生成已启动，请稍后刷新查看"}


@router.post("/plan/{plan_id}/cancel-generate")
def api_cancel_generate(plan_id: int, db: Session = Depends(get_db)):
    """Reset a plan stuck in '生成中' back to '异常' so it can be retried.

    This does NOT kill the background thread (Python threads are not
    interruptible), but it resets the DB status so the user is unblocked.
    If the old thread is still running, it will see the status mismatch
    and its final commit will be a no-op or overwritten by a future run.
    """
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")

    if plan.status != PLAN_STATUS_GENERATING:
        raise HTTPException(
            status_code=400,
            detail=f"当前状态 '{plan.status}' 不是生成中，无需取消",
        )

    plan.status = PLAN_STATUS_ERROR
    # Bump the generation_token so any in-flight worker rolls back at
    # its next pre-commit check instead of writing into a plan the
    # user has cancelled.  Python threads aren't interruptible, but this
    # at least prevents stale commits from corrupting the cancelled
    # state.
    plan.generation_token = (plan.generation_token or 0) + 1
    db.commit()

    # Release the concurrency guard so a new generation can start
    with _generating_lock:
        _generating_plans.discard(plan_id)

    log_event(
        db,
        event_type="ai_draft",
        entity_type="plan",
        entity_id=plan_id,
        message="用户手动取消草稿生成",
    )

    return {"message": "已取消生成，计划状态已重置为异常"}


@router.get("/{draft_id}")
def api_draft_detail(draft_id: int, db: Session = Depends(get_db)):
    """Get full detail for a single draft."""
    detail = get_draft_detail(db, draft_id)
    if not detail:
        raise HTTPException(status_code=404, detail="草稿不存在")
    return detail


@router.get("/{draft_id}/versions")
def api_draft_versions(draft_id: int, db: Session = Depends(get_db)):
    """Get all versions for the same recipient as this draft."""
    draft = db.query(AiDraft).get(draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="草稿不存在")
    return get_draft_versions(db, draft.recipient_id)


@router.put("/{draft_id}")
def api_edit_draft(draft_id: int, body: DraftEdit, db: Session = Depends(get_db)):
    """Edit a draft's subject and body."""
    try:
        draft = edit_draft(db, draft_id, subject=body.subject, body_html=body.body_html)
        return {"message": "保存成功", "status": draft.status}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{draft_id}/regenerate")
def api_regenerate_draft(draft_id: int, db: Session = Depends(get_db)):
    """Discard the current draft and generate a fresh one."""
    try:
        new_draft = regenerate_draft(db, draft_id)
        return {
            "message": "重新生成成功",
            "draft_id": new_draft.id,
            "version": new_draft.version,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # pragma: no cover - external dependency path
        raise HTTPException(status_code=500, detail=f"生成失败: {exc}")


@router.post("/{draft_id}/approve")
def api_approve_draft(draft_id: int, db: Session = Depends(get_db)):
    """Approve a single draft."""
    try:
        draft = approve_draft(db, draft_id)
        return {"message": "已批准", "status": draft.status}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/plan/{plan_id}/approve-all")
def api_approve_all(plan_id: int, db: Session = Depends(get_db)):
    """Approve all reviewable drafts for a plan."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")
    count = approve_all_drafts(db, plan_id)
    return {"message": f"已批准 {count} 封草稿", "count": count}


@router.post("/{draft_id}/delete-domain")
def api_delete_unapprovable_draft_domain(draft_id: int, db: Session = Depends(get_db)):
    """Soft-delete the draft domain and active contacts when the draft cannot be approved."""
    try:
        result = delete_domain_for_unapprovable_draft(db, draft_id)
        return {
            "message": (
                f"已删除 {len(result['domains'])} 个域名，"
                f"{result['deleted_contacts']} 个联系方式"
            ),
            **result,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/plan/{plan_id}/delete-unapprovable-domains")
def api_bulk_delete_unapprovable_draft_domains(
    plan_id: int,
    body: BulkDraftDeleteRequest,
    db: Session = Depends(get_db),
):
    """Bulk soft-delete selected unapprovable draft domains and contacts."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="计划不存在")
    try:
        result = bulk_delete_domains_for_unapprovable_drafts(db, plan_id, body.draft_ids)
        return {
            "message": (
                f"已删除 {len(result['domains'])} 个域名，"
                f"{result['deleted_contacts']} 个联系方式"
            ),
            **result,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
