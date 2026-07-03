"""SQLAlchemy ORM models for the outreach automation system."""

from datetime import datetime
from sqlalchemy import (
    Column, Integer, Float, String, Text, Date, DateTime, Boolean, ForeignKey,
    Index, UniqueConstraint,
)
from sqlalchemy.orm import relationship
from .database import Base


# ---------------------------------------------------------------------------
# Crawl
# ---------------------------------------------------------------------------

class CrawlBatch(Base):
    __tablename__ = "crawl_batch"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_type = Column(String(20), nullable=False, default="manual")  # manual / csv / text
    source_filename = Column(String(255), nullable=True)
    domain_count = Column(Integer, nullable=False, default=0)
    status = Column(String(20), nullable=False, default="pending")  # pending / running / paused / completed / failed / blocked / rate_limited
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)
    # Prescreen routing: "legacy" = import goes straight to CrawlTask (old
    # behavior); "v2" = import runs Layer-1 rule prescreen first and skips
    # CrawlTask creation for rule_reject domains. Kept as a per-batch field
    # so a rollback to legacy is immediate and reversible.
    prescreen_mode = Column(String(20), nullable=False, default="legacy")
    # Layer-2 AI prescreen job status. Acts as a mutex on the
    # /prescreen-ai endpoint: a second click while queued/running is
    # refused with 409 instead of spawning a duplicate background job
    # that would double-spend AI tokens and race on status writes.
    #   idle    — never run (or reset)
    #   queued  — endpoint accepted, waiting for BackgroundTasks pickup
    #   running — worker started
    #   done    — last run finished cleanly; may be re-queued
    #   failed  — last run errored; may be re-queued
    prescreen_job_status = Column(String(20), nullable=False, default="idle", index=True)
    prescreen_job_started_at = Column(DateTime, nullable=True)
    prescreen_job_finished_at = Column(DateTime, nullable=True)

    tasks = relationship("CrawlTask", back_populates="batch", cascade="all, delete-orphan")


class CrawlTask(Base):
    __tablename__ = "crawl_task"

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("crawl_batch.id"), nullable=False)
    domain = Column(String(255), nullable=False)
    status = Column(String(20), nullable=False, default="pending")  # pending / running / completed / failed / blocked
    attempt_count = Column(Integer, nullable=False, default=0)
    pages_crawled = Column(Integer, nullable=False, default=0)
    emails_found = Column(Integer, nullable=False, default=0)
    error_message = Column(Text, nullable=True)
    last_crawled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # Phase B: discovery stats
    sitemap_urls_found = Column(Integer, nullable=False, default=0)
    target_pages_found = Column(Integer, nullable=False, default=0)
    # Anti-block: canonical host and block stats
    canonical_host = Column(String(255), nullable=True)
    blocked_count = Column(Integer, nullable=False, default=0)
    blocked_reason_summary = Column(Text, nullable=True)
    # Structured failure taxonomy — see services.crawler.CrawlFailureCode.
    # NULL on success; set to exactly one enum value on any terminal failure
    # so the funnel can be aggregated without parsing error_message strings.
    failure_code = Column(String(30), nullable=True)

    batch = relationship("CrawlBatch", back_populates="tasks")
    staged_contacts = relationship("StagedContact", back_populates="crawl_task", cascade="all, delete-orphan")
    page_logs = relationship("CrawlPageLog", back_populates="task", cascade="all, delete-orphan")

    # Composite index on (batch_id, status) is the workhorse for the crawl
    # detail page: it covers WHERE batch_id=? scoping (leading column) and
    # speeds up status-filtered task lists and the summary aggregation —
    # SQLite can index-only-scan the (batch_id, status) entries without
    # hydrating each row. Without this, every refresh on a 10k-row batch
    # forced a full table scan.
    __table_args__ = (
        Index("ix_crawl_task_batch_status", "batch_id", "status"),
    )


class CrawlPageLog(Base):
    """Per-page fetch log for a crawl task — records every URL attempted."""
    __tablename__ = "crawl_page_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, ForeignKey("crawl_task.id"), nullable=False)
    url = Column(Text, nullable=False)
    final_url = Column(Text, nullable=True)            # after redirects
    http_status = Column(Integer, nullable=True)       # 200, 404, None (connection error)
    fetch_method = Column(String(20), nullable=False, default="requests")  # requests / playwright / skipped
    page_type = Column(String(30), nullable=True)      # contact / about / blog / other
    emails_found = Column(Integer, nullable=False, default=0)
    was_blocked = Column(Boolean, nullable=False, default=False)
    blocked_reason = Column(String(100), nullable=True)
    skipped_reason = Column(String(50), nullable=True)  # disallowed / duplicate / unreachable
    duration_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    task = relationship("CrawlTask", back_populates="page_logs")


# ---------------------------------------------------------------------------
# Staged (review pool)
# ---------------------------------------------------------------------------

class StagedContact(Base):
    __tablename__ = "staged_contact"

    id = Column(Integer, primary_key=True, autoincrement=True)
    crawl_task_id = Column(Integer, ForeignKey("crawl_task.id"), nullable=False)
    email = Column(String(255), nullable=False)
    domain = Column(String(255), nullable=False)
    source_url = Column(Text, nullable=True)
    discovery_count = Column(Integer, nullable=False, default=1)
    contact_form_url = Column(Text, nullable=True)
    social_links = Column(Text, nullable=True)  # JSON array
    name_guess = Column(String(255), nullable=True)
    notes = Column(Text, nullable=True)
    review_status = Column(String(20), nullable=False, default="pending")  # pending / approved / rejected
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # Phase A: email validation fields
    normalized_email = Column(String(255), nullable=True)
    validation_status = Column(String(20), nullable=True)  # 可发 / 谨慎 / 不建议 / 无效
    validation_score = Column(Integer, nullable=True)
    validation_reasons = Column(Text, nullable=True)  # JSON array of reason objects
    is_disposable = Column(Boolean, nullable=False, default=False)
    is_free_provider = Column(Boolean, nullable=False, default=False)
    is_role_based = Column(Boolean, nullable=False, default=False)
    has_mx_or_mail_dns = Column(Boolean, nullable=True)
    domain_mismatch_flag = Column(Boolean, nullable=False, default=False)
    # Phase B: crawl enrichment fields
    page_type = Column(String(50), nullable=True)  # contact/about/write-for-us/advertise/blog/other
    page_title = Column(String(500), nullable=True)
    page_summary = Column(Text, nullable=True)
    email_role_tier = Column(String(10), nullable=True)  # P1/P2/P3/P4

    crawl_task = relationship("CrawlTask", back_populates="staged_contacts")


# ---------------------------------------------------------------------------
# Contacts (approved library)
# ---------------------------------------------------------------------------

class Contact(Base):
    __tablename__ = "contact"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), nullable=False, unique=True)
    domain = Column(String(255), nullable=False)
    name = Column(String(255), nullable=True)
    position = Column(String(255), nullable=True)
    source_url = Column(Text, nullable=True)
    discovery_count = Column(Integer, nullable=False, default=1)
    contact_form_url = Column(Text, nullable=True)
    social_links = Column(Text, nullable=True)  # JSON array
    tags = Column(String(500), nullable=True)  # comma-separated
    notes = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="未触达")
    # 未触达 / 已发送 / 已回复 / 退信 / 无效 / 忽略
    last_sent_at = Column(DateTime, nullable=True)
    last_replied_at = Column(DateTime, nullable=True)
    cooperation_count = Column(Integer, nullable=False, default=0)
    last_cooperated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Soft delete
    is_deleted = Column(Boolean, nullable=False, default=False)
    deleted_at = Column(DateTime, nullable=True)
    # Domain primary contact selection fields
    outreach_fit_score = Column(Integer, nullable=True)         # 0-100 composite score
    outreach_fit_level = Column(String(20), nullable=True)      # high / medium / low
    outreach_role_guess = Column(String(100), nullable=True)    # e.g. "editor", "marketing manager"
    outreach_reasoning = Column(Text, nullable=True)            # AI/rule explanation
    outreach_confidence = Column(Float, nullable=True)          # 0.0-1.0
    outreach_rank_in_domain = Column(Integer, nullable=True)    # 1 = primary, 2+ = backup
    is_domain_primary = Column(Boolean, nullable=False, default=False)
    is_domain_backup = Column(Boolean, nullable=False, default=False)
    selection_source = Column(String(20), nullable=True)        # rules / ai / manual
    manual_priority_lock = Column(Boolean, nullable=False, default=False)

    discoveries = relationship("ContactDiscovery", back_populates="contact", cascade="all, delete-orphan")
    plan_recipients = relationship("PlanRecipient", back_populates="contact")


class ContactDiscovery(Base):
    __tablename__ = "contact_discovery"

    id = Column(Integer, primary_key=True, autoincrement=True)
    contact_id = Column(Integer, ForeignKey("contact.id"), nullable=False)
    crawl_task_id = Column(Integer, ForeignKey("crawl_task.id"), nullable=True)
    source_url = Column(Text, nullable=True)
    discovered_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    contact = relationship("Contact", back_populates="discoveries")


# ---------------------------------------------------------------------------
# Blocklist
# ---------------------------------------------------------------------------

class BlocklistEntry(Base):
    __tablename__ = "blocklist_entry"

    id = Column(Integer, primary_key=True, autoincrement=True)
    entry_type = Column(String(20), nullable=False, default="email")  # email / domain
    value = Column(String(255), nullable=False, unique=True)
    reason = Column(Text, nullable=True)
    source = Column(String(30), nullable=False, default="manual")  # manual / hard_bounce / unsubscribe / invalid_domain
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# Sender accounts
# ---------------------------------------------------------------------------

class SenderAccount(Base):
    __tablename__ = "sender_account"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), nullable=False, unique=True)
    display_name = Column(String(255), nullable=True)
    auth_method = Column(String(30), nullable=False, default="password")  # password / microsoft_graph
    smtp_host = Column(String(255), nullable=False, default="smtp.gmail.com")
    smtp_port = Column(Integer, nullable=False, default=587)
    imap_host = Column(String(255), nullable=False, default="imap.gmail.com")
    imap_port = Column(Integer, nullable=False, default=993)
    credential_ref = Column(String(255), nullable=False)  # keyring service name
    oauth_provider = Column(String(50), nullable=True)  # microsoft_graph
    oauth_tenant_id = Column(String(255), nullable=True)
    oauth_client_id = Column(String(255), nullable=True)
    oauth_scope = Column(Text, nullable=True)
    oauth_token_expires_at = Column(DateTime, nullable=True)
    oauth_connected_at = Column(DateTime, nullable=True)
    oauth_account_email = Column(String(255), nullable=True)
    default_signature = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Phase C: sender profile / sending cadence
    hourly_limit = Column(Integer, nullable=False, default=20)
    min_gap_seconds = Column(Integer, nullable=False, default=60)
    jitter_seconds_min = Column(Integer, nullable=False, default=5)
    jitter_seconds_max = Column(Integer, nullable=False, default=30)
    send_weekdays = Column(String(20), nullable=False, default="1,2,3,4,5")  # 1=Mon..7=Sun
    send_window_start = Column(String(5), nullable=False, default="09:00")
    send_window_end = Column(String(5), nullable=False, default="17:00")
    same_domain_cooldown_minutes = Column(Integer, nullable=False, default=60)
    breaker_window_size = Column(Integer, nullable=False, default=100)
    breaker_bounce_threshold = Column(Float, nullable=False, default=0.05)
    breaker_failure_threshold = Column(Float, nullable=False, default=0.10)
    # IMAP incremental-sync high-water mark. Persisted so a process restart
    # doesn't cause the next sync to re-scan 7 days of mail (and possibly
    # miss messages due to the MAX_GRAPH_SYNC_PAGES cap).
    imap_last_uid = Column(Integer, nullable=False, default=0)
    # Microsoft Graph incremental-sync watermark — the most recent
    # receivedDateTime we successfully processed. Used to bound
    # `$filter=receivedDateTime ge X` so a busy inbox can't silently drop
    # replies past the 5×100 page cap. Stored timezone-naive UTC to
    # match the rest of the codebase (datetime.utcnow()).
    graph_last_synced_at = Column(DateTime, nullable=True)

    site = relationship("Site", back_populates="sender", uselist=False)


# ---------------------------------------------------------------------------
# Sites
# ---------------------------------------------------------------------------

class Site(Base):
    __tablename__ = "site"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    url = Column(String(500), nullable=False)
    sender_id = Column(Integer, ForeignKey("sender_account.id"), nullable=True)
    brand_description = Column(Text, nullable=True)
    sender_name_override = Column(String(255), nullable=True)
    sender_signature_override = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    sender = relationship("SenderAccount", back_populates="site")
    templates = relationship("Template", back_populates="site")
    plans = relationship("Plan", back_populates="site")


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

class Template(Base):
    __tablename__ = "template"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    template_type = Column(String(50), nullable=False, default="static")  # static / ai_outreach
    site_id = Column(Integer, ForeignKey("site.id"), nullable=True)  # optional binding
    # --- Static template fields ---
    subject_template = Column(String(500), nullable=True)  # required for static, optional for ai
    body_html = Column(Text, nullable=True)  # required for static, optional for ai
    # --- AI outreach strategy fields ---
    ai_goal = Column(Text, nullable=True)  # e.g. "Guest Post / 外链合作"
    ai_tone = Column(String(100), nullable=True)  # e.g. "professional-friendly"
    ai_length_target = Column(String(50), nullable=True)  # e.g. "150-250 words"
    ai_cta_rule = Column(Text, nullable=True)  # e.g. "一个明确的合作邀请 CTA"
    ai_forbidden_phrases = Column(Text, nullable=True)  # comma or newline separated
    ai_variation_level = Column(String(20), nullable=True, default="medium")  # low / medium / high
    ai_extra_instructions = Column(Text, nullable=True)  # freeform instructions for AI
    # ---
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    site = relationship("Site", back_populates="templates")


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

class Plan(Base):
    __tablename__ = "plan"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    site_id = Column(Integer, ForeignKey("site.id"), nullable=False)
    sender_id = Column(Integer, ForeignKey("sender_account.id"), nullable=False)
    template_id = Column(Integer, ForeignKey("template.id"), nullable=False)
    # For static templates, store snapshot at plan creation
    template_snapshot_subject = Column(String(500), nullable=True)
    template_snapshot_body = Column(Text, nullable=True)
    interval_minutes = Column(Integer, nullable=False, default=5)
    daily_limit = Column(Integer, nullable=False, default=50)
    status = Column(String(20), nullable=False, default="草稿")
    # 草稿 / 生成中 / 待审核 / 运行中 / 已暂停 / 已停止 / 已完成 / 异常
    total_recipients = Column(Integer, nullable=False, default=0)
    sent_count = Column(Integer, nullable=False, default=0)
    sent_today = Column(Integer, nullable=False, default=0)
    sent_today_date = Column(String(10), nullable=True)  # YYYY-MM-DD for daily reset
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Phase C: delivery enhancements
    fallback_timezone = Column(String(50), nullable=False, default="America/New_York")
    preflight_status = Column(String(20), nullable=True)  # pending / passed / failed
    preflight_report = Column(Text, nullable=True)  # JSON
    last_paused_reason = Column(Text, nullable=True)
    is_archived = Column(Boolean, nullable=False, default=False)
    archived_at = Column(DateTime, nullable=True)
    # Monotonic counter incremented every time a generate / cancel-generate
    # happens. Background AI-draft workers capture this at submit time and
    # re-check it before each commit; if it has changed, the generation
    # was cancelled or restarted by the user, and the worker rolls back
    # rather than racing the new run. Without this, the previous code
    # produced "failed + 已生成待审核" contradictory states whenever a
    # cancel/timeout fired while a worker's AI call was still in flight.
    generation_token = Column(Integer, nullable=False, default=0)

    site = relationship("Site", back_populates="plans")
    sender = relationship("SenderAccount")
    template = relationship("Template")
    recipients = relationship("PlanRecipient", back_populates="plan", cascade="all, delete-orphan")


class PlanRecipient(Base):
    __tablename__ = "plan_recipient"

    id = Column(Integer, primary_key=True, autoincrement=True)
    plan_id = Column(Integer, ForeignKey("plan.id"), nullable=False)
    contact_id = Column(Integer, ForeignKey("contact.id"), nullable=False)
    # For static plans: rendered at plan creation; for AI plans: copied from approved draft before send
    snapshot_subject = Column(String(500), nullable=True)
    snapshot_body = Column(Text, nullable=True)
    # Sender snapshot at first successful send. Replies workbench and other
    # historical views must not drift when the plan/site/sender is edited
    # later or the plan is switched to a different sender.
    #
    # `sender_snapshot_id` is the primary anchor — it survives any later
    # edit to the SenderAccount row's email/host fields. Email/host
    # snapshots remain for human-readable display and as a fallback when
    # the sender row was hard-deleted (FK then NULL via SET NULL).
    sender_snapshot_id = Column(
        Integer, ForeignKey("sender_account.id", ondelete="SET NULL"), nullable=True
    )
    sender_snapshot_email = Column(String(255), nullable=True)
    sender_snapshot_auth_method = Column(String(30), nullable=True)
    sender_snapshot_smtp_host = Column(String(255), nullable=True)
    sender_snapshot_imap_host = Column(String(255), nullable=True)
    status = Column(String(20), nullable=False, default="pending")
    # pending / approved / sent / replied / bounced / failed
    attempt_count = Column(Integer, nullable=False, default=0)
    error_message = Column(Text, nullable=True)
    sent_at = Column(DateTime, nullable=True)
    replied_at = Column(DateTime, nullable=True)
    bounced_at = Column(DateTime, nullable=True)
    gmail_message_id = Column(String(255), nullable=True)
    gmail_thread_id = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # Phase C: outbox scheduling and error tracking
    scheduled_at = Column(DateTime, nullable=True)
    last_attempt_at = Column(DateTime, nullable=True)
    next_retry_at = Column(DateTime, nullable=True)
    smtp_code = Column(String(10), nullable=True)
    failure_category = Column(String(20), nullable=True)  # temporary / permanent
    delivery_reason = Column(Text, nullable=True)
    owner_reply_count = Column(Integer, nullable=False, default=0)
    owner_last_replied_at = Column(DateTime, nullable=True)
    # Domain-level single-touch fields
    domain_key = Column(String(255), nullable=True)         # target domain for dedup
    selection_rank = Column(Integer, nullable=True)          # 1=primary, 2+=backup
    selection_mode = Column(String(20), nullable=True)       # primary / backup / manual
    promoted_from_contact_id = Column(Integer, nullable=True)  # previous contact when auto-promoted

    plan = relationship("Plan", back_populates="recipients")
    contact = relationship("Contact", back_populates="plan_recipients")
    drafts = relationship("AiDraft", back_populates="recipient", cascade="all, delete-orphan")
    reply_messages = relationship("ReplyMessage", back_populates="recipient", cascade="all, delete-orphan")

    # Hot-path indexes — without these the outbox dispatcher, daily-limit
    # counter, plan stats, and reply sync all degrade to full table scans
    # as plan_recipient grows.
    #   (plan_id, status)        — outbox build (status='approved' filter),
    #                              get_plan_stats (GROUP BY status), every
    #                              per-plan recipient lookup.
    #   (status, scheduled_at)   — outbox dispatcher hot loop scanning
    #                              "approved + scheduled_at <= now"
    #                              across all plans for a sender.
    #   (plan_id, last_attempt_at) — get_plan_daily_attempt_count's
    #                              per-day window count.
    __table_args__ = (
        UniqueConstraint("plan_id", "contact_id", name="uq_plan_contact"),
        Index("ix_plan_recipient_plan_status", "plan_id", "status"),
        Index("ix_plan_recipient_status_scheduled", "status", "scheduled_at"),
        Index("ix_plan_recipient_plan_last_attempt", "plan_id", "last_attempt_at"),
    )


# ---------------------------------------------------------------------------
# AI Research Cache
# ---------------------------------------------------------------------------

class AiResearchCache(Base):
    __tablename__ = "ai_research_cache"

    id = Column(Integer, primary_key=True, autoincrement=True)
    domain = Column(String(255), nullable=False, unique=True)
    language = Column(String(20), nullable=True)  # detected primary language
    site_summary = Column(Text, nullable=True)  # AI-generated site summary
    cooperation_angles = Column(Text, nullable=True)  # JSON array of angle objects
    key_pages = Column(Text, nullable=True)  # JSON array of notable URLs
    source_urls = Column(Text, nullable=True)  # JSON array of URLs AI referenced
    raw_response = Column(Text, nullable=True)  # full AI response for debug
    model_used = Column(String(100), nullable=True)
    needs_refresh = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Domain fitness screening
    domain_fitness = Column(String(10), nullable=True)       # fit / maybe / unfit
    domain_fitness_reason = Column(Text, nullable=True)      # AI explanation
    # Concrete evidence backing the fitness verdict — URL or structural quote
    # like "nav: curtains" / "footer: advertise with us". When verdict is
    # "unfit" but evidence is empty or unstructured, research_domain() demotes
    # to "maybe" so a low-confidence rejection doesn't poison the prescreen
    # reuse window (services/prescreen.py:AI_UNFIT_REUSE_DAYS).
    domain_fitness_evidence = Column(Text, nullable=True)
    # Exact moment domain_fitness was set by deep research. Distinct from
    # updated_at (which advances on any row write, e.g. prescreen updates)
    # so the "historical AI_UNFIT" TTL in prescreen_rules measures actual
    # fitness verdict age, not arbitrary row touches.
    domain_fitness_at = Column(DateTime, nullable=True, index=True)
    fitness_override = Column(String(10), nullable=True)     # manual override value
    fitness_override_by = Column(String(100), nullable=True)
    fitness_override_at = Column(DateTime, nullable=True)

    # Layer-1/2 prescreen — populated at import time, before any crawl.
    # domain_fitness above is the *post-deep-research* verdict; these
    # fields are the cheap up-front triage that decides whether we spend
    # crawl budget on the domain at all.
    prescreen_status = Column(String(10), nullable=True, index=True)  # pass / review / reject
    prescreen_reason = Column(Text, nullable=True)              # rule name or AI explanation
    prescreen_stage = Column(String(10), nullable=True)         # rule / ai / manual
    prescreen_site_guess = Column(String(30), nullable=True)    # editorial / ecommerce / competitor / marketplace / ugc / unknown
    prescreen_confidence = Column(Float, nullable=True)         # 0.0-1.0
    prescreened_at = Column(DateTime, nullable=True)
    # Set by Layer-3 deep-crawl evidence that contradicts the cached
    # verdict (e.g. prescreen=reject but crawler found /blog with fresh
    # posts). Triggers a re-run of Layer 2 on next import.
    prescreen_needs_refresh = Column(Boolean, nullable=False, default=False)

    # Guest post / direct submission detection
    accepts_guest_post = Column(Boolean, nullable=True)         # site accepts submissions
    guest_post_url = Column(Text, nullable=True)                # write-for-us / submission page
    guest_post_email = Column(String(255), nullable=True)       # submission email if found
    # Email strategy / outreach playbook fields
    site_intent_type = Column(String(30), nullable=True)        # direct_submit / business_collab / exploratory / reject / manual_review
    site_intent_confidence = Column(Float, nullable=True)       # 0.0-1.0
    site_intent_evidence_url = Column(Text, nullable=True)
    has_business_page = Column(Boolean, nullable=True)
    has_submission_page = Column(Boolean, nullable=True)
    has_pricing_signal = Column(Boolean, nullable=True)
    email_playbook_type = Column(String(30), nullable=True)     # business_collab / exploratory / direct_submit / reject / manual_review
    money_explicit = Column(Boolean, nullable=True)
    guest_post_explicit = Column(Boolean, nullable=True)
    backlink_explicit = Column(Boolean, nullable=True)
    observation_anchor = Column(Text, nullable=True)
    recommended_cta = Column(String(50), nullable=True)         # ask_pricing / ask_formats / ask_accepts_collab / direct_submit
    suggested_soft_angles = Column(Text, nullable=True)         # JSON array of light direction strings
    tone_profile = Column(String(30), nullable=True)            # business_direct / media_formal / blogger_warm / intl_bilingual / neutral

    @property
    def effective_fitness(self) -> str | None:
        """Return override fitness if set, otherwise AI fitness."""
        return self.fitness_override or self.domain_fitness


# ---------------------------------------------------------------------------
# AI Drafts
# ---------------------------------------------------------------------------

class AiDraft(Base):
    __tablename__ = "ai_draft"

    id = Column(Integer, primary_key=True, autoincrement=True)
    recipient_id = Column(Integer, ForeignKey("plan_recipient.id"), nullable=False)
    version = Column(Integer, nullable=False, default=1)
    subject = Column(String(500), nullable=True)
    body_html = Column(Text, nullable=True)
    research_summary = Column(Text, nullable=True)  # AI's rationale / cited evidence
    language = Column(String(20), nullable=True)
    angle_label = Column(String(100), nullable=True)  # which angle was used
    source_urls = Column(Text, nullable=True)  # JSON array
    model_used = Column(String(100), nullable=True)
    generation_params = Column(Text, nullable=True)  # JSON: template strategy snapshot
    quality_score = Column(Integer, nullable=True)
    quality_flags = Column(Text, nullable=True)  # JSON array
    draft_strategy_reason = Column(Text, nullable=True)
    observation_used = Column(Text, nullable=True)
    why_money_is_or_is_not_mentioned = Column(Text, nullable=True)
    why_guest_post_is_or_is_not_mentioned = Column(Text, nullable=True)
    cta_used = Column(String(50), nullable=True)
    status = Column(String(30), nullable=False, default="待生成")
    # 待生成 / 已生成待审核 / 已人工修改 / 已批准待发送 / 已发送 / 已废弃
    edited_by_human = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    recipient = relationship("PlanRecipient", back_populates="drafts")


# ---------------------------------------------------------------------------
# Delivery Attempts (Phase C)
# ---------------------------------------------------------------------------

class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempt"

    id = Column(Integer, primary_key=True, autoincrement=True)
    recipient_id = Column(Integer, ForeignKey("plan_recipient.id"), nullable=False)
    attempt_number = Column(Integer, nullable=False, default=1)
    attempted_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    smtp_code = Column(String(10), nullable=True)
    smtp_response = Column(Text, nullable=True)
    category = Column(String(20), nullable=True)  # success / temporary / permanent
    message_id = Column(String(255), nullable=True)
    duration_ms = Column(Integer, nullable=True)

    recipient = relationship("PlanRecipient")

    # Hot-path indexes — delivery throttling joins this table on every
    # send attempt to count "attempts in the last hour for sender X",
    # which without indexes is a full scan.
    #   (recipient_id)        — FK back-join + per-recipient history.
    #   (attempted_at)        — hourly rate-limit window scan.
    __table_args__ = (
        Index("ix_delivery_attempt_recipient", "recipient_id"),
        Index("ix_delivery_attempt_attempted_at", "attempted_at"),
    )


# ---------------------------------------------------------------------------
# Reply messages
# ---------------------------------------------------------------------------

class ReplyMessage(Base):
    __tablename__ = "reply_message"

    id = Column(Integer, primary_key=True, autoincrement=True)
    recipient_id = Column(Integer, ForeignKey("plan_recipient.id"), nullable=False)
    message_id = Column(String(255), nullable=True)
    from_email = Column(String(255), nullable=True)
    subject = Column(String(500), nullable=True)
    body_text = Column(Text, nullable=True)
    snippet = Column(Text, nullable=True)
    received_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # Auto-reply / OOO / ticket-ack marker. We store a row even for these
    # so the message_id dedup short-circuits the next sync cycle (the
    # Graph cursor overlap and IMAP UID rescans would otherwise re-detect
    # the same OOO every 10 minutes). The workbench query filters on
    # PlanRecipient.status == "replied" and these rows live on status==
    # "sent" recipients, so they never surface in the human queue.
    is_auto_reply = Column(Boolean, nullable=False, default=False)

    recipient = relationship("PlanRecipient", back_populates="reply_messages")


# ---------------------------------------------------------------------------
# Cooperation tracking — one row per cooperated backlink, plus one
# domain-level metric row reused across cooperations on that domain.
# ---------------------------------------------------------------------------

class CooperationRecord(Base):
    """One row per cooperated link.

    A single Contact can have many CooperationRecords (cooperations happen
    repeatedly with productive partners). The optional `recipient_id`
    captures which outbound reply the cooperation grew out of, but the
    primary owner is `contact_id` because cooperation tracking lives
    longer than a single send/reply cycle.
    """
    __tablename__ = "cooperation_record"

    id = Column(Integer, primary_key=True, autoincrement=True)
    contact_id = Column(
        Integer, ForeignKey("contact.id", ondelete="CASCADE"), nullable=False,
    )
    # Optional source — which reply triggered this cooperation. Kept nullable
    # so a Contact-level "manual log" cooperation (no inbound reply) is
    # still recordable.
    recipient_id = Column(
        Integer, ForeignKey("plan_recipient.id", ondelete="SET NULL"), nullable=True,
    )

    # Backlink details (the part that actually carries SEO value).
    # `url` is nullable so the +1 button can create an empty placeholder
    # row that the user fills in later.
    url = Column(Text, nullable=True)
    anchor_text = Column(String(500), nullable=True)
    target_url = Column(Text, nullable=True)  # which page on our side gets the link
    cooperation_type = Column(String(30), nullable=True)
    # cooperation_type values:
    #   guest_post     — we wrote a contributed article
    #   link_insertion — niche edit / link added to existing post
    #   paid_placement — pure paid link
    #   link_exchange  — reciprocal link
    #   mention        — brand mention without our chosen anchor
    #   other
    link_type = Column(String(20), nullable=True)
    # link_type values: dofollow / nofollow / sponsored / ugc

    # Lifecycle
    cooperated_at = Column(Date, nullable=True)        # user-supplied cooperation date
    last_verified_at = Column(Date, nullable=True)     # last time we confirmed link is live
    status = Column(String(20), nullable=False, default="live")
    # status values: pending (placeholder, not yet filled) / live / removed / expired

    # Commercial
    cost = Column(Float, nullable=True)  # USD; 0 means free, NULL means unknown

    notes = Column(Text, nullable=True)

    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    contact = relationship("Contact")

    __table_args__ = (
        Index("ix_cooperation_record_contact", "contact_id"),
        Index("ix_cooperation_record_recipient", "recipient_id"),
        Index("ix_cooperation_record_cooperated_at", "cooperated_at"),
    )


class DomainMetric(Base):
    """SEO / outreach metrics for a target domain.

    Keyed by domain string (lowercase), so multiple Contacts on the same
    domain share the same metric row — DR / AS only need to be filled
    once per domain regardless of how many cooperations happen there.
    """
    __tablename__ = "domain_metric"

    id = Column(Integer, primary_key=True, autoincrement=True)
    domain = Column(String(255), nullable=False, unique=True)

    ahrefs_dr = Column(Integer, nullable=True)        # 0–100
    semrush_as = Column(Integer, nullable=True)       # 0–100
    ahrefs_traffic = Column(Integer, nullable=True)   # monthly estimate

    language = Column(String(10), nullable=True)
    country = Column(String(10), nullable=True)      # ISO country code (US, GB, ...)
    niche = Column(String(50), nullable=True)        # home_decor / lifestyle / parenting / ...

    notes = Column(Text, nullable=True)
    metrics_updated_at = Column(Date, nullable=True)  # when DR/AS were last filled

    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


# ---------------------------------------------------------------------------
# Event log
# ---------------------------------------------------------------------------

class EventLog(Base):
    __tablename__ = "event_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_type = Column(String(50), nullable=False)
    # crawl / approve / send / sync / plan_start / plan_pause / plan_stop / error
    entity_type = Column(String(50), nullable=True)  # batch / task / contact / plan / recipient
    entity_id = Column(Integer, nullable=True)
    message = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
