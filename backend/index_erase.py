"""
Takes deleted text off the disk after a delete, away from the request
(owner decision C9; bugs_audit_fixed.md #151.1; DEC-420).

Deleting a vector removes it from search only: its text stays readable in
Chroma's file until `VectorStore.erase_deleted` rewrites that file. That can take
two minutes, and index writes wait meanwhile, so it runs on one background
thread, and deletes that come close together share one erase.

What is still owed is kept as an empty file beside the index (`.erase_due`): a
restart, or an erase that kept failing, is picked up at the next start
(`resume`) or by the next delete.
"""

from __future__ import annotations

import logging
import threading
import time

import config
from backend.vectorstore import get_vector_store

log = logging.getLogger("backend")

GATHER_SECONDS = 5                   # deletes this close together share one erase
RETRY_AFTER_SECONDS = (60, 600, 1800)
START_AFTER_SECONDS = 60             # at boot: after the server is up, it loads the embedder

_lock = threading.Lock()
_due = False                         # asked for since the last erase began
_running = False


def _marker():
    return config.VECTORDB_DIR / ".erase_due"


def request(after: float = GATHER_SECONDS) -> None:
    """Ask for an erase soon. Call it after the vectors are dropped. Never
    raises: the records are out of search either way."""
    global _due, _running
    with _lock:
        _due = True
        try:
            _marker().touch()
        except OSError as exc:
            log.error("could not note that an index erase is due (%s); a restart would forget it",
                      type(exc).__name__)
        if _running:
            return
        _running = True
        try:
            threading.Thread(target=_run, args=(after,), name="index-erase", daemon=True).start()
        except RuntimeError:
            _running = False
            log.error("no thread for the index erase; the next delete or restart will retry it")


def resume() -> None:
    """At boot: do the erase an earlier process still owed, if any."""
    if _marker().exists():
        request(after=START_AFTER_SECONDS)


def _run(wait: float) -> None:
    global _due, _running
    retries = iter(RETRY_AFTER_SECONDS)
    while True:
        time.sleep(wait)
        with _lock:
            _due = False
        try:
            get_vector_store().erase_deleted()
            failed = None
        except Exception as exc:
            # The class only: the message can quote the erase script's output.
            failed = type(exc).__name__
        with _lock:
            if failed is None:
                if not _due:
                    _forget_marker()
                    _running = False
                    return
                wait, retries = GATHER_SECONDS, iter(RETRY_AFTER_SECONDS)
                continue
            wait = next(retries, None)
            if wait is None and _due:       # a delete came during the last try: it gets its own retries
                retries = iter(RETRY_AFTER_SECONDS)
                wait = next(retries)
            if wait is None:
                _running = False
                log.error("erasing deleted text from the search index failed (%s); "
                          "the next delete or restart will retry it", failed)
                return
        log.warning("erasing deleted text from the search index failed (%s); trying again in %ss",
                    failed, wait)


def _forget_marker() -> None:
    try:
        _marker().unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not clear the index-erase note (%s); it runs once more at the next start",
                    type(exc).__name__)
