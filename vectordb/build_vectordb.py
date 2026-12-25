"""
Build the vector DB: knowledge_base/*.json fixtures -> Chroma.

First run downloads the embedding model (~440 MB), index persists to
config.VECTORDB_DIR. Re-running is idempotent, it upserts. The CV matcher's bullet
index (config.CV_BULLET_INDEX_DIR) is built with it, so the first run need not.

Library only, runs nothing on import. Entry point: build_index().
Runner:  python scripts/build_vectordb.py
"""

from __future__ import annotations

import logging
from pathlib import Path

import config
from vectordb.ingest import COLLECTIONS, build
from vectordb.store import VectorStore

log = logging.getLogger("vectordb")


def build_bullets(store: VectorStore) -> int:
    """Bring the CV matcher's bullet index up to date (#44 c). Returns how many bullets.

    Embeds only if a bullet or the embedding model changed. That replaces the
    collection in place, so a CV run going on in the backend meanwhile can fail:
    stop the backend for a build."""
    from utils.cv_handling.cv_match import build_bullet_index

    profile_ids = set(store._collection("profile").get(include=[])["ids"])
    bullets = VectorStore(embedder=store.embedder, persist_dir=config.CV_BULLET_INDEX_DIR)
    return len(build_bullet_index(bullets, profile_ids, rebuild=False).ids)


def build_index(store: VectorStore | None = None, kb_dir: Path | None = None,
                reset: bool = True) -> tuple[dict[str, int], dict[str, int]]:
    """Index the KB. store=None -> persistent store at config.VECTORDB_DIR.
    Returns ({record_type: n indexed}, {collection: n vectors})."""
    # The bullet index belongs to the real index and config.KB_DIR, so an injected
    # store or another KB leaves it alone.
    real = store is None and kb_dir is None
    store = store or VectorStore()
    counts = build(store, kb_dir=kb_dir, reset=reset)
    if real:
        try:
            build_bullets(store)
        except Exception:
            log.exception("the CV bullet index was not built; the first CV run will build it")
    return counts, {col: store.count(col) for col in COLLECTIONS}
