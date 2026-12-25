"""
The daily Gemini budget: count every call, refuse the ones past the limit.

config.GEMINI_DAILY_LIMIT calls a day, a warning at config.GEMINI_ALERT_THRESHOLD.
agents/base.py asks before each Gemini call; a refusal sends that call to the next
provider in the lane, as a real "daily quota" error does (bugs_audit_fixed.md, audit #7).

The count is kept in a small SQLite file beside the checkpoints, so it survives a
restart, and the server and a command-line run share it. It holds dates and numbers only.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import config

logger = logging.getLogger(__name__)


def _db_path() -> Path:
    # Read per call: tests and the smoke server point CHECKPOINT_DB at a temp folder.
    return Path(config.CHECKPOINT_DB).with_name("llm_usage.sqlite")


def _quota_day() -> str:
    """Today as Google counts it: its daily limits reset at midnight Pacific time."""
    try:
        zone = ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:            # an image without time zone data: off by an hour in summer
        zone = timezone(timedelta(hours=-8))
    return datetime.now(zone).date().isoformat()


def spend_call() -> bool:
    """Count one Gemini call about to be sent. False = today's budget is used up, do not send it.

    Checked and counted in one statement, so two runs cannot both take the last call.
    A call that then fails stays counted: it was sent. If the count itself cannot be
    kept, the call is allowed with a warning - Google's own limit still stands, and a
    full disk should not end a run.
    """
    limit = config.GEMINI_DAILY_LIMIT
    if limit <= 0:
        return False
    try:
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=5)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS gemini_calls (day TEXT PRIMARY KEY, n INTEGER NOT NULL)")
            rows = conn.execute(
                "INSERT INTO gemini_calls (day, n) VALUES (?, 1) "
                "ON CONFLICT(day) DO UPDATE SET n = n + 1 WHERE n < ? RETURNING n",
                (_quota_day(), limit),
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Gemini budget: could not count this call (%s), sending it anyway", type(exc).__name__)
        return True
    if not rows:
        return False
    if rows[0][0] == config.GEMINI_ALERT_THRESHOLD:
        logger.warning("Gemini budget: %d of %d calls used today", rows[0][0], limit)
    return True
