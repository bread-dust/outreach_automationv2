"""FastAPI router for blocklist management endpoints."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.database import get_db
from core.models import BlocklistEntry
from services.events import log_event

router = APIRouter()


# ---- Request / Response models ----

class BlocklistCreateRequest(BaseModel):
    entry_type: str  # email | domain
    value: str
    reason: str | None = None


class BlocklistImportRequest(BaseModel):
    entries: list[BlocklistCreateRequest]


def _serialize_entry(e) -> dict:
    return {
        "id": e.id,
        "entry_type": e.entry_type,
        "value": e.value,
        "reason": e.reason,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }


# ---- Endpoints ----

@router.get("/")
def list_blocklist(
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
    entry_type: str | None = None,
    db: Session = Depends(get_db),
):
    """Paginated list of blocklist entries with optional search."""
    query = db.query(BlocklistEntry)

    if search:
        pattern = f"%{search}%"
        query = query.filter(
            BlocklistEntry.value.ilike(pattern) | BlocklistEntry.reason.ilike(pattern)
        )

    if entry_type:
        query = query.filter(BlocklistEntry.entry_type == entry_type)

    total = query.count()
    items = (
        query.order_by(BlocklistEntry.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "items": [_serialize_entry(e) for e in items],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    }


@router.post("/")
def create_blocklist_entry(body: BlocklistCreateRequest, db: Session = Depends(get_db)):
    """Add a single entry to the blocklist. Value must be unique."""
    if body.entry_type not in ("email", "domain"):
        raise HTTPException(status_code=400, detail="entry_type 必须为 email 或 domain")

    value = body.value.strip().lower()
    if not value:
        raise HTTPException(status_code=400, detail="value 不能为空")

    existing = db.query(BlocklistEntry).filter(BlocklistEntry.value == value).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"'{value}' 已存在于忽略名单中")

    entry = BlocklistEntry(
        entry_type=body.entry_type,
        value=value,
        reason=body.reason,
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)

    log_event(db, "blocklist_add", entity_type="blocklist", entity_id=entry.id,
              message=f"添加忽略项: {entry.entry_type} - {entry.value}")

    return _serialize_entry(entry)


@router.delete("/{entry_id}")
def delete_blocklist_entry(entry_id: int, db: Session = Depends(get_db)):
    """Remove an entry from the blocklist."""
    entry = db.query(BlocklistEntry).get(entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="未找到该忽略项")

    value = entry.value
    db.delete(entry)
    db.commit()

    log_event(db, "blocklist_remove", entity_type="blocklist", entity_id=entry_id,
              message=f"移除忽略项: {value}")

    return {"ok": True}


@router.post("/import")
def import_blocklist(body: BlocklistImportRequest, db: Session = Depends(get_db)):
    """Bulk-import blocklist entries. Skips duplicates."""
    created = 0
    skipped = 0

    for item in body.entries:
        if item.entry_type not in ("email", "domain"):
            skipped += 1
            continue

        value = item.value.strip().lower()
        if not value:
            skipped += 1
            continue

        existing = db.query(BlocklistEntry).filter(BlocklistEntry.value == value).first()
        if existing:
            skipped += 1
            continue

        db.add(BlocklistEntry(
            entry_type=item.entry_type,
            value=value,
            reason=item.reason,
        ))
        created += 1

    db.commit()

    if created:
        log_event(db, "blocklist_import", entity_type="blocklist",
                  message=f"批量导入忽略项: 新增 {created}, 跳过 {skipped}")

    return {"created": created, "skipped": skipped}
