"""
Atomic JSON file helpers.

Same tmp-file + `os.replace` pattern as `learning/store.py:38-51`: a crash
mid-write can never truncate the file, because readers only ever see the old
inode or the new one, never a half-written one. `os.replace` is atomic on POSIX.

Lifted into its own module here because three separate callers now need it (the
auth store, profile entries, and run logs) and `learning/store.py`'s copy is
private to that package.

`write_json` alone is not enough for a file with more than one writer:
read-modify-write is three steps and only the last is atomic, so two overlapping
writers lose one another's changes entirely. `update_json` holds a per-path lock
across all three.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

# One lock per file, created on demand. Per path rather than one global lock so
# an edit to manual_entries.json does not serialise against an unrelated file.
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(Path(path).resolve())  # so two spellings of one file share a lock
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.RLock()
        return lock


def lock_for(path: Path) -> threading.RLock:
    """The lock `update_json` holds for `path`. For a read-modify-write whose
    step also touches something outside the file (cv_store moves a PDF into
    place beside its index), so both land together. Re-entrant."""
    return _lock_for(path)


# Files a command-line run and the server both change. Only these also get a lock
# other processes respect (bugs_audit_fixed.md #121.1): it covers the file's whole
# folder, and for a folder like the run logs' that could make two unrelated files
# wait on each other.
_SHARED_BY_PROCESSES = {"manual_entries.json", "corrections.json", "exemplars.json"}
_held = threading.local()


@contextmanager
def _against_other_processes(path: Path):
    """Hold `path` against other processes, if it is one they also write.

    The lock is on the folder: the file itself is replaced by every write, and a
    lock file would be one more file to explain. Taken inside `_lock_for(path)`,
    and once per thread, so a nested `update_json` does not wait for itself. The
    system drops it if the process dies. A folder that is missing, or a disk that
    cannot lock, leaves the in-process lock only.
    """
    folder = str(Path(path).resolve().parent)
    held = _held.__dict__.setdefault("folders", set())
    if Path(path).name not in _SHARED_BY_PROCESSES or folder in held:
        yield
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except FileNotFoundError:
        yield
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            log.warning("cannot lock %s against other processes (%s)", folder, type(exc).__name__)
        held.add(folder)
        yield
    finally:
        held.discard(folder)
        os.close(fd)   # releases the lock


def read_json(path: Path, default: Any = None) -> Any:
    """Parse `path`, or return `default` (a new list by default) if absent/empty."""
    if default is None:
        default = []
    if not path.exists():
        return default
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return default
    return json.loads(text)


def read_records(path: Path) -> list:
    """Rows from a store where "no data" and "damaged" must not look alike.

    `read_json` answers `[]` for a file that is absent, empty or whitespace —
    right for a cache, wrong for the auth stores, where "no records" is a
    *decision*: no account has that name, no token is valid, no request is
    waiting. A present-but-empty file is damage, and reading it as "none"
    silently (a) answers those questions wrongly and (b) becomes the base for
    the next read-modify-write, so one transient empty file permanently
    destroys every row the store had. Reproduced before this was written: an
    empty `profiles.json` let `create_profile` mint a second profile for a
    name that already had one — the collision guard bug#68 item 1 exists for —
    and the next write left only that new row on disk.

    So: `[]` only when the file does not exist (a first run), and otherwise a
    raise. A decode error is deliberately left to propagate from `json.loads`
    unchanged — `tokens.json` corrupt raising `JSONDecodeError` is a pinned
    decision (`test_the_admin_still_gets_in_when_tokens_json_is_corrupt`), and
    `ADMIN_TOKEN` is compared before any of these reads, so the admin can
    still sign in and repair the file.
    """
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"{path.name} is present but empty; refusing to read it as 'no records'")
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError(f"{path.name} holds {type(data).__name__}, not a list of records")
    return data


# A process killed between creating its temp file and the rename leaves it behind (#121.2).
STRAY_AGE_SECONDS = 3600
_STRAY_NAME = re.compile(r"\..+\.[a-z0-9_]{8}\.tmp")   # what mkstemp makes in write_text, nobody else's files
_swept: set[str] = set()


def _sweep_strays(folder: Path) -> None:
    """Remove other writes' leftover temp files, once per folder per process. Only
    ones an hour old: a younger one may be a write in progress in another process.
    While a younger one is there the folder is looked at again on the next write,
    because after a crash the server is back within seconds."""
    key = str(folder.resolve())
    if key in _swept:
        return
    young = False
    for stray in folder.glob(".*.tmp"):
        if not _STRAY_NAME.fullmatch(stray.name):
            continue
        try:
            if time.time() - stray.stat().st_mtime > STRAY_AGE_SECONDS:
                stray.unlink()
            else:
                young = True
        except OSError:
            continue   # already gone, or not ours to remove: never fail the write
    if not young:
        _swept.add(key)


def write_text(path: Path, text: str) -> None:
    """Write `text` atomically, creating parent directories as needed.

    Each call gets its own temp file in the target's folder. A shared
    `<file>.tmp` let two writers on one path rename each other's half-written
    file into place - a torn JSON file under 16 threads - or find it already
    gone (`FileNotFoundError`) (bugs_audit_fixed.md #62 item 1).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    _sweep_strays(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        tmp.write_text(text, encoding="utf-8")
        # mkstemp makes the file 0600; keep the mode the file already had (0644 if new).
        os.chmod(tmp, (path.stat().st_mode & 0o777) if path.exists() else 0o644)
        os.replace(tmp, path)  # atomic on POSIX
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_json(path: Path, data: Any) -> None:
    """Write `data` as JSON atomically (`write_text`). Serialised first, so a
    value JSON cannot hold leaves neither a temp file nor a new folder."""
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


def drop_strays(path: Path) -> None:
    """Remove half-written copies of `path` that a killed process left. Call
    under `lock_for(path)`, so none of them is a write in progress."""
    for stray in path.parent.glob(f".{path.name}.*.tmp"):
        stray.unlink(missing_ok=True)


def update_json(path: Path, fn: Callable[[Any], tuple[Any, Any]], default: Any = None) -> Any:
    """Read-modify-write `path` under its lock. Use this for any file with more
    than one writer.

    `fn` receives the parsed contents and returns `(data_to_write, result)`.
    Return `None` as the data to skip the write entirely (nothing changed, e.g. a
    lookup that found no match); `result` is handed back to the caller either way.

    NOTE this only serialises callers that come through here (or hold
    `lock_for(path)`), and only within one process, except for the files named in
    `_SHARED_BY_PROCESSES`. A writer that calls read_json/write_json itself still
    races.
    """
    with _lock_for(path), _against_other_processes(path):
        data, result = fn(read_json(path, default=default))
        if data is not None:
            write_json(path, data)
        return result
