"""
`accounts.db` — the one SQLite file behind the auth stores. No FastAPI import.

Replaces the three flat JSON files (`profiles.json`, `tokens.json`,
`requests.json`) that `backend/auth/profiles.py` and `store.py` used to read,
modify and rewrite whole under a module `RLock`. Same function contracts above
it, different storage below it (batch B1, `backend/user_admin_batches.md`).

Tables (created by `_create_schema`, `CREATE TABLE IF NOT EXISTS`):

    schema_meta  key PK, value
    profiles     profile_id PK, identifier_norm UNIQUE, display, created
    tokens       id PK, token_hash UNIQUE, token_prefix, identifier,
                 profile_id -> profiles (NULL until a legacy token is first
                 used), role, runs_remaining, created, request_id,
                 last_used_at, expires_at, revoked_at, revoked_by,
                 runs_allowed (NULL = unknown)                (schema 5)
    requests     id PK, kind, identifier, note, status, created, resolved,
                 token_id
    admins          username PK, display, pw_hash, created, last_login,
                    password_changed                         (schema 3, B4)
    admin_sessions  sid_hash PK, username -> admins (CASCADE), created,
                    expires_at, user_agent                   (schema 3, B4)
    user_credentials   profile_id PK -> profiles (CASCADE), pw_hash, created,
                       last_login, password_changed          (schema 4, B5)
    user_sessions      sid_hash PK, profile_id -> profiles (CASCADE), created,
                       expires_at, user_agent                (schema 4, B5)
    request_passwords  request_id PK -> requests (CASCADE), pw_hash: the
                       password given at sign-up, waiting for approval (schema 4, B5)
    user_state         profile_id PK -> profiles (CASCADE), state (JSON text),
                       updated                               (schema 4, B5)

The four trailing `tokens` columns are read since batch B3 (revoke, expiry,
last use). Since schema version 2 (batch B2, S2) the raw token is
never stored: `token_hash` is its SHA-256 (`crypto.hash_secret`) and
`token_prefix` its first 6 characters, for display only. A version-1 database
(B1: raw `tokens.token`) is rebuilt in place on its first open by
`_migrate_v1_to_v2`, hashing every row, so every issued token keeps working.
Each batch since B1 adds its tables with `CREATE TABLE IF NOT EXISTS` and a
`SCHEMA_VERSION` bump, never an ALTER: a new table needs no migration code
(schema 3 added the admin tables, schema 4 the user password, session and
state tables). One-way like every bump: an older build refuses the file.

How a caller uses it:

    with db.transaction() as conn:   # BEGIN IMMEDIATE ... COMMIT; ROLLBACK on raise
        ...
    with db.reading() as conn:       # no transaction; one connection, closed after

`transaction()` is re-entrant **per thread**: a store function called from
inside another one (`store.approve_request` -> `profiles.create_profile`) joins
the outer transaction instead of opening a second write connection that would
wait on the first until the busy timeout. Every mutation therefore owns exactly
one transaction, and a raise anywhere inside it undoes all of it. `reading()`
inside a transaction uses that transaction's connection, so it sees the
transaction's own uncommitted rows.

Connections are opened per call and never shared across threads. The path is
resolved per call from `config.KB_AUTH_DIR` (the lazy rule the JSON stores
followed, so a test can point it at a tmp_path); schema creation and the JSON
import run once per path per process (`_ready`).

The JSON import (`_import_json`) copies every row of the three files in one
transaction, once, and never touches the files: they stay as the rollback. It
refuses (raises `AuthDbError`) rather than guess: a duplicate id, a row missing
its key, a file present but empty or corrupt (DEC-124's rule: "no records" is a
decision, not a read error). A refused import rolls back and deletes a database
this call created, so the next call tries again from the same JSON.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import config
from backend.auth import crypto
from backend.jsonstore import read_records

log = logging.getLogger("backend")

DB_NAME = "accounts.db"
SCHEMA_VERSION = 5   # 5 = runs_allowed on tokens (DEC-405); 1 = B1 (raw tokens.token); 2 = B2 (token_hash + token_prefix); 3 = B4 (admins, admin_sessions); 4 = B5 (user_credentials, user_sessions, request_passwords, user_state)
BUSY_TIMEOUT_SECONDS = 15.0
IMPORT_MARKER = "json_imported"
# A file beside the database, written once the import has committed. The
# `schema_meta` marker above lives INSIDE the database, so it disappears with
# it: a deleted or unmounted `accounts.db` would otherwise be recreated and
# re-imported from JSON that stopped changing at the import, quietly handing
# back old run allowances, re-opening approved requests and forgetting every
# account approved since. With this file present and the database missing,
# opening refuses (`AuthDbError`) instead. Delete it by hand only to re-import
# on purpose.
# Limit, said plainly: the flag sits in the SAME folder as the database, so it
# guards a lost or emptied FILE, not a lost FOLDER. If KB_AUTH_DIR itself is
# missing or its volume not mounted, flag and JSON are gone too, and boot makes
# a fresh empty database (every token then reads as unknown, nothing stale is
# imported). Check the volume before first boot (B12).
IMPORTED_FLAG = "accounts.db.imported"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    profile_id      TEXT PRIMARY KEY,
    identifier_norm TEXT NOT NULL UNIQUE,
    display         TEXT NOT NULL DEFAULT '',
    created         TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tokens (
    id             TEXT PRIMARY KEY,
    token_hash     TEXT NOT NULL UNIQUE,      -- crypto.hash_secret(raw), never the raw token
    token_prefix   TEXT NOT NULL DEFAULT '',  -- first 6 chars, display only
    identifier     TEXT NOT NULL,
    profile_id     TEXT REFERENCES profiles(profile_id),
    role           TEXT NOT NULL DEFAULT 'user',
    runs_remaining INTEGER,
    created        TEXT NOT NULL DEFAULT '',
    request_id     TEXT,
    last_used_at   TEXT,
    expires_at     TEXT,
    revoked_at     TEXT,
    revoked_by     TEXT,
    runs_allowed   INTEGER                    -- every run given so far, NULL = unknown (a row from before schema 5)
);
CREATE INDEX IF NOT EXISTS idx_tokens_profile ON tokens(profile_id);

CREATE TABLE IF NOT EXISTS requests (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL DEFAULT 'signup' CHECK (kind IN ('signup', 'topup')),
    identifier TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'approved', 'rejected')),
    created    TEXT NOT NULL DEFAULT '',
    resolved   TEXT,
    token_id   TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status);

CREATE TABLE IF NOT EXISTS admins (
    username         TEXT PRIMARY KEY,       -- admins.normalise_username()
    display          TEXT NOT NULL DEFAULT '',
    pw_hash          TEXT NOT NULL,          -- crypto.hash_password(), self-describing
    created          TEXT NOT NULL DEFAULT '',
    last_login       TEXT,
    password_changed TEXT
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    sid_hash   TEXT PRIMARY KEY,             -- crypto.hash_secret(session id), never the id
    username   TEXT NOT NULL REFERENCES admins(username) ON DELETE CASCADE,
    created    TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_user ON admin_sessions(username);

CREATE TABLE IF NOT EXISTS user_credentials (
    profile_id       TEXT PRIMARY KEY REFERENCES profiles(profile_id) ON DELETE CASCADE,
    pw_hash          TEXT NOT NULL,          -- crypto.hash_password(), self-describing
    created          TEXT NOT NULL DEFAULT '',
    last_login       TEXT,
    password_changed TEXT
);

CREATE TABLE IF NOT EXISTS user_sessions (
    sid_hash   TEXT PRIMARY KEY,             -- crypto.hash_secret(session id), never the id
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    created    TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_profile ON user_sessions(profile_id);

CREATE TABLE IF NOT EXISTS request_passwords (
    request_id TEXT PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    pw_hash    TEXT NOT NULL                 -- moved to user_credentials on approval
);

CREATE TABLE IF NOT EXISTS user_state (
    profile_id TEXT PRIMARY KEY REFERENCES profiles(profile_id) ON DELETE CASCADE,
    state      TEXT NOT NULL,                -- JSON, at most user_accounts.MAX_STATE_BYTES
    updated    TEXT NOT NULL
);
"""


class AuthDbError(Exception):
    """The auth database or its one-shot import cannot be used as it is.

    Never a request error: it means the data on disk needs a person (a
    duplicate id in the old JSON, a database from a newer build). Routes do not
    catch it, so it surfaces as a 500 and, at boot, as a refusal to start.
    """


# The connection of the transaction this thread has open, else None. A store
# function called inside another one finds it here and joins.
_local = threading.local()

# Paths whose schema exists and whose JSON import has run in this process.
_READY: set[str] = set()
_READY_LOCK = threading.RLock()


def db_path() -> Path:
    """`accounts.db` under the folder `config.KB_AUTH_DIR` names *right now*."""
    return config.KB_AUTH_DIR / DB_NAME


def imported_flag_path() -> Path:
    """`IMPORTED_FLAG` beside the database, resolved per call like `db_path`."""
    return config.KB_AUTH_DIR / IMPORTED_FLAG


def _write_imported_flag(path: Path) -> None:
    """Idempotent. Atomic (temp file + `os.replace`), so a crash never leaves a
    half-written flag. Called after every successful `_ready`, which also covers
    a crash between the import's COMMIT and this write: the next start finds
    the in-database marker and writes the flag then."""
    flag = path.parent / IMPORTED_FLAG
    if flag.exists():
        return
    tmp = flag.with_name(f".{IMPORTED_FLAG}.{os.getpid()}.tmp")
    tmp.write_text(datetime.now(timezone.utc).isoformat() + "\n", encoding="utf-8")
    os.replace(tmp, flag)


def _connect(path: Path) -> sqlite3.Connection:
    """Open an EXISTING database file. Never creates one.

    `mode=rw` in a SQLite URI: a missing file raises `OperationalError` instead
    of being created empty. A plain `sqlite3.connect(path)` creates it, which is
    how a database deleted under a running server came back as a 0-byte file
    that slipped past the IMPORTED_FLAG guard and was re-imported from stale
    JSON on the next start (review 2026-11-19, DEC-216). Only `_ready` makes the
    file, with `os.open(O_EXCL)`, before it calls this.

    `as_uri()` percent-encodes the path, so a `?`, `#` or `%` in KB_AUTH_DIR
    cannot be read as part of the URI and open a different file.
    """
    # isolation_level=None: autocommit, so the BEGIN/COMMIT below are the only
    # transaction boundaries and nothing opens one behind our back.
    uri = path.resolve().as_uri() + "?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")  # per connection; not stored in the file
    # Per connection too: overwrite what a change frees, not only mark it free.
    # On every connection, or an ordinary update leaves an old copy of a row
    # that deleting the account later cannot reach (DEC-402).
    conn.execute("PRAGMA secure_delete = ON")
    return conn


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass  # the caller closes the connection; SQLite undoes an open transaction on close


def _restrict(path: Path) -> None:
    """chmod 0600 the database and whichever of its -wal/-shm exist, on each
    process's first open of the path (inside `_ready`; not per request).

    Was done only when `_ready` itself created the file, so a database restored
    or copied in at the default umask (0644), and the -wal/-shm SQLite then
    creates with the same mode, stayed readable by every local user: password
    hashes, session hashes, every name and note. Best effort: a failure (a
    read-only mount, a file owned by someone else) is a warning, not a refusal.
    """
    # From the resolved path: `_connect` opens the symlink target, and SQLite
    # puts -wal/-shm beside the target, not beside the link.
    base = path.resolve()
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(base) + suffix)
        try:
            if target.exists() and (target.stat().st_mode & 0o077):
                os.chmod(target, 0o600)
        except OSError as exc:
            log.warning("could not restrict %s to 0600: %s", target.name, exc)


def _create_file(path: Path) -> bool:
    """Create `path` empty with mode 0600 if absent. True only if THIS call made it.

    `O_EXCL` makes the answer atomic across processes. The old `created = not
    path.exists()` was a stat before connect, so two processes opening a fresh
    folder at once (the server's boot and `python -m backend.admin_cli`) could
    both think they created the file, and the one whose import then failed
    (busy timeout, Ctrl-C) deleted the database the other had just committed.
    """
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _checkpoint(conn: sqlite3.Connection) -> None:
    """`wal_checkpoint(TRUNCATE)` after a migration, with a few retries.

    SQLite does not raise when a reader blocks the checkpoint; it returns
    `busy = 1` and leaves the WAL (holding pre-migration pages, i.e. raw tokens)
    in place. That result used to be ignored. Now it is read, retried, and a
    leftover is logged by name so nobody backs up a -wal believing it clean.
    """
    for attempt in range(5):
        busy, _log_frames, _done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not busy:
            return
        time.sleep(0.2 * (attempt + 1))
    log.warning("auth: %s-wal could not be truncated after the token-hash migration "
                "(another connection held a read). It may still hold pre-migration raw "
                "tokens until the next checkpoint; restart with other readers closed "
                "before taking a backup.", DB_NAME)


def flush_wal() -> None:
    """Empty the write-ahead log, which keeps copies of old pages, after rows
    that must not be recoverable were deleted. Best effort: the rows are gone."""
    try:
        with reading() as conn:
            if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                log.info("auth: %s-wal not emptied yet: another connection is reading", DB_NAME)
    except sqlite3.Error as exc:
        log.warning("auth: could not empty %s-wal: %s", DB_NAME, exc)


def _drop_files(path: Path) -> None:
    base = path.resolve()
    for suffix in ("", "-wal", "-shm"):
        Path(str(base) + suffix).unlink(missing_ok=True)


def _safe_to_drop(path: Path) -> bool:
    """May a failed first open delete the database file it created?

    Only when nothing has been committed into it by anyone. `O_EXCL` makes one
    process the creator, but another process can still connect to that 0-byte
    file, win `BEGIN IMMEDIATE`, import and commit while the creator waits; if
    the creator then fails (busy timeout, Ctrl-C) and deletes the file, it
    deletes the other's committed import (review of the fixes, 2026-11-19).
    So: never once the flag exists, and never when a fresh look at the file
    finds the import marker. Any doubt keeps the file.
    """
    if imported_flag_path().exists():
        return False
    try:
        conn = _connect(path)
    except sqlite3.Error:
        return False
    try:
        try:
            row = conn.execute("SELECT 1 FROM schema_meta WHERE key = ?", (IMPORT_MARKER,)).fetchone()
        except sqlite3.OperationalError:
            return True  # no schema_meta table: nothing was ever committed
        return row is None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _create_schema(conn: sqlite3.Connection) -> bool:
    """Create missing tables, then bring an older database up to
    `SCHEMA_VERSION`. True if a migration rewrote data (the caller then
    truncates the WAL, so the old rows do not linger in it).

    Note `CREATE TABLE IF NOT EXISTS` leaves an existing table exactly as it
    is: on a version-1 database `tokens` keeps its raw `token` column until
    `_migrate_v1_to_v2` rebuilds it. That is why nothing in `_SCHEMA` may index
    a column added after version 1 - the index statement would run against
    the old table first and fail.
    """
    # Statement by statement: `executescript` commits first, which would end the
    # transaction `_ready` is holding.
    for statement in _SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                     (str(SCHEMA_VERSION),))
        return False
    version = int(row["value"])
    if version > SCHEMA_VERSION:
        raise AuthDbError(
            f"{DB_NAME} is schema version {row['value']}, but this build only knows "
            f"version {SCHEMA_VERSION}. Refusing to open a database from a newer build."
        )
    migrated = False
    if version < 2:
        _migrate_v1_to_v2(conn)
        migrated = True
    # Schema 5 (DEC-405). By column, not by version, so a half-known file is
    # judged by what it holds. Existing rows stay NULL: what they were given
    # before was never recorded, and it is not guessed (owner, 2026-12-16).
    if "runs_allowed" not in {r["name"] for r in conn.execute("PRAGMA table_info(tokens)")}:
        conn.execute("ALTER TABLE tokens ADD COLUMN runs_allowed INTEGER")
    if version != SCHEMA_VERSION:
        conn.execute("UPDATE schema_meta SET value = ? WHERE key = 'schema_version'",
                     (str(SCHEMA_VERSION),))
    return migrated


# The version-2 `tokens` table under a temporary name: what `_SCHEMA` had then.
# Later columns are added after it by `_create_schema`; `_migrate_v1_to_v2` checks the result has the same columns.
_TOKENS_V2 = """
CREATE TABLE tokens_v2 (
    id             TEXT PRIMARY KEY,
    token_hash     TEXT NOT NULL UNIQUE,
    token_prefix   TEXT NOT NULL DEFAULT '',
    identifier     TEXT NOT NULL,
    profile_id     TEXT REFERENCES profiles(profile_id),
    role           TEXT NOT NULL DEFAULT 'user',
    runs_remaining INTEGER,
    created        TEXT NOT NULL DEFAULT '',
    request_id     TEXT,
    last_used_at   TEXT,
    expires_at     TEXT,
    revoked_at     TEXT,
    revoked_by     TEXT
)"""

_V2_TOKEN_COLUMNS = ["id", "token_hash", "token_prefix", "identifier", "profile_id", "role",
                     "runs_remaining", "created", "request_id", "last_used_at", "expires_at",
                     "revoked_at", "revoked_by"]


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Replace raw tokens with their hashes (B2, S2), inside `_ready`'s transaction.

    SQLite cannot drop a NOT NULL UNIQUE column in place, so the table is
    rebuilt: create `tokens_v2`, copy every row with its token hashed, drop the
    old table, rename. Ids, profile links, allowances and timestamps are copied
    unchanged - the run registry, CV store and log plane key on them.

    Refuses on doubt, like the JSON import (DEC-185): a row with no token, or
    two rows whose tokens hash alike, raises `AuthDbError` and the whole
    transaction rolls back, leaving the version-1 database as it was.

    One-way. After this commits, a B1 build refuses the file (version 2 is
    newer than it knows), and the raw tokens exist only in the frozen
    `tokens.json` and any backup taken before - the owner decides when those go.
    """
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(tokens)")]
    if "token_hash" in columns:
        return  # already rebuilt (a version row that lagged behind its table)
    if "token" not in columns:
        raise AuthDbError(f"{DB_NAME}: the tokens table has neither 'token' nor 'token_hash'; "
                          f"columns are {columns}")
    rows = conn.execute(
        "SELECT id, token, identifier, profile_id, role, runs_remaining, created, request_id, "
        "last_used_at, expires_at, revoked_at, revoked_by FROM tokens").fetchall()
    conn.execute(_TOKENS_V2)
    for r in rows:
        raw = r["token"]
        if not raw:
            raise AuthDbError(f"cannot migrate {DB_NAME}: token {r['id']!r} has no token value")
        _insert_checked(
            conn, "tokens (v1 -> v2)", r["id"],
            f"INSERT INTO tokens_v2 ({', '.join(_V2_TOKEN_COLUMNS)}) "
            f"VALUES ({', '.join('?' * len(_V2_TOKEN_COLUMNS))})",
            (r["id"], crypto.hash_secret(raw), crypto.token_prefix(raw), r["identifier"],
             r["profile_id"], r["role"], r["runs_remaining"], r["created"], r["request_id"],
             r["last_used_at"], r["expires_at"], r["revoked_at"], r["revoked_by"]))
    conn.execute("DROP TABLE tokens")
    conn.execute("ALTER TABLE tokens_v2 RENAME TO tokens")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_profile ON tokens(profile_id)")
    got = [r["name"] for r in conn.execute("PRAGMA table_info(tokens)")]
    if got != _V2_TOKEN_COLUMNS:
        raise AuthDbError(f"{DB_NAME}: tokens rebuilt with columns {got}, expected {_V2_TOKEN_COLUMNS}")
    log.info("auth: migrated %s to schema 2 - %d tokens now stored as hashes", DB_NAME, len(rows))


def _json_rows(name: str) -> list[dict]:
    """Rows of `<name>.json`, or [] when the file is absent (a first run).

    `read_records`' rule, kept: present-but-empty or corrupt is damage, never
    "no records" - importing it as nothing would make the database look like a
    fresh install and the old accounts silently disappear.
    """
    path = config.KB_AUTH_DIR / f"{name}.json"
    try:
        rows = read_records(path)
    except ValueError as exc:  # includes json.JSONDecodeError
        raise AuthDbError(f"cannot import {path.name}: {exc}") from exc
    for row in rows:
        if not isinstance(row, dict):
            raise AuthDbError(f"cannot import {path.name}: a row is {type(row).__name__}, not an object")
    return rows


def _need(row: dict, key: str, source: str) -> object:
    value = row.get(key)
    if value is None or value == "":
        # Named by its id only, never the row itself: a tokens.json row carries
        # the raw token, and this message reaches the server log and the boot
        # failure.
        raise AuthDbError(f"cannot import {source}: row {row.get('id') or row.get('profile_id')!r} "
                          f"has no {key!r}")
    return value


def _insert_checked(conn: sqlite3.Connection, source: str, key: object, sql: str, values: tuple) -> None:
    try:
        conn.execute(sql, values)
    except sqlite3.IntegrityError as exc:
        raise AuthDbError(f"cannot import {source} row {key!r}: {exc}") from exc


def _import_json(conn: sqlite3.Connection) -> None:
    """Copy `profiles.json`, `tokens.json`, `requests.json` into the tables, once.

    Runs inside `_ready`'s transaction. The marker row makes it idempotent, so a
    second process or a restart does nothing. Ids, tokens and timestamps are
    copied byte for byte: the run registry, CV store and log plane key on
    `profile_id` / `token_id`, and a changed id would orphan every one of them.
    Legacy shapes are kept as they are: a token with no `profile_id` stays NULL
    (the lazy backfill in `store._with_profile_id` still owns it), a request with
    no `kind` is a signup, a `runs_remaining` of null stays null. `runs_allowed`
    stays NULL (unknown): the JSON says what is left, never what was given.

    A file that appears AFTER the marker is written is ignored; the JSON is
    frozen as of the import.
    """
    if conn.execute("SELECT 1 FROM schema_meta WHERE key = ?", (IMPORT_MARKER,)).fetchone():
        return
    if imported_flag_path().exists():
        # The flag beside the file says this folder's JSON was imported once;
        # a database without the marker is therefore not that database - a
        # 0-byte or schema-less file from a bad restore, a `touch`, or a file
        # recreated under a running server. Importing again would hand back
        # the JSON as it was at the first import: spent runs, re-opened
        # requests, revoked tokens alive again, later accounts gone.
        raise AuthDbError(
            f"{DB_NAME} has no import record, but {IMPORTED_FLAG} says the JSON files "
            f"were already imported. It is not the live database (empty or replaced). "
            f"Restore {DB_NAME} (with its -wal file) from backup; delete {IMPORTED_FLAG} "
            f"by hand only to re-import the JSON on purpose.")

    profiles = _json_rows("profiles")
    for p in profiles:
        pid = _need(p, "profile_id", "profiles.json")
        _insert_checked(
            conn, "profiles.json", pid,
            "INSERT INTO profiles (profile_id, identifier_norm, display, created) VALUES (?, ?, ?, ?)",
            (pid, _need(p, "identifier_norm", "profiles.json"), p.get("display") or "", p.get("created") or ""))

    tokens = _json_rows("tokens")
    for t in tokens:
        tid = _need(t, "id", "tokens.json")
        runs = t.get("runs_remaining")
        if runs is not None and (isinstance(runs, bool) or not isinstance(runs, int)):
            raise AuthDbError(f"cannot import tokens.json row {tid!r}: runs_remaining is {runs!r}")
        _insert_checked(
            conn, "tokens.json", tid,
            "INSERT INTO tokens (id, token_hash, token_prefix, identifier, profile_id, role, "
            "runs_remaining, created, request_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            # Hashed on the way in (schema 2): the raw value is read from the
            # frozen JSON and never written to the database.
            (tid, crypto.hash_secret(str(_need(t, "token", "tokens.json"))),
             crypto.token_prefix(str(t["token"])), _need(t, "identifier", "tokens.json"),
             t.get("profile_id") or None, t.get("role") or "user", runs, t.get("created") or "",
             t.get("request_id")))

    requests = _json_rows("requests")
    for r in requests:
        rid = _need(r, "id", "requests.json")
        _insert_checked(
            conn, "requests.json", rid,
            "INSERT INTO requests (id, kind, identifier, note, status, created, resolved, token_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (rid, r.get("kind") or "signup", _need(r, "identifier", "requests.json"), r.get("note") or "",
             _need(r, "status", "requests.json"), r.get("created") or "", r.get("resolved"),
             r.get("token_id")))

    counts = {"profiles": len(profiles), "tokens": len(tokens), "requests": len(requests)}
    conn.execute("INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                 (IMPORT_MARKER, json.dumps({**counts, "at": datetime.now(timezone.utc).isoformat()})))
    # WARNING, not INFO (B12, Frontend Round 59 item 3): nothing configures
    # logging for the "backend" logger, so INFO never printed and a first boot
    # on an empty folder looked the same as a good import. Python's last-resort
    # handler prints WARNING to stderr, i.e. into `docker compose logs`. Once
    # per database: the marker above stops a second import.
    if any(counts.values()):
        log.warning("auth: imported %(profiles)d profiles, %(tokens)d tokens, %(requests)d requests "
                    "from JSON into %(db)s (the JSON files are left untouched)", {**counts, "db": DB_NAME})
    else:
        log.warning("auth: no JSON records found in %s; %s starts empty. Expected on a brand-new "
                    "install. Otherwise stop the server, fix the mount or the JSON location, and move "
                    "%s, its -wal/-shm and %s out of that folder before restarting (context/Deploy.md), "
                    "or the JSON will never be imported.",
                    config.KB_AUTH_DIR, DB_NAME, DB_NAME, IMPORTED_FLAG)


def _ready(path: Path) -> None:
    """Create the schema and run the one-shot import, once per path.

    Both run inside ONE `BEGIN IMMEDIATE` transaction, so a refused import
    leaves no half-filled database: the file is deleted only if THIS call
    created it (`_create_file`, atomic across processes). A second process
    waits on the transaction, then finds the marker and skips.

    Refuses (AuthDbError), never re-imports, when IMPORTED_FLAG says the JSON
    was already imported and the database is either missing (here) or present
    but without the import marker - a 0-byte or schema-less file from a bad
    restore or a `touch` (`_import_json`, DEC-216).
    """
    key = str(path)
    if key in _READY and path.exists():
        return
    with _READY_LOCK:
        if key in _READY and path.exists():
            return
        if not path.exists() and (path.parent / IMPORTED_FLAG).exists():
            # Checked on every open, not only the first: `sqlite3.connect`
            # silently creates a missing file, so a database deleted under a
            # running server would otherwise come back empty-then-reimported.
            raise AuthDbError(
                f"{DB_NAME} is missing, but {IMPORTED_FLAG} says the JSON files were "
                f"already imported into it. Restore {DB_NAME} (with its -wal file) from "
                f"backup. Re-importing would bring back the JSON as it was at the import, "
                f"so it is refused; delete {IMPORTED_FLAG} by hand only if that is wanted.")
        path.parent.mkdir(parents=True, exist_ok=True)
        created = _create_file(path)
        conn = _connect(path)
        try:
            _restrict(path)  # account data and hashes; nothing else should read it
            conn.execute("PRAGMA journal_mode = WAL")  # persists in the file; must run outside a transaction
            conn.execute("BEGIN IMMEDIATE")
            try:
                migrated = _create_schema(conn)
                _import_json(conn)
                conn.execute("COMMIT")
            except BaseException:
                _rollback(conn)
                raise
            if migrated:
                # The old pages also sit in the WAL until a checkpoint; copy
                # them back into the (zeroed) file and truncate the WAL now.
                _checkpoint(conn)
        except BaseException as exc:
            if type(exc) is sqlite3.DatabaseError:   # damaged: see _damage_explained
                _close_damaged(conn)
            else:
                conn.close()
            if created and _safe_to_drop(path):
                _drop_files(path)
            raise
        conn.close()
        if not path.exists():
            # Committed into a file another process unlinked meanwhile (its
            # failed first open). Writing the flag now would brick the folder:
            # every later open would see "flag present, database missing".
            raise AuthDbError(f"{DB_NAME} was removed while it was being prepared; "
                              "nothing was lost from the JSON files. Start again.")
        _restrict(path)  # the -wal/-shm WAL mode just created
        _write_imported_flag(path)
        _READY.add(key)


def _close_damaged(conn: sqlite3.Connection) -> None:
    """Close without touching the files. An ordinary last close copies the -wal
    into the database file and deletes it: on a damaged file that destroys the
    newest rows, which a restore may still need (DEC-413)."""
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    conn.close()


@contextmanager
def _damage_explained():
    """A file that is not a database, or a damaged one, as an AuthDbError that
    says what to do (DEC-413). SQLite raises plain `DatabaseError` for those two
    only; a lock, a missing table or a bad value is a subclass and passes as it is."""
    try:
        yield
    except sqlite3.DatabaseError as exc:
        if type(exc) is not sqlite3.DatabaseError:
            raise
        raise AuthDbError(
            f"{DB_NAME} is damaged or is not a database ({exc}). Stop the server, copy "
            f"{DB_NAME} and its -wal file somewhere safe, then restore {DB_NAME} (with its -wal file) from backup.") from exc


def ensure_ready() -> None:
    """Create/import now instead of on the first request. Called at boot so a
    refused import fails the deploy, not the first person to sign in."""
    with _damage_explained():
        _ready(db_path())


def _open(path: Path) -> sqlite3.Connection:
    """`_open_ready`, with a damaged file explained."""
    with _damage_explained():
        return _open_ready(path)


def _open_ready(path: Path) -> sqlite3.Connection:
    """A connection to a ready database, for `transaction()` and `reading()`.

    `_ready` returns at once when this process has already prepared the path;
    the file can still vanish between that and the connect. `_connect` then
    raises instead of creating an empty file, and this runs `_ready` again from
    scratch, which refuses with the IMPORTED_FLAG explanation (or, on a folder
    that was never imported, creates a fresh database as on a first boot).
    """
    _ready(path)
    try:
        conn = _connect(path)
    except sqlite3.OperationalError:
        if path.exists():
            raise
        with _READY_LOCK:
            _READY.discard(str(path))
        _ready(path)
        return _connect(path)
    # One indexed read per call: is this still the database `_ready` prepared?
    # A file replaced under a running server (a bad restore, `rm` + `touch`)
    # opens fine with mode=rw; without this every request would be a bare
    # "no such table" 500 instead of the restore instructions.
    try:
        prepared = conn.execute("SELECT 1 FROM schema_meta WHERE key = ?",
                                (IMPORT_MARKER,)).fetchone() is not None
    except sqlite3.OperationalError:
        prepared = False
    except sqlite3.DatabaseError:
        _close_damaged(conn)
        raise
    if prepared:
        return conn
    conn.close()
    with _READY_LOCK:
        _READY.discard(str(path))
    _ready(path)  # refuses (AuthDbError) when the flag says the import already happened
    return _connect(path)


@contextmanager
def transaction():
    """One write transaction: `BEGIN IMMEDIATE`, commit on success, roll back on
    any exception. Re-entrant per thread (see the module docstring)."""
    joined = getattr(_local, "conn", None)
    if joined is not None:
        yield joined
        return
    conn = _open(db_path())
    _local.conn = conn
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            _rollback(conn)
            raise
        else:
            conn.execute("COMMIT")
    finally:
        _local.conn = None
        conn.close()


@contextmanager
def reading():
    """A connection for reads. Joins this thread's open transaction if any."""
    joined = getattr(_local, "conn", None)
    if joined is not None:
        yield joined
        return
    conn = _open(db_path())
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def snapshot():
    """Several reads that see ONE state of the file (B7 §7.5). `reading()`
    autocommits each statement, so two counts in a row could straddle a write
    (a reissue between them shows both tokens active). Here a deferred `BEGIN`
    pins one WAL snapshot until the block ends; it takes no write lock, and it
    always ends in ROLLBACK (nothing is written). Joins this thread's open
    transaction if any, which is already one snapshot."""
    joined = getattr(_local, "conn", None)
    if joined is not None:
        yield joined
        return
    conn = _open(db_path())
    try:
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            _rollback(conn)
    finally:
        conn.close()
