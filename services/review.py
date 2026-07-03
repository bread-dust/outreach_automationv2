"""Staged contacts review service - manages the review pool before approval."""

import logging
import threading
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.database import SessionLocal
from core.models import (
    AiResearchCache, StagedContact, Contact, ContactDiscovery, BlocklistEntry, EventLog,
)

logger = logging.getLogger(__name__)


# Background AI research coordination.
#   _research_in_flight  : domains currently being researched (across all threads)
#   _research_lock       : guards _research_in_flight
#   _research_semaphore  : keeps staged-approval research single-file; the
#                          central AI research service also enforces the
#                          configured request interval between provider calls.
_research_in_flight: set[str] = set()
_research_lock = threading.Lock()
_research_semaphore = threading.BoundedSemaphore(1)


def get_research_in_flight() -> list[str]:
    """Return a snapshot of domains currently being researched."""
    with _research_lock:
        return sorted(_research_in_flight)


def _spawn_background_research(domains: list[str]) -> list[str]:
    """Queue missing-research domains for a daemon thread.

    Dedups against the in-flight set so re-clicking approve on the same
    pending batch does not start duplicate AI calls. Returns the list of
    domains actually queued by this call (i.e. those that weren't already
    in flight).
    """
    if not domains:
        return []
    with _research_lock:
        new_domains = [d for d in domains if d not in _research_in_flight]
        for d in new_domains:
            _research_in_flight.add(d)
    if not new_domains:
        return []

    def _runner():
        from services.ai_research import (
            record_ai_research_failure,
            research_domain as _ai_research,
        )
        bg_db = SessionLocal()
        try:
            for d in new_domains:
                try:
                    with _research_semaphore:
                        _ai_research(bg_db, d)
                    logger.info("Background AI research for %s completed", d)
                except Exception as exc:
                    record_ai_research_failure(d, exc, source="staged_approval")
                    logger.warning("Background AI research failed for %s", d, exc_info=True)
                finally:
                    with _research_lock:
                        _research_in_flight.discard(d)
        finally:
            bg_db.close()

    threading.Thread(target=_runner, daemon=True).start()
    return new_domains


def list_staged(
    db: Session,
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    status_filter: str | None = None,
    validation_status: str | None = None,
    fitness_filter: str | None = None,
) -> dict:
    """Paginated list of staged contacts with optional search, status, validation, and fitness filter."""
    query = db.query(StagedContact)

    if search:
        pattern = f"%{search}%"
        query = query.filter(
            StagedContact.email.ilike(pattern) | StagedContact.domain.ilike(pattern)
        )

    if status_filter:
        query = query.filter(StagedContact.review_status == status_filter)

    if validation_status:
        query = query.filter(StagedContact.validation_status == validation_status)

    if fitness_filter:
        _eff = func.coalesce(AiResearchCache.fitness_override, AiResearchCache.domain_fitness)
        if fitness_filter == "none":
            # Domains with no effective fitness (no research, or legacy row without fitness)
            query = query.filter(
                ~StagedContact.domain.in_(
                    db.query(AiResearchCache.domain).filter(_eff.isnot(None))
                )
            )
        elif fitness_filter == "guest_post":
            # Domains that accept guest posts / direct submissions
            query = query.filter(
                StagedContact.domain.in_(
                    db.query(AiResearchCache.domain).filter(
                        AiResearchCache.accepts_guest_post == True  # noqa: E712
                    )
                )
            )
        else:
            # Filter by effective fitness (override takes precedence over AI)
            query = query.filter(
                StagedContact.domain.in_(
                    db.query(AiResearchCache.domain).filter(_eff == fitness_filter)
                )
            )

    total = query.count()
    items = (
        query.order_by(StagedContact.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    }


def update_staged(db: Session, staged_id: int, data_dict: dict) -> StagedContact | None:
    """Update mutable fields (notes, name_guess, etc.) on a staged contact."""
    staged = db.query(StagedContact).get(staged_id)
    if not staged:
        return None

    allowed = {"notes", "name_guess", "contact_form_url", "social_links"}
    for key, value in data_dict.items():
        if key in allowed:
            setattr(staged, key, value)

    db.commit()
    db.refresh(staged)
    return staged


def delete_staged(db: Session, staged_id: int) -> bool:
    """Delete a staged contact."""
    staged = db.query(StagedContact).get(staged_id)
    if not staged:
        return False
    db.delete(staged)
    db.commit()
    return True


def _is_blocklisted(db: Session, email: str, domain: str) -> str | None:
    """Return the blocklist reason if email or domain is blocked, else None."""
    entry = db.query(BlocklistEntry).filter(
        (BlocklistEntry.value == email) | (BlocklistEntry.value == domain)
    ).first()
    return entry.reason if entry else None


def approve_staged(db: Session, staged_ids: list[int]) -> dict:
    """Approve selected staged contacts and move them into the Contact table.

    Returns a summary dict with counts of created, merged, blocked, and not_found.
    """
    # Pre-pass: identify domains that lack AI research / fitness screening.
    # Previously this ran research_domain() synchronously inside the request
    # which made bulk approve effectively hang (one ~30s AI call per domain).
    # Now we spawn the work to a background thread and skip those staged
    # contacts in this call — they remain "pending" so the user can retry
    # after research finishes. Fail-closed posture preserved: no contact
    # is approved until its domain has fitness data.
    pending_research: set[str] = set()
    staged_domains = (
        db.query(StagedContact.domain)
        .filter(StagedContact.id.in_(staged_ids))
        .distinct()
        .all()
    )
    domain_set = {d[0] for d in staged_domains if d[0]}
    if domain_set:
        # "Screened" = cache row exists AND effective_fitness is populated.
        # effective_fitness = coalesce(fitness_override, domain_fitness), so a
        # manual override alone is sufficient — no need to re-call AI.
        screened = set(
            r[0] for r in db.query(AiResearchCache.domain)
            .filter(
                AiResearchCache.domain.in_(list(domain_set)),
                func.coalesce(
                    AiResearchCache.fitness_override,
                    AiResearchCache.domain_fitness,
                ).isnot(None),
            )
            .all()
        )
        pending_research = domain_set - screened
        newly_queued_count = 0
        if pending_research:
            newly_queued = _spawn_background_research(list(pending_research))
            newly_queued_count = len(newly_queued)
    else:
        newly_queued_count = 0

    created = 0
    merged = 0
    blocked = 0
    not_found = 0
    pending_research_count = 0
    affected_domains: set[str] = set()

    for sid in staged_ids:
        staged = db.query(StagedContact).get(sid)
        if not staged:
            not_found += 1
            continue

        # Validation status gate: reject invalid / not-recommended emails
        # Values written by email_validation.py are Chinese: 无效 / 不建议 / 谨慎 / 可发
        _blocked_validations = {"无效", "不建议"}
        if staged.validation_status in _blocked_validations:
            staged.review_status = "rejected"
            db.add(EventLog(
                event_type="approve",
                entity_type="staged_contact",
                entity_id=staged.id,
                message=f"Rejected: validation_status={staged.validation_status}",
            ))
            blocked += 1
            continue

        # Blocklist check
        block_reason = _is_blocklisted(db, staged.email, staged.domain)
        if block_reason is not None:
            staged.review_status = "rejected"
            db.add(EventLog(
                event_type="approve",
                entity_type="staged_contact",
                entity_id=staged.id,
                message=f"Blocked by blocklist: {block_reason}",
            ))
            blocked += 1
            continue

        # Domain fitness gate: skip contacts whose domain still has no AI
        # research. We deliberately do NOT mark them as rejected — they stay
        # "pending" so the user can re-approve once the background research
        # job finishes (typically within a minute or two per domain).
        if staged.domain in pending_research:
            pending_research_count += 1
            continue

        research = db.query(AiResearchCache).filter(
            AiResearchCache.domain == staged.domain
        ).first()
        if research and research.effective_fitness == "unfit":
            staged.review_status = "rejected"
            reason = research.domain_fitness_reason or "no reason"
            db.add(EventLog(
                event_type="approve",
                entity_type="staged_contact",
                entity_id=staged.id,
                message=f"Rejected: domain fitness = unfit ({reason})",
            ))
            blocked += 1
            continue

        # Determine initial status: divert to "直投" if domain accepts guest posts
        initial_status = "未触达"
        guest_post_note = ""
        if research and research.accepts_guest_post:
            initial_status = "直投"
            parts = []
            if research.guest_post_url:
                parts.append(f"投稿页: {research.guest_post_url}")
            if research.guest_post_email:
                parts.append(f"投稿邮箱: {research.guest_post_email}")
            guest_post_note = " | ".join(parts)

        # Check if contact already exists (only among active contacts)
        existing = db.query(Contact).filter(
            Contact.email == staged.email, Contact.is_deleted == False  # noqa: E712
        ).first()

        if existing:
            existing.discovery_count += 1
            # Upgrade to 直投 if previously 未触达 and domain now known to accept guest posts
            if initial_status == "直投" and existing.status == "未触达":
                existing.status = "直投"
                if guest_post_note:
                    existing.notes = (existing.notes + "\n" + guest_post_note).strip() if existing.notes else guest_post_note
            db.add(ContactDiscovery(
                contact_id=existing.id,
                crawl_task_id=staged.crawl_task_id,
                source_url=staged.source_url,
                discovered_at=datetime.utcnow(),
            ))
            affected_domains.add(staged.domain)
            merged += 1
        else:
            notes = staged.notes or ""
            if guest_post_note:
                notes = (notes + "\n" + guest_post_note).strip() if notes else guest_post_note

            # Check for soft-deleted contact with same email — restore instead
            # of inserting to avoid UNIQUE constraint violation
            deleted = db.query(Contact).filter(
                Contact.email == staged.email, Contact.is_deleted == True  # noqa: E712
            ).first()
            if deleted:
                deleted.is_deleted = False
                deleted.deleted_at = None
                deleted.domain = staged.domain
                deleted.name = staged.name_guess
                deleted.source_url = staged.source_url
                deleted.discovery_count = staged.discovery_count
                deleted.contact_form_url = staged.contact_form_url
                deleted.social_links = staged.social_links
                deleted.notes = notes
                deleted.status = initial_status
                contact = deleted
            else:
                contact = Contact(
                    email=staged.email,
                    domain=staged.domain,
                    name=staged.name_guess,
                    source_url=staged.source_url,
                    discovery_count=staged.discovery_count,
                    contact_form_url=staged.contact_form_url,
                    social_links=staged.social_links,
                    notes=notes,
                    status=initial_status,
                )
                db.add(contact)
            db.flush()  # get contact.id

            db.add(ContactDiscovery(
                contact_id=contact.id,
                crawl_task_id=staged.crawl_task_id,
                source_url=staged.source_url,
                discovered_at=datetime.utcnow(),
            ))
            affected_domains.add(staged.domain)
            created += 1

        staged.review_status = "approved"
        db.add(EventLog(
            event_type="approve",
            entity_type="staged_contact",
            entity_id=staged.id,
            message=f"Approved staged contact {staged.email}",
        ))

    db.commit()

    # Recompute domain primary/backup contacts for affected domains
    if affected_domains:
        from services.domain_selection import recompute_domain_contacts
        for d in affected_domains:
            try:
                recompute_domain_contacts(db, d)
            except Exception as exc:
                logger.warning("Domain recompute failed for %s: %s", d, exc)

    return {
        "created": created,
        "merged": merged,
        "blocked": blocked,
        "not_found": not_found,
        "pending_research": pending_research_count,
        "pending_research_domains": len(pending_research),
        "newly_queued_research": newly_queued_count,
    }


def reject_staged(db: Session, staged_ids: list[int]) -> int:
    """Reject selected staged contacts. Returns count of rejected."""
    count = 0
    for sid in staged_ids:
        staged = db.query(StagedContact).get(sid)
        if staged and staged.review_status == "pending":
            staged.review_status = "rejected"
            db.add(EventLog(
                event_type="approve",
                entity_type="staged_contact",
                entity_id=staged.id,
                message=f"Rejected staged contact {staged.email}",
            ))
            count += 1
    db.commit()
    return count


def get_staged_stats(db: Session) -> dict:
    """Return counts grouped by review_status."""
    rows = (
        db.query(StagedContact.review_status, func.count(StagedContact.id))
        .group_by(StagedContact.review_status)
        .all()
    )
    stats = {"pending": 0, "approved": 0, "rejected": 0}
    for status, cnt in rows:
        stats[status] = cnt
    stats["total"] = sum(stats.values())
    stats["domain_total"] = (
        db.query(func.count(func.distinct(StagedContact.domain))).scalar()
    ) or 0
    stats["pending_domain_total"] = (
        db.query(func.count(func.distinct(StagedContact.domain)))
        .filter(StagedContact.review_status == "pending")
        .scalar()
    ) or 0
    stats["approved_domain_total"] = (
        db.query(func.count(func.distinct(StagedContact.domain)))
        .filter(StagedContact.review_status == "approved")
        .scalar()
    ) or 0
    stats["rejected_domain_total"] = (
        db.query(func.count(func.distinct(StagedContact.domain)))
        .filter(StagedContact.review_status == "rejected")
        .scalar()
    ) or 0
    return stats
