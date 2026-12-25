"""
Delete one account and everything it owns (owner decision 2026-12-16,
`backend/owner_decisions.md` C9; DEC-402). Immediate and permanent. Used by
`POST /me/delete` (the user) and `POST /admin/accounts/{profile_id}/delete`.

Order, and why:

  1. the account is marked closing: its requests get 409, and no run, upload or
     profile entry can start (`user_accounts.begin_closing`);
  2. its runs are stopped and waited for;
  3. `account_delete_started` is written before anything is erased, so a delete
     that fails part way still says who began it (DEC-421);
  4. its content goes: profile entries and their search vectors, saved CVs,
     uploaded CVs, what it taught the agents, its lines in the log plane,
     planner cache, checkpoints, review snapshots, run logs;
  5. its sign-in rows go LAST, in one transaction that also writes the one line
     that stays (`account_deleted`; step 3's line then goes). Until then the
     password or token still works, so a delete that failed part way can simply
     be pressed again;
  6. a few late sweeps catch what a request already under way wrote meanwhile;
  7. in the background, the deleted entries' text is taken out of the search
     index's own file (`backend/index_erase.py`, DEC-420).

Not reached from here, and said so to the owner (`backend/owner_decisions.md`
C17): the frozen `tokens.json` / `profiles.json` / `requests.json`, agent memory
saved before accounts had their own folder, the server's own output, backups,
Langfuse.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
import time

import config
from backend import cv_store, index_erase, logplane
from backend.auth import db, profiles, store, user_accounts
from backend.deps import ScopeError, contained_path
from backend.jsonstore import drop_strays, read_json, update_json
from backend.routes import profile as profile_routes
from backend.runs import erase, registry
from learning.store import remove_account_memory

log = logging.getLogger("backend")

# Every id `profiles._new_record` mints. The admin's own `p-__admin__` does not
# match, so it can never be deleted here whatever a route forgets to check.
_PROFILE_ID = re.compile(r"p-[0-9a-f]{8}")
STOP_WAIT_SECONDS = 15
SWEEP_AFTER_SECONDS = (5, 60, 600, 1800)
_dropped: dict[str, set[str]] = {}   # profile id -> vector ids its delete removed


class AlreadyClosing(Exception):
    """Another request is deleting this account right now."""


class RunStillEnding(Exception):
    """A run was told to stop and is still in its current step. Nothing erased."""


class DeleteFailed(Exception):
    """Stopped part way. Safe to call again."""


def delete_account(profile_id: str, actor: str) -> None:
    """Delete the account. The caller has already proven the right to. Raises
    store.NotFound, AlreadyClosing, RunStillEnding or DeleteFailed."""
    if not _PROFILE_ID.fullmatch(profile_id or ""):
        raise store.NotFound("No such account.")
    if not user_accounts.begin_closing(profile_id):
        raise AlreadyClosing()
    closed = False
    try:
        if profiles.display_for(profile_id) is None:
            raise store.NotFound("No such account.")
        log.info("deleting account %s, asked by %s", profile_id, actor)
        if not registry.end_all_for(profile_id, STOP_WAIT_SECONDS):
            raise RunStillEnding()
        with registry.owner_lock(profile_id):
            _erase_content(profile_id, actor)
            store.delete_account(profile_id, before_commit=lambda: logplane.write(
                "audit", event="account_deleted", actor=actor, profile_id=profile_id, critical=True))
        closed = True
    except (RunStillEnding, store.NotFound):
        raise
    except Exception as exc:
        # The class only: an exception's text can quote a file.
        log.error("deleting account %s failed: %s", profile_id, type(exc).__name__)
        raise DeleteFailed() from exc
    finally:
        # Once deleted, the mark stays for this process: the id is never reused,
        # and it keeps refusing a request that signed in before the delete.
        if not closed:
            user_accounts.end_closing(profile_id)
    db.flush_wal()
    try:
        # `account_deleted` is on file now, so the started line has done its job.
        logplane.forget({profile_id})
    except Exception as exc:      # the late sweeps try again
        log.error("deleted account %s: its last log lines stay for now: %s", profile_id,
                  type(exc).__name__)
    try:
        threading.Thread(target=_sweep_later, args=(profile_id,),
                         name=f"sweep-{profile_id}", daemon=True).start()
    except RuntimeError:
        log.error("no late sweep for deleted account %s: no thread to run it", profile_id)


def finish_log_cleanup() -> None:
    """At boot: an account whose delete finished, but whose other log lines were
    still there when the server stopped (DEC-421). Never raises. The account must
    really be gone: a commit that failed leaves a false `account_deleted` line."""
    try:
        seen: dict[str, set[str]] = {"account_delete_started": set(), "account_deleted": set()}
        for entry in logplane._read_all("audit"):
            if isinstance(entry, dict) and entry.get("event") in seen and entry.get("profile_id"):
                seen[entry["event"]].add(entry["profile_id"])
        for profile_id in seen["account_delete_started"] & seen["account_deleted"]:
            if profiles.display_for(profile_id) is None:
                logplane.forget({profile_id})
    except Exception as exc:
        log.error("log lines of a deleted account could not be cleaned up: %s", type(exc).__name__)


def _erase_content(profile_id: str, actor: str) -> None:
    """Everything but the sign-in rows. The runs go last: entries, saved CVs and
    log lines are found through them, so a retry finds those too."""
    owners, request_ids = store.account_ids(profile_id)
    runs = erase.owned_runs(owners)
    # Critical: if this cannot be written, nothing is erased (DEC-421).
    logplane.write("audit", event="account_delete_started", actor=actor,
                   profile_id=profile_id, critical=True)
    _drop_entries(profile_id, set(runs))
    for records in runs.values():
        for record in records:
            _drop_exports(record)
    _drop_folders(profile_id)
    for owner in owners - {profile_id}:     # a run from before accounts is owned by a token id
        remove_account_memory(owner)
    logplane.forget(owners, set(runs), request_ids, keep_deleted=False)
    erase.drop_runs(runs)
    registry.forget(profile_id)


def _drop_entries(profile_id: str, run_ids: set[str]) -> None:
    """Its Build-Profile entries and checkpoint answers. An answer saved before
    entries had owners is found by the run it came from."""
    def mine(entry) -> bool:
        if not isinstance(entry, dict):
            return False
        owner = entry.get("owner")
        return owner == profile_id or (not owner and entry.get("run_id") in run_ids)

    path = profile_routes.MANUAL_ENTRIES
    found = [vid for e in read_json(path) if mine(e) for vid in profile_routes._vector_ids(e)]
    # Remembered for the late sweeps and for a retry: after a first try that
    # failed further on, the file no longer has these rows.
    _dropped.setdefault(profile_id, set()).update(found)
    ids = sorted(_dropped[profile_id])
    # Vectors first: an entry gone from the file but still searchable would have
    # no owner on record, and other accounts' runs could be given it.
    profile_routes._drop_vectors(ids)

    def keep_others(entries):
        drop_strays(path)
        kept = [e for e in entries if not mine(e)]
        return (kept if len(kept) != len(entries) else None), None

    update_json(path, keep_others)
    if ids:
        try:
            # Again: an index rebuild can put an entry back between the drop
            # above and this write, which is all it reads (#151.2).
            profile_routes._drop_vectors(ids)
        finally:
            if found:       # not on every late sweep: each erase rewrites the whole file
                index_erase.request()


def _drop_exports(record: dict) -> None:
    # By the run's own record too: a run from before accounts saved its files
    # in a folder that is not named after this account.
    for relative in registry.current_export(record).values():
        try:
            path = contained_path(config.OUTPUTS_DIR, str(relative))
        except ScopeError:
            continue   # not one of our files (registry.delete_document's rule)
        path.unlink(missing_ok=True)
        # A run from before accounts: its folder is named after a token id.
        folder = path.parent
        if folder != config.OUTPUTS_DIR.resolve() and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def _drop_folders(profile_id: str) -> None:
    cv_store.delete_all(profile_id)
    folder = contained_path(config.OUTPUTS_DIR, profile_id)
    if folder.is_dir():
        shutil.rmtree(folder)
    remove_account_memory(profile_id)       # what its runs taught the agents (C9, DEC-420)


def _sweep_later(profile_id: str) -> None:
    """Take out again what a request already under way wrote after the delete,
    and a vector an index rebuild brought back (145.K1). In memory: a restart
    drops the schedule."""
    waited = 0
    for due in SWEEP_AFTER_SECONDS:
        time.sleep(due - waited)
        waited = due
        for name, step in (("vectors", lambda: profile_routes._drop_vectors(
                               sorted(_dropped.get(profile_id, ())))),
                           ("entries", lambda: _drop_entries(profile_id, set())),
                           ("folders", lambda: _drop_folders(profile_id)),
                           ("log lines", lambda: logplane.forget({profile_id}))):
            try:
                step()
            except Exception as exc:
                log.error("late sweep of deleted account %s: %s failed: %s", profile_id, name,
                          type(exc).__name__)
    if _dropped.pop(profile_id, None) and waited:
        index_erase.request()       # for what a rebuild brought back meanwhile
