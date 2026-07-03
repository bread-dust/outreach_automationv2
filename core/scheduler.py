"""APScheduler setup for delivery and IMAP sync jobs."""

from apscheduler.schedulers.background import BackgroundScheduler

# Pin the scheduler to UTC so cron triggers match our DB timestamps
# (we store everything as naive UTC via datetime.utcnow). Without this,
# APScheduler picks up the host's local tz and 08:00 means different
# things on dev machines vs. the server. Wall-clock send windows are
# applied separately inside outbox.py using each plan's fallback_timezone.
scheduler = BackgroundScheduler(timezone="UTC")


def start_scheduler():
    """Start the scheduler with delivery and sync jobs."""
    from services.delivery import run_delivery_cycle
    from services.sync import run_sync_cycle
    from core.config import SEND_INTERVAL_MINUTES, IMAP_SYNC_INTERVAL_MINUTES

    # coalesce=True: if a delivery/sync run takes longer than the interval
    # (slow SMTP, AI stalls, IMAP timeouts), missed ticks would otherwise pile
    # up and replay back-to-back when the lock releases. Coalescing collapses
    # them into a single run so we don't burst.
    scheduler.add_job(
        run_delivery_cycle,
        "interval",
        minutes=SEND_INTERVAL_MINUTES,
        id="delivery_cycle",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_sync_cycle,
        "interval",
        minutes=IMAP_SYNC_INTERVAL_MINUTES,
        id="sync_cycle",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Daily: auto-promote backup contacts for domains with no reply after 7 days
    def _backup_promotion_job():
        from core.database import SessionLocal
        from services.domain_selection import promote_backup_contacts
        db = SessionLocal()
        try:
            count = promote_backup_contacts(db)
            if count:
                import logging
                logging.getLogger(__name__).info("Backup promotion: promoted %d contacts", count)
        finally:
            db.close()

    scheduler.add_job(
        _backup_promotion_job,
        "cron",
        hour=8, minute=0,  # run daily at 08:00
        id="backup_promotion",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()


def shutdown_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)
