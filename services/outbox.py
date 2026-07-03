"""Outbox queue service.

Manages the outbox queue model where each approved recipient gets a scheduled_at
timestamp. The delivery cycle pulls "due and sendable" entries respecting sender
profile (hourly limit, min gap, jitter, send window, weekday, domain cooldown).
"""

import logging
import math
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, and_
from sqlalchemy.orm import Session

from core.models import Contact, Plan, PlanRecipient, SenderAccount, DeliveryAttempt

logger = logging.getLogger(__name__)


_SENDER_SCHEDULE_STATUSES = ("草稿", "生成中", "待审核", "运行中", "已暂停", "异常")


# ---------------------------------------------------------------------------
# Send-pace profiles
# ---------------------------------------------------------------------------
# Controls how randomly emails are spaced out and how much the daily total
# fluctuates, to avoid the metronomic cadence that gets senders flagged/banned.
#
# Switch profile at runtime via data/settings.json:  {"send_pace": "safest"}
# (no DB migration / restart needed — config.get_setting picks it up by mtime).
#
# Per profile:
#   gap_mean   — average spacing between emails, seconds (drives volume/hour)
#   gap_min    — hard floor on a normal gap, seconds
#   gap_max    — cap on a normal gap before a "break" is added, seconds
#   break_prob — chance any given gap also gets a long human-like pause
#   break_min/break_max — extra seconds added on a break
#   daily_factor — (low, high) random multiplier on the day's send target
PACE_PROFILES = {
    # ~6–10/hour, gaps mostly 2–8 min, occasional 10–20 min breaks.
    "safest": {
        "gap_mean": 300, "gap_min": 90, "gap_max": 900,
        "break_prob": 0.12, "break_min": 600, "break_max": 1200,
        "daily_factor": (0.60, 1.0),
    },
    # ~12–15/hour, gaps ~1.5–5 min, occasional 5–12 min breaks.
    "balanced": {
        "gap_mean": 150, "gap_min": 60, "gap_max": 420,
        "break_prob": 0.08, "break_min": 300, "break_max": 720,
        "daily_factor": (0.75, 1.0),
    },
    # Keeps volume high (~20/hour) but breaks up the fixed-interval pattern.
    "volume": {
        "gap_mean": 75, "gap_min": 45, "gap_max": 180,
        "break_prob": 0.05, "break_min": 180, "break_max": 360,
        "daily_factor": (0.85, 1.0),
    },
}
_DEFAULT_PACE = "safest"


def _get_pace_profile_name() -> str:
    """Return the active send-pace profile name (runtime setting > safest)."""
    try:
        from core.config import get_setting
        name = get_setting("send_pace", _DEFAULT_PACE)
    except Exception:
        name = _DEFAULT_PACE
    return name if name in PACE_PROFILES else _DEFAULT_PACE


def _get_pace_profile() -> dict:
    """Return the active send-pace profile (runtime setting > safest default)."""
    return PACE_PROFILES[_get_pace_profile_name()]


def _human_gap_seconds(profile: dict, base_gap: int) -> float:
    """Generate one human-like gap (seconds) between consecutive sends.

    Uses an exponential draw (memoryless, like real independent human actions)
    instead of the old ``min_gap + small_jitter`` band, which spaced every
    email 65–90s apart — a near-constant cadence spam filters flag. The result
    is a wide, right-skewed spread with occasional long "break" pauses.

    The sender's configured ``min_gap_seconds`` is honored as a hard floor.
    """
    mean = max(profile["gap_mean"], base_gap)
    gap = random.expovariate(1.0 / mean)
    gap = max(profile["gap_min"], base_gap, gap)
    gap = min(profile["gap_max"], gap)
    # Occasionally take a longer "coffee break" so the rhythm isn't uniform.
    if random.random() < profile["break_prob"]:
        gap += random.uniform(profile["break_min"], profile["break_max"])
    return gap


def _daily_volume_factor(plan_id: int, day_key: str, profile: dict) -> float:
    """Per-(plan, day) random multiplier on the daily send target.

    Seeded deterministically by plan + date so the SAME value is used all day
    by both the scheduler (outbox build) and the runtime gate (get_next_sendable)
    — otherwise the cap would jitter every tick. Each day lands on a different
    total so the volume itself isn't a constant fingerprint.
    """
    low, high = profile["daily_factor"]
    rng = random.Random(f"{plan_id}:{day_key}")
    return rng.uniform(low, high)


def _get_tz(tz_name: str):
    """Return a ZoneInfo object for the given timezone name.

    Falls back to UTC if the timezone name is invalid.
    """
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        from zoneinfo import ZoneInfo
        return ZoneInfo("UTC")


def _utc_now_aware() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def _to_local(dt_utc: datetime, tz) -> datetime:
    """Convert a UTC datetime (naive or aware) to target timezone."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    return dt_utc.astimezone(tz)


def _to_utc_naive(dt_local: datetime) -> datetime:
    """Convert a timezone-aware local datetime back to a naive UTC datetime
    (for storage in the DB which uses naive datetimes)."""
    dt_utc = dt_local.astimezone(timezone.utc)
    return dt_utc.replace(tzinfo=None)


def _window_capacity_per_day(sender: SenderAccount) -> int:
    """Best-effort max number of deliveries a sender can fit in one local day."""
    hourly_limit = sender.hourly_limit or 20
    start_h, start_m = _parse_time(sender.send_window_start or "09:00")
    end_h, end_m = _parse_time(sender.send_window_end or "17:00")
    start_minutes = start_h * 60 + start_m
    end_minutes = end_h * 60 + end_m
    window_minutes = end_minutes - start_minutes
    if window_minutes <= 0:
        window_minutes = 8 * 60
    window_hours = max(1, math.ceil(window_minutes / 60))
    return hourly_limit * window_hours


def _success_target_for_plan(
    plan: Plan, sender: SenderAccount, *, day_key: str | None = None
) -> int:
    """Daily success target for the plan.

    When *day_key* ("YYYY-MM-DD") is given, the target is multiplied by a
    per-day random factor (see ``_daily_volume_factor``) so the daily volume
    fluctuates instead of hitting the exact same cap every day.
    """
    physical_cap = _window_capacity_per_day(sender)
    raw_daily = plan.daily_limit or physical_cap
    target = min(raw_daily, physical_cap)
    if day_key is not None:
        factor = _daily_volume_factor(plan.id, day_key, _get_pace_profile())
        target = max(1, int(round(target * factor)))
    return target


def _attempt_limit_for_plan(
    plan: Plan, sender: SenderAccount, *, day_key: str | None = None
) -> int:
    """Daily attempt budget for the plan.

    This is intentionally higher than the success target so immediate failures
    do not consume the whole day's quota. Example: target 50 -> attempt 70.
    """
    target = _success_target_for_plan(plan, sender, day_key=day_key)
    physical_cap = _window_capacity_per_day(sender)
    buffered = max(target + 10, math.ceil(target * 1.4))
    return min(physical_cap, buffered)


def _local_day_bounds_utc_naive(local_dt: datetime) -> tuple[datetime, datetime]:
    """Return [start, end) for the local day as naive UTC datetimes."""
    start_local = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return _to_utc_naive(start_local), _to_utc_naive(end_local)


def get_plan_daily_success_count(db: Session, plan_id: int, local_dt: datetime) -> int:
    """Count successful deliveries for the plan in the current local day.

    Bounces are excluded on purpose: they should not consume the success goal.
    """
    day_start_utc, day_end_utc = _local_day_bounds_utc_naive(local_dt)
    return (
        db.query(func.count(PlanRecipient.id))
        .filter(
            PlanRecipient.plan_id == plan_id,
            PlanRecipient.status.in_(["sent", "replied"]),
            PlanRecipient.sent_at.isnot(None),
            PlanRecipient.sent_at >= day_start_utc,
            PlanRecipient.sent_at < day_end_utc,
        )
        .scalar()
    ) or 0


def get_plan_daily_attempt_count(db: Session, plan_id: int, local_dt: datetime) -> int:
    """Count recipients attempted for the plan in the current local day."""
    day_start_utc, day_end_utc = _local_day_bounds_utc_naive(local_dt)
    return (
        db.query(func.count(PlanRecipient.id))
        .filter(
            PlanRecipient.plan_id == plan_id,
            PlanRecipient.last_attempt_at.isnot(None),
            PlanRecipient.last_attempt_at >= day_start_utc,
            PlanRecipient.last_attempt_at < day_end_utc,
        )
        .scalar()
    ) or 0


# Keep the old name as a compat shim for any callers that still use it
def _get_tz_offset(tz_name: str) -> timedelta:
    """DEPRECATED — prefer _get_tz() + _to_local()/_to_utc_naive()."""
    tz = _get_tz(tz_name)
    return datetime.now(tz).utcoffset() or timedelta(0)


def build_outbox_for_plan(db: Session, plan_id: int, *, rebuild_all: bool = False) -> int:
    """Generate scheduled_at for all approved recipients in a plan.

    Respects sender profile settings: hourly limit, min gap, jitter,
    weekday restrictions, send window, same-domain cooldown.

    Returns the number of recipients scheduled.
    """
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("计划不存在")

    sender = db.query(SenderAccount).get(plan.sender_id)
    if not sender:
        raise ValueError("发件邮箱不存在")

    if rebuild_all:
        (
            db.query(PlanRecipient)
            .filter(
                PlanRecipient.plan_id == plan_id,
                PlanRecipient.status == "approved",
            )
            .update(
                {
                    PlanRecipient.scheduled_at: None,
                    PlanRecipient.next_retry_at: None,
                },
                synchronize_session=False,
            )
        )
        db.flush()

    # Get approved recipients that don't have a scheduled_at yet.
    # Already-scheduled recipients are left untouched so that re-running
    # this function (e.g. after a backup promotion) doesn't overwrite
    # existing send times for other recipients in the same plan.
    recipients = (
        db.query(PlanRecipient)
        .filter(
            PlanRecipient.plan_id == plan_id,
            PlanRecipient.status == "approved",
            PlanRecipient.scheduled_at.is_(None),
        )
        .order_by(PlanRecipient.id)
        .all()
    )

    if not recipients:
        return 0

    # Sender profile params
    min_gap = sender.min_gap_seconds or 60
    hourly_limit = sender.hourly_limit or 20
    pace = _get_pace_profile()
    # Per-day attempt budgets are looked up lazily (and cached) so each day
    # gets its own randomized cap via _daily_volume_factor.
    day_attempt_limits: dict[str, int] = {}

    def _attempt_limit_for_day(day_key: str) -> int:
        if day_key not in day_attempt_limits:
            day_attempt_limits[day_key] = _attempt_limit_for_plan(
                plan, sender, day_key=day_key
            )
        return day_attempt_limits[day_key]

    success_target = _success_target_for_plan(plan, sender)
    raw_daily = plan.daily_limit or success_target
    if raw_daily > success_target:
        logger.info(
            "Plan %d daily_limit %d capped to %d by sender capacity",
            plan_id, raw_daily, success_target,
        )
    logger.info(
        "Plan %d scheduling with success_target=%d (pre-daily-jitter), "
        "pace=%s, attempt_limit varies per day",
        plan_id, success_target, _get_pace_profile_name(),
    )
    send_weekdays = _parse_weekdays(sender.send_weekdays or "1,2,3,4,5")
    window_start = _parse_time(sender.send_window_start or "09:00")
    window_end = _parse_time(sender.send_window_end or "17:00")
    domain_cooldown = sender.same_domain_cooldown_minutes or 60

    # Target timezone for send window evaluation (DST-safe)
    target_tz = _get_tz(plan.fallback_timezone or "America/New_York")

    # Track per-hour counts and per-domain last scheduled time.
    # Pre-load from existing scheduled (but not yet sent) recipients so that
    # incremental calls (e.g. after backup promotion or draft approval) respect
    # the hourly/daily limits and domain cooldown of the existing schedule.
    hour_counts: dict[str, int] = {}  # "YYYY-MM-DD-HH" -> count
    domain_last: dict[str, datetime] = {}  # domain -> last scheduled_at (local tz)
    daily_counts: dict[str, int] = {}  # "YYYY-MM-DD" -> count
    latest_existing_local = None  # track the latest existing scheduled time

    # Pull existing scheduled rows AND the contact.domain in one go.
    # Previously this loop did `db.query(Contact).get(er.contact_id)`
    # per row (line was ~242), giving N+1 SQLs scaled by the sender's
    # full schedule history; on heavy senders that turned a 50ms job
    # into multi-second blocking work on every backup/promote tick.
    existing_rows = (
        db.query(PlanRecipient.scheduled_at, Contact.domain)
        .join(Plan, Plan.id == PlanRecipient.plan_id)
        .join(Contact, Contact.id == PlanRecipient.contact_id)
        .filter(
            Plan.sender_id == plan.sender_id,
            Plan.status.in_(_SENDER_SCHEDULE_STATUSES),
            PlanRecipient.status.in_(["approved", "sent"]),
            PlanRecipient.scheduled_at.isnot(None),
        )
        .all()
    )
    for scheduled_at, domain in existing_rows:
        er_local = _to_local(scheduled_at.replace(tzinfo=None), target_tz) \
            if scheduled_at.tzinfo is None \
            else _to_local(scheduled_at, target_tz)
        hk = er_local.strftime("%Y-%m-%d-%H")
        dk = er_local.strftime("%Y-%m-%d")
        hour_counts[hk] = hour_counts.get(hk, 0) + 1
        daily_counts[dk] = daily_counts.get(dk, 0) + 1

        if domain:
            prev = domain_last.get(domain)
            if prev is None or er_local > prev:
                domain_last[domain] = er_local

        if latest_existing_local is None or er_local > latest_existing_local:
            latest_existing_local = er_local

    # Start scheduling from the later of (now, last existing schedule + gap),
    # so new recipients don't overlap with existing ones.
    cursor = _to_local(_utc_now_aware(), target_tz)
    if latest_existing_local is not None:
        after_last = latest_existing_local + timedelta(seconds=min_gap)
        if after_last > cursor:
            cursor = after_last
    cursor = _advance_to_send_window(cursor, send_weekdays, window_start, window_end)

    # Bulk-load contacts referenced by this batch of approved recipients
    # so the scheduling loop doesn't issue one SELECT per row (the prior
    # `db.query(Contact).get(recipient.contact_id)` was an N+1 hot path).
    contact_ids = [r.contact_id for r in recipients if r.contact_id]
    contact_domain_map: dict[int, str] = {}
    if contact_ids:
        contact_domain_map = {
            cid: domain
            for cid, domain in db.query(Contact.id, Contact.domain)
            .filter(Contact.id.in_(contact_ids))
            .all()
        }

    scheduled = 0
    for recipient in recipients:
        contact_domain = contact_domain_map.get(recipient.contact_id)
        if not contact_domain:
            continue

        # Advance cursor past any constraints
        for _ in range(1000):  # Safety limit
            cursor = _advance_to_send_window(cursor, send_weekdays, window_start, window_end)

            hour_key = cursor.strftime("%Y-%m-%d-%H")
            day_key = cursor.strftime("%Y-%m-%d")

            # Check hourly limit
            if hour_counts.get(hour_key, 0) >= hourly_limit:
                cursor = cursor.replace(minute=0, second=0) + timedelta(hours=1)
                continue

            # Check daily limit (randomized per day so volume fluctuates)
            if daily_counts.get(day_key, 0) >= _attempt_limit_for_day(day_key):
                cursor = cursor.replace(hour=0, minute=0, second=0) + timedelta(days=1)
                continue

            # Check same-domain cooldown
            last_for_domain = domain_last.get(contact_domain)
            if last_for_domain and (cursor - last_for_domain).total_seconds() < domain_cooldown * 60:
                cursor = last_for_domain + timedelta(minutes=domain_cooldown)
                continue

            break
        else:
            # Safety limit exhausted — constraints could not be satisfied
            # within 1000 iterations.  Schedule at cursor anyway so the
            # recipient is not silently dropped, but log a warning.
            logger.warning(
                "Scheduling safety limit reached for plan %d, "
                "contact_id=%d domain=%s — scheduled at best-effort position",
                plan_id, recipient.contact_id, contact_domain,
            )

        # Store scheduled_at as naive UTC for DB
        recipient.scheduled_at = _to_utc_naive(cursor)
        domain_last[contact_domain] = cursor

        hour_key = cursor.strftime("%Y-%m-%d-%H")
        day_key = cursor.strftime("%Y-%m-%d")
        hour_counts[hour_key] = hour_counts.get(hour_key, 0) + 1
        daily_counts[day_key] = daily_counts.get(day_key, 0) + 1
        scheduled += 1

        # Advance cursor by a human-like, widely-randomized gap for the next
        # recipient (replaces the old fixed min_gap + 5–30s jitter band).
        cursor += timedelta(seconds=_human_gap_seconds(pace, min_gap))

    db.commit()
    logger.info("Scheduled %d recipients for plan %d", scheduled, plan_id)
    return scheduled


def get_next_sendable(db: Session, sender_id: int) -> PlanRecipient | None:
    """Get the next due outbox entry for a sender.

    Criteria:
    - Plan is 运行中
    - Recipient status is 'approved'
    - Has scheduled_at <= now
    - Has snapshot_subject and snapshot_body filled
    - Current time is within the sender's send window and weekday constraints

    The send-window check here is the runtime gate — even if a recipient
    is "due" (scheduled_at <= now), we only return it when the sender's
    window is open. This prevents retries from firing outside business hours.

    Recipients without scheduled_at are deliberately ignored: they should
    only get sent after build_outbox_for_plan() has assigned them a time.
    """
    sender = db.query(SenderAccount).get(sender_id)
    if not sender:
        return None

    # Check if we're currently inside the sender's send window.
    # Same sender cannot have multiple running plans at once, so one running
    # plan gives us both the timezone and the daily caps.
    running_plan = (
        db.query(Plan)
        .filter(Plan.sender_id == sender_id, Plan.status == "运行中")
        .first()
    )
    if not running_plan:
        return None

    tz_name = running_plan.fallback_timezone or "UTC"

    local_now = _to_local(_utc_now_aware(), _get_tz(tz_name))
    weekdays = _parse_weekdays(sender.send_weekdays or "1,2,3,4,5")
    window_start = _parse_time(sender.send_window_start or "09:00")
    window_end = _parse_time(sender.send_window_end or "17:00")

    # Is current local time within window?
    if local_now.isoweekday() not in weekdays:
        return None
    start_dt = local_now.replace(hour=window_start[0], minute=window_start[1], second=0, microsecond=0)
    end_dt = local_now.replace(hour=window_end[0], minute=window_end[1], second=0, microsecond=0)
    if local_now < start_dt or local_now >= end_dt:
        return None

    day_key = local_now.strftime("%Y-%m-%d")
    success_target = _success_target_for_plan(running_plan, sender, day_key=day_key)
    if get_plan_daily_success_count(db, running_plan.id, local_now) >= success_target:
        return None

    attempt_limit = _attempt_limit_for_plan(running_plan, sender, day_key=day_key)
    if get_plan_daily_attempt_count(db, running_plan.id, local_now) >= attempt_limit:
        return None

    now = datetime.utcnow()

    recipient = (
        db.query(PlanRecipient)
        .join(Plan, Plan.id == PlanRecipient.plan_id)
        .filter(
            Plan.id == running_plan.id,
            Plan.sender_id == sender_id,
            Plan.status == "运行中",
            PlanRecipient.status == "approved",
            PlanRecipient.scheduled_at.isnot(None),
            PlanRecipient.scheduled_at <= now,
            PlanRecipient.snapshot_subject.isnot(None),
            PlanRecipient.snapshot_body.isnot(None),
        )
        .order_by(PlanRecipient.scheduled_at)
        .first()
    )
    if recipient is None:
        return None

    # Atomically transition approved → sending so a crash between the SMTP/
    # Graph call and the status write in _process_sender can't leave this
    # row re-queueable. If another worker or a stale replica grabbed the
    # same row first, the UPDATE matches 0 rows and we return None.
    updated = (
        db.query(PlanRecipient)
        .filter(
            PlanRecipient.id == recipient.id,
            PlanRecipient.status == "approved",
        )
        .update({"status": "sending"}, synchronize_session=False)
    )
    db.commit()
    if updated == 0:
        return None
    # Refresh can fail (detached instance, transient connection blip). The row
    # is already in 'sending' at this point, so on refresh failure we revert
    # to 'approved' so the next cycle can retry — otherwise the recipient is
    # stuck until startup_recovery runs on the next process restart.
    try:
        db.refresh(recipient)
    except Exception as exc:
        logger.warning(
            "Refresh failed for recipient %d after sending lock; reverting: %s",
            recipient.id, exc,
        )
        try:
            db.query(PlanRecipient).filter(
                PlanRecipient.id == recipient.id,
                PlanRecipient.status == "sending",
            ).update({"status": "approved"}, synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        return None
    return recipient


def reschedule_retry(db: Session, recipient_id: int, *, commit: bool = True) -> None:
    """Reschedule a failed recipient for retry with exponential backoff.

    The retry time is snapped forward into the sender's next valid send
    window so retries never land outside business hours.

    *commit* controls whether to persist immediately. Callers that already
    own the transaction (e.g. delivery._process_sender) pass False so the
    status revert + retry shift land atomically.
    """
    recipient = db.query(PlanRecipient).get(recipient_id)
    if not recipient:
        return

    plan = db.query(Plan).get(recipient.plan_id)
    sender = db.query(SenderAccount).get(plan.sender_id) if plan else None

    # Exponential backoff: 5min, 20min, 80min
    delay_minutes = 5 * (4 ** (recipient.attempt_count - 1))
    delay_minutes = min(delay_minutes, 240)  # Cap at 4 hours

    retry_utc_naive = datetime.utcnow() + timedelta(minutes=delay_minutes)

    # Snap into sender's send window if available (DST-safe)
    if sender and plan:
        target_tz = _get_tz(plan.fallback_timezone or "America/New_York")
        weekdays = _parse_weekdays(sender.send_weekdays or "1,2,3,4,5")
        window_start = _parse_time(sender.send_window_start or "09:00")
        window_end = _parse_time(sender.send_window_end or "17:00")

        # Convert to local, advance to window, convert back to naive UTC
        local_retry = _to_local(retry_utc_naive.replace(tzinfo=timezone.utc), target_tz)
        local_retry = _advance_to_send_window(local_retry, weekdays, window_start, window_end)
        retry_utc_naive = _to_utc_naive(local_retry)

    recipient.next_retry_at = retry_utc_naive
    recipient.scheduled_at = retry_utc_naive
    if commit:
        db.commit()


def preview_delivery_schedule(db: Session, plan_id: int) -> list[dict]:
    """Preview the delivery schedule for a plan.

    Returns list of {contact_email, contact_domain, scheduled_at, scheduled_at_shanghai, status}.
    """
    shanghai_tz = _get_tz("Asia/Shanghai")
    rows = (
        db.query(PlanRecipient, Contact)
        .join(Contact, PlanRecipient.contact_id == Contact.id)
        .filter(PlanRecipient.plan_id == plan_id)
        .order_by(PlanRecipient.scheduled_at.nullslast(), PlanRecipient.id)
        .all()
    )

    return [
        {
            "recipient_id": r.id,
            "contact_email": c.email,
            "contact_domain": c.domain,
            "contact_name": c.name,
            "scheduled_at": r.scheduled_at.isoformat() if r.scheduled_at else None,
            "scheduled_at_shanghai": (
                _to_local(r.scheduled_at, shanghai_tz).replace(tzinfo=None).isoformat()
                if r.scheduled_at else None
            ),
            "status": r.status,
        }
        for r, c in rows
    ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_weekdays(weekdays_str: str) -> set[int]:
    """Parse "1,2,3,4,5" into a set of ISO weekday ints (1=Mon..7=Sun)."""
    try:
        return {int(d.strip()) for d in weekdays_str.split(",") if d.strip()}
    except ValueError:
        return {1, 2, 3, 4, 5}


def _parse_time(time_str: str) -> tuple[int, int]:
    """Parse "09:00" into (hour, minute)."""
    try:
        parts = time_str.split(":")
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return 9, 0


def _advance_to_send_window(
    dt: datetime,
    weekdays: set[int],
    window_start: tuple[int, int],
    window_end: tuple[int, int],
) -> datetime:
    """Advance a datetime to the next valid send window."""
    for _ in range(14):  # Max 2 weeks lookahead
        isoday = dt.isoweekday()
        if isoday not in weekdays:
            # Skip to next day at window start
            dt = dt.replace(hour=window_start[0], minute=window_start[1], second=0, microsecond=0)
            dt += timedelta(days=1)
            continue

        # Check time window
        start_time = dt.replace(hour=window_start[0], minute=window_start[1], second=0, microsecond=0)
        end_time = dt.replace(hour=window_end[0], minute=window_end[1], second=0, microsecond=0)

        if dt < start_time:
            return start_time
        if dt >= end_time:
            # Move to next day
            dt = dt.replace(hour=window_start[0], minute=window_start[1], second=0, microsecond=0)
            dt += timedelta(days=1)
            continue

        return dt

    return dt
