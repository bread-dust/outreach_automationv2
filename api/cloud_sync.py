"""FastAPI router for cloud sync management (Baserow)."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.database import get_db
from services.baserow_sync import (
    bootstrap_schema,
    get_public_config,
    save_config,
    sync_all,
    test_connection,
)

router = APIRouter()


class CloudSyncConfigRequest(BaseModel):
    base_url: str = "https://api.baserow.io"
    database_id: int
    api_token: str | None = None
    auth_mode: str = "Token"


@router.get("/config")
def api_get_cloud_sync_config():
    return get_public_config()


@router.put("/config")
def api_save_cloud_sync_config(body: CloudSyncConfigRequest):
    try:
        cfg = save_config(
            base_url=body.base_url,
            database_id=body.database_id,
            api_token=body.api_token,
            auth_mode=body.auth_mode,
        )
        return {
            "ok": True,
            "base_url": cfg["base_url"],
            "database_id": cfg["database_id"],
            "auth_mode": cfg["auth_mode"],
            "has_token": True if body.api_token else get_public_config()["has_token"],
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/test")
def api_test_cloud_sync():
    try:
        return test_connection()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/bootstrap")
def api_bootstrap_cloud_sync():
    try:
        return bootstrap_schema()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/sync")
def api_run_cloud_sync(db: Session = Depends(get_db)):
    try:
        return sync_all(db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
