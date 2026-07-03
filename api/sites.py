"""FastAPI router for site management."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.database import get_db
from services.site import list_sites, create_site, update_site, delete_site, toggle_site

router = APIRouter()


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class SiteCreate(BaseModel):
    name: str
    url: str
    sender_id: int | None = None
    brand_description: str | None = None
    sender_name_override: str | None = None
    sender_signature_override: str | None = None


class SiteUpdate(BaseModel):
    name: str | None = None
    url: str | None = None
    sender_id: int | None = None
    brand_description: str | None = None
    sender_name_override: str | None = None
    sender_signature_override: str | None = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/")
def api_list_sites(db: Session = Depends(get_db)):
    sites = list_sites(db)
    return [
        {
            "id": s.id,
            "name": s.name,
            "url": s.url,
            "sender_id": s.sender_id,
            "sender_email": s.sender.email if s.sender else None,
            "brand_description": s.brand_description,
            "sender_name_override": s.sender_name_override,
            "sender_signature_override": s.sender_signature_override,
            "is_active": s.is_active,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "updated_at": s.updated_at.isoformat() if s.updated_at else None,
        }
        for s in sites
    ]


@router.post("/")
def api_create_site(body: SiteCreate, db: Session = Depends(get_db)):
    site = create_site(
        db,
        name=body.name,
        url=body.url,
        sender_id=body.sender_id,
        brand_description=body.brand_description,
        sender_name_override=body.sender_name_override,
        sender_signature_override=body.sender_signature_override,
    )
    return {"id": site.id, "name": site.name, "message": "创建成功"}


@router.put("/{site_id}")
def api_update_site(site_id: int, body: SiteUpdate, db: Session = Depends(get_db)):
    data = body.model_dump(exclude_none=True)
    site = update_site(db, site_id, data)
    return {"id": site.id, "name": site.name, "message": "更新成功"}


@router.delete("/{site_id}")
def api_delete_site(site_id: int, db: Session = Depends(get_db)):
    delete_site(db, site_id)
    return {"message": "删除成功"}


@router.post("/{site_id}/toggle")
def api_toggle_site(site_id: int, db: Session = Depends(get_db)):
    site = toggle_site(db, site_id)
    return {"id": site.id, "is_active": site.is_active, "message": "状态已切换"}
