"""Startup recovery — reset stale in-flight states after unclean shutdown.

When the process is killed while tasks are running, their DB status stays
"running"/"运行中"/"生成中" forever. This module resets them on startup so they
can be retried or manually restarted.
"""

import logging
from sqlalchemy.orm import Session

from core.models import AiDraft, CrawlBatch, CrawlTask, Plan, PlanRecipient

logger = logging.getLogger(__name__)


def recover_stale_states(db: Session) -> None:
    """Reset all in-flight statuses that cannot survive a process restart."""

    # --- Crawl batches & tasks ---
    stale_batches = (
        db.query(CrawlBatch)
        .filter(CrawlBatch.status == "running")
        .all()
    )
    for batch in stale_batches:
        batch.status = "pending"
        logger.warning("恢复: 抓取批次 #%d running → pending", batch.id)

    stale_tasks = (
        db.query(CrawlTask)
        .filter(CrawlTask.status == "running")
        .all()
    )
    for task in stale_tasks:
        task.status = "pending"
        logger.warning("恢复: 抓取任务 #%d (%s) running → pending", task.id, task.domain)

    # --- Prescreen-AI batch mutex ---
    # CrawlBatch.prescreen_job_status uses {idle,queued,running,done,failed}
    # and the /prescreen-ai endpoint refuses re-entry unless it's in
    # idle/done/failed. If the worker died between "queued"/"running" and
    # the finally-block transition to "done"/"failed", the batch would be
    # locked at 409 forever. Reset to "failed" so the next click can retry.
    stuck_prescreen = (
        db.query(CrawlBatch)
        .filter(CrawlBatch.prescreen_job_status.in_(("queued", "running")))
        .update({"prescreen_job_status": "failed"}, synchronize_session=False)
    )
    if stuck_prescreen:
        logger.warning("恢复: %d 个批次的预筛 AI 任务 queued/running → failed", stuck_prescreen)

    # --- Plans stuck in transient states ---
    # "生成中" → back to "异常" so user can re-trigger generation.
    # We also discard any unfinished AiDrafts for those plans (drafts in
    # "待生成" or "已生成待审核" that the previous generation never finalised),
    # otherwise re-generation would either duplicate them or be blocked by
    # leftover orphans. Approved/sent/discarded drafts are kept untouched.
    generating_plans = (
        db.query(Plan)
        .filter(Plan.status == "生成中")
        .all()
    )
    discarded_drafts = 0
    for plan in generating_plans:
        plan.status = "异常"
        recipient_ids = [
            r.id for r in db.query(PlanRecipient.id)
            .filter(PlanRecipient.plan_id == plan.id)
            .all()
        ]
        if recipient_ids:
            n = (
                db.query(AiDraft)
                .filter(
                    AiDraft.recipient_id.in_(recipient_ids),
                    AiDraft.status.in_(("待生成", "已生成待审核")),
                )
                .update({"status": "已废弃"}, synchronize_session=False)
            )
            discarded_drafts += n or 0
        logger.warning("恢复: 计划 #%d 「%s」 生成中 → 异常 (上次生成被中断)", plan.id, plan.name)
    if discarded_drafts:
        logger.warning("恢复: 废弃 %d 个孤儿草稿 (随中断的计划生成)", discarded_drafts)

    # "运行中" plans: the scheduler will pick them up again automatically
    # in the next delivery cycle, so they stay "运行中" — no reset needed.
    running_plans = (
        db.query(Plan)
        .filter(Plan.status == "运行中")
        .count()
    )
    if running_plans:
        logger.info("恢复: %d 个运行中的计划将由调度器自动恢复投递", running_plans)

    # --- PlanRecipient stuck in 'sending' ---
    # get_next_sendable atomically transitions approved → sending before the
    # SMTP/Graph call. If the process dies between that transition and the
    # success/failure commit, the row is stuck and would never be retried.
    stuck_sending = (
        db.query(PlanRecipient)
        .filter(PlanRecipient.status == "sending")
        .update({"status": "approved"}, synchronize_session=False)
    )
    if stuck_sending:
        logger.warning("恢复: %d 个收件人 sending → approved (上次发送被中断)", stuck_sending)

    if (
        stale_batches or stale_tasks or generating_plans
        or stuck_sending or stuck_prescreen or discarded_drafts
    ):
        db.commit()
        logger.info("启动恢复完成")
