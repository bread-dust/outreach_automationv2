"""Safely re-queue (re-space) stuck/unsent recipients after a sender ban.

When a sending mailbox is blocked (e.g. Microsoft suspends outbound), in-flight
sends fail as *temporary* errors and the recipients stay 'approved' with their
ORIGINAL scheduled_at — which is now in the past. The moment the plan runs
again, the dispatcher sees every one of them as "due now" and fires them in a
burst (throttled only by the hourly cap) — the exact pattern that triggers the
ban in the first place.

This tool fixes that safely:

1. For each target plan, ensure it is NOT 运行中 (pause it first so the live
   dispatcher can't grab a recipient mid-rebuild — get_next_sendable filters on
   status='运行中').
2. Move 已停止 plans to 已暂停 so their approved recipients become resumable.
3. Rebuild the outbox with rebuild_all=True, which re-spaces every 'approved'
   recipient into the FUTURE using the active send-pace profile (default
   'safest': 2–8 min randomized gaps, occasional long breaks, fluctuating
   daily totals). See services/outbox.py.

Plans are left 已暂停 on purpose — you resume them manually when ready.

Usage:
  # dry-run: show what would happen, change nothing
  python scripts/resend_stuck_recipients.py --plans 4,6,12 --dry-run
  # apply
  python scripts/resend_stuck_recipients.py --plans 4,6,12
  # auto-detect every plan on a sender that has past-due approved recipients
  python scripts/resend_stuck_recipients.py --sender mophinx@thehues.com
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.database import SessionLocal  # noqa: E402
from core.models import Plan, PlanRecipient, SenderAccount  # noqa: E402
from services.outbox import (  # noqa: E402
    build_outbox_for_plan,
    _get_pace_profile_name,
    _to_local,
    _get_tz,
)


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--plans", help="Comma-separated plan IDs, e.g. 4,6,12")
    p.add_argument("--sender", help="Auto-detect plans for this sender email")
    p.add_argument("--dry-run", action="store_true",
                   help="Show what would change without writing anything")
    return p.parse_args()


def _approved_stats(db, plan_id: int) -> tuple[int, int]:
    """Return (approved_count, past_due_count) for a plan."""
    now = datetime.utcnow()
    approved = (
        db.query(PlanRecipient)
        .filter(PlanRecipient.plan_id == plan_id,
                PlanRecipient.status == "approved")
        .count()
    )
    past_due = (
        db.query(PlanRecipient)
        .filter(PlanRecipient.plan_id == plan_id,
                PlanRecipient.status == "approved",
                PlanRecipient.scheduled_at.isnot(None),
                PlanRecipient.scheduled_at <= now)
        .count()
    )
    return approved, past_due


def _resolve_plan_ids(db, args) -> list[int]:
    if args.plans:
        return [int(x) for x in args.plans.split(",") if x.strip()]
    if args.sender:
        sender = (
            db.query(SenderAccount)
            .filter(SenderAccount.email == args.sender)
            .first()
        )
        if not sender:
            print(f"找不到发件邮箱: {args.sender}")
            return []
        now = datetime.utcnow()
        rows = (
            db.query(Plan.id)
            .join(PlanRecipient, PlanRecipient.plan_id == Plan.id)
            .filter(Plan.sender_id == sender.id,
                    PlanRecipient.status == "approved",
                    PlanRecipient.scheduled_at <= now)
            .distinct()
            .all()
        )
        return [r[0] for r in rows]
    print("必须指定 --plans 或 --sender")
    return []


def _preview_new_schedule(db, plan_id: int, n: int = 6) -> None:
    plan = db.query(Plan).get(plan_id)
    tz = _get_tz(plan.fallback_timezone or "America/New_York")
    rows = (
        db.query(PlanRecipient.scheduled_at)
        .filter(PlanRecipient.plan_id == plan_id,
                PlanRecipient.status == "approved",
                PlanRecipient.scheduled_at.isnot(None))
        .order_by(PlanRecipient.scheduled_at)
        .all()
    )
    times = [r[0] for r in rows]
    if not times:
        return
    print(f"    新排程前 {min(n, len(times))} 个 (本地时区 {plan.fallback_timezone or 'America/New_York'}):")
    prev = None
    for t in times[:n]:
        local = _to_local(t, tz).replace(tzinfo=None)
        gap = f"  (+{(t - prev).total_seconds()/60:.1f} 分钟)" if prev else ""
        print(f"      {local:%Y-%m-%d %H:%M:%S}{gap}")
        prev = t
    span_h = (times[-1] - times[0]).total_seconds() / 3600
    print(f"    共 {len(times)} 封，跨度约 {span_h:.1f} 小时 "
          f"(约 {span_h/24:.1f} 天)")


def main() -> None:
    args = _parse_args()
    db = SessionLocal()
    try:
        plan_ids = _resolve_plan_ids(db, args)
        if not plan_ids:
            return

        mode = "DRY-RUN（不写入）" if args.dry_run else "应用"
        print(f"=== 重排卡住的收件人 [{mode}] | 节奏档位: {_get_pace_profile_name()} ===\n")

        total_rescheduled = 0
        for pid in plan_ids:
            plan = db.query(Plan).get(pid)
            if not plan:
                print(f"plan {pid}: 不存在，跳过\n")
                continue

            approved, past_due = _approved_stats(db, pid)
            print(f"plan {pid} 「{plan.name}」 状态={plan.status} "
                  f"approved={approved} (其中过期={past_due})")

            if approved == 0:
                print("  无 approved 收件人，跳过\n")
                continue

            # Decide the status transition needed for a safe rebuild.
            new_status = None
            if plan.status == "运行中":
                new_status = "已暂停"  # stop the live dispatcher first
                print("  ⚠️ 计划正在运行 —— 将先暂停以避免重排时与发送线程冲突")
            elif plan.status == "已停止":
                new_status = "已暂停"  # make it resumable
                print("  计划已停止 —— 将改为已暂停，便于你之后恢复")
            elif plan.status not in ("草稿", "已暂停", "待审核"):
                print(f"  状态「{plan.status}」不适合重排，跳过\n")
                continue

            if args.dry_run:
                print(f"  [DRY-RUN] 将{'把状态改为 ' + new_status + ' 并' if new_status else ''}"
                      f"重排 {approved} 个收件人到未来\n")
                continue

            # 1) pause/transition first and COMMIT so the dispatcher (separate
            #    process) stops pulling from this plan before we null times.
            if new_status:
                plan.status = new_status
                db.commit()

            # 2) rebuild_all: clears scheduled_at on approved recipients and
            #    reassigns future, safely-spaced times via the active profile.
            count = build_outbox_for_plan(db, pid, rebuild_all=True)
            total_rescheduled += count
            print(f"  ✅ 已重排 {count} 个收件人，状态={plan.status}")
            _preview_new_schedule(db, pid)
            print()

        if args.dry_run:
            print("DRY-RUN 结束，未做任何修改。去掉 --dry-run 即可应用。")
        else:
            print(f"完成：共重排 {total_rescheduled} 个收件人。"
                  f"相关计划现为「已暂停」，确认无误后到界面手动「恢复」即可安全发送。")
    finally:
        db.close()


if __name__ == "__main__":
    main()
