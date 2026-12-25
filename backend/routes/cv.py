"""
CV upload - the PDF a run tailors.

Every route takes a `Scope` (backend/deps.py), not a raw `Identity` - the
account to touch comes only from the verified token, never from anything in
the request (backend/bugs.md "2026-10-09 (design)" §2). `backend/cv_store.py`
keys everything off `scope.profile_id` - the account, not a credential a
re-issue would replace (§1). No route ever takes a path from the client. A
`cv_id` that is not in the caller's own index - whether it belongs to someone
else or never existed - is reported as 403, never 404: this store has no
cross-owner listing to tell the two apart, and 403 keeps the "not yours"
discipline consistent with every other ownership check in this package. Never
401 - a 401 anywhere logs the caller out (backend/deps.py).

Upload is a two-step commit: POST stores the file and returns a preview but
does not make it current; confirm does. `GET` answers `{"cv": null}` for "no
CV yet", never 404 - the frontend reads a 404 there as "this backend has no CV
routes at all" (frontend/bugs.md, Round 12).

See backend/bugs.md, "2026-10-09 (later) - what the backend must build for a
user-supplied CV" and frontend/design.md for the full contract this implements.
DELETE also erases the CV's text from the account's finished runs
(`backend/runs/erase.py`, DEC-401).
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, File, Header, HTTPException, UploadFile

from backend import cv_store, logplane
from backend.auth import user_accounts
from backend.deps import Caller, Identity, audit_actor
from backend.runs import erase, registry

router = APIRouter(prefix="/profile/cv")

# design.md "Caps": 5 MB and 4 pages.
MAX_BYTES = 5 * 1024 * 1024
MAX_PAGES = 4
_CHUNK = 1024 * 1024

CV_IN_USE = ("A run that has not finished uses this CV. Finish or stop it in Runs, "
             "then delete the CV.")
CV_NOT_ERASED = ("Some of this CV's text could not be erased from your past runs, "
                 "so the CV was not deleted. Try again.")
CV_IN_USE_AGAIN = ("This CV is no longer one of your older CVs: it was uploaded again since. "
                   "It was not deleted.")
CV_REPLACED = "A newer upload replaced this one, so it can't be used. Upload this file again to use it."
CV_NOT_DELETED = "Your CV could not be fully deleted. Try again."


@router.get("")
def get_current_cv(scope: Caller, with_pending: bool = False):
    """`?with_pending=1` adds `pending`: an upload stored but never confirmed,
    or null, so the owner can confirm or delete it (DEC-411). Opt-in: the
    base reply shape is pinned."""
    reply = {"cv": cv_store.current_summary(scope.profile_id)}
    if with_pending:
        reply["pending"] = cv_store.pending_summary(scope.profile_id)
    return reply


@router.get("/older")
def list_older_cvs(scope: Caller):
    """The caller's CVs that a newer one replaced (owner decision 2026-12-24,
    DEC-410). `DELETE /{cv_id}` below takes any of these ids."""
    return {"cvs": cv_store.older_summaries(scope.profile_id)}


@router.post("", status_code=201)
async def upload_cv(scope: Caller, file: UploadFile = File(...)):
    # Read in chunks and stop at the cap - never load the whole body first and
    # check after (design.md "Caps").
    content = bytearray()
    while True:
        chunk = await file.read(_CHUNK)
        if not chunk:
            break
        content.extend(chunk)
        if len(content) > MAX_BYTES:
            raise HTTPException(413, "This PDF is larger than 5 MB.")
    content = bytes(content)
    # By magic bytes, not extension: a renamed .docx is still not a PDF.
    if not content.startswith(b"%PDF-"):
        raise HTTPException(415, "This file isn't a PDF.")

    try:
        # Parsing is CPU work with no model load (~1s), but it is still CPU
        # work: off the event loop, so one slow PDF can't stall every request.
        summary, preview, stored = await asyncio.to_thread(
            cv_store.ingest_upload, scope.profile_id, content, file.filename or "cv.pdf", MAX_PAGES
        )
    except cv_store.CvTooManyPages:
        raise HTTPException(422, "too_many_pages")
    except cv_store.CvNoText:
        raise HTTPException(422, "no_text")
    except cv_store.CvNoSections:
        raise HTTPException(422, "no_sections")
    except cv_store.CvAccountClosing:
        raise HTTPException(409, user_accounts.CLOSING)
    except cv_store.CvUnreadable:
        if user_accounts.is_closing(scope.profile_id):   # its file went with the account's folder
            raise HTTPException(409, user_accounts.CLOSING)
        raise HTTPException(415, "This file isn't a PDF.")

    # `stored` (D1, DEC-243): "pending" = new, confirm or DELETE it; "current"
    # / "kept" = these bytes are already a confirmed CV and `cv` is that
    # entry. The client must not DELETE those to "cancel" (it would remove
    # the stored CV). Still 201: the status code is pinned by tests and the
    # frontend; the field carries the difference.
    return {"cv": summary, "preview": preview, "stored": stored}


@router.post("/{cv_id}/confirm")
def confirm_cv(cv_id: str, scope: Caller):
    # The owner's lock, as `delete_cv` holds it from its check to its delete:
    # a CV can then not become the current one half way through (DEC-423).
    with registry.owner_lock(scope.profile_id):
        try:
            summary = cv_store.confirm(scope.profile_id, cv_id)
        except cv_store.CvReplaced:
            raise HTTPException(409, CV_REPLACED) from None
    if summary is None:
        raise HTTPException(403, "Not your CV")
    return {"cv": summary}


@router.delete("/{cv_id}", status_code=204)
def delete_cv(cv_id: str, scope: Caller, identity: Identity, pending_only: bool = False,
              older_only: bool = False,
              authorization: Annotated[str | None, Header()] = None):
    """Delete a CV, and its text from every finished run that used it (owner
    decision 2026-12-16; `runs/erase.py`, DEC-401). 409 while an unfinished run
    uses it, nothing changed; 503 when some text could not be erased, and the
    CV is then still there to delete again. A saved tailored CV stays.

    `?pending_only=1` (DEC-290) cancels an upload: it deletes only while the
    upload is still pending, erases nothing from any run, and answers 204 for a
    confirmed CV it left alone. An upload a newer one replaced is already gone:
    204 (DEC-424). Any other id not in the caller's index is 403 always.

    `?older_only=1` (DEC-423) deletes only a CV that `GET /older` lists: 409,
    nothing changed, if it was uploaded again since and is in use or waiting.
    """
    owner = scope.profile_id
    # The lock `start_run` picks the CV under and `resume` runs under: no run
    # can start on this CV between the check, the erase and the delete.
    with registry.owner_lock(owner):
        if not cv_store.holds(owner, cv_id) and cv_store.was_replaced(owner, cv_id):
            return
        if pending_only:
            if not cv_store.delete(owner, cv_id, registry.cv_ids_in_use(owner), pending_only=True):
                raise HTTPException(403, "Not your CV")
            return
        if not cv_store.holds(owner, cv_id):
            raise HTTPException(403, "Not your CV")
        if older_only and not cv_store.is_older(owner, cv_id):
            raise HTTPException(409, CV_IN_USE_AGAIN)
        try:
            erased = erase.erase_cv(owner, cv_id)
        except erase.RunUnfinished:
            raise HTTPException(409, CV_IN_USE) from None
        except erase.EraseFailed as exc:
            raise HTTPException(503, CV_NOT_ERASED) from exc
        try:
            cv_store.delete(owner, cv_id)
        except OSError as exc:
            raise HTTPException(503, CV_NOT_DELETED) from exc
    logplane.write("audit", event="cv_deleted", actor=audit_actor(identity, authorization),
                   profile_id=owner, fields={"runs": erased})
