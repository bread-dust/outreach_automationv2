"""Centralised logging configuration.

Call ``setup_logging()`` once at application startup (before any service
import that uses ``logging.getLogger``).

Logs are written to:
  1. Console (stderr) — coloured by level, INFO and above.
  2. Rotating file ``logs/outreach.log`` — DEBUG and above, 5 MB × 5 backups.
  3. Rotating file ``logs/error.log``   — WARNING and above, 5 MB × 3 backups.

Format: ``2026-04-02 14:03:22 | INFO  | services.crawler | Batch 3 started``
"""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from core.config import BASE_DIR

LOG_DIR = BASE_DIR / "logs"

# 5 MB per file
MAX_BYTES = 5 * 1024 * 1024


def setup_logging(console_level: int = logging.INFO) -> None:
    """Configure root logger with console + two rotating file handlers."""
    LOG_DIR.mkdir(exist_ok=True)

    fmt = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(fmt, datefmt=datefmt)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    # Avoid duplicate handlers on reload
    if root.handlers:
        return

    # --- Console handler (INFO+) ---
    console = logging.StreamHandler()
    console.setLevel(console_level)
    console.setFormatter(formatter)
    root.addHandler(console)

    # --- All-log rotating file (DEBUG+) ---
    all_file = RotatingFileHandler(
        str(LOG_DIR / "outreach.log"),
        maxBytes=MAX_BYTES,
        backupCount=5,
        encoding="utf-8",
    )
    all_file.setLevel(logging.DEBUG)
    all_file.setFormatter(formatter)
    root.addHandler(all_file)

    # --- Error-only rotating file (WARNING+) ---
    err_file = RotatingFileHandler(
        str(LOG_DIR / "error.log"),
        maxBytes=MAX_BYTES,
        backupCount=3,
        encoding="utf-8",
    )
    err_file.setLevel(logging.WARNING)
    err_file.setFormatter(formatter)
    root.addHandler(err_file)

    # Quiet noisy third-party loggers
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("hpack").setLevel(logging.WARNING)
    logging.getLogger("chardet").setLevel(logging.WARNING)
    logging.getLogger("charset_normalizer").setLevel(logging.WARNING)
