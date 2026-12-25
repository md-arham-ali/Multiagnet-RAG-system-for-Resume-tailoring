"""
Admin command line — batch B4, feature A28. A peer of the HTTP API, not a client
of it: it calls the same store functions the routes call, against the same
`accounts.db`, so it works with the server stopped and needs no token.

    python -m backend.admin_cli init                 # first admin (asks for name + password)
    python -m backend.admin_cli add <username>       # another admin
    python -m backend.admin_cli passwd <username>    # reset a password; ends that admin's sessions
    python -m backend.admin_cli admins               # list admins
    python -m backend.admin_cli logout-all [<username>]
    python -m backend.admin_cli requests [--status pending|approved|rejected|all]
    python -m backend.admin_cli approve <request_id> # token-only sign-up: prints a token ONCE; password sign-up: none
    python -m backend.admin_cli reject <request_id>
    python -m backend.admin_cli revoke <token_id>
    python -m backend.admin_cli reissue <token_id>   # new token, same account; prints it ONCE
    python -m backend.admin_cli tokens [<profile_id>] # ids, prefixes, status - never a secret
    python -m backend.admin_cli accounts
    python -m backend.admin_cli user-passwd <name>        # set/reset a user's password; ends their sessions
    python -m backend.admin_cli user-sessions-end <name>  # sign a user out everywhere
    python -m backend.admin_cli status                # read-only deploy check (B12); no secrets

Run it on the server, from the repo root (on the VM: inside the backend
container, `docker compose exec backend python -m backend.admin_cli ...`).
Shell access to the server is the credential; that is why `passwd` needs no
current password. Every change writes the same audit event the console would,
with `actor="cli"`.

Passwords are read with `getpass` (never echoed, never an argument, so never in
shell history) and asked twice. `init` is the only way to create the first admin:
there is no web form for it (`backend/auth/admins.py`).
"""

from __future__ import annotations

import argparse
import getpass
import sqlite3
import sys

from backend import logplane
from backend.auth import admins, crypto, db, profiles, store, user_accounts


def _password(prompt: str = "Password") -> str:
    print(f"({crypto.PASSWORD_MIN}-{crypto.PASSWORD_MAX} characters)")
    first = getpass.getpass(f"{prompt}: ")
    if getpass.getpass(f"{prompt} again: ") != first:
        raise SystemExit("The two passwords differ. Nothing changed.")
    return first


def _audit(event: str, profile_id: str | None = None, **fields) -> None:
    logplane.write("audit", event=event, actor="cli", profile_id=profile_id, fields=fields or None)


def cmd_init(args) -> None:
    if admins.count():
        raise SystemExit("An admin already exists. Use `add` for another one.")
    username = args.username or input("Admin username: ").strip()
    made = admins.create_admin(username, _password())
    _audit("admin_created", username=made["username"])
    print(f"Admin '{made['username']}' created. Sign in at the admin login.")


def cmd_add(args) -> None:
    made = admins.create_admin(args.username, _password())
    _audit("admin_created", username=made["username"])
    print(f"Admin '{made['username']}' created.")


def cmd_passwd(args) -> None:
    ended = admins.set_password(args.username, _password("New password"))
    _audit("admin_password_changed", username=admins.normalise_username(args.username),
           sessions_ended=ended)
    print(f"Password changed. {ended} session(s) ended.")


def cmd_admins(_args) -> None:
    rows = admins.list_admins()
    if not rows:
        print("No admins. Run `init`.")
    for r in rows:
        print(f"{r['username']:<24} created {r['created'][:19]}  last login {(r['last_login'] or '-')[:19]}")


def cmd_logout_all(args) -> None:
    ended = admins.end_all_sessions(args.username)
    # B8: the line names its subject, so "bob's sessions" and "everyone's"
    # are told apart (`username` passed through the same normaliser).
    if args.username:
        _audit("admin_sessions_ended", username=admins.normalise_username(args.username), count=ended)
    else:
        _audit("admin_sessions_ended", all=True, count=ended)
    print(f"{ended} admin session(s) ended.")


def cmd_requests(args) -> None:
    rows = store.list_requests()
    if args.status != "all":
        rows = [r for r in rows if r.get("status") == args.status]
    if not rows:
        print("Nothing to show.")
    for r in rows:
        print(f"{r['id']}  {r['status']:<8} {r['kind']:<6} {r['identifier']!r}  {r['created'][:19]}"
              + ("  password" if r.get("has_password") else "")
              + (f"  ({r['same_name_pending']} other pending for this name)"
                 if r.get("same_name_pending") else "")
              + (f"  token {r['token_id']}" if r.get("token_id") else "")
              + (f"  note: {r['note']!r}" if r.get("note") else ""))


def _audit_critical(event: str, profile_id: str | None, **fields) -> None:
    """A line that must be written for its change to stand (B8): raises, and
    the store rolls the change back. Used where a raw token is minted."""
    try:
        logplane.write("audit", event=event, actor="cli", profile_id=profile_id,
                       fields=fields or None, critical=True)
    except Exception as exc:
        # SystemExit is a BaseException: the store's transaction still rolls
        # back, and the operator reads a sentence, not a traceback.
        raise SystemExit(f"Could not write the audit line ({exc}). Nothing was approved or "
                         "reissued; fix the log folder and try again.") from exc


def cmd_approve(args) -> None:
    result = store.approve_request(args.request_id, before_commit=lambda r: _audit_critical(
        "request_approved", r.get("profile_id"), request_id=args.request_id))
    if result.get("password_account"):
        # B5: nothing to hand over; the credit token's raw value was dropped.
        print(f"Approved: {result['identifier']!r} signs in with the password they chose "
              f"({result['runs_remaining']} run(s), credit token {result['id']}).")
    elif "token" in result:
        print(f"Approved: token {result['id']} for {result['identifier']!r}. Give this token to the "
              "person. It is shown ONCE and cannot be shown again:")
        print(result["token"])
    else:
        print(f"Top-up approved: {result['runs_remaining']} run(s) now on {result['id']}.")


def cmd_reject(args) -> None:
    record = store.reject_request(args.request_id)
    _audit("request_rejected", profile_id=store.profile_id_for_token(record.get("token_id")),
           request_id=args.request_id)
    print("Rejected.")


def cmd_revoke(args) -> None:
    record = store.revoke_token(args.token_id, by="cli")
    _audit("token_revoked", profile_id=record.get("profile_id"), token_id=args.token_id)
    print(f"Token {args.token_id} revoked. Its holder is signed out on their next request; "
          "the account's password and sessions, if any, are ended too.")


def cmd_reissue(args) -> None:
    record = store.reissue_token(args.token_id, by="cli", before_commit=lambda r: _audit_critical(
        "token_reissued", r.get("profile_id"), token_id=args.token_id, new_token_id=r["id"]))
    print(f"Token {args.token_id} replaced by {record['id']} on the same account "
          f"({record['runs_remaining']} run(s) carried over; any password and sessions ended, "
          "the holder can set a new password with this token). Shown ONCE:")
    print(record["token"])


def cmd_tokens(args) -> None:
    rows = store.list_tokens(args.profile_id)
    if not rows:
        print("No tokens.")
    for r in rows:
        of = "" if r["runs_allowed"] is None else f" of {r['runs_allowed']}"
        print(f"{r['id']}  {r['token_prefix'] or '-':<6}...  {r['status']:<7} {r['identifier']!r}  "
              f"{r['profile_id'] or '(legacy)'}  runs left {r['runs_remaining']}{of}  "
              f"last used {(r['last_used_at'] or '-')[:19]}")


def cmd_accounts(_args) -> None:
    rows = profiles.list_profiles()
    if not rows:
        print("No accounts.")
    for r in rows:
        print(f"{r['profile_id']}  {r['display']!r}  created {r['created'][:19]}")


def _profile_of(name: str) -> str:
    """The account a typed user name signs in as, or a refusal."""
    profile_id = profiles.profile_for(name)
    if profile_id is None:
        raise SystemExit(f"No account named {name!r}. See `accounts`.")
    return profile_id


def cmd_user_passwd(args) -> None:
    profile_id = _profile_of(args.name)
    # A password signs in only while the account has a live token. Checked
    # BEFORE writing: a reissue ends password access (DEC-269), so "set, then
    # reissue" would delete the password just set.
    unlinked = False
    if store.token_for_profile(profile_id) is None:
        # "used-up" is live too (B7 derives it): it signs in, it just has no runs.
        live = [t for t in store.list_tokens(profile_id) if t["status"] in ("active", "used-up")]
        if not live:
            raise SystemExit("No live token on this account: run `reissue <token_id>` first "
                             "(see `tokens`), then `user-passwd` again. Nothing changed.")
        unlinked = True   # a legacy token, linked on its holder's next request
    ended = user_accounts.set_password(profile_id, _password("New password"))
    _audit("user_password_changed", profile_id=profile_id, sessions_ended=ended)
    print(f"Password set. {ended} session(s) ended.")
    if unlinked:
        print("Note: this account's token is not linked to it yet (not used since the import); "
              "the password signs in once the token has been used once.")


def cmd_user_sessions_end(args) -> None:
    profile_id = _profile_of(args.name)
    ended = user_accounts.end_all_sessions(profile_id)
    _audit("user_sessions_ended", profile_id=profile_id, count=ended)
    print(f"{ended} session(s) ended.")


def _signature(real) -> tuple:
    """What must not change while the database is copied: the file's inode,
    size and mtime, and the same for its -wal (None when absent)."""
    from pathlib import Path
    out = []
    for f in (real, Path(str(real) + "-wal")):
        try:
            st = f.stat()
            out.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            out.append(None)
    return tuple(out)


def _status_db(path) -> dict:
    """Read-only facts about `accounts.db`: counts and ids only, no hash, name
    or secret. Never creates, migrates or imports.

    It reads a COPY, never the file in place (B12 review): any SQLite open of
    a WAL database in place can create, keep or even delete `-wal`/`-shm`
    files (a read-only open of a 0-byte file deletes its `-wal`), and
    `immutable=1` reads wrong pages if the server checkpoints meanwhile. So
    the database and its `-wal` (beside the RESOLVED path: SQLite keeps them
    beside a symlink's target) are copied into a private temporary folder,
    the copy is checked against the originals' inode/size/mtime before and
    after (retried while the server is writing), and the copy is opened and
    then deleted. The auth folder is only ever read."""
    import json as _json
    import shutil
    import tempfile
    from pathlib import Path
    real = path.resolve()
    wal = Path(str(real) + "-wal")
    out: dict = {}
    with tempfile.TemporaryDirectory(prefix="auth-status-") as tmp:
        copy = Path(tmp) / db.DB_NAME
        for _attempt in range(5):
            before = _signature(real)
            try:
                shutil.copyfile(real, copy)
                if before[1] is not None:
                    shutil.copyfile(wal, Path(tmp) / (db.DB_NAME + "-wal"))
            except FileNotFoundError:
                continue   # a -wal unlinked mid-copy: try again
            if _signature(real) == before:
                break
            (Path(tmp) / (db.DB_NAME + "-wal")).unlink(missing_ok=True)
        else:
            out["error"] = "the server kept writing during the check; run status again"
            return out
        conn = sqlite3.connect(copy, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "schema_meta" not in tables:
                out["error"] = "not an initialised auth database (no schema_meta table)"
                return out
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM schema_meta")}
            out["schema_version"] = meta.get("schema_version")
            try:
                out["import"] = _json.loads(meta.get(db.IMPORT_MARKER) or "null")
            except ValueError:
                out["import"] = "unreadable"

            def count(table: str, where: str = "", params: tuple = ()) -> int | None:
                # `table` and `where` are literals below, never input.
                if table not in tables:
                    return None
                return conn.execute(f"SELECT COUNT(*) FROM {table} {where}", params).fetchone()[0]

            out["accounts"] = count("profiles")
            out["requests_pending"] = count("requests", "WHERE status = 'pending'")
            out["admins"] = count("admins")
            now = store._now()
            out["admin_sessions_live"] = count("admin_sessions", "WHERE expires_at > ?", (now,))
            out["user_sessions_live"] = count("user_sessions", "WHERE expires_at > ?", (now,))
            out["passwords"] = count("user_credentials")
            statuses: dict[str, int] = {}
            if "tokens" in tables:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(tokens)")}
                if {"revoked_at", "expires_at"} <= cols:
                    for row in conn.execute("SELECT id, role, runs_remaining, revoked_at, expires_at "
                                            "FROM tokens"):
                        s = store.token_status(row)
                        statuses[s] = statuses.get(s, 0) + 1
                else:
                    statuses["(old schema: status not derivable)"] = count("tokens")
            out["tokens"] = statuses
        finally:
            conn.close()
    return out


def _probe(f) -> tuple[str, str, int | None]:
    """(state, mode, size) from ONE stat, so the answer cannot change between
    two calls (sidecars come and go on a live server). state: present, absent
    or "error <reason>"."""
    import stat
    try:
        st = f.stat()
    except FileNotFoundError:
        return "absent", "-", None
    except OSError as exc:
        return f"error {exc.strerror}", "-", None
    return "present", oct(stat.S_IMODE(st.st_mode)), st.st_size


def cmd_status(_args) -> None:
    """B12: what the runbook checks before and after a deploy, read-only. Safe
    on a live server: the auth folder is only read (the database through a
    private copy, `_status_db`). Prints counts, flags, file modes and a
    verdict; never a secret, hash or name."""
    import os
    from pathlib import Path
    import config
    from backend import deps
    from backend.auth import throttle
    from backend.jsonstore import read_records

    folder = config.KB_AUTH_DIR
    path = folder / db.DB_NAME
    print(f"auth folder        {folder}")
    verdict = None
    files: dict = {}
    refused: list[str] = []
    json_rows: dict = {}
    try:
        if not folder.is_dir():
            raise FileNotFoundError
        real = path.resolve()
        if real != path.absolute():
            print(f"  {db.DB_NAME} is a link to {real}")
        for name, f in ((db.DB_NAME, path), (db.DB_NAME + "-wal", Path(str(real) + "-wal")),
                        (db.DB_NAME + "-shm", Path(str(real) + "-shm")),
                        (db.IMPORTED_FLAG, folder / db.IMPORTED_FLAG)):
            files[name] = _probe(f)
            state, mode, _ = files[name]
            note = "  (comes and goes with traffic)" if name.endswith(("-wal", "-shm")) else ""
            print(f"  {name:<22} {state:<8} mode {mode}{note}")
        for name in ("profiles.json", "tokens.json", "requests.json"):
            state, mode, _ = _probe(folder / name)
            if state == "absent":
                print(f"  {name:<22} absent")
                continue
            try:
                rows = read_records(folder / name)
                bad = next((type(r).__name__ for r in rows if not isinstance(r, dict)), None)
                if bad:
                    raise ValueError(f"{name}: a row is {bad}, not an object")
            except (ValueError, RecursionError, OSError) as exc:  # the import refuses it too
                print(f"  {name:<22} {state}  mode {mode}  THE IMPORT WILL REFUSE IT: {exc}")
                refused.append(name)
                continue
            json_rows[name] = len(rows)
            raw = name == "tokens.json" and any(r.get("token") for r in rows)
            print(f"  {name:<22} present  mode {mode}  rows {len(rows)}"
                  + ("  HOLDS RAW TOKENS (frozen rollback copy; delete once the backup is proven)"
                     if raw else ""))
    except FileNotFoundError:
        verdict = ("auth folder does not exist: the volume is probably not mounted. Do not start "
                   "the server: it would start with an EMPTY account store.")
    except PermissionError as exc:
        verdict = (f"auth folder not readable by this user ({exc.strerror}): the server cannot use "
                   "it either. On the VM: sudo chown -R 10001:10001 data")
    import_refusal = (f"the server will REFUSE to start: its JSON import refuses "
                      f"{', '.join(refused)}. Fix or restore those files first.") if refused else None
    if verdict is None:
        db_state, _, db_size = files[db.DB_NAME]
        flag = files[db.IMPORTED_FLAG][0] == "present"
        if db_state.startswith("error"):
            verdict = f"{db.DB_NAME}: {db_state}"
        elif db_state == "absent":
            if flag:
                verdict = (f"{db.DB_NAME} is MISSING but {db.IMPORTED_FLAG} is present: the server "
                           f"will REFUSE to start. Restore {db.DB_NAME} (with its -wal) from backup.")
            elif import_refusal:
                verdict = import_refusal
            elif not json_rows:
                verdict = ("nothing to import and no database: fine ONLY on a brand-new install. "
                           "Otherwise the auth volume is not mounted; do not start the server.")
            else:
                verdict = (f"{db.DB_NAME} absent: the server creates it and imports the JSON above "
                           "on its first start.")
        elif db_size == 0:
            verdict = (f"{db.DB_NAME} is EMPTY (0 bytes): the server refuses it if {db.IMPORTED_FLAG} "
                       f"exists. Restore {db.DB_NAME} with its -wal from backup. Not opened here.")
        else:
            try:
                facts = _status_db(path)
            except (sqlite3.Error, OSError) as exc:
                verdict = f"database unreadable: {exc}"
            else:
                if "error" in facts:
                    verdict = f"{db.DB_NAME}: {facts['error']}"
                else:
                    print(f"database           schema {facts['schema_version']} "
                          f"(this build expects {db.SCHEMA_VERSION})")
                    print(f"  import           {facts['import']}")
                    for key in ("accounts", "passwords", "requests_pending", "admins",
                                "admin_sessions_live", "user_sessions_live"):
                        value = facts[key] if facts[key] is not None else "(table missing)"
                        print(f"  {key:<16} {value}")
                    print(f"  tokens           {facts['tokens'] or 'none'}")
                    try:
                        version = int(facts["schema_version"])
                    except (TypeError, ValueError):
                        version = None
                    if version is None:
                        verdict = "schema version unreadable: the server will fail to start."
                    elif version > db.SCHEMA_VERSION:
                        verdict = (f"database is from a newer build (schema {version}): this build "
                                   "REFUSES it. Deploy the newer build, or restore a matching backup.")
                    elif facts["import"] is None and flag:
                        verdict = (f"{db.IMPORTED_FLAG} is present but the database has no import "
                                   "marker: the server will REFUSE it. Restore from backup.")
                    elif facts["import"] is None and import_refusal:
                        verdict = import_refusal
                    elif facts["import"] is None:
                        verdict = "no import marker yet: the server imports the JSON above on its next start."
                    else:
                        verdict = "ok" + (f" (the server migrates schema {version} to "
                                          f"{db.SCHEMA_VERSION} on start: one-way, back up first)"
                                          if version < db.SCHEMA_VERSION else "")
    print(f"verdict            {verdict}")
    token = config.ADMIN_TOKEN or ""
    print("flags")
    print(f"  ADMIN_TOKEN               {'set, ' + str(len(token)) + ' characters' if token else 'not set'}"
          + ("  (short: use 32+ random characters)" if token and len(token) < 32 else ""))
    print(f"  STREAM_ALLOW_TOKEN_QUERY  {deps.stream_token_query_allowed()}"
          + ("" if hasattr(config, "STREAM_ALLOW_TOKEN_QUERY") else "  (not in config.py: default)"))
    print(f"  THROTTLE_TRUST_IP         {throttle.trust_ip()}"
          + ("" if hasattr(config, "THROTTLE_TRUST_IP") else "  (not in config.py: default)"))
    print(f"  TOKEN_TTL_DAYS            {store.TOKEN_TTL_DAYS}")
    keys = [k for k in ("GROQ_API_KEY", "GOOGLE_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY",
                        "OPENAI_API_KEY") if getattr(config, k, "")]
    print(f"  live runs possible        {bool(keys)}"
          + ("  (admins only: DEC-355)" if keys else ""))
    print(f"  Langfuse traces           {bool(getattr(config, 'LANGFUSE_ENABLED', False))}")
    log_dir = logplane.LOG_DIR
    target = log_dir if log_dir.exists() else log_dir.parent
    print(f"  log plane                 {log_dir} "
          f"({'writable' if os.access(target, os.W_OK) else 'NOT writable'})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.admin_cli",
                                     description="Administer accounts, tokens and admins.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init", help="create the first admin")
    p.add_argument("username", nargs="?")
    p.set_defaults(fn=cmd_init)
    for name, fn, arg in (("add", cmd_add, "username"), ("passwd", cmd_passwd, "username"),
                          ("approve", cmd_approve, "request_id"), ("reject", cmd_reject, "request_id"),
                          ("revoke", cmd_revoke, "token_id"), ("reissue", cmd_reissue, "token_id")):
        p = sub.add_parser(name)
        p.add_argument(arg)
        p.set_defaults(fn=fn)
    p = sub.add_parser("logout-all", help="end every admin session (or one admin's)")
    p.add_argument("username", nargs="?")
    p.set_defaults(fn=cmd_logout_all)
    p = sub.add_parser("requests")
    p.add_argument("--status", default="pending", choices=["pending", "approved", "rejected", "all"])
    p.set_defaults(fn=cmd_requests)
    p = sub.add_parser("tokens", help="list tokens (ids, prefixes, status; never a secret)")
    p.add_argument("profile_id", nargs="?")
    p.set_defaults(fn=cmd_tokens)
    for name, fn in (("user-passwd", cmd_user_passwd), ("user-sessions-end", cmd_user_sessions_end)):
        p = sub.add_parser(name)
        p.add_argument("name")
        p.set_defaults(fn=fn)
    sub.add_parser("admins").set_defaults(fn=cmd_admins)
    sub.add_parser("accounts").set_defaults(fn=cmd_accounts)
    sub.add_parser("status", help="read-only deploy check: files, schema, counts, flags; no secrets"
                   ).set_defaults(fn=cmd_status)

    args = parser.parse_args(argv)
    try:
        args.fn(args)
    except (admins.AdminError, store.AuthError, profiles.ProfileError, user_accounts.AccountError,
            db.AuthDbError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    except sqlite3.DatabaseError as exc:
        if type(exc) is sqlite3.DatabaseError:
            # A damaged page met by a query; one met on opening is an AuthDbError (DEC-413).
            print(f"The auth database is damaged ({exc}). Stop the server, copy accounts.db and its -wal "
                  "file somewhere safe, then restore from backup.", file=sys.stderr)
            return 1
        if not isinstance(exc, sqlite3.OperationalError):
            raise
        # "Nothing changed" is only certain for a lock/busy error, which SQLite
        # raises before a write lands. Any other error may come after a
        # commit (e.g. reject commits, then the audit lookup fails), or be a
        # real schema problem, so it is reported as such, not as retryable.
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            print(f"The auth database is busy ({exc}). Nothing changed; try again.", file=sys.stderr)
        else:
            print(f"Auth database error: {exc}. The command may not have completed; check with "
                  "`requests` or `tokens` before running it again.", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled. Nothing changed.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
