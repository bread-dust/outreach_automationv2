"""Site management service – CRUD with sender binding validation."""

from sqlalchemy.orm import Session, joinedload
from fastapi import HTTPException

from core.models import Site, SenderAccount, Plan, EventLog


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

def list_sites(db: Session) -> list[Site]:
    return (
        db.query(Site)
        .options(joinedload(Site.sender))
        .order_by(Site.id.desc())
        .all()
    )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

def create_site(
    db: Session,
    name: str,
    url: str,
    sender_id: int | None = None,
    brand_description: str | None = None,
    sender_name_override: str | None = None,
    sender_signature_override: str | None = None,
) -> Site:
    # Validate sender uniqueness: one site per sender
    if sender_id is not None:
        sender = db.query(SenderAccount).get(sender_id)
        if not sender:
            raise HTTPException(status_code=400, detail="指定的发件邮箱不存在")
        existing_site = (
            db.query(Site)
            .filter(Site.sender_id == sender_id, Site.is_active == True)
            .first()
        )
        if existing_site:
            raise HTTPException(
                status_code=400,
                detail=f"该发件邮箱已绑定站点「{existing_site.name}」，每个发件邮箱只能绑定一个站点",
            )

    site = Site(
        name=name,
        url=url,
        sender_id=sender_id,
        brand_description=brand_description,
        sender_name_override=sender_name_override,
        sender_signature_override=sender_signature_override,
    )
    db.add(site)
    db.commit()
    db.refresh(site)

    db.add(EventLog(event_type="create", entity_type="site", entity_id=site.id, message=f"新增站点 {name}"))
    db.commit()
    return site


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------

def update_site(db: Session, site_id: int, data: dict) -> Site:
    site = db.query(Site).get(site_id)
    if not site:
        raise HTTPException(status_code=404, detail="站点不存在")

    new_sender_id = data.get("sender_id")
    if new_sender_id is not None and new_sender_id != site.sender_id:
        existing_site = (
            db.query(Site)
            .filter(Site.sender_id == new_sender_id, Site.is_active == True, Site.id != site_id)
            .first()
        )
        if existing_site:
            raise HTTPException(
                status_code=400,
                detail=f"该发件邮箱已绑定站点「{existing_site.name}」，每个发件邮箱只能绑定一个站点",
            )

    for key, value in data.items():
        if hasattr(site, key):
            setattr(site, key, value)

    db.commit()
    db.refresh(site)
    return site


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

def delete_site(db: Session, site_id: int) -> None:
    site = db.query(Site).get(site_id)
    if not site:
        raise HTTPException(status_code=404, detail="站点不存在")

    active_plan = (
        db.query(Plan)
        .filter(Plan.site_id == site_id, Plan.status.in_(["运行中", "已暂停"]))
        .first()
    )
    if active_plan:
        raise HTTPException(status_code=400, detail="该站点有正在使用的邮件计划，无法删除")

    db.add(EventLog(event_type="delete", entity_type="site", entity_id=site.id, message=f"删除站点 {site.name}"))
    db.delete(site)
    db.commit()


# ---------------------------------------------------------------------------
# Toggle active
# ---------------------------------------------------------------------------

def toggle_site(db: Session, site_id: int) -> Site:
    site = db.query(Site).get(site_id)
    if not site:
        raise HTTPException(status_code=404, detail="站点不存在")
    site.is_active = not site.is_active
    db.commit()
    db.refresh(site)
    return site
