"""
Profile-store enrichment — persist gap-interview answers so future runs find them.

The gap-interview closes a gap for the *current* run by appending a ProfileBlock
to `state.evidence`. This module is the other half: it writes the same polished
text to disk and embeds it, so the next run retrieves it instead of asking the
same question again.

Two destinations, one text:
  - `knowledge_base/profile/manual_entries.json` — the durable record. Same file
    the frontend's Build-Profile flow writes (`backend/routes/profile.py`), so
    CLI and UI enrichment land in one place rather than two.
  - the `profile` Chroma collection, tagged `type="gap_answer"` — what makes it
    retrievable. `agents/profile.py`'s QUOTAS has a slot for that type.

The curated KB fixtures (`profile/projects.json` etc.) are never touched.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

import config
from backend.jsonstore import read_json, update_json

log = logging.getLogger(__name__)

MANUAL_ENTRIES = config.KB_DIR / "profile" / "manual_entries.json"

# Chroma metadata must be scalars, and ingest.py's id convention is "<type>:<id>".
RECORD_TYPE = "gap_answer"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def entry_scope(profile_id: str) -> tuple[set[str], set[str]]:
    """Every manual entry id on file, split for this account: (visible, foreign).

    One read of the file, so the two sets always describe the same moment. A file
    that is not a list gives two empty sets; may_use then drops every user-written
    hit, so a damaged file hides entries and never exposes them.
    """
    from backend.auth.store import ADMIN_PROFILE_ID
    from backend.jsonstore import read_json

    visible: set[str] = set()
    foreign: set[str] = set()
    entries = read_json(MANUAL_ENTRIES)
    if not isinstance(entries, list):
        return visible, foreign
    for entry in entries:
        if not isinstance(entry, dict) or "id" not in entry:
            continue
        owner = entry.get("owner")
        mine = owner == profile_id or (not owner and profile_id == ADMIN_PROFILE_ID)
        (visible if mine else foreign).add(str(entry["id"]))
    return visible, foreign


def foreign_entry_ids(profile_id: str) -> set[str]:
    """Ids of the manual entries this account must not see.

    Every manual entry is indexed in the shared `profile` collection as
    "<type>:<entry id>" (here, backend/routes/profile.py, vectordb/ingest.py), so
    an index hit whose id ends in one of these belongs to someone else. Same rule
    as backend/routes/profile.py:visible_entries: an entry is visible only to its
    `owner`, and an ownerless one (written before owners existed) only to the
    admin. Seed fixtures are not manual entries and stay shared.
    """
    return entry_scope(profile_id)[1]


def stored_gap_answers(profile_id: str) -> list[tuple[str, str, str]]:
    """This account's saved gap answers, oldest first: (requirement, index id, polished text).

    Read from the entries file, not searched: agents/profile.py must find an answer
    whatever retrieval ranks (#14, decided 2026-10-09). Only answers that name this
    account: an ownerless one could be anybody's, and what is returned here becomes
    evidence without a question. The admin can still find those by search.
    """
    from backend.jsonstore import read_json

    entries = read_json(MANUAL_ENTRIES)
    found = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or "id" not in entry or entry.get("section") != "gap_answers":
            continue
        record = entry.get("record")
        if entry.get("owner") != profile_id or not isinstance(record, dict):
            continue
        requirement, content = record.get("requirement"), record.get("content")
        if not (isinstance(requirement, str) and requirement.strip()
                and isinstance(content, str) and content.strip()):
            continue
        found.append((str(entry.get("created") or ""), requirement, f"{RECORD_TYPE}:{entry['id']}", content))
    found.sort(key=lambda row: row[0])
    return [row[1:] for row in found]


def is_foreign(index_id: str, foreign: set[str]) -> bool:
    """Is this profile-index id ("<type>:<entry id>") one of `foreign`?"""
    return bool(foreign) and index_id.split(":", 1)[-1] in foreign


def is_user_written(metadata: dict | None) -> bool:
    """A Build-Profile entry or a gap answer, as both live writers and
    vectordb/ingest.py stamp it. Seed fixtures carry neither mark. Same rule as
    backend/routes/kb.py:_is_manual."""
    meta = metadata or {}
    return meta.get("source") == "build_profile" or meta.get("type") == RECORD_TYPE


def may_use(index_id: str, metadata: dict | None, visible: set[str], foreign: set[str]) -> bool:
    """May a scoped run use this `profile` index record? (sets from entry_scope)

    is_foreign alone knows only entries still on file. A deleted entry whose
    vector survived (an index rebuild that overlapped the delete) was in no set
    and so counted as shared seed data (bugs_audit_fixed.md #145.1). So a
    user-written record needs its own row on file, visible to this account.
    """
    if is_foreign(index_id, foreign):
        return False
    return not is_user_written(metadata) or index_id.split(":", 1)[-1] in visible


def save_gap_answers(entries: list[dict], store=None, run_id: str | None = None) -> list[dict]:
    """
    Persist enriched gap answers and index them for retrieval.

    `entries` is what the profile_enrich LLM produced, one dict per answered gap:
        {"requirement": str, "question": str, "raw_answer": str,
         "content": str, "category": str, "skills": list[str]}

    Entries with empty `content` are skipped — that is how profile_enrich reports
    "the candidate said they haven't done this", and storing an empty block would
    pollute retrieval.

    `store` is injected so tests can pass a fake/in-memory VectorStore; when None
    a real one is constructed lazily (it loads a ~440MB embedding model, so it is
    deliberately NOT imported at module scope — see the boot-time regression noted
    in context.md 2026-08-19).

    Returns the records actually written (empty list if nothing qualified). If
    indexing fails twice, the rows are taken back out of the file and the error is raised.
    """
    usable = [e for e in entries if (e.get("content") or "").strip()]
    if not usable:
        return []

    records: list[dict] = []
    for entry in usable:
        record_id = uuid.uuid4().hex[:8]
        record = {
            "id": record_id,
            "section": "gap_answers",
            "source": "gap_interview",
            "run_id": run_id,
            "created": _now(),
            "record": {
                "gap_answer_id": record_id,
                "requirement": entry.get("requirement", ""),
                "question": entry.get("question", ""),
                "raw_answer": entry.get("raw_answer", ""),   # kept for audit//traceability
                "content": entry["content"],                  # the polished, embedded text
                "category": entry.get("category", ""),
                "skills": entry.get("skills", []),
            },
        }
        # The run's account, top-level like a Build-Profile entry's. Without it the
        # answer is ownerless, which foreign_entry_ids and visible_entries treat
        # as admin-only. Left out on an unscoped (CLI) run, as before.
        if entry.get("owner"):
            record["owner"] = entry["owner"]
        records.append(record)

    # Through update_json, like the Build-Profile routes: a raw read + write here
    # dropped a concurrent UI save, and with the shared temp name it once tore
    # the file (bugs_audit_fixed.md #35; scripts/check_storage.py --stress).
    update_json(MANUAL_ENTRIES, lambda existing: (existing + records, None))
    saved = {rec["id"] for rec in records}
    try:
        try:
            index_gap_answers(records, store=store)
        except Exception as exc:
            # Once more: a rebuild going live replaces the collection, and a write
            # that lands just then fails for that reason alone (#151.3).
            log.warning("indexing %d gap answer(s) failed (%s), trying once more", len(records), type(exc).__name__)
            index_gap_answers(records, store=store)
    except BaseException:
        # On file but not searchable is a half-saved answer (bugs_audit_fixed.md #62.2).
        # File first, not index first: a crash in between must not leave a vector with
        # no row, because account deletion finds vectors through their rows.
        try:
            update_json(MANUAL_ENTRIES, lambda existing: (
                [e for e in existing if not (isinstance(e, dict) and e.get("id") in saved)], None))
        except (OSError, ValueError) as exc:
            log.error("gap answers %s are on file but not indexed (%s)", sorted(saved), type(exc).__name__)
        else:
            # A rebuild may have indexed the row before it went. Rows first: a rebuild
            # that reads the file after this cannot bring the vector back.
            _drop_vectors(records, store)
        raise
    # Deleted while it was being embedded (its account, or the entry itself): the
    # vector would outlive its row, and nothing could find it to delete it.
    on_file = {e.get("id") for e in read_json(MANUAL_ENTRIES) if isinstance(e, dict)}
    gone = [rec for rec in records if rec["id"] not in on_file]
    if gone:
        _drop_vectors(gone, store)
    return records


def _drop_vectors(records: list[dict], store=None) -> None:
    """Take `records` out of the profile collection. Never raises: it runs after
    something else has already gone wrong, and that is what the caller must hear."""
    try:
        if store is None:
            from vectordb.store import VectorStore
            store = VectorStore()
        store.delete("profile", [f"{RECORD_TYPE}:{rec['record']['gap_answer_id']}" for rec in records])
    except Exception as exc:
        log.error("vectors of %d removed gap answer(s) may still be indexed (%s)", len(records), type(exc).__name__)


def index_gap_answers(records: list[dict], store=None) -> int:
    """Embed `records` into the profile collection. Returns how many were indexed."""
    if not records:
        return 0

    if store is None:
        # Lazy, and no longer a fresh ~440MB embedder per save: VectorStore's
        # default embedder is the process's shared one (vectordb/models.py, #43).
        from vectordb.store import VectorStore
        store = VectorStore()

    ids, texts, metas = [], [], []
    for rec in records:
        inner = rec["record"]
        ids.append(f"{RECORD_TYPE}:{inner['gap_answer_id']}")
        texts.append(inner["content"])
        metas.append({
            "type": RECORD_TYPE,                       # what QUOTAS filters on
            "source_id": inner["gap_answer_id"],
            "requirement": inner.get("requirement", ""),
            "category": inner.get("category", ""),
            # Chroma rejects list values, so skills are flattened to a string.
            "skills": ", ".join(inner.get("skills") or []),
        })

    store.add("profile", ids, texts, metas)
    return len(ids)
