"""
Frontend bridge API — the ONE connection layer between the backend and the UI.

Read-only over the curated knowledge base; everything it writes is additive: run
logs under logs/frontend_runs/, graph checkpoints under logs/, auth records under
knowledge_base/auth/, and Build-Profile entries in
knowledge_base/profile/manual_entries.json plus their vectors in the `profile`
collection. Existing KB files and fixtures are never touched.

Endpoints
---------
  GET  /api/health                        liveness + mode          (OPEN)
  GET  /api/config                        secret-free config summary
  POST /api/auth/request-access           queue a signup request    (OPEN)
  POST /api/auth/request-more             queue a top-up on the caller's OWN account
  POST /api/auth/login                    exchange a token for an identity (OPEN)
  GET  /api/user/policy                   password + name limits for sign-up (OPEN, B5)
  POST /api/user/register                 sign up with a password; pending review (OPEN, B5)
  POST /api/user/login                    name + password -> session (OPEN, B5)
  POST /api/user/logout                   end this session (any bearer, B5)
  GET  /api/user/me                       identity + via / expires_at / has_password (user, B5)
  POST /api/user/password                 set first / change password (user, B5)
  GET  /api/user/state | PUT              saved UI state, 4 KB (user, B5)
  GET  /api/auth/me                       the caller's identity (now carries profile_id)
  GET  /api/auth/requests                 the request queue          (admin)
  POST /api/auth/requests/{id}/approve    approve; a token-only sign-up returns its token once, a password sign-up none (admin)
  POST /api/auth/requests/{id}/reject     reject a request           (admin)
  GET  /api/kb                            store -> files -> record counts
  GET  /api/kb/{store}/{file}             records of one KB file
  POST /api/search                        evidence retrieval over Chroma
  POST /api/runs                          start a run (demo: free; live: admin only)
  GET  /api/runs                          past runs (owner-filtered)
  POST /api/runs/{id}/stream-ticket       single-use 60 s ticket for the stream (B6)
  GET  /api/runs/{id}/events              SSE event stream (?ticket=, header; ?token= while flagged)
  POST /api/runs/{id}/gate                answer the waiting human gate
  POST /api/runs/{id}/stop                end a run on request; no refund (DEC-294)
  GET  /api/runs/{id}/log                 one run's saved event trail
  GET  /api/profile/entries               Build-Profile entries
  POST /api/profile/entries               add an entry
  PUT  /api/profile/entries/{id}          edit an entry in place
  DELETE /api/profile/entries/{id}        delete an entry or checkpoint answer + its vector (DEC-293)
  GET  /api/profile/cv                    the caller's current CV, or null
  POST /api/profile/cv                    upload a CV PDF (pending, not yet current)
  POST /api/profile/cv/{id}/confirm       make an uploaded CV current
  DELETE /api/profile/cv/{id}             remove a pending upload / unused CV (?pending_only=1, DEC-290)
  GET  /api/me/export                     everything this account owns, as a zip
  GET  /api/logs/mine                     the caller's own audit log, projected
  GET  /api/admin/logs                    the full log plane; actor/until/events filters (admin)
  GET  /api/auth/requests?status=&kind=   the queue narrowed (admin, B7)
  GET  /api/admin/summary                 console tiles: counts only    (admin, B7)
  GET  /api/admin/tokens                  token list, derived status, never a secret (admin, B7)
  POST /api/admin/tokens                  issue a token directly; raw token once (admin, B7)
  POST /api/admin/tokens/{id}/revoke      revoke a token               (admin, B7)
  POST /api/admin/tokens/{id}/reissue     new token, same account; raw token once (admin, B7)
  GET  /api/admin/accounts                account list                 (admin, B7)
  POST /api/admin/accounts/{profile_id}/grant-runs  add runs to the one live token (admin, B7)
  GET  /api/admin/users/{profile_id}/profile  one account's Build-Profile entries, audited (admin)
  GET  /api/admin/users/{profile_id}/cv       one account's current CV, audited        (admin)

Every route except /api/health requires `Authorization: Bearer <token>`.

Run:  .venv/bin/python -m uvicorn scripts.frontend_api:app --port 8000
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

import config
from backend import logplane
from backend.auth import admins, db, store
from backend.deps import audit_actor, stream_token_query_allowed
from backend.routes import (admin, admin_auth, admin_console, auth, cv, kb, logs, me, profile, runs,
                            system, user_auth)

log = logging.getLogger("backend")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Make sure the two data dirs exist, and refuse to be quietly unusable."""
    config.KB_AUTH_DIR.mkdir(parents=True, exist_ok=True)
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    logplane.LOG_DIR.mkdir(parents=True, exist_ok=True)
    # Create accounts.db and import the old JSON now, not on the first request:
    # a refused import (db.AuthDbError) stops the boot, so a bad deploy is loud.
    db.ensure_ready()
    if not config.ADMIN_TOKEN and admins.count() == 0:
        # Without either nobody can approve an access request, so no user token
        # can ever be issued and the app is unusable. Fail loudly in the log
        # rather than silently serving a dead system. Since B4 an admin account
        # (made with the CLI) is enough on its own; ADMIN_TOKEN is break-glass.
        log.warning(
            "No admin account and ADMIN_TOKEN is empty — no one can administer this "
            "bridge. Run `python -m backend.admin_cli init`, or set ADMIN_TOKEN in .env."
        )
    # Both are deploy-time omissions that only show up six nodes into a run
    # (bugs_audit_fixed.md #42), so they are said once here, at boot, the same
    # way an empty ADMIN_TOKEN is. Warnings, not a refusal to start: the bridge
    # still serves auth, the KB and saved runs without either of them, and a
    # fresh deploy is expected to build the index after the API is already up.
    if not config.CV_DEFAULT_PATH.is_file():
        log.warning(
            "No sample CV at %s — an admin with no uploaded CV cannot start a run "
            "(503). Users are unaffected; they upload their own.",
            config.CV_DEFAULT_PATH,
        )
    from backend import account_delete, index_erase, vectorstore

    problem = vectorstore.profile_index_problem()
    if problem is not None:
        log.warning("Profile index: %s — every run will fail at cv_link until then.", problem)
    # Deleted text an earlier process had not yet taken off the disk (DEC-420).
    index_erase.resume()
    account_delete.finish_log_cleanup()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="Agentic frontend bridge", lifespan=lifespan)

    # Only the dashboard's own origins — "*" would let any web page open in the
    # browser drive runs, answer gates, and write profile entries via localhost.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://localhost:5173"],  # nginx / vite dev
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(RequestValidationError)
    async def validation_without_input(request: Request, exc: RequestValidationError):
        """422 as FastAPI words it, minus `input` and `ctx` (B5 review).

        Pydantic puts the offending value, or for a missing field the whole
        body, in `input`. So `POST /api/user/login {"password": ...}` with no
        name, or `/admin/password` with no `new`, sent the password straight
        back in the error. Nothing reads those keys: the frontend shows
        `detail` only for 4xx it knows, and no test pins a 422 body."""
        errors = [{k: v for k, v in e.items() if k not in ("input", "ctx", "url")}
                  for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(HTTPException)
    async def _audit_every_403(request: Request, exc: HTTPException):
        """Every 403 lands in the audit log automatically (backend/bugs.md
        "2026-10-09 (design)" §5: "every 403"), so a new ownership check
        anywhere in this package is covered without needing its own explicit
        log line. The response itself is unchanged — this only adds the side
        effect, then falls through to FastAPI's own default handler.

        The caller is resolved from the `Authorization` header, and failing
        that from `?token=` (bugs_audit_fixed.md #69 item 3).
        `GET /api/runs/{id}/events` authenticates by query param because
        `EventSource` cannot set headers, so a 403 there - one account
        opening another's run stream, exactly the attempt this log exists to
        record - had no header to read and was written as
        `actor: "anonymous"`, `profile_id: null`. The refused user never saw
        their own refusal in `/logs/mine`, and the admin could not attribute
        it to anyone.

        The fallback is not confined to that one route, unlike
        `deps.identity_from_query_token` itself: this is attribution, not
        authentication, so a second SSE route would be covered without a
        second fix here, and presenting a token is what identifies its holder
        either way. Only the resolved `profile_id` is written, and
        `request.url.path` deliberately excludes the query string, so the
        token itself never reaches the log plane.
        """
        if exc.status_code == 403:
            raw = request.headers.get("authorization") or ""
            _, _, header_token = raw.partition(" ")
            # `?token=` only while the stream still accepts it (B6 §10.5): a 403
            # on the ticket path comes from the mint route, which has a header.
            query_token = (request.query_params.get("token") or "").strip() \
                if stream_token_query_allowed() else ""
            raw_token = header_token.strip() or query_token
            try:
                # Off the event loop, like run_events: this handler is async and
                # resolving a token touches SQLite (review 2026-11-19).
                record = await run_in_threadpool(store.resolve_token, raw_token) if raw_token else None
            except Exception:
                # Attribution must never turn a 403 into a 500: a damaged
                # tokens.json would otherwise answer an ordinary ownership
                # refusal with the wrong status.
                log.exception("could not attribute a 403 on %s", request.url.path)
                record = None
            identity = store.identity_of(record) if record else None
            logplane.write(
                "audit", event="forbidden",
                # B8: one actor rule (`deps.audit_actor`); an admin refused
                # on a user-only route is named, not called "account".
                actor=audit_actor(identity, f"Bearer {raw_token}" if raw_token else None),
                profile_id=(identity["profile_id"] if identity else None),
                fields={"path": request.url.path},
            )
        return await http_exception_handler(request, exc)

    for router in (system.router, auth.router, kb.router, runs.router, profile.router, cv.router, logs.router,
                   me.router, admin.router, admin_auth.router, admin_console.router, user_auth.router):
        app.include_router(router, prefix="/api")

    return app


app = create_app()
