"""Circuit breaker service.

Monitors sender and plan health metrics. Auto-pauses when bounce or failure
rates exceed configured thresholds within a sliding window.
"""

import logging
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import Plan, PlanRecipient, SenderAccount, EventLog

logger = logging.getLogger(__name__)


# Cold-start protection: do not trip breakers on tiny samples where a few bad
# addresses would otherwise pause the whole plan prematurely.
MIN_SENDER_BREAKER_SAMPLES = 30
MIN_PLAN_BREAKER_SAMPLES = 20
AUTO_PAUSE_ENABLED = False


def check_sender_health(db: Session, sender_id: int) -> dict:
    """Check a sender's bounce/failure rates in its configured sliding window.

    Returns: {ok: bool, bounce_rate: float, failure_rate: float, total_recent: int, reason: str|None}
    """
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        return {"ok": False, "bounce_rate": 0, "failure_rate": 0, "total_recent": 0, "reason": "发件邮箱不存在"}

    window = sender.breaker_window_size or 100

    # Get the most recent N recipients sent by this sender
    recent = (
        db.query(PlanRecipient.status)
        .join(Plan, Plan.id == PlanRecipient.plan_id)
        .filter(
            Plan.sender_id == sender_id,
            PlanRecipient.status.in_(["sent", "bounced", "failed", "replied"]),
        )
        .order_by(PlanRecipient.sent_at.desc())
        .limit(window)
        .all()
    )

    total = len(recent)
    if total < MIN_SENDER_BREAKER_SAMPLES:
        # Not enough data to judge
        return {"ok": True, "bounce_rate": 0, "failure_rate": 0, "total_recent": total, "reason": None}

    bounced = sum(1 for r in recent if r[0] == "bounced")
    failed = sum(1 for r in recent if r[0] == "failed")

    bounce_rate = bounced / total
    failure_rate = failed / total

    reasons = []
    ok = True

    if bounce_rate >= (sender.breaker_bounce_threshold or 0.05):
        reasons.append(f"退信率 {bounce_rate:.1%} 超过阈值 {sender.breaker_bounce_threshold:.1%}")
        ok = False

    if failure_rate >= (sender.breaker_failure_threshold or 0.10):
        reasons.append(f"失败率 {failure_rate:.1%} 超过阈值 {sender.breaker_failure_threshold:.1%}")
        ok = False

    return {
        "ok": ok,
        "bounce_rate": bounce_rate,
        "failure_rate": failure_rate,
        "total_recent": total,
        "reason": "; ".join(reasons) if reasons else None,
    }


def check_plan_health(db: Session, plan_id: int) -> dict:
    """Check a plan's bounce/failure rates."""
    plan = db.query(Plan).get(plan_id)
    if not plan:
        return {"ok": False, "bounce_rate": 0, "failure_rate": 0, "total": 0, "reason": "计划不存在"}

    sender = db.query(SenderAccount).get(plan.sender_id)
    window = (sender.breaker_window_size if sender else 100) or 100

    recent = (
        db.query(PlanRecipient.status)
        .filter(
            PlanRecipient.plan_id == plan_id,
            PlanRecipient.status.in_(["sent", "bounced", "failed", "replied"]),
        )
        .order_by(PlanRecipient.sent_at.desc())
        .limit(window)
        .all()
    )

    total = len(recent)
    if total < MIN_PLAN_BREAKER_SAMPLES:
        return {"ok": True, "bounce_rate": 0, "failure_rate": 0, "total": total, "reason": None}

    bounced = sum(1 for r in recent if r[0] == "bounced")
    failed = sum(1 for r in recent if r[0] == "failed")

    bounce_rate = bounced / total
    failure_rate = failed / total

    bounce_threshold = sender.breaker_bounce_threshold if sender else 0.05
    failure_threshold = sender.breaker_failure_threshold if sender else 0.10

    reasons = []
    ok = True

    if bounce_rate >= bounce_threshold:
        reasons.append(f"退信率 {bounce_rate:.1%} 超过阈值 {bounce_threshold:.1%}")
        ok = False
    if failure_rate >= failure_threshold:
        reasons.append(f"失败率 {failure_rate:.1%} 超过阈值 {failure_threshold:.1%}")
        ok = False

    return {
        "ok": ok,
        "bounce_rate": bounce_rate,
        "failure_rate": failure_rate,
        "total": total,
        "reason": "; ".join(reasons) if reasons else None,
    }


def auto_pause_if_needed(db: Session, sender_id: int, plan_id: int) -> bool:
    """Check both sender and plan health after a send. Auto-pause if thresholds exceeded.

    Returns True if the plan was paused.
    """
    sender_health = check_sender_health(db, sender_id)
    plan_health = check_plan_health(db, plan_id)

    if sender_health["ok"] and plan_health["ok"]:
        return False

    plan = db.query(Plan).get(plan_id)
    if not plan or plan.status != "运行中":
        return False

    reasons = []
    if not sender_health["ok"] and sender_health["reason"]:
        reasons.append(f"发件箱熔断: {sender_health['reason']}")
    if not plan_health["ok"] and plan_health["reason"]:
        reasons.append(f"计划熔断: {plan_health['reason']}")

    reason_text = "; ".join(reasons)
    if not AUTO_PAUSE_ENABLED:
        db.add(EventLog(
            event_type="circuit_breaker_warning",
            entity_type="plan",
            entity_id=plan.id,
            message=f"熔断告警（未自动暂停）: {reason_text}",
        ))
        db.commit()
        logger.warning("Circuit breaker warning only for plan %d: %s", plan_id, reason_text)
        return False

    plan.status = "已暂停"
    plan.last_paused_reason = reason_text

    db.add(EventLog(
        event_type="circuit_breaker",
        entity_type="plan",
        entity_id=plan.id,
        message=f"自动熔断暂停: {reason_text}",
    ))
    db.commit()

    logger.warning("Circuit breaker paused plan %d: %s", plan_id, reason_text)
    return True
