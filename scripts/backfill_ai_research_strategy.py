"""Backfill AI research strategy fields from existing cached research rows.

This is designed for low-token upgrades after strategy/schema changes:
1. Reuse existing `raw_response`, `source_urls`, `key_pages`, and fitness fields.
2. Derive strategy fields locally with deterministic fallbacks.
3. Optionally mark ambiguous rows for later AI refresh, instead of re-researching everything.

Usage examples:
  python scripts/backfill_ai_research_strategy.py
  python scripts/backfill_ai_research_strategy.py --contacts-only
  python scripts/backfill_ai_research_strategy.py --mark-needs-refresh
  python scripts/backfill_ai_research_strategy.py --limit 200
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy.orm import Session

import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.database import SessionLocal  # noqa: E402
from core.models import AiResearchCache, Contact  # noqa: E402
from core.ai_client import parse_ai_json  # noqa: E402
from services.ai_research import _as_list, _derive_strategy  # noqa: E402


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill ai_research_cache strategy fields without re-calling the AI service."
    )
    parser.add_argument(
        "--contacts-only",
        action="store_true",
        help="Only backfill domains currently referenced by active, non-deleted contacts.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Process at most N rows (0 = no limit).",
    )
    parser.add_argument(
        "--commit-every",
        type=int,
        default=200,
        help="Commit every N updated rows.",
    )
    parser.add_argument(
        "--mark-needs-refresh",
        action="store_true",
        help=(
            "Mark lower-confidence rows for later AI refresh. "
            "Useful when you want local backfill first, then selective AI refresh."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview counts without writing changes.",
    )
    return parser.parse_args()


def _load_rows(db: Session, contacts_only: bool, limit: int) -> list[AiResearchCache]:
    query = db.query(AiResearchCache)

    if contacts_only:
        domains = (
            db.query(Contact.domain)
            .filter(
                Contact.is_deleted == False,  # noqa: E712
                Contact.status == "未触达",
            )
            .distinct()
            .all()
        )
        domain_values = [row[0] for row in domains if row[0]]
        if not domain_values:
            return []
        query = query.filter(AiResearchCache.domain.in_(domain_values))

    query = query.filter(
        (AiResearchCache.email_playbook_type.is_(None))
        | (AiResearchCache.recommended_cta.is_(None))
        | (AiResearchCache.observation_anchor.is_(None))
        | (AiResearchCache.site_intent_type.is_(None))
    ).order_by(AiResearchCache.id.asc())

    if limit and limit > 0:
        query = query.limit(limit)
    return query.all()


def _should_mark_for_refresh(row: AiResearchCache, strategy: dict) -> bool:
    playbook = strategy["email_playbook_type"]
    confidence = float(strategy["site_intent_confidence"] or 0)
    source_urls = _as_list(row.source_urls)
    key_pages = _as_list(row.key_pages)

    if playbook in {"manual_review", "reject"}:
        return True
    if playbook == "exploratory" and confidence < 0.75:
        return True
    if len(source_urls) < 2 and len(key_pages) < 2:
        return True
    return False


def _update_row(row: AiResearchCache, strategy: dict, mark_needs_refresh: bool) -> None:
    row.site_intent_type = strategy["site_intent_type"]
    row.site_intent_confidence = strategy["site_intent_confidence"]
    row.site_intent_evidence_url = strategy["site_intent_evidence_url"]
    row.has_business_page = strategy["has_business_page"]
    row.has_submission_page = strategy["has_submission_page"]
    row.has_pricing_signal = strategy["has_pricing_signal"]
    row.email_playbook_type = strategy["email_playbook_type"]
    row.money_explicit = strategy["money_explicit"]
    row.guest_post_explicit = strategy["guest_post_explicit"]
    row.backlink_explicit = strategy["backlink_explicit"]
    row.observation_anchor = strategy["observation_anchor"]
    row.recommended_cta = strategy["recommended_cta"]
    row.suggested_soft_angles = json.dumps(
        strategy["suggested_soft_angles"], ensure_ascii=False
    )
    row.tone_profile = strategy["tone_profile"]

    if mark_needs_refresh:
        row.needs_refresh = _should_mark_for_refresh(row, strategy)
    else:
        row.needs_refresh = False


def main() -> int:
    args = _parse_args()
    db = SessionLocal()
    try:
        rows = _load_rows(db, args.contacts_only, args.limit)
        if not rows:
            print("No stale research rows found.")
            return 0

        updated = 0
        marked_refresh = 0
        failed = 0

        for row in rows:
            try:
                parsed = parse_ai_json(row.raw_response) if row.raw_response else {}
            except Exception:
                parsed = {}

            try:
                strategy = _derive_strategy(
                    parsed=parsed,
                    domain=row.domain,
                    language=row.language,
                    site_summary=row.site_summary,
                    cooperation_angles_data=_as_list(row.cooperation_angles),
                    key_pages_data=_as_list(row.key_pages),
                    source_urls_data=_as_list(row.source_urls),
                    domain_fitness=row.effective_fitness or row.domain_fitness or "maybe",
                    accepts_guest_post=bool(row.accepts_guest_post),
                    guest_post_url=row.guest_post_url,
                )
            except Exception as exc:
                failed += 1
                print(f"[FAIL] {row.domain}: {exc}")
                continue

            if args.dry_run:
                if args.mark_needs_refresh and _should_mark_for_refresh(row, strategy):
                    marked_refresh += 1
                updated += 1
                continue

            _update_row(row, strategy, args.mark_needs_refresh)
            if row.needs_refresh:
                marked_refresh += 1
            updated += 1

            if updated % args.commit_every == 0:
                db.commit()
                print(
                    f"[COMMIT] updated={updated} marked_refresh={marked_refresh} failed={failed}"
                )

        if not args.dry_run:
            db.commit()

        print(
            f"Done. updated={updated} marked_refresh={marked_refresh} failed={failed} dry_run={args.dry_run}"
        )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
