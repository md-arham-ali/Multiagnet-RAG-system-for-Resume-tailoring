"""
Build Profile — conversational KB feeding.

Writes to manual_entries.json ONLY; the curated KB files are never touched.

Every write is also embedded into the `profile` collection. Retrieval reads the
collection and nothing else, so a JSON-only write is an entry the system can
never find, and a JSON-only edit leaves the superseded text answering queries
forever (bugs.md #30). `VectorStore.add` is an upsert on a stable id, so
re-indexing the same entry overwrites rather than accumulating.

Every entry is owner-scoped (backend/bugs.md "2026-10-09 (design)" §4's
interim fix, built 2026-10-10): `GET` returned, and `PUT` could silently
overwrite, every user's entries until now. `visible_entries()` is the one
place that decides who may see which record — `backend/routes/kb.py` reuses
it for `/kb/profile/manual_entries`, which exposes the same file through a
second route, rather than re-deriving the rule there.

**Known gap, outside this folder's jurisdiction:** `learning/profile_store.
save_gap_answers` (the gate-2 answer path, called from the graph, not from
here) writes into this SAME file with no `owner` field — confirmed against
the real `knowledge_base/profile/manual_entries.json`, which already holds 3
such records from offline CLI runs (`run_id`s, no `owner`). `visible_entries`
treats an ownerless entry as admin-only (the same convention
`backend/runs/registry.owns()` already uses for run logs written before
ownership existed), so until that module stamps `owner` the same way
`backend/auth/store.py` now does for tokens (§1), a user's OWN gate-2 answers
won't appear in their own Build-Profile list. Flagged, not fixed here — it is
Agents/Data-Storage lane code, not backend/.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, field_validator

import config
from backend import admin_reads, index_erase, logplane
from backend.auth import user_accounts
from backend.deps import Caller, Identity, Scope, audit_actor
from backend.jsonstore import read_json, update_json
from backend.vectorstore import get_vector_store

log = logging.getLogger("backend")

router = APIRouter(prefix="/profile")

MANUAL_ENTRIES = config.KB_DIR / "profile" / "manual_entries.json"

# Build-Profile section -> the record `type` the profile collection already uses
# (vectordb/ingest.py SOURCES). Must equal vectordb/ingest.py:BUILD_PROFILE_TYPES
# (checked at the first index, `_check_section_types`). Kept here, not imported:
# the validator below runs at import and ingest is heavy to import. agents/profile.py's QUOTAS filters retrieval on
# exactly these values, so a new type invented here would be a record that is
# indexed and never retrieved.
SECTION_TYPES = {
    "projects":    "project",
    "skills":      "skill",
    "achievements": "achievement",
    "education":   "education",
    "internships": "work_experience",
    "extras":      "extracurricular",
}


# One entry's record as compact JSON (DEC-415, owner_decisions T38). Generous
# for one project or skill; before this only nginx's 6 MB body limit applied,
# and every entry lands in one shared file every account's reads parse.
MAX_RECORD_BYTES = 16_384

# How many entries one account can hold (DEC-422, owner_decisions T49). The size
# cap bounds one entry, not a loop that adds them. Checkpoint answers don't count.
MAX_ENTRIES_PER_ACCOUNT = 100
ENTRIES_FULL = (f"You have {MAX_ENTRIES_PER_ACCOUNT} saved entries, the most one account can hold. "
                "Delete one you no longer need, then add this one.")


class ProfileEntry(BaseModel):
    section: str  # projects | skills | achievements | education | internships | extras
    record: dict

    @field_validator("record")
    @classmethod
    def _record_is_servable(cls, value: dict) -> dict:
        """Plain JSON only, and bounded (DEC-415).

        The body parser accepts `NaN`, `Infinity` and an overflowing number
        such as `1e999`; the file writer stored them, and every reply that
        later carried the row (the owner's list, the admin's list of every
        account, the admin's view of that account) was a 500, because the
        response encoder refuses them. The user never got the id back to
        delete it. A lone surrogate failed the file write with a 500. Same
        check as `user_accounts.put_state`."""
        try:
            size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                                  allow_nan=False).encode("utf-8"))
        except ValueError as exc:   # UnicodeEncodeError is a ValueError
            raise ValueError("The entry must be plain JSON (no NaN, Infinity, "
                             "overflowing numbers or broken text).") from exc
        if size > MAX_RECORD_BYTES:
            raise ValueError(f"The entry must be {MAX_RECORD_BYTES} bytes or fewer "
                             f"(this is {size}).")
        return value

    @field_validator("section")
    @classmethod
    def _section_is_indexable(cls, value: str) -> str:
        """A section outside SECTION_TYPES is a 422, not a silent save
        (bugs_audit_fixed.md #69 item 2).

        `_index_entry` below warns and returns for an unknown section, so the
        save answered 200, the record sat in manual_entries.json, and
        retrieval could never find it - the user is told their entry is in
        when nothing will ever read it. The docstring on SECTION_TYPES calls
        an invented type "a record that is indexed and never retrieved";
        this was worse, not even indexed.

        Validated against SECTION_TYPES itself rather than a `Literal[...]`
        spelled out on the field: one source of truth for the allowed
        sections, so adding a section to the table can't leave this check
        behind (the drift that produced `AGENTS`/`GATES`/`STUB_NODES`).
        """
        if value not in SECTION_TYPES:
            raise ValueError(f"Unknown section {value!r}. Expected one of: "
                             f"{', '.join(SECTION_TYPES)}.")
        return value


def _entry_text(entry: dict) -> str:
    """The one string that gets embedded: `vectordb.ingest._build_profile_text`
    itself, not a copy (KB handover KB-3, DEC-263). A rebuild re-embeds
    manual_entries.json through that function, so a second definition here
    could drift and the rebuilt index would answer with text the save never
    embedded, with no error. Imported here, not at module top: vectordb.ingest
    imports chromadb and the KB generator, which the API's boot must not pay
    for. Every caller already runs on the indexing thread."""
    from vectordb.ingest import _build_profile_text

    return _build_profile_text(entry)


_types_checked = False


def _check_section_types() -> None:
    """Log once if SECTION_TYPES (this route's validator) and
    vectordb.ingest.BUILD_PROFILE_TYPES (the rebuild) disagree: an entry
    would be accepted here and then typed differently, or dropped, by a
    rebuild. Not an assert: the save already succeeded."""
    global _types_checked
    if _types_checked:
        return
    _types_checked = True
    from vectordb.ingest import BUILD_PROFILE_TYPES

    if BUILD_PROFILE_TYPES != SECTION_TYPES:
        log.error("backend/routes/profile.py:SECTION_TYPES != vectordb/ingest.py:"
                  "BUILD_PROFILE_TYPES; a rebuild will index Build-Profile entries "
                  "differently from a save. Keep the two tables equal.")


# One lock per entry id (#145.6): two quick edits each embedded on their own
# thread and the last to FINISH won, which could be the older text. Now each
# embed runs alone for its entry and embeds what is stored at that moment.
_INDEX_LOCKS_GUARD = threading.Lock()
_index_locks: dict[str, threading.Lock] = {}


def _index_lock(entry_id: str) -> threading.Lock:
    with _INDEX_LOCKS_GUARD:
        lock = _index_locks.get(entry_id)
        if lock is None:
            lock = _index_locks[entry_id] = threading.Lock()
        return lock


def _index_entry(entry: dict) -> None:
    with _index_lock(entry["id"]):
        current = next((item for item in read_json(MANUAL_ENTRIES)
                        if item.get("id") == entry["id"]), None)
        # The stored row, not the one handed to this thread: a later edit may
        # already have replaced it. Gone: nothing to embed (the delete route
        # drops the vector itself).
        if current is not None:
            _index_current(current)


def _index_current(entry: dict) -> None:
    try:
        _check_section_types()
    except Exception:
        log.exception("could not compare SECTION_TYPES with vectordb.ingest")
    record_type = SECTION_TYPES.get(entry.get("section"))
    if record_type is None:
        # Kept as defence in depth, not as the gate: ProfileEntry refuses an
        # unknown section at the door now, so this can only be reached by an
        # entry already on disk (one written before that validator, or by
        # learning/profile_store.save_gap_answers, which doesn't come through
        # these routes).
        log.warning("profile entry %s has unknown section %r, not indexed",
                    entry.get("id"), entry.get("section"))
        return
    try:
        # Inside the try since KB-3: the text now comes from vectordb.ingest,
        # whose import can fail, and a failure here must mark the entry
        # (`index_error`), not die silently on the indexing thread.
        text = _entry_text(entry)
        if not text.strip():
            return
        get_vector_store().add(
            "profile",
            [f"{record_type}:{entry['id']}"],
            [text],
            [{
                "type": record_type,          # what QUOTAS filters on
                "source_id": entry["id"],
                "section": entry["section"],
                "source": "build_profile",
            }],
        )
    except Exception as exc:
        # The JSON record is already written; a failed embed must not 500 the
        # save, but it must not be silent either — it is why retrieval would
        # then not find the entry.
        log.exception("failed to index profile entry %s", entry.get("id"))
        _mark_index_result(entry["id"], INDEX_FAILED.get(type(exc).__name__, INDEX_FAILED_DEFAULT))
        return
    # A DELETE may have landed while this thread was embedding (DEC-293): the
    # upsert above would then bring back a vector for an entry that no longer
    # exists, searchable by every later run. Take it out again.
    if not any(item.get("id") == entry["id"] for item in read_json(MANUAL_ENTRIES)):
        try:
            get_vector_store().delete("profile", [f"{record_type}:{entry['id']}"])
        except Exception:
            log.exception("could not remove the vector of deleted profile entry %s", entry.get("id"))
        return
    _mark_index_result(entry["id"], None)


# What `GET /entries` shows on an entry that was saved but never made
# searchable (bugs.md "2026-10-22" KB handover B2). The save answers 200 before
# indexing runs (it loads a ~440MB model), so a failure there used to reach only
# the server log: the entry was listed as saved, and retrieval could never find
# it. Plain fixed sentences only - never the exception text, which can carry
# model ids, paths, or the entry's own content.
INDEX_FAILED = {
    "IndexModelMismatch": "Saved, but not searchable yet: the search index must be rebuilt by an admin.",
    "CollectionNotFound": "Saved, but not searchable yet: the search index has not been built.",
}
INDEX_FAILED_DEFAULT = "Saved, but not searchable yet: indexing failed. Save it again to retry."


def _mark_index_result(entry_id: str, error: str | None) -> None:
    """Set `index_error` on the stored entry, or clear it after a good index.

    Writes only when the value changes (update_json skips a `None` write), so
    a normal successful save never rewrites the file a second time. An edit
    that re-indexes cleanly clears an earlier failure. A failure here is
    logged and swallowed: it runs on the indexing thread, after the response.
    """
    def apply(entries):
        for item in entries:
            if item.get("id") != entry_id:
                continue
            if item.get("index_error") == error:
                return None, None
            if error is None:
                item.pop("index_error", None)
            else:
                item["index_error"] = error
            return entries, None
        return None, None  # deleted or never written: nothing to mark

    try:
        update_json(MANUAL_ENTRIES, apply)
    except Exception:
        log.exception("could not record the index result of profile entry %s", entry_id)


def _index_in_background(entry: dict) -> None:
    """First call loads the ~440MB embedder, which cannot sit in the request
    path. The save returns immediately; indexing follows."""
    threading.Thread(target=_index_entry, args=(entry,), daemon=True).start()


def visible_entries(scope: Scope) -> list[dict]:
    """Every entry `scope` may see. Admin sees all; otherwise only entries
    this account owns. An entry with no "owner" (written before this field
    existed, or by learning/profile_store.save_gap_answers - see the module
    docstring) is admin-visible only - never shown to everyone, and never a
    KeyError on a missing field."""
    entries = read_json(MANUAL_ENTRIES)
    if scope.role == "admin":
        return entries
    return [e for e in entries if e.get("owner") == scope.profile_id]


def record_entries_read(entries: list[dict], scope: Scope, identity: dict | None,
                        authorization: str | None) -> None:
    """An admin is about to be sent these entries: one line per other account
    among them (DEC-400). Shared with `routes/kb.py`, which serves the same file.
    A direct in-process call has no identity; the scope then says who it is."""
    caller = identity or {"role": scope.role, "profile_id": scope.profile_id}
    owners = [e.get("owner") if isinstance(e, dict) else None for e in entries]
    admin_reads.record_once(caller, authorization, owners, "profile")


@router.get("/entries")
def profile_entries(scope: Caller, identity: Identity = None,
                    authorization: Annotated[str | None, Header()] = None):
    entries = visible_entries(scope)
    record_entries_read(entries, scope, identity, authorization)
    return {"entries": entries}


@router.post("/entries")
def add_profile_entry(entry: ProfileEntry, scope: Caller):
    new = {
        "id": uuid.uuid4().hex[:8],
        "owner": scope.profile_id,
        "section": entry.section,
        "record": entry.record,
        "created": datetime.now(timezone.utc).isoformat(),
    }
    # update_json, not read + write: FastAPI serves these handlers from a thread
    # pool and a graph run writes the same file from a worker thread, so a bare
    # read-modify-write drops one of two overlapping saves (bugs.md #35).
    def append(entries):
        # Under the file's lock, which the account's delete takes after marking
        # it: a save is either swept with the rest or refused here (DEC-402).
        if user_accounts.is_closing(scope.profile_id):
            raise HTTPException(409, user_accounts.CLOSING)
        held = sum(1 for e in entries if e.get("owner") == scope.profile_id
                   and e.get("section") != "gap_answers")
        if held >= MAX_ENTRIES_PER_ACCOUNT:
            raise HTTPException(409, ENTRIES_FULL)
        return entries + [new], new

    update_json(MANUAL_ENTRIES, append)
    _index_in_background(new)
    return new


_FORBIDDEN = object()


_CHECKPOINT_ANSWER = object()
_OTHER_SECTION = object()


@router.put("/entries/{entry_id}")
def edit_profile_entry(entry_id: str, entry: ProfileEntry, scope: Caller, identity: Identity,
                       authorization: Annotated[str | None, Header()] = None):
    def replace(entries):
        for item in entries:
            if item["id"] != entry_id:
                continue
            # Checked inside the same read-modify-write as the edit itself,
            # under MANUAL_ENTRIES' own lock (update_json) - not as a separate
            # read beforehand, which would leave a window between the check
            # and the write for a concurrent edit to land in between.
            if scope.role != "admin" and item.get("owner") != scope.profile_id:
                return None, _FORBIDDEN
            # #145.5: the section was ignored, so a request naming another one
            # overwrote the record under the old section, and on a checkpoint
            # answer replaced the answer while its own vector stayed searchable.
            if item.get("section") == "gap_answers":
                return None, _CHECKPOINT_ANSWER
            if item.get("section") != entry.section:
                return None, _OTHER_SECTION
            item["record"] = entry.record
            item["updated"] = datetime.now(timezone.utc).isoformat()
            return entries, item
        return None, None  # no such entry: nothing to write

    item = update_json(MANUAL_ENTRIES, replace)
    if item is _FORBIDDEN:
        raise HTTPException(403, "Not your entry")
    if item is None:
        raise HTTPException(404, "Unknown entry")
    if item is _CHECKPOINT_ANSWER:
        raise HTTPException(422, "A checkpoint answer cannot be edited here. Delete it and answer again.")
    if item is _OTHER_SECTION:
        raise HTTPException(422, "An entry's section cannot be changed. Delete it and add it again.")
    # #145.4: as the delete is. About the entry's owner, by the verified caller
    # (B8): an admin editing someone's entry is named, and the owner sees it.
    logplane.write("audit", event="profile_entry_edited",
                    actor=audit_actor(identity, authorization),
                    profile_id=item.get("owner"),
                    fields={"section": item.get("section")})
    # Re-embed under the same id: the upsert replaces the old text, so the
    # correction actually reaches the thing that retrieves it.
    _index_in_background(item)
    return item


def _vector_ids(item: dict) -> list[str]:
    """The `profile` collection ids an entry was embedded under: a Build-Profile
    entry as `<type>:<id>` (`_index_entry`), a checkpoint answer as
    `gap_answer:<gap_answer_id>` (learning/profile_store.index_gap_answers).
    An entry in a section nothing indexes has none."""
    if item.get("section") == "gap_answers":
        inner = item.get("record") or {}
        return [f"gap_answer:{inner.get('gap_answer_id') or item['id']}"]
    record_type = SECTION_TYPES.get(item.get("section"))
    return [f"{record_type}:{item['id']}"] if record_type else []


def _drop_vectors(ids: list[str]) -> None:
    """Remove `ids` from the profile collection, and from the copies an index
    rebuild makes and an interrupted one leaves behind (vectordb/ingest.py
    STAGING_SUFFIX, vectordb/store.py BACKUP_SUFFIX). A collection that is not
    there holds nothing to remove; any other failure propagates."""
    if not ids:
        return
    from chromadb.errors import NotFoundError      # local: keeps module import light
    from vectordb.store import CollectionNotFound
    # The live one last: a failure on a copy then leaves the entry whole. A
    # rebuild can drop a copy between the store's own check and its delete.
    for name in ("profile__staging", "profile__old", "profile"):
        try:
            get_vector_store().delete(name, ids)
        except CollectionNotFound:
            pass
        except NotFoundError:
            if name == "profile":
                raise


@router.delete("/entries/{entry_id}", status_code=204)
def delete_profile_entry(entry_id: str, scope: Caller, identity: Identity,
                         authorization: Annotated[str | None, Header()] = None):
    """Delete one entry: a Build-Profile entry or a checkpoint (gap) answer,
    and its embedding (DEC-293; Frontend 11-24 ask 5, Round 56 ask 2).

    Same rule as `PUT`: the owner, or an admin. Another account's entry is
    403, an unknown id 404. Order matters for privacy: the vector goes first,
    so a failed index call (503) leaves the entry listed and nothing deleted,
    never a listed-as-gone entry that retrieval still finds. The vector is
    removed once more after the file row, in case an edit re-embedded it in
    between; `_index_entry` does the same for an embed that lands later.
    A rebuild that read the file before this can bring the vector back; it
    checks the file again after going live (DEC-800), and `_redrop_later` drops
    it again. The text itself leaves the disk a little later (`index_erase`).
    """
    item = next((e for e in read_json(MANUAL_ENTRIES) if e.get("id") == entry_id), None)
    if item is None:
        raise HTTPException(404, "Unknown entry")
    if scope.role != "admin" and item.get("owner") != scope.profile_id:
        raise HTTPException(403, "Not your entry")
    ids = _vector_ids(item)
    try:
        _drop_vectors(ids)
    except Exception:
        log.exception("could not remove the vector of profile entry %s", entry_id)
        raise HTTPException(503, "Could not delete the entry right now. Nothing was deleted; try again.")

    def remove(entries):
        for i, entry in enumerate(entries):
            if entry.get("id") != entry_id:
                continue
            if scope.role != "admin" and entry.get("owner") != scope.profile_id:
                return None, _FORBIDDEN
            return entries[:i] + entries[i + 1:], entry
        return None, None  # removed meanwhile: already gone

    removed = update_json(MANUAL_ENTRIES, remove)
    if removed is _FORBIDDEN:
        raise HTTPException(403, "Not your entry")
    if removed is not None:
        # About the entry's owner (None for an ownerless one), by the verified
        # caller (B8): an admin deleting someone's entry is named, and the
        # owner sees that it happened in /logs/mine.
        logplane.write("audit", event="profile_entry_deleted",
                        actor=audit_actor(identity, authorization),
                        profile_id=removed.get("owner"),
                        fields={"section": removed.get("section")})
        _redrop_later(entry_id, _vector_ids(removed))


# #145.1, backend half. The row is gone, but its vector can come back: the
# second drop above may fail, and an index rebuild that read manual_entries.json
# before the delete swaps a copy holding it in afterwards. Such a vector has no
# file row, so foreign_entry_ids does not call it foreign and other accounts'
# runs can retrieve it. Drop it again now, then after delays that cover a
# rebuild finishing later. In memory: a restart drops the schedule; the
# rebuild's own re-check after the swap (145.K1, DEC-800) covers that.
REDROP_DELAYS_SECONDS = (0, 30, 300, 1800)


def _redrop_later(entry_id: str, ids: list[str]) -> None:
    if not ids:
        return

    index_erase.request()       # its text is still in the index's own file (DEC-420)

    def run() -> None:
        delay = 0
        for delay in REDROP_DELAYS_SECONDS:
            if delay:
                time.sleep(delay)
            if any(item.get("id") == entry_id for item in read_json(MANUAL_ENTRIES)):
                return  # the id is in use again: never drop a live entry's vector
            try:
                _drop_vectors(ids)
            except Exception:
                log.exception("re-drop %ss after deleting profile entry %s failed; will retry",
                              delay, entry_id)
                continue
        if delay:
            index_erase.request()   # for what a rebuild brought back meanwhile

    threading.Thread(target=run, name=f"redrop-{entry_id}", daemon=True).start()
