"""
本地 AI 外联邮件系统 V1
========================
本地运行的单用户 Web 应用，覆盖 域名导入 → 自动抓取联系邮箱 → 未收录池 → 正式邮箱库
→ 站点/发件箱/模板 → AI 研究与草稿生成 → 人工 review/rewrite → Gmail 发送
→ 回复/退信同步 → 状态回写 的完整闭环。

技术栈: FastAPI + Jinja2/HTMX/Alpine + SQLite + APScheduler + Sub2API (gpt-5.4) + Gmail SMTP/IMAP
运行方式: python main.py  →  浏览器打开 http://127.0.0.1:8899
"""

import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pathlib import Path

# Logging must be configured before any service import
from core.logging_config import setup_logging
setup_logging()

from core.config import HOST, PORT
from core.database import init_db
from core.scheduler import scheduler, start_scheduler, shutdown_scheduler

# API routers
from api.crawl import router as crawl_router
from api.staged import router as staged_router
from api.contacts import router as contacts_router
from api.senders import router as senders_router
from api.sites import router as sites_router
from api.templates_ import router as templates_router
from api.plans import router as plans_router
from api.blocklist import router as blocklist_router
from api.events import router as events_router
from api.ai_research import router as ai_research_router
from api.ai_drafts import router as ai_drafts_router
from api.cloud_sync import router as cloud_sync_router
from api.settings import router as settings_router
from api.replies import router as replies_router
from api.cooperations import router as cooperations_router

BASE_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Lifespan (replaces deprecated on_event("startup") / on_event("shutdown"))
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- Startup ---
    init_db()
    from core.database import engine, SessionLocal
    from core.migrations import run_migrations
    from core.startup_recovery import recover_stale_states
    run_migrations(engine)
    db = SessionLocal()
    try:
        recover_stale_states(db)
    finally:
        db.close()
    start_scheduler()

    yield  # app is running

    # --- Shutdown ---
    shutdown_scheduler()
    # Stop the batch-research thread pool so a stuck AI call doesn't keep
    # the interpreter alive past lifespan shutdown.
    from api.ai_research import shutdown_batch_research_executor
    shutdown_batch_research_executor(wait=False)


app = FastAPI(title="邮箱采集与邮件外链系统", version="1.0.0", lifespan=lifespan)

# Static files & templates
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# Register API routers
app.include_router(crawl_router, prefix="/api/crawl-batches", tags=["crawl"])
app.include_router(staged_router, prefix="/api/staged-contacts", tags=["staged"])
app.include_router(contacts_router, prefix="/api/contacts", tags=["contacts"])
app.include_router(senders_router, prefix="/api/senders", tags=["senders"])
app.include_router(sites_router, prefix="/api/sites", tags=["sites"])
app.include_router(templates_router, prefix="/api/templates", tags=["templates"])
app.include_router(plans_router, prefix="/api/plans", tags=["plans"])
app.include_router(blocklist_router, prefix="/api/blocklist", tags=["blocklist"])
app.include_router(events_router, prefix="/api/events", tags=["events"])
app.include_router(ai_research_router, prefix="/api/ai-research", tags=["ai-research"])
app.include_router(ai_drafts_router, prefix="/api/ai-drafts", tags=["ai-drafts"])
app.include_router(cloud_sync_router, prefix="/api/cloud-sync", tags=["cloud-sync"])
app.include_router(settings_router, prefix="/api/settings", tags=["settings"])
app.include_router(replies_router, prefix="/api/replies", tags=["replies"])
app.include_router(cooperations_router, prefix="/api/cooperations", tags=["cooperations"])


# ---------------------------------------------------------------------------
# Page routes (serve Jinja2 HTML)
# ---------------------------------------------------------------------------

@app.get("/", name="home")
async def page_home(request: Request):
    return templates.TemplateResponse(request, "home.html")


@app.get("/crawl", name="page_crawl")
async def page_crawl(request: Request):
    return templates.TemplateResponse(request, "crawl.html")


@app.get("/staged", name="page_staged")
async def page_staged(request: Request):
    return templates.TemplateResponse(request, "staged.html")


@app.get("/contacts", name="page_contacts")
async def page_contacts(request: Request):
    return templates.TemplateResponse(request, "contacts.html")


@app.get("/senders", name="page_senders")
async def page_senders(request: Request):
    return templates.TemplateResponse(request, "senders.html")


@app.get("/sites", name="page_sites")
async def page_sites(request: Request):
    return templates.TemplateResponse(request, "sites.html")


@app.get("/email-templates", name="page_templates")
async def page_templates(request: Request):
    return templates.TemplateResponse(request, "email_templates.html")


@app.get("/plans", name="page_plans")
async def page_plans(request: Request):
    return templates.TemplateResponse(request, "plans.html")


@app.get("/ai-research", name="page_ai_research")
async def page_ai_research(request: Request):
    return templates.TemplateResponse(request, "ai_research.html")


@app.get("/ai-drafts", name="page_ai_drafts")
async def page_ai_drafts(request: Request):
    return templates.TemplateResponse(request, "ai_drafts.html")


@app.get("/replies", name="page_replies")
async def page_replies(request: Request):
    return templates.TemplateResponse(request, "replies.html")


@app.get("/blocklist", name="page_blocklist")
async def page_blocklist(request: Request):
    return templates.TemplateResponse(request, "blocklist.html")


@app.get("/cloud-sync", name="page_cloud_sync")
async def page_cloud_sync(request: Request):
    return templates.TemplateResponse(request, "cloud_sync.html")


@app.get("/settings", name="page_settings")
async def page_settings(request: Request):
    return templates.TemplateResponse(request, "settings.html")


if __name__ == "__main__":
    print("=" * 50)
    print("  本地 AI 外联邮件系统 V1")
    print(f"  http://{HOST}:{PORT}")
    print("=" * 50)
    uvicorn.run("main:app", host=HOST, port=PORT, reload=False)
