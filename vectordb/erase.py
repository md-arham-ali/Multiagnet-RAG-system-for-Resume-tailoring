"""
Take deleted text out of Chroma's own file, `chroma.sqlite3`.

`VectorStore.delete` removes a record from search, but the text stays readable on
disk in three places: the write queue (`embeddings_queue` keeps every write until
the vector index is saved, which a small collection never reaches), the full-text
index, and the freed pages of the file. This clears all three. It also removes the
index folders Chroma leaves behind when a collection is replaced.

Runs as its own process, started by `VectorStore.erase_deleted`, never imported to
do the work: chromadb carries its own copy of SQLite, and two copies opening one
file in one process silently drop each other's file locks
(sqlite.org/howtocorrupt.html, 2.2.1). So: standard library only, no chromadb.

What it may remove from the queue is narrow, because the queue is also the only
saved copy of the vectors until the index is saved (read from chromadb 1.5.9's
source, rust/segment/src/local_hnsw.rs):
  - a write goes only if a LATER row for the same record deletes it or writes it
    whole again, and the text side of the collection has already applied that row;
  - or if its collection is gone (a rebuild replaced it while a write was on its
    way): nothing will ever read or clear such a row;
  - the later row itself always stays. A saved index still needs the delete, and
    row numbers are reused once the highest is gone: Chroma would then take the
    next write for one it has already applied, and skip it.

    python -I vectordb/erase.py <chroma folder>     # prints how many writes it removed
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import uuid
from pathlib import Path

LOCK_WAIT_SECONDS = 30
UPSERT, DELETE = 2, 3       # embeddings_queue.operation (rust/log/src/sqlite_log.rs)

# All that Chroma puts in an index folder (rust/segment/src/local_hnsw.rs, and hnswlib's own four).
INDEX_FILES = {"data_level0.bin", "header.bin", "length.bin", "link_lists.bin", "index_metadata.pickle"}

# The columns this file relies on. Another chromadb version may lay them out differently.
LAYOUT = {
    "embeddings_queue": {"seq_id", "operation", "topic", "id", "vector"},
    "collections": {"id"},
    "segments": {"id", "scope", "collection"},
    "max_seq_id": {"segment_id", "seq_id"},
    "embedding_fulltext_search": {"string_value"},
}


def _check_layout(db: sqlite3.Connection) -> None:
    for table, columns in LAYOUT.items():
        found = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if not columns <= found:
            raise RuntimeError(f"{table} is not laid out as in chromadb 1.5.9; nothing was changed")


def _superseded(db: sqlite3.Connection) -> list[int]:
    """Row numbers of the writes that a later, already applied row made obsolete, or
    whose collection no longer exists."""
    existing = {row[0] for row in db.execute("SELECT id FROM collections")}
    applied = {id_: seq for id_, seq in db.execute(
        "SELECT s.collection, m.seq_id FROM segments s JOIN max_seq_id m ON m.segment_id = s.id "
        "WHERE s.scope = 'METADATA'")}
    gone: list[int] = []
    replaced: set[tuple[str, str]] = set()      # (topic, record id) seen with a later whole write or delete
    rows = db.execute("SELECT seq_id, topic, id, operation, vector IS NOT NULL "
                      "FROM embeddings_queue ORDER BY seq_id DESC").fetchall()
    for seq, topic, record_id, operation, has_vector in rows:
        # topic = persistent://<tenant>/<namespace>/<collection id>
        collection = topic.rsplit("/", 1)[-1]
        if collection not in existing:
            gone.append(seq)
            continue
        if seq > applied.get(collection, -1):
            continue                             # not applied yet: neither removable nor a reason to remove
        key = (topic, record_id)
        if key in replaced and operation != DELETE:
            gone.append(seq)
        elif operation == DELETE or (operation == UPSERT and has_vector):
            replaced.add(key)
    return gone


def _is_index_folder(path: Path) -> bool:
    """Named like a segment and holding nothing but index files."""
    try:
        return (str(uuid.UUID(path.name)) == path.name and path.is_dir() and not path.is_symlink()
                and {f.name for f in path.iterdir()} <= INDEX_FILES)
    except (ValueError, OSError):
        return False


def _remove_dead_folders(db: sqlite3.Connection, root: Path) -> None:
    """Remove the index folders of collections that no longer exist.

    Call it holding the write lock. Chroma commits a collection's segments before it
    makes their folder, and cannot commit new ones meanwhile, so a folder without a
    `segments` row here belongs to a dropped collection. A folder that cannot be
    removed is left for the next erase: it must not stop the text from going.
    """
    folders = [p for p in root.iterdir() if _is_index_folder(p)]
    known = {row[0] for row in db.execute("SELECT id FROM segments")}
    for path in folders:
        if path.name not in known:
            shutil.rmtree(path, ignore_errors=True)


def erase(folder: str) -> int:
    """Clear deleted and overwritten text from `folder`/chroma.sqlite3. Returns the
    number of queued writes removed. Raises on any failure; running it again is
    always safe. If only the last step (the rewrite) failed, the rows are gone but
    pieces of their text may remain in freed pages."""
    root = Path(folder).resolve()
    uri = (root / "chroma.sqlite3").as_uri() + "?mode=rw"     # rw: never create one
    db = sqlite3.connect(uri, uri=True, timeout=LOCK_WAIT_SECONDS, isolation_level=None)
    try:
        db.execute("PRAGMA secure_delete = ON")     # zero what this connection frees
        db.execute("BEGIN IMMEDIATE")
        try:
            _check_layout(db)
            gone = _superseded(db)
            db.executemany("DELETE FROM embeddings_queue WHERE seq_id = ?", [(seq,) for seq in gone])
            # A deleted record's words stay in the full-text index until it is written anew.
            db.execute("INSERT INTO embedding_fulltext_search(embedding_fulltext_search) VALUES ('rebuild')")
            _remove_dead_folders(db, root)
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        # Chroma frees pages without zeroing them, so only a rewrite of the file clears those.
        db.execute("VACUUM")
        return len(gone)
    finally:
        db.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -I vectordb/erase.py <chroma folder>")
    try:
        print(erase(sys.argv[1]))
    except Exception as exc:
        raise SystemExit(f"{type(exc).__name__}: {exc}")
