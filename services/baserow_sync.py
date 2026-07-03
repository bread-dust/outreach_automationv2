"""Baserow cloud sync service.

Provides a practical "cloud source of truth" for the outreach system by:
- storing Baserow connection settings locally
- testing connectivity
- bootstrapping a friendly backlink/outreach library schema
- syncing local SQLite data into Baserow tables

The implementation intentionally uses only simple text/long_text fields so the
bootstrap process stays compatible across Baserow deployments and token scopes.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import keyring
import requests
from sqlalchemy.orm import Session

from core.models import BlocklistEntry, Contact, Plan, PlanRecipient, Site

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).resolve().parent.parent / "data" / "cloud_sync.json"
KEYRING_SERVICE = "outreach_cloud_sync_baserow"


TABLE_DEFINITIONS = {
    "Prospect Domains": {
        "primary_key": "Name",
        "fields": [
            ("Local ID", "text"),
            ("Contact Count", "text"),
            ("Contact Emails", "long_text"),
            ("Status Summary", "text"),
            ("Last Sent At", "text"),
            ("Last Replied At", "text"),
            ("Notes", "long_text"),
        ],
    },
    "Contacts": {
        "primary_key": "Name",
        "fields": [
            ("Local ID", "text"),
            ("Domain", "text"),
            ("Contact Name", "text"),
            ("Position", "text"),
            ("Status", "text"),
            ("Tags", "text"),
            ("Source URL", "text"),
            ("Discovery Count", "text"),
            ("Contact Form URL", "text"),
            ("Social Links", "long_text"),
            ("Notes", "long_text"),
            ("Last Sent At", "text"),
            ("Last Replied At", "text"),
            ("Created At", "text"),
        ],
    },
    "Your Sites": {
        "primary_key": "Name",
        "fields": [
            ("Local ID", "text"),
            ("Site URL", "text"),
            ("Sender Email", "text"),
            ("Active", "text"),
            ("Brand Description", "long_text"),
            ("Sender Name Override", "text"),
        ],
    },
    "Outreach Plans": {
        "primary_key": "Name",
        "fields": [
            ("Local ID", "text"),
            ("Site", "text"),
            ("Sender Email", "text"),
            ("Status", "text"),
            ("Daily Limit", "text"),
            ("Interval Minutes", "text"),
            ("Preflight Status", "text"),
            ("Fallback Timezone", "text"),
            ("Sent Count", "text"),
            ("Last Paused Reason", "long_text"),
            ("Created At", "text"),
        ],
    },
    "Outreach Messages": {
        "primary_key": "Name",
        "fields": [
            ("Local ID", "text"),
            ("Plan Name", "text"),
            ("Contact Email", "text"),
            ("Contact Domain", "text"),
            ("Status", "text"),
            ("Subject", "long_text"),
            ("Scheduled At", "text"),
            ("Sent At", "text"),
            ("Replied At", "text"),
            ("Bounced At", "text"),
            ("Attempt Count", "text"),
            ("Failure Category", "text"),
            ("Delivery Reason", "long_text"),
        ],
    },
    "Blocklist": {
        "primary_key": "Name",
        "fields": [
            ("Local ID", "text"),
            ("Type", "text"),
            ("Source", "text"),
            ("Reason", "long_text"),
            ("Created At", "text"),
        ],
    },
    "Placements": {
        "primary_key": "Name",
        "fields": [
            ("Linked Page URL", "text"),
            ("Target URL", "text"),
            ("Anchor Text", "text"),
            ("Status", "text"),
            ("Notes", "long_text"),
        ],
    },
}


def _iso(dt) -> str:
    return dt.isoformat() if dt else ""


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {
            "provider": "baserow",
            "base_url": "https://api.baserow.io",
            "database_id": None,
            "auth_mode": "Token",
            "table_ids": {},
            "last_sync_at": None,
        }
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("provider", "baserow")
    data.setdefault("base_url", "https://api.baserow.io")
    data.setdefault("database_id", None)
    data.setdefault("auth_mode", "Token")
    data.setdefault("table_ids", {})
    data.setdefault("last_sync_at", None)
    return data


def _save_config(cfg: dict) -> dict:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


def _set_token(token: str) -> None:
    keyring.set_password(KEYRING_SERVICE, "token", token)


def _get_token() -> str:
    return keyring.get_password(KEYRING_SERVICE, "token") or ""


def save_config(
    base_url: str,
    database_id: int,
    api_token: str | None = None,
    auth_mode: str = "Token",
) -> dict:
    cfg = load_config()
    cfg["base_url"] = (base_url or "https://api.baserow.io").rstrip("/")
    cfg["database_id"] = int(database_id) if database_id else None
    cfg["auth_mode"] = auth_mode if auth_mode in ("Token", "Database-Token") else "Token"
    if api_token:
        _set_token(api_token.strip())
    return _save_config(cfg)


def get_public_config() -> dict:
    cfg = load_config()
    return {
        **cfg,
        "has_token": bool(_get_token()),
    }


def _auth_headers(token: str, mode: str) -> dict[str, str]:
    return {"Authorization": f"{mode} {token}"}


def _request(
    method: str,
    path: str,
    *,
    cfg: dict | None = None,
    params: dict | None = None,
    body: dict | list | None = None,
    timeout: int = 30,
    expected: tuple[int, ...] = (200, 201, 202),
) -> requests.Response:
    cfg = cfg or load_config()
    token = _get_token()
    if not cfg.get("database_id"):
        raise ValueError("请先配置 Baserow database_id")
    if not token:
        raise ValueError("请先配置 Baserow API Token")

    base_url = cfg["base_url"].rstrip("/")
    url = f"{base_url}{path}"
    modes = [cfg.get("auth_mode", "Token")]
    alt_mode = "Database-Token" if modes[0] == "Token" else "Token"
    if alt_mode not in modes:
        modes.append(alt_mode)

    last_resp = None
    for mode in modes:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            **_auth_headers(token, mode),
        }
        resp = requests.request(method, url, params=params, json=body, headers=headers, timeout=timeout)
        last_resp = resp
        if resp.status_code in expected:
            return resp
        if resp.status_code != 401:
            break

    detail = ""
    if last_resp is not None:
        try:
            detail = last_resp.text[:500]
        except Exception:
            detail = ""
        raise RuntimeError(f"Baserow API {method} {path} 失败: HTTP {last_resp.status_code} {detail}")
    raise RuntimeError(f"Baserow API {method} {path} 未返回响应")


def test_connection() -> dict:
    cfg = load_config()
    database_id = cfg.get("database_id")
    if not database_id:
        raise ValueError("请先填写 database_id")

    resp = _request("GET", f"/api/database/tables/database/{database_id}/", cfg=cfg, expected=(200,))
    data = resp.json()
    tables = data if isinstance(data, list) else data.get("results", data)
    if not isinstance(tables, list):
        tables = []
    return {
        "ok": True,
        "database_id": database_id,
        "table_count": len(tables),
        "tables": [{"id": t.get("id"), "name": t.get("name")} for t in tables],
    }


def _list_tables(cfg: dict) -> list[dict]:
    resp = _request(
        "GET",
        f"/api/database/tables/database/{cfg['database_id']}/",
        cfg=cfg,
        expected=(200,),
    )
    data = resp.json()
    tables = data if isinstance(data, list) else data.get("results", data)
    return tables if isinstance(tables, list) else []


def _list_fields(cfg: dict, table_id: int) -> list[dict]:
    resp = _request(
        "GET",
        f"/api/database/fields/table/{table_id}/",
        cfg=cfg,
        expected=(200,),
    )
    data = resp.json()
    return data if isinstance(data, list) else data.get("results", data) or []


def _create_table(cfg: dict, name: str) -> dict:
    resp = _request(
        "POST",
        f"/api/database/tables/database/{cfg['database_id']}/",
        cfg=cfg,
        body={"name": name},
        expected=(200, 201),
    )
    return resp.json()


def _create_field(cfg: dict, table_id: int, name: str, field_type: str) -> dict:
    payload = {"name": name, "type": field_type}
    resp = _request(
        "POST",
        f"/api/database/fields/table/{table_id}/",
        cfg=cfg,
        body=payload,
        expected=(200, 201),
    )
    return resp.json()


def bootstrap_schema() -> dict:
    cfg = load_config()
    tables = {t.get("name"): t for t in _list_tables(cfg)}
    created_tables = []
    created_fields = []

    for table_name, definition in TABLE_DEFINITIONS.items():
        table = tables.get(table_name)
        if not table:
            table = _create_table(cfg, table_name)
            tables[table_name] = table
            created_tables.append(table_name)

        table_id = table["id"]
        existing_fields = {f.get("name") for f in _list_fields(cfg, table_id)}
        for field_name, field_type in definition["fields"]:
            if field_name in existing_fields:
                continue
            _create_field(cfg, table_id, field_name, field_type)
            created_fields.append(f"{table_name}.{field_name}")

    cfg["table_ids"] = {name: table["id"] for name, table in tables.items() if name in TABLE_DEFINITIONS}
    _save_config(cfg)

    return {
        "ok": True,
        "created_tables": created_tables,
        "created_fields": created_fields,
        "table_ids": cfg["table_ids"],
    }


def _table_id(cfg: dict, table_name: str) -> int:
    table_id = (cfg.get("table_ids") or {}).get(table_name)
    if table_id:
        return int(table_id)
    tables = {t.get("name"): t for t in _list_tables(cfg)}
    table = tables.get(table_name)
    if not table:
        raise ValueError(f"Baserow 中未找到表: {table_name}，请先执行初始化")
    cfg.setdefault("table_ids", {})[table_name] = table["id"]
    _save_config(cfg)
    return int(table["id"])


def _fetch_rows(cfg: dict, table_id: int) -> list[dict]:
    page = 1
    rows: list[dict] = []
    while True:
        resp = _request(
            "GET",
            f"/api/database/rows/table/{table_id}/",
            cfg=cfg,
            params={"user_field_names": "true", "size": 200, "page": page},
            expected=(200,),
        )
        data = resp.json()
        if isinstance(data, dict) and "results" in data:
            batch = data["results"]
            rows.extend(batch)
            if not data.get("next"):
                break
            page += 1
            continue
        if isinstance(data, list):
            rows.extend(data)
        break
    return rows


def _upsert_rows(cfg: dict, table_name: str, rows: list[dict]) -> dict:
    table_id = _table_id(cfg, table_name)
    existing = _fetch_rows(cfg, table_id)
    by_local_id = {}
    for row in existing:
        local_id = str(row.get("Local ID", "")).strip()
        row_id = row.get("id")
        if local_id and row_id:
            by_local_id[local_id] = row_id

    created = 0
    updated = 0
    for row in rows:
        local_id = str(row.get("Local ID", "")).strip()
        if local_id and local_id in by_local_id:
            _request(
                "PATCH",
                f"/api/database/rows/table/{table_id}/{by_local_id[local_id]}/",
                cfg=cfg,
                params={"user_field_names": "true"},
                body=row,
                expected=(200,),
            )
            updated += 1
        else:
            _request(
                "POST",
                f"/api/database/rows/table/{table_id}/",
                cfg=cfg,
                params={"user_field_names": "true"},
                body=row,
                expected=(200, 201),
            )
            created += 1
    return {"created": created, "updated": updated, "table_id": table_id}


def _sync_domains(db: Session) -> list[dict]:
    groups: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "emails": [],
        "count": 0,
        "status_summary": set(),
        "last_sent_at": None,
        "last_replied_at": None,
    })
    contacts = db.query(Contact).all()
    for c in contacts:
        g = groups[c.domain]
        g["emails"].append(c.email)
        g["count"] += 1
        if c.status:
            g["status_summary"].add(c.status)
        if c.last_sent_at and (g["last_sent_at"] is None or c.last_sent_at > g["last_sent_at"]):
            g["last_sent_at"] = c.last_sent_at
        if c.last_replied_at and (g["last_replied_at"] is None or c.last_replied_at > g["last_replied_at"]):
            g["last_replied_at"] = c.last_replied_at

    rows = []
    for domain, g in sorted(groups.items()):
        rows.append({
            "Name": domain,
            "Local ID": domain,
            "Contact Count": str(g["count"]),
            "Contact Emails": "\n".join(sorted(g["emails"])),
            "Status Summary": ", ".join(sorted(g["status_summary"])),
            "Last Sent At": _iso(g["last_sent_at"]),
            "Last Replied At": _iso(g["last_replied_at"]),
            "Notes": "",
        })
    return rows


def _sync_contacts(db: Session) -> list[dict]:
    rows = []
    for c in db.query(Contact).order_by(Contact.id).all():
        rows.append({
            "Name": c.email,
            "Local ID": str(c.id),
            "Domain": c.domain or "",
            "Contact Name": c.name or "",
            "Position": c.position or "",
            "Status": c.status or "",
            "Tags": c.tags or "",
            "Source URL": c.source_url or "",
            "Discovery Count": str(c.discovery_count or 0),
            "Contact Form URL": c.contact_form_url or "",
            "Social Links": c.social_links or "",
            "Notes": c.notes or "",
            "Last Sent At": _iso(c.last_sent_at),
            "Last Replied At": _iso(c.last_replied_at),
            "Created At": _iso(c.created_at),
        })
    return rows


def _sync_sites(db: Session) -> list[dict]:
    rows = []
    for s in db.query(Site).order_by(Site.id).all():
        rows.append({
            "Name": s.name,
            "Local ID": str(s.id),
            "Site URL": s.url or "",
            "Sender Email": s.sender.email if s.sender else "",
            "Active": "yes" if s.is_active else "no",
            "Brand Description": s.brand_description or "",
            "Sender Name Override": s.sender_name_override or "",
        })
    return rows


def _sync_plans(db: Session) -> list[dict]:
    rows = []
    for p in db.query(Plan).order_by(Plan.id).all():
        rows.append({
            "Name": p.name,
            "Local ID": str(p.id),
            "Site": p.site.name if p.site else "",
            "Sender Email": p.sender.email if p.sender else "",
            "Status": p.status or "",
            "Daily Limit": str(p.daily_limit or 0),
            "Interval Minutes": str(p.interval_minutes or 0),
            "Preflight Status": p.preflight_status or "",
            "Fallback Timezone": p.fallback_timezone or "",
            "Sent Count": str(p.sent_count or 0),
            "Last Paused Reason": p.last_paused_reason or "",
            "Created At": _iso(p.created_at),
        })
    return rows


def _sync_messages(db: Session) -> list[dict]:
    rows = []
    recipients = db.query(PlanRecipient).order_by(PlanRecipient.id).all()
    for r in recipients:
        subject = r.snapshot_subject or ""
        if len(subject) > 1000:
            subject = subject[:1000]
        rows.append({
            "Name": f"plan-{r.plan_id}-recipient-{r.id}",
            "Local ID": str(r.id),
            "Plan Name": r.plan.name if r.plan else "",
            "Contact Email": r.contact.email if r.contact else "",
            "Contact Domain": r.contact.domain if r.contact else "",
            "Status": r.status or "",
            "Subject": subject,
            "Scheduled At": _iso(r.scheduled_at),
            "Sent At": _iso(r.sent_at),
            "Replied At": _iso(r.replied_at),
            "Bounced At": _iso(r.bounced_at),
            "Attempt Count": str(r.attempt_count or 0),
            "Failure Category": r.failure_category or "",
            "Delivery Reason": r.delivery_reason or r.error_message or "",
        })
    return rows


def _sync_blocklist(db: Session) -> list[dict]:
    rows = []
    for b in db.query(BlocklistEntry).order_by(BlocklistEntry.id).all():
        rows.append({
            "Name": b.value,
            "Local ID": str(b.id),
            "Type": b.entry_type or "",
            "Source": b.source or "",
            "Reason": b.reason or "",
            "Created At": _iso(b.created_at),
        })
    return rows


def sync_all(db: Session) -> dict:
    cfg = load_config()
    bootstrap_schema()

    payloads = {
        "Prospect Domains": _sync_domains(db),
        "Contacts": _sync_contacts(db),
        "Your Sites": _sync_sites(db),
        "Outreach Plans": _sync_plans(db),
        "Outreach Messages": _sync_messages(db),
        "Blocklist": _sync_blocklist(db),
    }

    summary = {}
    for table_name, rows in payloads.items():
        summary[table_name] = {
            "rows": len(rows),
            **_upsert_rows(cfg, table_name, rows),
        }

    cfg = load_config()
    cfg["last_sync_at"] = datetime.utcnow().isoformat()
    _save_config(cfg)
    return {"ok": True, "summary": summary, "last_sync_at": cfg["last_sync_at"]}
