"""SQLAlchemy engine and session management.

Dual-pool design — Background work (crawler threads, APScheduler jobs, AI
research daemon, FastAPI BackgroundTasks) and FastAPI request handlers
each get their own SQLAlchemy engine + connection pool. Both pools point
at the same SQLite file (WAL mode supports concurrent readers + 1 writer
just fine), but they don't share connection slots — so a crawl burst
can never starve the UI's pool, and switching pages during a crawl no
longer waits for a worker to release a connection.

Routing:
  - FastAPI endpoints via Depends(get_db) → ApiSessionLocal (api_engine)
  - Everything else (services/, scheduler/, background tasks)
    that imports SessionLocal directly → WorkerSessionLocal (worker_engine)

The `engine` and `SessionLocal` names are kept as aliases for backward
compatibility — SessionLocal aliases the worker pool because every
non-API caller is, by definition, doing background work.
"""

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from sqlalchemy.pool import QueuePool

from .config import DATABASE_URL


# SQLite concurrency hardening — every new connection gets these PRAGMAs.
# Hooked to a function so we can attach it to both engines below.
def _attach_sqlite_pragmas(target_engine):
    @event.listens_for(target_engine, "connect")
    def _set_pragmas(dbapi_conn, _connection_record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=15000")
            cur.execute("PRAGMA synchronous=NORMAL")  # safe with WAL, much faster
        finally:
            cur.close()


# API engine — exclusively for FastAPI request handlers (via get_db()).
# Small dedicated pool: peak concurrent UI requests is well under 10 even
# with auto-poll and parallel page-load fetches. pool_timeout is short so
# the UI fails fast on the rare case the pool is exhausted, instead of
# spinning a 30-second wait on the user's screen.
api_engine = create_engine(
    DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=QueuePool,
    pool_size=10,
    max_overflow=10,
    pool_timeout=10,
    pool_recycle=3600,
    pool_pre_ping=True,
)
_attach_sqlite_pragmas(api_engine)


# Worker engine — for crawl workers (CRAWL_CONCURRENCY=5), the AI research
# daemon, APScheduler jobs (delivery / sync / lifecycle), prescreen jobs,
# draft generation pools (max_workers=3), and any FastAPI BackgroundTasks.
# Larger pool (25+25=50) covers the burst capacity and is fully isolated
# from the API pool above.
worker_engine = create_engine(
    DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=QueuePool,
    pool_size=25,
    max_overflow=25,
    pool_timeout=30,
    pool_recycle=3600,
    pool_pre_ping=True,
)
_attach_sqlite_pragmas(worker_engine)


ApiSessionLocal = sessionmaker(bind=api_engine, autoflush=False, expire_on_commit=False)
WorkerSessionLocal = sessionmaker(bind=worker_engine, autoflush=False, expire_on_commit=False)


# Backward-compat aliases — every existing import keeps working unchanged.
# `SessionLocal` aliases the WORKER pool intentionally: every non-API caller
# (services/*, scheduler/*, BackgroundTasks that open a fresh session in a
# background thread) is doing background work and should not consume the
# UI's reserved pool. API endpoints use Depends(get_db) which routes to
# ApiSessionLocal explicitly.
engine = api_engine  # used by migrations / create_all (same .db file regardless)
SessionLocal = WorkerSessionLocal


class Base(DeclarativeBase):
    pass


def get_db():
    """FastAPI dependency — always uses the dedicated API pool."""
    db = ApiSessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """Create all tables (used on first run)."""
    from . import models  # noqa: F401 - ensure models are registered
    Base.metadata.create_all(bind=api_engine)
