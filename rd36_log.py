"""RD36 Tools - Session debug logging (writes timestamped logs to ./logs/)."""

from __future__ import annotations

import datetime
import logging
import os
import platform
import sys
import traceback
from typing import Optional

APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(APP_DIR, "logs")
MAX_KEEP_LOGS = 20

_initialized = False
_log_path: Optional[str] = None
_root_logger = logging.getLogger("rd36")


def _prune_old_logs() -> None:
    try:
        entries = [
            os.path.join(LOG_DIR, f)
            for f in os.listdir(LOG_DIR)
            if f.startswith("rd36_tools_") and f.endswith(".log")
        ]
        entries.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for old in entries[MAX_KEEP_LOGS:]:
            try:
                os.remove(old)
            except OSError:
                pass
    except OSError:
        pass


def init_logging(version: str, admin: bool, echo_debug: bool = False) -> Optional[str]:
    """Initialize file debug logging once per process. Returns log file path."""
    global _initialized, _log_path
    if _initialized:
        return _log_path
    _initialized = True
    _root_logger.setLevel(logging.DEBUG)
    _root_logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s.%(msecs)03d [%(levelname)-7s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        _prune_old_logs()
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        _log_path = os.path.join(LOG_DIR, f"rd36_tools_{stamp}.log")
        fh = logging.FileHandler(_log_path, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        _root_logger.addHandler(fh)
    except OSError:
        _log_path = None

    if echo_debug:
        sh = logging.StreamHandler(sys.stderr)
        sh.setLevel(logging.DEBUG)
        sh.setFormatter(fmt)
        _root_logger.addHandler(sh)

    _root_logger.info(
        "=== RD36 Tools v%s started | Python %s | %s | admin=%s | argv=%s ===",
        version,
        platform.python_version(),
        platform.platform(),
        admin,
        sys.argv,
    )
    return _log_path


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"rd36.{name}")


def current_log_path() -> Optional[str]:
    return _log_path


def log_exception(logger: logging.Logger, context: str, exc: BaseException) -> None:
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    logger.error("%s: %s\n%s", context, exc, tb.rstrip())
