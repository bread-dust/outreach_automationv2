"""Database migration helpers for SQLite.

Since we use create_all() without Alembic, new columns on existing tables
need manual ALTER TABLE ADD COLUMN statements. SQLite supports ADD COLUMN
but not DROP or RENAME column.

Run on startup after init_db().
"""

import logging
from sqlalchemy import inspect, text

logger = logging.getLogger(__name__)


def _table_exists(engine, table_name: str) -> bool:
    """Check if a table exists in the database."""
    insp = inspect(engine)
    return table_name in insp.get_table_names()


def _column_exists(engine, table_name: str, column_name: str) -> bool:
    """Check if a column already exists in a table."""
    if not _table_exists(engine, table_name):
        return False
    insp = inspect(engine)
    columns = [c["name"] for c in insp.get_columns(table_name)]
    return column_name in columns


def _create_index(engine, table_name: str, column_name: str, index_name: str | None = None) -> None:
    """Create an index on a single column if neither table nor index is missing."""
    if not _table_exists(engine, table_name):
        return
    if not _column_exists(engine, table_name, column_name):
        return
    name = index_name or f"ix_{table_name}_{column_name}"
    insp = inspect(engine)
    existing = {idx["name"] for idx in insp.get_indexes(table_name)}
    if name in existing:
        return
    sql = f"CREATE INDEX {name} ON {table_name}({column_name})"
    with engine.begin() as conn:
        conn.execute(text(sql))
    logger.info("Migration: created index %s on %s(%s)", name, table_name, column_name)


def _create_composite_index(
    engine, table_name: str, columns: list[str], index_name: str | None = None
) -> None:
    """Create a multi-column index if the table and all columns exist."""
    if not _table_exists(engine, table_name):
        return
    for col in columns:
        if not _column_exists(engine, table_name, col):
            return
    name = index_name or f"ix_{table_name}_{'_'.join(columns)}"
    insp = inspect(engine)
    existing = {idx["name"] for idx in insp.get_indexes(table_name)}
    if name in existing:
        return
    cols_sql = ", ".join(columns)
    sql = f"CREATE INDEX {name} ON {table_name}({cols_sql})"
    with engine.begin() as conn:
        conn.execute(text(sql))
    logger.info("Migration: created composite index %s on %s(%s)", name, table_name, cols_sql)


def _add_column(engine, table_name: str, column_name: str, column_type: str, default=None):
    """Add a column to a table if it doesn't exist."""
    if not _table_exists(engine, table_name):
        logger.debug("Migration: table %s does not exist, skipping %s", table_name, column_name)
        return
    if _column_exists(engine, table_name, column_name):
        return
    default_clause = ""
    if default is not None:
        if isinstance(default, str):
            default_clause = f" DEFAULT '{default}'"
        elif isinstance(default, bool):
            default_clause = f" DEFAULT {1 if default else 0}"
        elif isinstance(default, (int, float)):
            default_clause = f" DEFAULT {default}"
    sql = f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}{default_clause}"
    with engine.begin() as conn:
        conn.execute(text(sql))
    logger.info("Migration: added %s.%s (%s)", table_name, column_name, column_type)


def _normalize_graph_sender_hosts(engine) -> None:
    """One-time backfill: enforce the invariant that any Graph sender row
    holds M365 SMTP/IMAP hosts.

    The earlier version only matched Gmail leftovers, but a sender that
    was migrated from a custom password setup (e.g. smtp.zoho.com) to
    microsoft_graph would still leak its old host into provider inference.
    We now snap unconditionally — Graph senders never use SMTP/IMAP at all,
    so any non-M365 value is meaningless data that misleads downstream code.

    Idempotent — re-running on already-clean rows updates nothing.
    """
    if not _table_exists(engine, "sender_account"):
        return
    with engine.begin() as conn:
        result = conn.execute(text("""
            UPDATE sender_account
               SET smtp_host = 'smtp.office365.com',
                   smtp_port = 587
             WHERE auth_method = 'microsoft_graph'
               AND (smtp_host != 'smtp.office365.com' OR smtp_port != 587)
        """))
        smtp_fixed = result.rowcount or 0
        result = conn.execute(text("""
            UPDATE sender_account
               SET imap_host = 'outlook.office365.com',
                   imap_port = 993
             WHERE auth_method = 'microsoft_graph'
               AND (imap_host != 'outlook.office365.com' OR imap_port != 993)
        """))
        imap_fixed = result.rowcount or 0
    if smtp_fixed or imap_fixed:
        logger.info(
            "Migration: normalized %d Graph sender SMTP host(s), %d IMAP host(s)",
            smtp_fixed, imap_fixed,
        )


def _create_reply_message_table(engine):
    """Create reply_message if missing."""
    if _table_exists(engine, "reply_message"):
        return
    sql = """
    CREATE TABLE reply_message (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recipient_id INTEGER NOT NULL,
        message_id VARCHAR(255),
        from_email VARCHAR(255),
        subject VARCHAR(500),
        body_text TEXT,
        snippet TEXT,
        received_at DATETIME NOT NULL,
        created_at DATETIME NOT NULL,
        FOREIGN KEY(recipient_id) REFERENCES plan_recipient(id)
    )
    """
    with engine.begin() as conn:
        conn.execute(text(sql))
        conn.execute(text("CREATE INDEX ix_reply_message_recipient_id ON reply_message(recipient_id)"))
        conn.execute(text("CREATE INDEX ix_reply_message_message_id ON reply_message(message_id)"))
    logger.info("Migration: created reply_message table")


def _repair_misclassified_bounce_replies(engine) -> None:
    """Reclassify obvious mailbox bounce reports that were previously stored
    as normal replies, especially Microsoft 365 non-delivery reports that use
    subjects like '未送达: ...' and sender addresses such as
    MicrosoftExchange...@tenant.
    """
    if not _table_exists(engine, "plan_recipient") or not _table_exists(engine, "reply_message"):
        return
    # Compute pre-condition checks BEFORE opening the transaction. Calling
    # _table_exists() (which goes through inspect(engine)) inside a
    # `with engine.begin()` block is unsafe under SingletonThreadPool —
    # the inspector grabs the same connection, runs a metadata PRAGMA,
    # and that implicit BEGIN/COMMIT silently rolls back the in-progress
    # UPDATE. Doesn't bite the production file-SQLite + QueuePool config,
    # but having stricter ordering keeps tests honest too.
    contact_table_present = _table_exists(engine, "contact")
    with engine.begin() as conn:
        result = conn.execute(text("""
            UPDATE plan_recipient
               SET status = 'bounced',
                   bounced_at = COALESCE(
                       bounced_at,
                       replied_at,
                       (
                           SELECT MAX(rm.received_at)
                             FROM reply_message rm
                            WHERE rm.recipient_id = plan_recipient.id
                       )
                   ),
                   replied_at = NULL,
                   failure_category = COALESCE(failure_category, 'permanent'),
                   delivery_reason = COALESCE(delivery_reason, 'bounce detected')
             WHERE status = 'replied'
               AND EXISTS (
                   SELECT 1
                     FROM reply_message rm
                   WHERE rm.recipient_id = plan_recipient.id
                      AND (
                           INSTR(LOWER(COALESCE(rm.from_email, '')), 'microsoftexchange') > 0
                        OR INSTR(LOWER(COALESCE(rm.from_email, '')), 'postmaster') > 0
                        OR INSTR(LOWER(COALESCE(rm.from_email, '')), 'mailer-daemon') > 0
                        OR INSTR(COALESCE(rm.subject, ''), '未送达') > 0
                        OR INSTR(COALESCE(rm.subject, ''), '无法投递') > 0
                        OR INSTR(COALESCE(rm.subject, ''), '无法送达') > 0
                        OR INSTR(COALESCE(rm.subject, ''), '投递状态通知') > 0
                        OR INSTR(LOWER(COALESCE(rm.subject, '')), 'undeliver') > 0
                        OR INSTR(LOWER(COALESCE(rm.subject, '')), 'delivery status notification') > 0
                        OR INSTR(LOWER(COALESCE(rm.subject, '')), 'mail delivery failed') > 0
                        OR INSTR(LOWER(COALESCE(rm.subject, '')), 'delivery has failed') > 0
                        OR INSTR(LOWER(COALESCE(rm.subject, '')), 'delivery has been delayed') > 0
                        OR INSTR(LOWER(COALESCE(rm.subject, '')), 'delivery failure') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'couldn''t be delivered') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'could not be delivered') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'wasn''t delivered') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'recipient unknown') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'unknown to address') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'mailbox is unavailable') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'diagnostic information for administrators') > 0
                        OR INSTR(LOWER(COALESCE(rm.body_text, '')), 'message expired') > 0
                      )
               )
        """))
        fixed = result.rowcount or 0
        if fixed and contact_table_present:
            conn.execute(text("""
                UPDATE contact
                   SET status = '退信',
                       last_replied_at = NULL
                 WHERE id IN (
                     SELECT DISTINCT pr.contact_id
                       FROM plan_recipient pr
                      WHERE pr.status = 'bounced'
                        AND COALESCE(pr.delivery_reason, '') = 'bounce detected'
                        AND pr.contact_id IS NOT NULL
                 )
            """))
    if fixed:
        logger.info("Migration: reclassified %d misclassified bounce replies", fixed)


def run_migrations(engine):
    """Apply all pending schema migrations."""
    _create_reply_message_table(engine)

    # -----------------------------------------------------------------------
    # Phase A: Email validation fields on staged_contact
    # -----------------------------------------------------------------------
    _add_column(engine, "staged_contact", "normalized_email", "VARCHAR(255)")
    _add_column(engine, "staged_contact", "validation_status", "VARCHAR(20)")
    _add_column(engine, "staged_contact", "validation_score", "INTEGER")
    _add_column(engine, "staged_contact", "validation_reasons", "TEXT")
    _add_column(engine, "staged_contact", "is_disposable", "BOOLEAN", default=False)
    _add_column(engine, "staged_contact", "is_free_provider", "BOOLEAN", default=False)
    _add_column(engine, "staged_contact", "is_role_based", "BOOLEAN", default=False)
    _add_column(engine, "staged_contact", "has_mx_or_mail_dns", "BOOLEAN")
    _add_column(engine, "staged_contact", "domain_mismatch_flag", "BOOLEAN", default=False)

    # Phase B: Crawl enrichment fields on staged_contact
    _add_column(engine, "staged_contact", "page_type", "VARCHAR(50)")
    _add_column(engine, "staged_contact", "page_title", "VARCHAR(500)")
    _add_column(engine, "staged_contact", "page_summary", "TEXT")
    _add_column(engine, "staged_contact", "email_role_tier", "VARCHAR(10)")

    # Phase B: CrawlTask additions
    _add_column(engine, "crawl_task", "sitemap_urls_found", "INTEGER", default=0)
    _add_column(engine, "crawl_task", "target_pages_found", "INTEGER", default=0)

    # -----------------------------------------------------------------------
    # Phase C: Sender profile fields
    # -----------------------------------------------------------------------
    _add_column(engine, "sender_account", "hourly_limit", "INTEGER", default=20)
    _add_column(engine, "sender_account", "min_gap_seconds", "INTEGER", default=60)
    _add_column(engine, "sender_account", "jitter_seconds_min", "INTEGER", default=5)
    _add_column(engine, "sender_account", "jitter_seconds_max", "INTEGER", default=30)
    _add_column(engine, "sender_account", "send_weekdays", "VARCHAR(20)", default="1,2,3,4,5")
    _add_column(engine, "sender_account", "send_window_start", "VARCHAR(5)", default="09:00")
    _add_column(engine, "sender_account", "send_window_end", "VARCHAR(5)", default="17:00")
    _add_column(engine, "sender_account", "same_domain_cooldown_minutes", "INTEGER", default=60)
    _add_column(engine, "sender_account", "breaker_window_size", "INTEGER", default=100)
    _add_column(engine, "sender_account", "breaker_bounce_threshold", "REAL", default=0.05)
    _add_column(engine, "sender_account", "breaker_failure_threshold", "REAL", default=0.10)
    _add_column(engine, "sender_account", "auth_method", "VARCHAR(30)", default="password")
    _add_column(engine, "sender_account", "oauth_provider", "VARCHAR(50)")
    _add_column(engine, "sender_account", "oauth_tenant_id", "VARCHAR(255)")
    _add_column(engine, "sender_account", "oauth_client_id", "VARCHAR(255)")
    _add_column(engine, "sender_account", "oauth_scope", "TEXT")
    _add_column(engine, "sender_account", "oauth_token_expires_at", "DATETIME")
    _add_column(engine, "sender_account", "oauth_connected_at", "DATETIME")
    _add_column(engine, "sender_account", "oauth_account_email", "VARCHAR(255)")
    _add_column(engine, "sender_account", "imap_last_uid", "INTEGER", default=0)
    _add_column(engine, "sender_account", "graph_last_synced_at", "DATETIME")

    # Phase C: Plan additions
    _add_column(engine, "plan", "fallback_timezone", "VARCHAR(50)", default="America/New_York")
    _add_column(engine, "plan", "preflight_status", "VARCHAR(20)")
    _add_column(engine, "plan", "preflight_report", "TEXT")
    _add_column(engine, "plan", "last_paused_reason", "TEXT")
    _add_column(engine, "plan", "is_archived", "BOOLEAN", default=False)
    _add_column(engine, "plan", "archived_at", "DATETIME")
    # AI-draft generation cancellation/restart token; see Plan.generation_token.
    _add_column(engine, "plan", "generation_token", "INTEGER", default=0)
    if _column_exists(engine, "plan", "is_archived"):
        with engine.begin() as conn:
            conn.execute(text("UPDATE plan SET is_archived = 0 WHERE is_archived IS NULL"))
    _create_index(engine, "plan", "is_archived")

    # Phase C: PlanRecipient additions
    _add_column(engine, "plan_recipient", "scheduled_at", "DATETIME")
    _add_column(engine, "plan_recipient", "last_attempt_at", "DATETIME")
    _add_column(engine, "plan_recipient", "next_retry_at", "DATETIME")
    _add_column(engine, "plan_recipient", "smtp_code", "VARCHAR(10)")
    _add_column(engine, "plan_recipient", "failure_category", "VARCHAR(20)")
    _add_column(engine, "plan_recipient", "delivery_reason", "TEXT")
    _add_column(engine, "plan_recipient", "owner_reply_count", "INTEGER", default=0)
    _add_column(engine, "plan_recipient", "owner_last_replied_at", "DATETIME")
    _add_column(engine, "plan_recipient", "sender_snapshot_email", "VARCHAR(255)")
    _add_column(engine, "plan_recipient", "sender_snapshot_auth_method", "VARCHAR(30)")
    _add_column(engine, "plan_recipient", "sender_snapshot_smtp_host", "VARCHAR(255)")
    _add_column(engine, "plan_recipient", "sender_snapshot_imap_host", "VARCHAR(255)")

    # Phase C: BlocklistEntry source
    _add_column(engine, "blocklist_entry", "source", "VARCHAR(30)", default="manual")

    # Auto-reply dedup marker on ReplyMessage. Without this, the Graph
    # cursor's 60s overlap and IMAP UID rescans re-process the same OOO
    # every 10-minute cycle, spamming EventLog.
    _add_column(engine, "reply_message", "is_auto_reply", "BOOLEAN", default=False)

    # -----------------------------------------------------------------------
    # Anti-block: CrawlTask new fields
    # -----------------------------------------------------------------------
    _add_column(engine, "crawl_task", "canonical_host", "VARCHAR(255)")
    _add_column(engine, "crawl_task", "blocked_count", "INTEGER", default=0)
    _add_column(engine, "crawl_task", "blocked_reason_summary", "TEXT")
    # Structured failure taxonomy for funnel analytics (see CrawlFailureCode)
    _add_column(engine, "crawl_task", "failure_code", "VARCHAR(30)")

    # Anti-block: CrawlPageLog new fields
    _add_column(engine, "crawl_page_log", "final_url", "TEXT")
    _add_column(engine, "crawl_page_log", "was_blocked", "BOOLEAN", default=False)
    _add_column(engine, "crawl_page_log", "blocked_reason", "VARCHAR(100)")

    # -----------------------------------------------------------------------
    # Domain primary contact selection: Contact outreach fields
    # -----------------------------------------------------------------------
    _add_column(engine, "contact", "outreach_fit_score", "INTEGER")
    _add_column(engine, "contact", "outreach_fit_level", "VARCHAR(20)")
    _add_column(engine, "contact", "outreach_role_guess", "VARCHAR(100)")
    _add_column(engine, "contact", "outreach_reasoning", "TEXT")
    _add_column(engine, "contact", "outreach_confidence", "REAL")
    _add_column(engine, "contact", "outreach_rank_in_domain", "INTEGER")
    _add_column(engine, "contact", "is_domain_primary", "BOOLEAN", default=False)
    _add_column(engine, "contact", "is_domain_backup", "BOOLEAN", default=False)
    _add_column(engine, "contact", "selection_source", "VARCHAR(20)")
    _add_column(engine, "contact", "manual_priority_lock", "BOOLEAN", default=False)

    # Domain single-touch: PlanRecipient fields
    _add_column(engine, "plan_recipient", "domain_key", "VARCHAR(255)")
    _add_column(engine, "plan_recipient", "selection_rank", "INTEGER")
    _add_column(engine, "plan_recipient", "selection_mode", "VARCHAR(20)")
    _add_column(engine, "plan_recipient", "promoted_from_contact_id", "INTEGER")

    # -----------------------------------------------------------------------
    # Domain Fitness Screening: AiResearchCache fitness fields
    # -----------------------------------------------------------------------
    _add_column(engine, "ai_research_cache", "domain_fitness", "VARCHAR(10)")
    _add_column(engine, "ai_research_cache", "domain_fitness_reason", "TEXT")
    _add_column(engine, "ai_research_cache", "domain_fitness_evidence", "TEXT")
    _add_column(engine, "ai_research_cache", "fitness_override", "VARCHAR(10)")
    _add_column(engine, "ai_research_cache", "fitness_override_by", "VARCHAR(100)")
    _add_column(engine, "ai_research_cache", "fitness_override_at", "DATETIME")

    # -----------------------------------------------------------------------
    # Contact soft delete
    # -----------------------------------------------------------------------
    _add_column(engine, "contact", "is_deleted", "BOOLEAN", default=False)
    _add_column(engine, "contact", "deleted_at", "DATETIME")
    _add_column(engine, "contact", "cooperation_count", "INTEGER", default=0)
    _add_column(engine, "contact", "last_cooperated_at", "DATETIME")
    # Backfill existing rows (ALTER TABLE ADD COLUMN DEFAULT doesn't backfill in SQLite)
    if _column_exists(engine, "contact", "is_deleted"):
        with engine.begin() as conn:
            conn.execute(text("UPDATE contact SET is_deleted = 0 WHERE is_deleted IS NULL"))
    if _column_exists(engine, "contact", "cooperation_count"):
        with engine.begin() as conn:
            conn.execute(text("UPDATE contact SET cooperation_count = 0 WHERE cooperation_count IS NULL"))

    # -----------------------------------------------------------------------
    # Guest post detection: AiResearchCache fields
    # -----------------------------------------------------------------------
    _add_column(engine, "ai_research_cache", "accepts_guest_post", "BOOLEAN")
    _add_column(engine, "ai_research_cache", "guest_post_url", "TEXT")
    _add_column(engine, "ai_research_cache", "guest_post_email", "VARCHAR(255)")

    # Email strategy / outreach playbook fields
    _add_column(engine, "ai_research_cache", "site_intent_type", "VARCHAR(30)")
    _add_column(engine, "ai_research_cache", "site_intent_confidence", "REAL")
    _add_column(engine, "ai_research_cache", "site_intent_evidence_url", "TEXT")
    _add_column(engine, "ai_research_cache", "has_business_page", "BOOLEAN")
    _add_column(engine, "ai_research_cache", "has_submission_page", "BOOLEAN")
    _add_column(engine, "ai_research_cache", "has_pricing_signal", "BOOLEAN")
    _add_column(engine, "ai_research_cache", "email_playbook_type", "VARCHAR(30)")
    _add_column(engine, "ai_research_cache", "money_explicit", "BOOLEAN")
    _add_column(engine, "ai_research_cache", "guest_post_explicit", "BOOLEAN")
    _add_column(engine, "ai_research_cache", "backlink_explicit", "BOOLEAN")
    _add_column(engine, "ai_research_cache", "observation_anchor", "TEXT")
    _add_column(engine, "ai_research_cache", "recommended_cta", "VARCHAR(50)")
    _add_column(engine, "ai_research_cache", "suggested_soft_angles", "TEXT")
    _add_column(engine, "ai_research_cache", "tone_profile", "VARCHAR(30)")

    # Dedicated timestamp for domain_fitness verdict age, independent of
    # updated_at. Used by prescreen_rules' historical AI_UNFIT TTL check.
    _add_column(engine, "ai_research_cache", "domain_fitness_at", "DATETIME")

    # Domain prescreen (Layer 1/2 triage, runs at import time before crawl)
    _add_column(engine, "ai_research_cache", "prescreen_status", "VARCHAR(10)")
    _add_column(engine, "ai_research_cache", "prescreen_reason", "TEXT")
    _add_column(engine, "ai_research_cache", "prescreen_stage", "VARCHAR(10)")
    _add_column(engine, "ai_research_cache", "prescreen_site_guess", "VARCHAR(30)")
    _add_column(engine, "ai_research_cache", "prescreen_confidence", "REAL")
    _add_column(engine, "ai_research_cache", "prescreened_at", "DATETIME")
    _add_column(engine, "ai_research_cache", "prescreen_needs_refresh", "BOOLEAN", default=False)

    # Prescreen grayscale flag on the batch — lets us flip between legacy
    # and v2 import flows without a code change or data rewrite.
    _add_column(engine, "crawl_batch", "prescreen_mode", "VARCHAR(20)", default="legacy")
    # Layer-2 prescreen job mutex + timing.
    _add_column(engine, "crawl_batch", "prescreen_job_status", "VARCHAR(20)", default="idle")
    _add_column(engine, "crawl_batch", "prescreen_job_started_at", "DATETIME")
    _add_column(engine, "crawl_batch", "prescreen_job_finished_at", "DATETIME")

    # Indexes for hot prescreen / fitness lookups (filter / range scans on
    # large ai_research_cache + crawl_batch tables).
    _create_index(engine, "ai_research_cache", "prescreen_status")
    _create_index(engine, "ai_research_cache", "domain_fitness_at")
    _create_index(engine, "crawl_batch", "prescreen_job_status")

    # crawl_task: composite (batch_id, status) is the hot path for the crawl
    # detail page (summary aggregation + paginated/filtered task list) and
    # for every retry/sweep query in api/crawl.py and services/crawler.py.
    # Without it, both endpoints scaled linearly with the *whole* table on
    # each refresh, not just the current batch.
    _create_composite_index(
        engine, "crawl_task", ["batch_id", "status"],
        index_name="ix_crawl_task_batch_status",
    )

    # plan_recipient: hot path for outbox dispatcher, daily-limit counter,
    # plan stats grouping, and reply-sync recipient lookups. Without these
    # indexes every cycle scans the full table.
    _create_composite_index(
        engine, "plan_recipient", ["plan_id", "status"],
        index_name="ix_plan_recipient_plan_status",
    )
    _create_composite_index(
        engine, "plan_recipient", ["status", "scheduled_at"],
        index_name="ix_plan_recipient_status_scheduled",
    )
    _create_composite_index(
        engine, "plan_recipient", ["plan_id", "last_attempt_at"],
        index_name="ix_plan_recipient_plan_last_attempt",
    )

    # delivery_attempt: hourly rate-limit window scan + per-recipient
    # history lookup. Table had ZERO indexes before this.
    _create_index(
        engine, "delivery_attempt", "recipient_id",
        index_name="ix_delivery_attempt_recipient",
    )
    _create_index(
        engine, "delivery_attempt", "attempted_at",
        index_name="ix_delivery_attempt_attempted_at",
    )

    # Stable sender anchor — `sender_snapshot_id` survives later edits to
    # the SenderAccount row's email/host fields, which the email/host
    # snapshots alone do not. Backfill from the existing snapshot_email
    # match below.
    _add_column(engine, "plan_recipient", "sender_snapshot_id", "INTEGER")
    if (
        _table_exists(engine, "plan_recipient")
        and _column_exists(engine, "plan_recipient", "sender_snapshot_id")
        and _column_exists(engine, "plan_recipient", "sender_snapshot_email")
    ):
        with engine.begin() as conn:
            # Best-effort: link snapshot_id to whichever active sender row
            # currently holds the snapshot_email. Rows that no longer match
            # any active sender stay NULL; resolution falls back to email
            # then plan.sender_id (existing behavior).
            conn.execute(text("""
                UPDATE plan_recipient
                   SET sender_snapshot_id = (
                           SELECT sa.id
                             FROM sender_account sa
                            WHERE LOWER(sa.email) = LOWER(plan_recipient.sender_snapshot_email)
                            LIMIT 1
                       )
                 WHERE sender_snapshot_id IS NULL
                   AND sender_snapshot_email IS NOT NULL
            """))

    # Freeze existing sent/replied/bounced recipients to the sender that is
    # currently attached to their plan. This is only a best-effort backfill:
    # if a plan had already been switched before this migration, the original
    # historical sender cannot be reconstructed from current schema. Still,
    # taking a snapshot now prevents any further drift in the replies
    # workbench and exports.
    if _table_exists(engine, "plan_recipient") and _table_exists(engine, "plan") and _table_exists(engine, "sender_account"):
        with engine.begin() as conn:
            conn.execute(text("""
                UPDATE plan_recipient
                   SET sender_snapshot_id = (
                           SELECT sa.id
                             FROM plan p
                             JOIN sender_account sa ON sa.id = p.sender_id
                            WHERE p.id = plan_recipient.plan_id
                       ),
                       sender_snapshot_email = (
                           SELECT sa.email
                             FROM plan p
                             JOIN sender_account sa ON sa.id = p.sender_id
                            WHERE p.id = plan_recipient.plan_id
                       ),
                       sender_snapshot_auth_method = (
                           SELECT sa.auth_method
                             FROM plan p
                             JOIN sender_account sa ON sa.id = p.sender_id
                            WHERE p.id = plan_recipient.plan_id
                       ),
                       sender_snapshot_smtp_host = (
                           SELECT sa.smtp_host
                             FROM plan p
                             JOIN sender_account sa ON sa.id = p.sender_id
                            WHERE p.id = plan_recipient.plan_id
                       ),
                       sender_snapshot_imap_host = (
                           SELECT sa.imap_host
                             FROM plan p
                             JOIN sender_account sa ON sa.id = p.sender_id
                            WHERE p.id = plan_recipient.plan_id
                       )
                 WHERE sent_at IS NOT NULL
                   AND sender_snapshot_email IS NULL
            """))

    # Data fix: Microsoft Graph senders that inherited Gmail SMTP/IMAP
    # defaults from earlier code paths. Graph senders never use SMTP/IMAP,
    # but the columns are NOT NULL so they hold whatever was passed at
    # create time. A "graph + gmail host" combo poisons any downstream
    # provider inference (e.g. the replies-workbench mailbox-search button).
    # Idempotent: only touches rows that still match the bad pattern.
    _normalize_graph_sender_hosts(engine)
    _repair_misclassified_bounce_replies(engine)

    # AI draft quality / rationale fields
    _add_column(engine, "ai_draft", "quality_score", "INTEGER")
    _add_column(engine, "ai_draft", "quality_flags", "TEXT")
    _add_column(engine, "ai_draft", "draft_strategy_reason", "TEXT")
    _add_column(engine, "ai_draft", "observation_used", "TEXT")
    _add_column(engine, "ai_draft", "why_money_is_or_is_not_mentioned", "TEXT")
    _add_column(engine, "ai_draft", "why_guest_post_is_or_is_not_mentioned", "TEXT")
    _add_column(engine, "ai_draft", "cta_used", "VARCHAR(50)")

    # cooperation_record + domain_metric — these are entirely new tables
    # introduced for the cooperation-detail panel on the replies workbench.
    # Base.metadata.create_all() (run by init_db before this) creates them
    # automatically when missing, so no explicit CREATE TABLE here. The
    # explicit log line is just a forward-compat marker — once a future
    # migration needs to backfill or alter these tables, this is where it
    # lands.
    if _table_exists(engine, "cooperation_record"):
        logger.debug("Migration: cooperation_record present (no schema change)")
    if _table_exists(engine, "domain_metric"):
        logger.debug("Migration: domain_metric present (no schema change)")

    logger.info("All migrations applied successfully")
