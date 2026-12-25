"""
Read profile records by id straight from the Chroma index. No embedding model is
loaded, so it is cheap enough to call from a node that only needs the text of a
few records it was pointed at (a CV line's linked records, for instance).

    from vectordb.lookup import profile_blocks
    blocks = profile_blocks(["project:derivatives_trading_bot_001", "work_experience:exp_003"])
"""

from __future__ import annotations

from typing import Callable, Optional

import chromadb

import config
from state.state import ProfileBlock

PROFILE_COLLECTION = "profile"


def account_filter() -> Optional[Callable[[str, dict], bool]]:
    # Which `profile` records the current run may use. One collection holds the shared seed records and
    # every account's own entries.
    # out: allowed(index id, metadata) -> bool for the account the run is bound to (config.set_profile_id),
    #      or None when it is bound to none (CLI, tests): everything is readable, as before
    profile_id = config.current_profile_id()
    if not profile_id:
        return None
    from learning.profile_store import entry_scope, may_use

    visible, foreign = entry_scope(profile_id)
    return lambda id_, metadata: may_use(id_, metadata, visible, foreign)


def profile_blocks(ids: list[str]) -> list[ProfileBlock]:
    # in : ids = profile record ids (the Chroma ids); duplicates and unknown ids are allowed
    # out: ProfileBlocks shaped the way agents/profile.py shapes retrieved evidence, in the order of
    #      `ids`, duplicates removed; an id that is not in the index is skipped, and so is one the run's
    #      account may not use (another account's entry, or a deleted one whose vector survived)
    # raises: RuntimeError if the profile collection does not exist
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    client = chromadb.PersistentClient(path=str(config.VECTORDB_DIR))
    try:
        col = client.get_collection(PROFILE_COLLECTION)
    except Exception as exc:
        raise RuntimeError(
            f"No '{PROFILE_COLLECTION}' collection in {config.VECTORDB_DIR}. "
            f"Build it: python scripts/build_vectordb.py"
        ) from exc
    got = col.get(ids=ids, include=["documents", "metadatas"])
    allowed = account_filter()
    by_id = {
        i: (doc or "", meta or {})
        for i, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
        if allowed is None or allowed(i, meta or {})
    }
    return [
        ProfileBlock(source_id=i, content=by_id[i][0], category=by_id[i][1].get("type"), skills=[])
        for i in ids
        if i in by_id
    ]
