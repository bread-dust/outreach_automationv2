"""FastAPI router for crawl batch management."""

import csv
import io
import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from core.database import SessionLocal, get_db
from core.models import CrawlBatch, CrawlPageLog, CrawlTask, EventLog, StagedContact
from services.crawler import (
    clear_domain_cooldown,
    clear_pause_flag,
    import_domains,
    parse_csv_domains,
    request_pause_batch,
    run_batch,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class DomainImportBody(BaseModel):
    domains: list[str]
    source_type: str = "manual"
    force_recrawl: bool = False
    # "legacy" = old flow (CrawlTask for every surviving domain);
    # "v2"     = run Layer-1 rule prescreen, skip CrawlTask creation for
    #            rule-rejected domains. Default stays legacy until UI opts in.
    prescreen_mode: str = "legacy"


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/")
def list_batches(page: int = 1, per_page: int = 20, db: Session = Depends(get_db)):
    """List crawl batches with pagination."""
    total = db.query(func.count(CrawlBatch.id)).scalar() or 0
    items = (
        db.query(CrawlBatch)
        .order_by(CrawlBatch.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    # Single GROUP BY across the page's batch_ids replaces the per-row
    # `SELECT SUM(...) WHERE batch_id=?` loop — that was N+1 and got worse
    # at per_page=100/200, since it runs on every list refresh.
    batch_ids = [b.id for b in items]
    emails_by_batch: dict[int, int] = {}
    if batch_ids:
        rows = (
            db.query(
                CrawlTask.batch_id,
                func.coalesce(func.sum(CrawlTask.emails_found), 0),
            )
            .filter(CrawlTask.batch_id.in_(batch_ids))
            .group_by(CrawlTask.batch_id)
            .all()
        )
        emails_by_batch = {bid: int(total_emails or 0) for bid, total_emails in rows}

    result = [
        {
            "id": b.id,
            "source_type": b.source_type,
            "source_filename": b.source_filename,
            "domain_count": b.domain_count,
            "status": b.status,
            "emails_found": emails_by_batch.get(b.id, 0),
            "created_at": b.created_at.isoformat() if b.created_at else None,
            "finished_at": b.finished_at.isoformat() if b.finished_at else None,
        }
        for b in items
    ]
    return {"items": result, "total": total}


@router.post("/")
def create_batch(body: DomainImportBody, db: Session = Depends(get_db)):
    """Create a crawl batch from JSON body with domain list."""
    if not body.domains:
        raise HTTPException(status_code=400, detail="域名列表不能为空")
    result = import_domains(
        db, body.domains,
        source_type=body.source_type,
        force_recrawl=body.force_recrawl,
        prescreen_mode=body.prescreen_mode,
    )
    batch = result["batch"]
    if batch is None:
        skipped_blacklist = result["skipped_blacklist"]
        skipped_existing = result.get("skipped_existing", 0)
        skipped_duplicate_input = result.get("skipped_duplicate_input", 0)
        skipped_prescreen = result.get("skipped_prescreen", 0)
        parts = []
        if skipped_blacklist:
            parts.append(f"黑名单过滤 {skipped_blacklist} 个")
        if skipped_existing:
            parts.append(f"已存在域名跳过 {skipped_existing} 个")
        if skipped_duplicate_input:
            parts.append(f"输入内重复跳过 {skipped_duplicate_input} 个")
        if skipped_prescreen:
            parts.append(f"规则预筛拒绝 {skipped_prescreen} 个")
        detail = "、".join(parts) if parts else "没有可导入的有效域名"
        raise HTTPException(
            status_code=400,
            detail=f"没有新域名可导入：{detail}",
        )
    return {
        "id": batch.id,
        "domain_count": batch.domain_count,
        "skipped_blacklist": result["skipped_blacklist"],
        "skipped_existing": result.get("skipped_existing", 0),
        "skipped_duplicate_input": result.get("skipped_duplicate_input", 0),
        "skipped_prescreen": result.get("skipped_prescreen", 0),
        "prescreen_stats": result.get("prescreen_stats"),
        "prescreen_mode": result.get("prescreen_mode", "legacy"),
        "source_type": body.source_type,
    }


@router.get("/stats")
def get_global_stats(db: Session = Depends(get_db)):
    """Global crawl stats for the page header.

    Replaces a frontend reduce() that summed only the *current page* of
    batches — the labels said "总域名数 / 已完成 / 已发现邮箱" but the
    numbers shifted on every page change. Cheap aggregate over both tables.
    """
    total_batches = db.query(func.count(CrawlBatch.id)).scalar() or 0
    total_domains = db.query(func.coalesce(func.sum(CrawlBatch.domain_count), 0)).scalar() or 0
    completed_batches = (
        db.query(func.count(CrawlBatch.id))
        .filter(CrawlBatch.status == "completed")
        .scalar()
        or 0
    )
    total_emails = db.query(func.coalesce(func.sum(CrawlTask.emails_found), 0)).scalar() or 0
    return {
        "total_batches": int(total_batches),
        "total_domains": int(total_domains),
        "completed_batches": int(completed_batches),
        "total_emails": int(total_emails),
    }


@router.get("/csv-template")
def download_csv_template():
    """Download a sample CSV template with the required 'domain' column."""
    output = io.StringIO()
    output.write("\ufeff")  # BOM for Excel
    writer = csv.writer(output)
    writer.writerow(["domain"])
    writer.writerow(["example.com"])
    writer.writerow(["another-site.org"])
    writer.writerow(["blog.example.net"])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="crawl_template.csv"'},
    )


MAX_CSV_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB — generous for ~500k domain rows


@router.post("/upload-csv")
async def create_batch_csv(
    file: UploadFile = File(...),
    force_recrawl: bool = Form(False),
    prescreen_mode: str = Form("legacy"),
    db: Session = Depends(get_db),
):
    """Create a crawl batch from CSV file upload."""
    # Cap upload size up-front so a malicious / accidental huge file can't
    # exhaust memory in file.read() / parse_csv_domains.
    content = await file.read(MAX_CSV_UPLOAD_BYTES + 1)
    if len(content) > MAX_CSV_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"CSV 文件超过 {MAX_CSV_UPLOAD_BYTES // (1024 * 1024)}MB 上限",
        )
    domains = parse_csv_domains(content)
    if not domains:
        raise HTTPException(status_code=400, detail="CSV中未找到域名，请确认包含domain列")
    result = import_domains(
        db, domains,
        source_type="csv",
        filename=file.filename,
        force_recrawl=force_recrawl,
        prescreen_mode=prescreen_mode,
    )
    batch = result["batch"]
    if batch is None:
        skipped_blacklist = result["skipped_blacklist"]
        skipped_existing = result.get("skipped_existing", 0)
        skipped_duplicate_input = result.get("skipped_duplicate_input", 0)
        skipped_prescreen = result.get("skipped_prescreen", 0)
        parts = []
        if skipped_blacklist:
            parts.append(f"黑名单过滤 {skipped_blacklist} 个")
        if skipped_existing:
            parts.append(f"已存在域名跳过 {skipped_existing} 个")
        if skipped_duplicate_input:
            parts.append(f"输入内重复跳过 {skipped_duplicate_input} 个")
        if skipped_prescreen:
            parts.append(f"规则预筛拒绝 {skipped_prescreen} 个")
        detail = "、".join(parts) if parts else "没有可导入的有效域名"
        raise HTTPException(
            status_code=400,
            detail=f"CSV 中没有新域名可导入：{detail}",
        )
    return {
        "id": batch.id,
        "domain_count": batch.domain_count,
        "skipped_blacklist": result["skipped_blacklist"],
        "skipped_existing": result.get("skipped_existing", 0),
        "skipped_duplicate_input": result.get("skipped_duplicate_input", 0),
        "skipped_prescreen": result.get("skipped_prescreen", 0),
        "prescreen_stats": result.get("prescreen_stats"),
        "prescreen_mode": result.get("prescreen_mode", "legacy"),
        "source_type": "csv",
    }


@router.get("/{batch_id}")
def get_batch(batch_id: int, db: Session = Depends(get_db)):
    """Return batch summary (counts + failure breakdown) only.

    The task list is served separately by ``GET /{batch_id}/tasks`` with
    pagination — the legacy fat response inlined every CrawlTask row, which
    forced the detail page to fetch and re-render 10k+ rows on every refresh.
    Counts here are computed with a single SQL aggregate query instead of
    ``.all()`` + Python ``sum()`` so the cost no longer scales linearly with
    task count.
    """
    batch = db.query(CrawlBatch).get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")

    stats_row = (
        db.query(
            func.coalesce(func.sum(CrawlTask.emails_found), 0).label("emails_found"),
            func.coalesce(func.sum(case((CrawlTask.status == "completed", 1), else_=0)), 0).label("completed"),
            func.coalesce(func.sum(case((CrawlTask.status == "failed", 1), else_=0)), 0).label("failed"),
            func.coalesce(func.sum(case((CrawlTask.status == "blocked", 1), else_=0)), 0).label("blocked"),
            func.coalesce(func.sum(case((CrawlTask.status == "rate_limited", 1), else_=0)), 0).label("rate_limited"),
            func.coalesce(func.sum(case((CrawlTask.status == "skipped_prescreen", 1), else_=0)), 0).label("skipped_prescreen"),
        )
        .filter(CrawlTask.batch_id == batch_id)
        .one()
    )

    # Failure funnel — single GROUP BY instead of a Python loop over all rows.
    failure_breakdown = {
        code: int(cnt)
        for code, cnt in (
            db.query(CrawlTask.failure_code, func.count(CrawlTask.id))
            .filter(
                CrawlTask.batch_id == batch_id,
                CrawlTask.failure_code.isnot(None),
            )
            .group_by(CrawlTask.failure_code)
            .all()
        )
    }

    return {
        "id": batch.id,
        "source_type": batch.source_type,
        "source_filename": batch.source_filename,
        "domain_count": batch.domain_count,
        "status": batch.status,
        "emails_found": int(stats_row.emails_found or 0),
        "completed": int(stats_row.completed or 0),
        "failed": int(stats_row.failed or 0),
        "blocked": int(stats_row.blocked or 0),
        "rate_limited": int(stats_row.rate_limited or 0),
        "skipped_prescreen": int(stats_row.skipped_prescreen or 0),
        "prescreen_mode": batch.prescreen_mode,
        "prescreen_job_status": batch.prescreen_job_status,
        "prescreen_job_started_at": batch.prescreen_job_started_at.isoformat() if batch.prescreen_job_started_at else None,
        "prescreen_job_finished_at": batch.prescreen_job_finished_at.isoformat() if batch.prescreen_job_finished_at else None,
        "failure_breakdown": failure_breakdown,
        "created_at": batch.created_at.isoformat() if batch.created_at else None,
        "finished_at": batch.finished_at.isoformat() if batch.finished_at else None,
    }


@router.get("/{batch_id}/tasks")
def get_batch_tasks(
    batch_id: int,
    page: int = 1,
    per_page: int = 100,
    status: Optional[str] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Paginated task list for a batch, filterable by status / domain search.

    Split out from ``GET /{batch_id}`` so the detail page no longer has to
    fetch every CrawlTask just to render a status badge and a couple of
    counters. Auto-poll loops should hit /{batch_id} (cheap summary) and
    only call this endpoint when the user changes page / filter / explicitly
    refreshes the table.
    """
    if page < 1:
        page = 1
    if per_page < 1:
        per_page = 100
    if per_page > 500:
        per_page = 500

    if db.query(CrawlBatch).get(batch_id) is None:
        raise HTTPException(status_code=404, detail="批次不存在")

    q = db.query(CrawlTask).filter(CrawlTask.batch_id == batch_id)
    if status:
        q = q.filter(CrawlTask.status == status)
    if search:
        q = q.filter(CrawlTask.domain.ilike(f"%{search.strip()}%"))

    total = q.count()
    rows = (
        q.order_by(CrawlTask.id)
        .limit(per_page)
        .offset((page - 1) * per_page)
        .all()
    )

    tasks = [
        {
            "id": t.id,
            "domain": t.domain,
            "status": t.status,
            "failure_code": t.failure_code,
            "canonical_host": t.canonical_host,
            "pages_crawled": t.pages_crawled,
            "emails_found": t.emails_found,
            "blocked_count": t.blocked_count,
            "error_message": t.error_message or t.blocked_reason_summary,
            "last_crawled_at": t.last_crawled_at.isoformat() if t.last_crawled_at else None,
        }
        for t in rows
    ]

    return {
        "batch_id": batch_id,
        "page": page,
        "per_page": per_page,
        "total": total,
        "tasks": tasks,
    }


def _run_prescreen_ai_job(
    batch_id: int,
    batch_size: int,
    skip_if_recent: bool,
    include_skipped: bool,
) -> None:
    """Background worker for POST /{batch_id}/prescreen-ai.

    Opens its own DB session because FastAPI's request-scoped ``db``
    dependency is already closed by the time BackgroundTasks fire.
    Transitions prescreen_job_status queued → running → done/failed so
    the endpoint's mutex knows when it's safe to accept a new request.
    """
    from datetime import datetime
    from services.prescreen import prescreen_batch

    bg_db = SessionLocal()
    job_outcome = "failed"
    try:
        # Transition queued → running. If the row is not in 'queued' (e.g.
        # the batch was deleted, or a manual status reset happened), bail
        # out without doing work.
        started = (
            bg_db.query(CrawlBatch)
            .filter(CrawlBatch.id == batch_id, CrawlBatch.prescreen_job_status == "queued")
            .update(
                {
                    "prescreen_job_status": "running",
                    "prescreen_job_started_at": datetime.utcnow(),
                },
                synchronize_session=False,
            )
        )
        bg_db.commit()
        if started == 0:
            logger.warning(
                "prescreen-ai batch=%d skipped: not in queued state at pickup", batch_id,
            )
            return

        # If include_skipped=True, also sweep previously-rejected tasks so
        # the user can re-examine them after changing prompt/model/rules.
        # We reset those tasks to "pending" and force a refresh on the
        # cache entries so TTL doesn't short-circuit.
        revived_count = 0
        if include_skipped:
            skipped = (
                bg_db.query(CrawlTask)
                .filter(
                    CrawlTask.batch_id == batch_id,
                    CrawlTask.status == "skipped_prescreen",
                )
                .all()
            )
            for t in skipped:
                t.status = "pending"
                from core.models import AiResearchCache as _Cache
                cache = (
                    bg_db.query(_Cache)
                    .filter(_Cache.domain == t.domain)
                    .first()
                )
                if cache:
                    cache.prescreen_needs_refresh = True
                revived_count += 1
            if revived_count:
                bg_db.commit()

        tasks = (
            bg_db.query(CrawlTask)
            .filter(CrawlTask.batch_id == batch_id, CrawlTask.status == "pending")
            .all()
        )
        domains = [t.domain for t in tasks]
        if not domains:
            logger.info("prescreen-ai batch=%d: no pending tasks", batch_id)
            job_outcome = "done"
            return

        logger.info(
            "prescreen-ai batch=%d start: %d domains (revived=%d, skip_if_recent=%s)",
            batch_id, len(domains), revived_count, skip_if_recent,
        )
        results = prescreen_batch(
            bg_db, domains,
            batch_size=batch_size,
            skip_if_recent=skip_if_recent,
        )

        rejected_domains = {d for d, r in results.items() if r.status == "reject"}
        rejected_count = 0
        if rejected_domains:
            for t in tasks:
                if t.domain in rejected_domains:
                    t.status = "skipped_prescreen"
                    rejected_count += 1

        bg_db.add(EventLog(
            event_type="prescreen",
            entity_type="batch",
            entity_id=batch_id,
            message=(
                f"Layer-2 AI processed {len(results)} / {len(tasks)} tasks; "
                f"rejected {rejected_count}, revived {revived_count}"
            ),
        ))
        bg_db.commit()
        job_outcome = "done"
        logger.info(
            "prescreen-ai batch=%d done: rejected=%d revived=%d",
            batch_id, rejected_count, revived_count,
        )
    except Exception:  # noqa: BLE001 — never let a bg job kill the worker silently
        logger.exception("prescreen-ai job failed for batch=%d", batch_id)
        job_outcome = "failed"
    finally:
        # Always land the job in a terminal state so the mutex releases,
        # even if the worker aborted mid-way. Using a separate query in
        # case the prior session was left in a broken transaction.
        try:
            bg_db.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            bg_db.query(CrawlBatch).filter(CrawlBatch.id == batch_id).update(
                {
                    "prescreen_job_status": job_outcome,
                    "prescreen_job_finished_at": datetime.utcnow(),
                },
                synchronize_session=False,
            )
            bg_db.commit()
        except Exception:  # noqa: BLE001
            logger.exception(
                "prescreen-ai batch=%d: failed to write terminal status", batch_id,
            )
        finally:
            bg_db.close()


@router.post("/{batch_id}/prescreen-ai")
def run_prescreen_ai(
    batch_id: int,
    background_tasks: BackgroundTasks,
    body: dict | None = None,
    db: Session = Depends(get_db),
):
    """Queue Layer-2 AI prescreen on a batch (runs in background).

    Fetches each pending task's homepage in parallel (bounded pool),
    classifies them in AI batches of ~30, and flips ``reject`` tasks to
    ``skipped_prescreen`` so ``/start`` ignores them.

    Body (all optional):
        ``batch_size``        — AI batch chunk size (default 30).
        ``skip_if_recent``    — reuse cached Layer-2 verdict if < 30d old
                                and not flagged needs_refresh (default True).
        ``include_skipped``   — also re-examine tasks previously rejected
                                by Layer-2 (default False). Useful after
                                prompt/model changes. Resets those tasks
                                back to pending and forces cache refresh.

    Returns 202 with the job-start summary. Poll GET /{batch_id} to watch
    skipped_prescreen count move as classification progresses.
    """
    batch = db.query(CrawlBatch).get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    if batch.status == "running":
        raise HTTPException(status_code=400, detail="批次正在运行中，请先停止")

    payload = body or {}
    batch_size = int(payload.get("batch_size") or 30)
    skip_if_recent = bool(payload.get("skip_if_recent", True))
    include_skipped = bool(payload.get("include_skipped", False))

    pending_count = (
        db.query(CrawlTask)
        .filter(CrawlTask.batch_id == batch_id, CrawlTask.status == "pending")
        .count()
    )
    skipped_count = 0
    if include_skipped:
        skipped_count = (
            db.query(CrawlTask)
            .filter(
                CrawlTask.batch_id == batch_id,
                CrawlTask.status == "skipped_prescreen",
            )
            .count()
        )

    if pending_count == 0 and skipped_count == 0:
        return {
            "batch_id": batch_id,
            "status": "nothing_to_do",
            "message": "没有待预筛的任务",
        }

    # Mutex: atomically claim the batch for prescreen. The conditional
    # UPDATE only succeeds if prescreen_job_status is one of the terminal
    # states (idle / done / failed); if it's already queued or running,
    # another request beat us to it and we return 409 instead of
    # spawning a duplicate background job that would double-spend AI
    # tokens and race on status writes.
    claimed = (
        db.query(CrawlBatch)
        .filter(
            CrawlBatch.id == batch_id,
            CrawlBatch.prescreen_job_status.in_(("idle", "done", "failed")),
        )
        .update(
            {"prescreen_job_status": "queued"},
            synchronize_session=False,
        )
    )
    db.commit()
    if claimed == 0:
        db.refresh(batch)
        raise HTTPException(
            status_code=409,
            detail=(
                f"已有一个预筛任务在进行中 (状态: {batch.prescreen_job_status})；"
                f"请等待完成或稍后再试"
            ),
        )

    background_tasks.add_task(
        _run_prescreen_ai_job,
        batch_id=batch_id,
        batch_size=batch_size,
        skip_if_recent=skip_if_recent,
        include_skipped=include_skipped,
    )

    return {
        "batch_id": batch_id,
        "status": "queued",
        "message": "Layer-2 已在后台运行，进度请看 GET /{batch_id}",
        "pending_domains": pending_count,
        "reviving_skipped": skipped_count,
        "batch_size": batch_size,
    }


@router.post("/{batch_id}/start")
def start_batch(batch_id: int, db: Session = Depends(get_db)):
    """Start crawling a batch in a background thread.

    Two correctness invariants enforced here, not by run_batch:

    1. Prescreen mutex — if Layer-2 AI prescreen is queued/running for this
       batch, refuse to start. Otherwise the crawl would happily pick up
       pending tasks before prescreen has labeled them, defeating the whole
       point of v2 prescreen.

    2. Atomic claim — the previous "check status, then later flip to running"
       pattern had a multi-second window between the HTTP handler's read and
       run_batch setting status='running' inside its background thread. A
       double-click or two concurrent POSTs both passed the check and both
       spawned run_batch, racing on the same pending tasks. We claim by
       conditional UPDATE here so only one start can win.
    """
    batch = db.query(CrawlBatch).get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    if batch.status == "running":
        raise HTTPException(status_code=400, detail="该批次正在运行中")
    if batch.prescreen_job_status in ("queued", "running"):
        raise HTTPException(
            status_code=409,
            detail="Layer-2 预筛尚未完成，请等待预筛结束再启动抓取",
        )

    # Defensive: drop any stale pause flag so the new run isn't immediately
    # short-circuited by a flag left over from an earlier pause that crashed
    # before run_batch could consume it.
    clear_pause_flag(batch_id)

    # For non-pending batches, reset failed/blocked/rate_limited tasks so they
    # get picked up again — makes "开始" on a finished batch act like retry-all.
    # Paused batches deliberately keep their pending tasks intact so resume
    # only re-runs what hasn't been attempted.
    # Note: skipped_prescreen is intentionally NOT in retry_statuses — those
    # rows must go through Layer-2 prescreen revival via /prescreen-ai
    # (include_skipped=True) instead of being silently re-queued for crawl.
    if batch.status not in ("pending", "paused"):
        retry_statuses = {"failed", "blocked", "rate_limited"}
        stale_tasks = db.query(CrawlTask).filter(
            CrawlTask.batch_id == batch_id,
            CrawlTask.status.in_(retry_statuses),
        ).all()
        for t in stale_tasks:
            # Clear any 429 cooldown so the retry isn't short-circuited by
            # leftover state from the prior run. Pass canonical_host too —
            # 429s usually land there, not on the bare domain.
            clear_domain_cooldown(t.domain, t.canonical_host)
            t.status = "pending"
            t.pages_crawled = 0
            t.emails_found = 0
            t.error_message = None
            t.blocked_count = 0
            t.blocked_reason_summary = None
            t.sitemap_urls_found = 0
            t.target_pages_found = 0
            t.canonical_host = None
            t.failure_code = None
            # Clear old staged contacts and page logs from previous attempt
            db.query(StagedContact).filter(StagedContact.crawl_task_id == t.id).delete()
            db.query(CrawlPageLog).filter(CrawlPageLog.task_id == t.id).delete()

    batch.finished_at = None
    db.commit()

    # Atomic claim. Conditional UPDATE returns the number of matched rows;
    # if 0, another concurrent /start already grabbed this batch (or the
    # prescreen mutex flipped between our read and now). run_batch will
    # find status='running' on entry and proceed normally.
    claimed = (
        db.query(CrawlBatch)
        .filter(
            CrawlBatch.id == batch_id,
            CrawlBatch.status != "running",
            ~CrawlBatch.prescreen_job_status.in_(("queued", "running")),
        )
        .update({"status": "running"}, synchronize_session=False)
    )
    db.commit()
    if claimed == 0:
        raise HTTPException(
            status_code=409,
            detail="该批次已被另一个请求启动，请勿重复点击",
        )

    def _background():
        bg_db = SessionLocal()
        try:
            run_batch(bg_db, batch_id)
        finally:
            bg_db.close()

    t = threading.Thread(target=_background, daemon=True)
    t.start()

    return {"message": "抓取任务已启动", "batch_id": batch_id}


class RetryAllBody(BaseModel):
    scope: str = "failed"  # "failed" or "all"


@router.post("/{batch_id}/pause")
def pause_batch(batch_id: int, db: Session = Depends(get_db)):
    """Request a graceful pause.

    In-flight ``crawl_single_domain`` calls finish to avoid leaving partial
    page logs or leaked Playwright contexts. Tasks that haven't started yet
    stay in ``pending`` so a later POST /start picks them up unchanged.
    """
    batch = db.query(CrawlBatch).get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    if batch.status != "running":
        raise HTTPException(status_code=400, detail=f"当前状态「{batch.status}」不允许暂停")

    request_pause_batch(batch_id)
    db.add(EventLog(
        event_type="crawl",
        entity_type="batch",
        entity_id=batch.id,
        message="Pause requested — in-flight tasks will finish first",
    ))
    db.commit()
    return {"message": "暂停请求已提交，等待运行中的任务结束后生效", "batch_id": batch_id}


@router.post("/{batch_id}/retry-all")
def retry_all_tasks(batch_id: int, body: RetryAllBody, db: Session = Depends(get_db)):
    """Retry all (or just failed) tasks in a batch."""
    batch = db.query(CrawlBatch).get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")

    # Capture pre-claim state so we can fully restore it if we end up
    # bailing out below (e.g. no tasks to retry). The atomic UPDATE
    # rewrites both fields and the in-memory `batch` object loses them
    # after the commit.
    pre_claim_status = batch.status
    pre_claim_finished_at = batch.finished_at

    # Atomic claim — same pattern as /start. Without this, a double-click or
    # two concurrent retry-all requests both pass the `status != running`
    # check, both reset task data, and both spawn run_batch() threads which
    # then race on the same CrawlTask rows (status flips back and forth,
    # duplicate AI research / staged contacts get inserted then deleted, log
    # looks like the batch is "talking to itself"). Conditional UPDATE
    # ensures exactly one request wins.
    claimed = (
        db.query(CrawlBatch)
        .filter(
            CrawlBatch.id == batch_id,
            CrawlBatch.status != "running",
            ~CrawlBatch.prescreen_job_status.in_(("queued", "running")),
        )
        .update({"status": "running", "finished_at": None}, synchronize_session=False)
    )
    db.commit()
    if claimed == 0:
        # Refetch to give a precise error reason
        db.refresh(batch)
        if batch.status == "running":
            raise HTTPException(status_code=409, detail="该批次正在运行中")
        if batch.prescreen_job_status in ("queued", "running"):
            raise HTTPException(status_code=409, detail="预筛任务进行中，请稍后再试")
        raise HTTPException(status_code=409, detail="批次状态已变化，请刷新")

    # Drop any stale pause flag so this fresh run isn't blocked by leftover state.
    clear_pause_flag(batch_id)

    # skipped_prescreen tasks must NEVER be reset directly to pending — that
    # would bypass Layer-2 prescreen entirely. The user has /prescreen-ai
    # (include_skipped=True) for revival, which re-evaluates and only flips
    # back to pending if the AI verdict says "pass/review".
    if body.scope == "all":
        tasks = db.query(CrawlTask).filter(
            CrawlTask.batch_id == batch_id,
            CrawlTask.status != "skipped_prescreen",
        ).all()
    else:
        # "failed" scope includes blocked + rate_limited — all retry-worthy
        tasks = db.query(CrawlTask).filter(
            CrawlTask.batch_id == batch_id,
            CrawlTask.status.in_(["failed", "blocked", "rate_limited"]),
        ).all()

    if not tasks:
        # Roll back the atomic claim FULLY — restore both status and
        # finished_at to their pre-claim values. Earlier version only
        # restored status, leaving a previously-completed batch with
        # finished_at=NULL (a "non-running but unfinished" dirty state
        # that confuses the UI summary cards and stats endpoints).
        db.query(CrawlBatch).filter(CrawlBatch.id == batch_id).update(
            {
                "status": pre_claim_status,
                "finished_at": pre_claim_finished_at,
            },
            synchronize_session=False,
        )
        db.commit()
        raise HTTPException(status_code=400, detail="没有可重试的任务")

    skipped_prescreen_count = (
        db.query(CrawlTask)
        .filter(
            CrawlTask.batch_id == batch_id,
            CrawlTask.status == "skipped_prescreen",
        )
        .count()
    )

    task_ids = []
    for t in tasks:
        if t.status == "running":
            continue
        # Clear old data
        db.query(StagedContact).filter(StagedContact.crawl_task_id == t.id).delete()
        db.query(CrawlPageLog).filter(CrawlPageLog.task_id == t.id).delete()
        clear_domain_cooldown(t.domain, t.canonical_host)
        t.status = "pending"
        t.pages_crawled = 0
        t.emails_found = 0
        t.error_message = None
        t.sitemap_urls_found = 0
        t.target_pages_found = 0
        t.canonical_host = None
        t.blocked_count = 0
        t.blocked_reason_summary = None
        t.failure_code = None
        task_ids.append(t.id)

    # Batch status is already "running" from the atomic claim above; only
    # commit the per-task field resets here. run_batch() will re-confirm
    # status="running" but the claim is what serializes concurrent clicks.
    db.commit()

    # Run in background
    def _background():
        bg_db = SessionLocal()
        try:
            run_batch(bg_db, batch_id)
        finally:
            bg_db.close()

    t = threading.Thread(target=_background, daemon=True)
    t.start()

    scope_label = "全部" if body.scope == "all" else "失败"
    msg = f"已重置 {len(task_ids)} 个{scope_label}任务并开始重新抓取"
    if skipped_prescreen_count and body.scope == "all":
        msg += (
            f"；另有 {skipped_prescreen_count} 个 skipped_prescreen 任务未重置，"
            f"如需复审请调用 /prescreen-ai (include_skipped=true)"
        )
    return {
        "message": msg,
        "count": len(task_ids),
        "skipped_prescreen": skipped_prescreen_count,
    }


@router.post("/{batch_id}/tasks/{task_id}/retry")
def retry_task(batch_id: int, task_id: int, db: Session = Depends(get_db)):
    """Retry a single failed/completed crawl task."""
    task = db.query(CrawlTask).filter(
        CrawlTask.id == task_id, CrawlTask.batch_id == batch_id
    ).first()
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status == "running":
        raise HTTPException(status_code=400, detail="该任务正在运行中")
    if task.status == "skipped_prescreen":
        # Single-task retry must not bypass Layer-2 prescreen for rejected
        # domains. Force the user through the prescreen revival path so the
        # AI verdict has a chance to flip pass/review/reject before crawl.
        raise HTTPException(
            status_code=400,
            detail="该任务已被预筛拒绝，请通过 /prescreen-ai (include_skipped=true) 复审",
        )

    # Cache fields needed AFTER the atomic claim flips status
    domain = task.domain
    canonical_host = task.canonical_host

    # Atomic claim — flip status to "running" only if it isn't already.
    # Without this, two clicks both see status='failed', both reset and
    # spawn worker threads, both threads then call crawl_single_domain()
    # which double-increments attempt_count and races on every write.
    # Reset all the per-task data fields in the same UPDATE so the worker
    # starts from a clean slate.
    claimed = (
        db.query(CrawlTask)
        .filter(
            CrawlTask.id == task_id,
            CrawlTask.batch_id == batch_id,
            ~CrawlTask.status.in_(("running", "skipped_prescreen")),
        )
        .update(
            {
                "status": "running",
                "pages_crawled": 0,
                "emails_found": 0,
                "error_message": None,
                "sitemap_urls_found": 0,
                "target_pages_found": 0,
                "canonical_host": None,
                "blocked_count": 0,
                "blocked_reason_summary": None,
                "failure_code": None,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    if claimed == 0:
        raise HTTPException(status_code=409, detail="任务已在运行或状态已变化，请刷新")

    # Clear old staged contacts and page logs AFTER the claim succeeds.
    # Safe now: status='running' prevents any other request from claiming
    # this task in parallel, so these deletes can't collide with a
    # concurrent re-import or another retry.
    db.query(StagedContact).filter(StagedContact.crawl_task_id == task_id).delete()
    db.query(CrawlPageLog).filter(CrawlPageLog.task_id == task_id).delete()
    clear_domain_cooldown(domain, canonical_host)
    db.commit()

    def _background():
        from services.crawler import crawl_single_domain
        bg_db = SessionLocal()
        try:
            crawl_single_domain(bg_db, task_id)
            # Recompute batch status
            batch = bg_db.query(CrawlBatch).get(batch_id)
            if batch and batch.status in ("completed", "failed", "blocked", "rate_limited"):
                tasks = bg_db.query(CrawlTask).filter(CrawlTask.batch_id == batch_id).all()
                failed = sum(1 for t in tasks if t.status == "failed")
                blocked = sum(1 for t in tasks if t.status == "blocked")
                rate_ltd = sum(1 for t in tasks if t.status == "rate_limited")
                pending = sum(1 for t in tasks if t.status == "pending")
                running = sum(1 for t in tasks if t.status == "running")
                completed = sum(1 for t in tasks if t.status == "completed")
                skipped = sum(1 for t in tasks if t.status == "skipped_prescreen")
                non_success = failed + blocked + rate_ltd
                attempted = len(tasks) - skipped
                if pending > 0 or running > 0:
                    batch.status = "running"
                elif attempted == 0:
                    batch.status = "completed"
                elif non_success == attempted and rate_ltd > 0:
                    batch.status = "rate_limited"
                elif non_success == attempted and blocked > 0:
                    batch.status = "blocked"
                elif failed == attempted:
                    batch.status = "failed"
                else:
                    batch.status = "completed"
                bg_db.commit()
        finally:
            bg_db.close()

    t = threading.Thread(target=_background, daemon=True)
    t.start()

    return {"message": f"域名 {domain} 重新抓取已启动", "task_id": task_id}


@router.get("/{batch_id}/tasks/{task_id}/pages")
def get_task_page_logs(batch_id: int, task_id: int, db: Session = Depends(get_db)):
    """Get the page-by-page crawl log for a single task."""
    task = db.query(CrawlTask).filter(
        CrawlTask.id == task_id, CrawlTask.batch_id == batch_id
    ).first()
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")

    logs = (
        db.query(CrawlPageLog)
        .filter(CrawlPageLog.task_id == task_id)
        .order_by(CrawlPageLog.id)
        .all()
    )
    return {
        "task_id": task_id,
        "domain": task.domain,
        "canonical_host": task.canonical_host,
        "blocked_count": task.blocked_count,
        "pages": [
            {
                "url": log.url,
                "final_url": log.final_url,
                "http_status": log.http_status,
                "fetch_method": log.fetch_method,
                "page_type": log.page_type,
                "emails_found": log.emails_found,
                "was_blocked": log.was_blocked,
                "blocked_reason": log.blocked_reason,
                "skipped_reason": log.skipped_reason,
                "duration_ms": log.duration_ms,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in logs
        ],
    }


@router.delete("/{batch_id}")
def delete_batch(batch_id: int, db: Session = Depends(get_db)):
    """Delete a batch and all related tasks and staged contacts."""
    batch = db.query(CrawlBatch).get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    if batch.status == "running":
        raise HTTPException(status_code=400, detail="无法删除运行中的批次")
    # Layer-2 prescreen runs on its own background executor independent of
    # batch.status, so a batch with status="paused"/"completed" can still
    # have an active prescreen job. Deleting underneath it lets the worker
    # keep writing to a vanished batch (FK errors, partial event logs).
    if batch.prescreen_job_status in ("queued", "running"):
        raise HTTPException(
            status_code=400,
            detail=f"无法删除批次：预筛任务进行中 (状态: {batch.prescreen_job_status})，请先取消或等待完成",
        )

    clear_pause_flag(batch_id)
    db.delete(batch)
    db.commit()
    return {"message": "批次已删除", "batch_id": batch_id}
