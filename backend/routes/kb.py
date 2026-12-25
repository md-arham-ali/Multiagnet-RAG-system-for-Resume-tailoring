"""
Knowledge-base browsing + evidence search.

Ported from scripts/frontend_api.py unchanged except for the auth dependency:
read-only over the KB files and the Chroma index.

The "profile" store's `manual_entries` file is the one exception to "read-only
over curated files": it's Build Profile's own owner-scoped data
(backend/routes/profile.py), reached here through a second route onto the same
file. `visible_entries()` is reused rather than re-derived, so this route can't
silently drift back to showing everyone's entries while profile.py's own stays
fixed (backend/bugs.md "2026-10-09 (design)" §4's interim fix, built
2026-10-10). Every OTHER file under every store here is genuinely shared and
curated, and stays unscoped.
"""

from __future__ import annotations

import logging
import os
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

import config
from backend import admin_reads
from backend.deps import Caller, Identity, Scope, require_scope
from backend.jsonstore import read_json
from backend.routes.profile import MANUAL_ENTRIES, record_entries_read, visible_entries
from backend.vectorstore import get_vector_store

log = logging.getLogger("backend")

router = APIRouter()

KB_DIR = config.KB_DIR
_MANUAL_ENTRIES_RESOLVED = MANUAL_ENTRIES.resolve()

# UI store name -> KB subfolder (jargon-free names live in the UI, real paths here).
STORES = {
    "profile": "profile",
    "documents": "documents",
    "claim_boundaries": "do_not_claim",
    "agent_memory": "learning",
}


def _is_manual_entries(path) -> bool:
    """Same file, not same spelling (#69 item 1): path-equality let a case
    variant open manual_entries unscoped on a case-insensitive filesystem."""
    try:
        return os.path.samefile(path, _MANUAL_ENTRIES_RESOLVED)
    except OSError:  # either side missing
        return False


def _records(path, scope) -> list:
    """The records of one KB file, whatever shape it is stored in (#51).

    `do_not_claim.json` is a wrapper object — `{_comment, version,
    forbidden_claims}` — so `len()` on the parsed file counted its three *keys*
    and the browser said "3 records", while `kb_file` sent the whole wrapper as
    a single record. Both now read through here: a wrapper's first list value
    IS its records.

    One function for both routes on purpose. The count and the listing
    disagreeing about one file is the same two-readers drift that produced the
    `AGENTS`/`GATES`/`STUB_NODES` tables and `load_log`'s three `final`
    lookups.
    """
    if _is_manual_entries(path):
        return visible_entries(scope)
    data = read_json(path)
    if isinstance(data, dict):
        # The wrapper's own scalar keys (_comment, version) are metadata about
        # the list, not records beside it. A dict with no list at all stays one
        # record, which is what it is.
        lists = [v for v in data.values() if isinstance(v, list)]
        return lists[0] if lists else [data]
    return data


def _record_count(path, scope) -> int:
    return len(_records(path, scope))


@router.get("/kb")
def kb_overview(scope: Caller):
    stores = {}
    for name, folder in STORES.items():
        files = sorted((KB_DIR / folder).glob("*.json"))
        stores[name] = [{"file": f.stem, "records": _record_count(f, scope)} for f in files]

    import chromadb  # local import: keeps module import light

    client = chromadb.PersistentClient(path=str(config.VECTORDB_DIR))
    # A rebuild embeds into `<name>__staging` and briefly renames the live one
    # to `<name>__old` (vectordb.ingest / VectorStore.swap, bug#65.2); a crash
    # mid-rebuild leaves either behind. They are not searchable data, so they
    # are not shown as if they were (bugs.md KB-1). Suffixes spelled here, not
    # imported: vectordb.ingest pulls in the KB generator at import time.
    vectors = {c.name: c.count() for c in client.list_collections()
               if not c.name.endswith(_REBUILD_SUFFIXES)}
    return {"stores": stores, "vectors": vectors}


# Must match vectordb.ingest.STAGING_SUFFIX and vectordb.store.BACKUP_SUFFIX.
_REBUILD_SUFFIXES = ("__staging", "__old")


@router.get("/kb/{store}/{file}")
def kb_file(store: str, file: str, scope: Caller, limit: int = 100, identity: Identity = None,
            authorization: Annotated[str | None, Header()] = None):
    if store not in STORES:
        raise HTTPException(404, f"Unknown store '{store}'")
    store_dir = (KB_DIR / STORES[store]).resolve()
    # Exact on-disk names only: a case variant opens the same file on macOS but
    # 404s on Linux - refuse it everywhere. Also no traversal: only listed names match.
    path = next((f for f in store_dir.glob("*.json") if f.stem == file), None)
    if path is None or not path.resolve().is_relative_to(store_dir):
        raise HTTPException(404, f"No file '{file}' in store '{store}'")
    # manual_entries is Build Profile's own owner-scoped data, reached through
    # this second route onto the same file as backend/routes/profile.py - see
    # the module docstring. Every other file here is genuinely shared.
    records = _records(path, scope)
    page = records[:limit]
    if _is_manual_entries(path):
        record_entries_read(page, scope, identity, authorization)
    return {"file": file, "total": len(records), "records": page}


# The shared collections search may read (#45). An allowlist, not any string:
# Stage 0's per-profile collections will live in this same index, and a free
# name would let any caller search someone else's.
Searchable = Literal["profile", "documents", "learning"]


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    collection: Searchable = "profile"
    k: int = Field(5, ge=1, le=50)  # Chroma 500s on k<=0


# Most extra hits fetched to make up for other accounts' entries dropped from a
# `profile` search. Past it a search may return fewer than `k`, never a foreign hit.
FOREIGN_FETCH_CAP = 200


def _entry_ids(entries) -> set[str]:
    if not isinstance(entries, list):
        return set()
    return {str(e["id"]) for e in entries if isinstance(e, dict) and "id" in e}


def _is_manual(metadata: dict | None) -> bool:
    """A user-written record (Build Profile or a gate-2 gap answer), as both
    live writers and vectordb/ingest.py stamp it. Seed fixtures are neither."""
    meta = metadata or {}
    return meta.get("source") == "build_profile" or meta.get("type") == "gap_answer"


def _allowed(hit, visible: set[str], foreign: set[str]) -> bool:
    """Keep a hit unless it is another account's entry: its id suffix (after
    the first ":", `learning.profile_store.is_foreign`'s rule) is a foreign
    entry, or it is a manual record whose entry this account cannot see,
    which also hides a vector left behind by an entry no longer on file."""
    entry_id = hit.id.split(":", 1)[-1]
    if entry_id in foreign:
        return False
    return not _is_manual(hit.metadata) or entry_id in visible


def _record_admin_search(hits, identity: dict, authorization: str | None) -> None:
    """An admin's `profile` hits are not filtered, so they can hold other
    accounts' entries: one line per account among them, before they are sent
    (DEC-400). A user-written hit with no entry on file names no account."""
    entries = visible_entries(Scope(profile_id=identity.get("profile_id"), role="admin"))   # all of them
    owner_of = {str(e["id"]): e.get("owner") for e in entries if isinstance(e, dict) and "id" in e}
    found = [(hit.id.split(":", 1)[-1], _is_manual(hit.metadata)) for hit in hits]
    admin_reads.record_once(identity, authorization,
                            [owner_of.get(entry_id) for entry_id, manual in found
                             if manual or entry_id in owner_of], "search")


@router.post("/search")
def search(req: SearchRequest, identity: Identity,
           authorization: Annotated[str | None, Header()] = None):
    """Semantic search over one shared collection.

    `profile` holds the shared seed records AND every account's own
    Build-Profile entries and gap answers, each indexed as
    "<type>:<entry id>". A non-admin's hits drop other accounts' entries
    (frontend item 6, DEC-264): before this any signed-in user could read
    anyone's evidence by searching for it. `documents` and `learning` hold
    seed fixtures only, so they are not filtered."""
    from vectordb.store import CollectionNotFound, IndexModelMismatch  # local: keeps module import light

    # `Identity`, not `Caller`, kept as the signature (tests call this with an
    # identity dict); the Scope is built by the same `require_scope` Caller uses,
    # and only when it is needed.
    scoped = req.collection == "profile" and identity.get("role") != "admin"
    visible: set[str] = set()
    foreign: set[str] = set()
    if scoped:
        try:
            # visible_entries is the one rule for who sees which entry
            # (routes/profile.py); everything else on file is foreign.
            visible = _entry_ids(visible_entries(require_scope(identity)))
            foreign = _entry_ids(read_json(MANUAL_ENTRIES)) - visible
        except Exception as exc:
            # Fail closed: without the owner list the filter cannot run, and an
            # unfiltered answer is the leak this exists to stop.
            log.exception("search: could not read manual entries to scope the results")
            raise HTTPException(503, "Search is unavailable right now.") from exc
    extra = min(len(foreign), FOREIGN_FETCH_CAP)

    try:
        hits = get_vector_store().query(req.collection, req.query, k=req.k + extra)
    except CollectionNotFound as exc:
        raise HTTPException(404, f"The '{req.collection}' index hasn't been built yet.") from exc
    except IndexModelMismatch as exc:
        # The index was built with a different embedding model than this
        # server loads (bug#80.2); its scores would be meaningless. Was an
        # uncaught 500 (bugs.md "2026-10-22" KB handover B1). 409: the request
        # is fine, the server's index is in the wrong state. Fixed text, not
        # the exception's: the frontend shows `detail` verbatim, and the
        # exception names model ids and a script path a user cannot act on.
        log.error("search on %r refused: %s", req.collection, exc)
        raise HTTPException(409, f"The '{req.collection}' index was built with a different "
                                 "embedding model and must be rebuilt by an admin "
                                 "before it can be searched.") from exc
    if scoped:
        hits = [h for h in hits if _allowed(h, visible, foreign)][:req.k]
    elif req.collection == "profile":
        try:
            _record_admin_search(hits, identity, authorization)
        except HTTPException:
            raise
        except Exception as exc:
            # Whose entries these are is unknown, so the read cannot be recorded.
            log.exception("search: could not read manual entries to record an admin's search")
            raise HTTPException(503, "Search is unavailable right now.") from exc
    return {
        "query": req.query,
        "collection": req.collection,
        "hits": [
            {"id": h.id, "text": h.document, "metadata": h.metadata, "score": h.score}
            for h in hits
        ],
    }
