"""
Learning Store — JSON-backed structured records per agent (Instructions.md #19).

Layout on disk (already populated with fixtures):
    knowledge_base/learning/<agent>/exemplars.json     # approved good examples
    knowledge_base/learning/<agent>/corrections.json   # human corrections
    knowledge_base/learning/<agent>/feedback.jsonl      # append-only raw feedback
    knowledge_base/learning/accounts/<owner>/<agent>/   # the same files, one account's own

The first three are the shared seeds. What a run learns from a person goes under
that account's folder: git-ignored, read only with that `owner`, and removed whole
by `remove_account_memory` (bugs_audit_fixed.md #132 D1, owner decision C9).

This module is pure file I/O (boilerplate). The *selection* of which records to
inject into an agent's context lives in learning/context_builder.py — that's the
part with real logic (the overfitting guard).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

import config
from backend import jsonstore   # one atomic-write helper, as its docstring intends (#62 item 1)


log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# A profile id ("p-1a2b3c4d", "p-__admin__") or "cli". Refused, not cleaned: two ids
# cleaned to one name would share one memory.
_OWNER = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _account_dir(owner: str) -> Path:
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        raise ValueError("not a usable account id for agent memory")
    return config.KB_LEARNING_DIR / "accounts" / owner


def _agent_dir(agent_name: str, owner: str | None = None) -> Path:
    return (config.KB_LEARNING_DIR if owner is None else _account_dir(owner)) / agent_name


def _writing(owner: str | None):
    """Held around a write to an account's folder, so `remove_account_memory`
    cannot run in the middle of one. Shared files need no more than their own lock."""
    return nullcontext() if owner is None else jsonstore.lock_for(_account_dir(owner))


def _read_json_list(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8").strip() or "[]")   # "\n" is empty, not a crash (#62 item 3)
    return data if isinstance(data, list) else [data]


def _append_json_list(path: Path, record: dict) -> None:
    """Read-modify-write append to a JSON array file (creates it if missing).

    Under the file's `jsonstore` lock, so two threads appending at once both
    land: unlocked, 16 threads x 10 corrections kept 10 of 160 (audit #12,
    scripts/check_storage.py --stress). `update_json` also holds these two files
    against another process, so two command-line runs cannot drop a record either
    (#121.1). The folder is made first, because that lock is on the folder.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    def add(records):
        return (records if isinstance(records, list) else [records]) + [record], None

    jsonstore.update_json(path, add)


def _read_jsonl(path: Path, damaged: list[Path] | None = None) -> list[dict]:
    """One record per line. A damaged line raises; with `damaged` it is left out and noted there."""
    if not path.exists():
        return []
    rows = []
    # Bytes, so half a character costs its own line and not the file. Not splitlines(): it also
    # breaks at U+2028 and U+0085, which JSON leaves as they are inside a pasted note.
    for line in path.read_bytes().split(b"\n"):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line.decode("utf-8")))
        except ValueError:
            if damaged is None:
                raise
            damaged.append(path)
    return rows


def _ends_mid_line(path: Path) -> bool:
    # out: True when the last write stopped halfway (a full disk), so the file has no final newline
    if not path.exists() or path.stat().st_size == 0:
        return False
    with path.open("rb") as fh:
        fh.seek(-1, 2)
        return fh.read(1) != b"\n"


# --- public API (Instructions.md #19) ----------------------------------------
def _load(folder: Path, damaged: list[Path] | None = None) -> dict:
    # in : damaged = a list to note unreadable files and lines in, or None to raise on the first
    def read(name: str) -> list[dict]:
        try:
            return _read_json_list(folder / name)
        except ValueError:
            if damaged is None:
                raise
            damaged.append(folder / name)
            return []

    return {"exemplars": read("exemplars.json"), "corrections": read("corrections.json"),
            "feedback": _read_jsonl(folder / "feedback.jsonl", damaged)}


def load_learning(agent_name: str, owner: str | None = None) -> dict:
    """Return all learning content for an agent as structured lists.

    {"exemplars": [...], "corrections": [...], "feedback": [...]}

    Without `owner`: the shared files only, never any account's folder. With it:
    the shared seeds, then that account's own records. A shared row a live run
    wrote before accounts had folders (it has a `run_id`) is left out then,
    because it may be another person's.
    """
    shared = _load(_agent_dir(agent_name))
    if owner is None:
        return shared
    own = _load(_agent_dir(agent_name, owner))
    return {kind: [r for r in rows if not (r.get("run_id") or r.get("owner"))] + own[kind]
            for kind, rows in shared.items()}


def account_memory(owner: str) -> dict:
    """Only what this account taught the agents, by agent: for its data export.

    A damaged line, or a damaged list file, is left out and the rest is returned.
    Then there is one more key beside the agents: "error", a sentence saying how
    many parts are missing, so the gap does not pass for "nothing saved".
    """
    folder = _account_dir(owner)
    if not folder.is_dir():
        return {}
    damaged: list[Path] = []
    memory: dict = {d.name: _load(d, damaged) for d in sorted(folder.iterdir()) if d.is_dir()}
    if damaged:
        log.warning("agent memory of %s: %d damaged part(s) left out", owner, len(damaged))
        memory["error"] = f"{len(damaged)} damaged part(s) of this data could not be read and are left out."
    return memory


def remove_account_memory(owner: str) -> bool:
    """Delete everything this account taught the agents. True if there was any.

    Under the account's lock, so a save in progress is finished first and then
    removed. A run still working can save again afterwards: call it after the
    account's runs have ended.
    """
    folder = _account_dir(owner)
    with jsonstore.lock_for(folder):
        if not folder.exists():
            return False
        shutil.rmtree(folder)
        return True


def save_exemplar(agent_name: str, input: dict | str, output: dict | str, feedback: str | None = None,
                  owner: str | None = None) -> dict:
    """Append one approved example to the agent's exemplars.json. Returns the record.
    With `owner` it goes to that account's own file, without one to the shared file."""
    record = {
        "agent_name": agent_name,
        "timestamp": _now(),
        "input_context": input,
        "generated_output": output,
        "feedback": feedback or "",
        **({"owner": owner} if owner is not None else {}),
    }
    path = _agent_dir(agent_name, owner) / "exemplars.json"
    with _writing(owner):
        _append_json_list(path, record)
    return record


def save_correction(agent_name: str, original: str, corrected: str, reason: str,
                    extra: dict | None = None, owner: str | None = None) -> dict:
    """Append one human correction to the agent's corrections.json. Returns the record.

    `extra` adds provenance fields (run_id, gate, ...) without changing the core keys:
    it is spread first, so a clashing key in it loses (#62 item 4).
    The record goes to the account named by `owner`, or by `extra["owner"]`; with
    neither it goes to the shared file.
    """
    owner = owner if owner is not None else (extra or {}).get("owner")
    record = {
        **(extra or {}),
        # same key the seeded records carry, so a deduper/selector sees live ones too (#66)
        "correction_id": f"corr_{uuid.uuid4().hex[:12]}",
        "agent_name": agent_name,
        "timestamp": _now(),
        "before": original,
        "after": corrected,
        "reason": reason,
        **({"owner": owner} if owner is not None else {}),
    }
    path = _agent_dir(agent_name, owner) / "corrections.json"
    with _writing(owner):
        _append_json_list(path, record)
    return record


def append_feedback(agent_name: str, record: dict, owner: str | None = None) -> dict:
    """Append one raw feedback record to the agent's feedback.jsonl. Returns it.

    One line per record, opened in append mode, so concurrent runs add lines
    rather than overwrite each other (unlike the JSON-array files, audit #12).
    If an earlier write stopped halfway, this record starts on a new line: joined
    to the broken one, both would be lost.
    The account is `owner`, or the record's own "owner"; with neither it is shared.
    """
    owner = owner if owner is not None else record.get("owner")
    record = {**record, "agent_name": agent_name, "timestamp": _now(),   # core keys last (#62 item 4)
              **({"owner": owner} if owner is not None else {})}
    path = _agent_dir(agent_name, owner) / "feedback.jsonl"
    with _writing(owner), jsonstore.lock_for(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        start = "\n" if _ends_mid_line(path) else ""
        with path.open("a", encoding="utf-8") as fh:
            fh.write(start + json.dumps(record, ensure_ascii=False) + "\n")
    return record


# --- existing append-only run log + (TODO) exemplar vector retrieval ----------
class LearningStore:
    """Append-only JSONL of full evaluation records (one row per run)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (config.KB_LEARNING_DIR / "records.jsonl")

    def record(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False) + "\n")

    def all_records(self) -> list[dict]:
        return _read_jsonl(self.path)
