"""
Bridge API end to end, through TestClient.

The graph is replaced with a stub that yields canned node updates and pauses at
the four gates the way interrupt() does, so these tests never load a model,
never call a provider, and run in milliseconds while still exercising the real
worker thread, the real gate relay (park on __interrupt__, resume with
Command), and the real event stream.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langgraph.types import Command, Interrupt

import agents.supervisor  # noqa: F401  the worker imports it inside a run: here, or its load time counts against a wait below
import config
from agents import base as agents_base
from backend import account_delete, admin_reads, cv_store, index_erase, logplane
from backend import vectorstore as backend_vectorstore
from backend.auth import db, store, throttle, tickets, user_accounts
from backend.jsonstore import write_json
from backend.routes import admin_auth, user_auth
from backend.routes import kb as kb_routes
from backend.routes import profile as profile_routes
from backend.runs import demo_limit, registry, worker
from learning import store as learning_store
from vectordb.store import VectorStore

ADMIN = "admin-secret"


GAP_QUESTIONS = [{"requirement": "Kubernetes", "question": "Have you used Kubernetes?"}]

# Every StubGraph the worker built in this test, in order (one per run).
BUILT: list["StubGraph"] = []

# One item per index erase the app asked for in this test.
ERASE_ASKED: list[int] = []


def _hop(next_node):
    """The Supervisor's update: the worker reads only supervisor_decision.next_node."""
    return {"supervisor": {"supervisor_decision": SimpleNamespace(next_node=next_node)}}


def _pause(gate, field, gap_questions=()):
    """The payload utils/human_gate.py hands to interrupt()."""
    return {"gate": gate, "field": field, "value": {}, "gap_questions": list(gap_questions),
            "revision": 0, "max_revisions": 2}                      # the round counter of #78 item 2


class StubGraph:
    """Mimics the compiled graph as backend/runs/worker.py drives it.

    stream(input, config=, stream_mode=) runs one segment of nodes, then yields
    {"__interrupt__": (Interrupt(value={"gate": ...}),)} and ends, as
    interrupt() does. stream(Command(resume=answer), ...) continues from the
    paused gate: approve/edit move on, reject replays the segment and reopens the
    SAME gate (since 08-31 a reject sends the work back, it never ends the run).
    Gate positions follow agents/supervisor.STAGE_GATE: gate 3 opens after
    cv_link, gate 4 after verifier.
    """

    SEGMENTS = [
        ([("jd_analysis", {"requirements": [{"text": "Python"}], "stage": "profile"})],
         _pause("gate1_requirements", "requirements")),
        ([("profile", {"evidence": [{"id": "e1"}], "stage": "profile_enrich"})],
         _pause("gate2_evidence", "evidence", GAP_QUESTIONS)),
        ([("profile_enrich", {"stage": "matching"}),
          ("matching", {"fit_report": {"overall_fit": 0.45}, "stage": "cv_link"}),
          ("cv_link", {"line_links": [], "stage": "document"})],
         _pause("gate3_fit", "fit_report")),
        ([("document", {"document": {"kind": "cv", "content": "THE CV BODY"}, "stage": "critic"}),
          ("critic", {"critique": {"verdict": "pass"}, "stage": "verifier"}),
          ("verifier", {"verifier_report": {"status": "pass"}, "stage": "evaluation"})],
         {**_pause("gate4_document", "document"), "changes": [],
          "standing_verdict": None}),                            # human_gate's FINAL_GATE extras
        ([("evaluation", {"eval_record": {}, "stage": "done"})], None),
    ]

    # The stub's "SQLite file": thread_id -> where that run is, what it is parked on, and
    # the few values utils/final_review.close_run reads. Shared by every StubGraph, as a
    # checkpoint DB is shared by every graph built on it, so a run resumed on a NEW graph
    # (registry.resume after a restart) picks up exactly where the old one stopped.
    CHECKPOINTS: dict[str, dict] = {}

    def __init__(self, checkpointer=None):
        self.checkpointer = checkpointer
        self.at = 0
        self.first_input = None   # the GraphState the worker started the run with
        self.answers = []         # every Command(resume=...) payload, in order

    # `config` has to be the parameter's name: the worker passes it by keyword.
    # Inside this method it shadows the config module, which is not used here.
    def stream(self, stream_input, config=None, stream_mode=None):
        # A failed assert here surfaces as the run's run_error event, which
        # wait_for_gate() prints.
        assert config["configurable"]["thread_id"]  # resumable by run id
        assert stream_mode == "updates"
        ck = self._thread(config)
        self.at = ck["at"]
        if isinstance(stream_input, Command):
            answer = stream_input.resume
            self.answers.append(answer)
            paused = self.SEGMENTS[self.at][1]["gate"]
            feedback = {"gate": paused, "decision": answer["decision"]}
            ck["values"]["gate_feedback"].append(feedback)
            # The gate node finishing, as human_gate() returns. The worker must
            # skip it: "gate" is not an agent and gets no node_done.
            yield {"gate": {"gate_feedback": [feedback]}}
            if answer["decision"] != "reject":
                self.at += 1
        else:
            self.first_input = stream_input
        ck["at"], ck["paused"] = self.at, None
        nodes, payload = self.SEGMENTS[self.at]
        for node, fields in nodes:
            yield _hop(node)
            if "document" in fields:
                ck["values"]["document"] = fields["document"]
            yield {node: fields}
        if payload is None:
            yield _hop("END")
            return
        ck["paused"] = payload
        yield _hop("gate")
        yield {"__interrupt__": (Interrupt(value=payload),)}

    def get_state(self, config):
        """What the worker reads at a run's close (values) and on a resume (tasks)."""
        ck = StubGraph.CHECKPOINTS.get(config["configurable"]["thread_id"])
        if ck is None:
            return SimpleNamespace(values={}, tasks=[], created_at=None)
        tasks = [SimpleNamespace(interrupts=[SimpleNamespace(value=ck["paused"])])] if ck["paused"] else []
        return SimpleNamespace(values={**ck["values"], "gate_feedback": list(ck["values"]["gate_feedback"])},
                               tasks=tasks, created_at="stub")

    @staticmethod
    def _thread(config) -> dict:
        return StubGraph.CHECKPOINTS.setdefault(config["configurable"]["thread_id"],
                                                {"at": 0, "paused": None, "values": {"gate_feedback": []}})


class StubCheckpointer:
    """The worker closes checkpointer.conn when a run ends; worker.erase_checkpoints
    also runs PRAGMAs on it and deletes threads."""

    def __init__(self):
        self.conn = SimpleNamespace(close=lambda: None, execute=lambda sql: SimpleNamespace(
            fetchone=lambda: (0, 0, 0)))

    def delete_thread(self, thread_id):
        StubGraph.CHECKPOINTS.pop(thread_id, None)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "KB_AUTH_DIR", tmp_path / "auth")
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "runs")
    # The audit log and CV uploads are storage too: without these, every test
    # appends to the real logs/logplane/ and seeds CVs into the real uploads/.
    monkeypatch.setattr(logplane, "LOG_DIR", tmp_path / "logplane")
    monkeypatch.setattr(config, "CV_UPLOADS_DIR", tmp_path / "uploads")
    # A run that reaches the end is closed (utils/final_review.close_run): an approved
    # one exports its CV, which must never land in the real outputs/.
    monkeypatch.setattr(config, "OUTPUTS_DIR", tmp_path / "outputs")
    # Deleting a CV or an account deletes files under these three.
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config, "KB_LEARNING_DIR", tmp_path / "learning")
    monkeypatch.setattr(config, "PLAN_CACHE_DIR", tmp_path / "plan_cache")
    monkeypatch.setattr(config, "CHECKPOINT_DB", tmp_path / "checkpoints.sqlite")
    StubGraph.CHECKPOINTS.clear()
    SEEDED_CV.clear()
    # Build-Profile entries and their vectors: a saved entry is indexed into the
    # process's one vector store. Without these, a save loads the real embedder
    # and writes into the real knowledge_base/chroma "profile" collection.
    manual = tmp_path / "profile" / "manual_entries.json"
    monkeypatch.setattr(profile_routes, "MANUAL_ENTRIES", manual)
    monkeypatch.setattr(kb_routes, "MANUAL_ENTRIES", manual)      # kb.py's own import of the name, read by a user's search
    monkeypatch.setattr(kb_routes, "_MANUAL_ENTRIES_RESOLVED", manual.resolve())
    monkeypatch.setattr(config, "VECTORDB_DIR", tmp_path / "chroma")
    fake_store = VectorStore(embedder=_HashEmbedder(), in_memory=True)
    fake_store.reset("profile")
    monkeypatch.setattr(backend_vectorstore, "_store", fake_store)
    # Indexed in the request, not on a daemon thread that could outlive the
    # test and reach a real store after monkeypatch has undone the fake.
    monkeypatch.setattr(profile_routes, "_index_in_background", profile_routes._index_entry)
    monkeypatch.setattr(config, "ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(config, "DEFAULT_RUN_ALLOWANCE", 2)
    BUILT.clear()

    def build_graph(checkpointer=None):
        BUILT.append(StubGraph(checkpointer))
        return BUILT[-1]

    monkeypatch.setattr(worker, "BUILD_GRAPH", build_graph)
    # Patched too, or every test run opens the real logs/checkpoints.sqlite.
    monkeypatch.setattr(worker, "MAKE_CHECKPOINTER", StubCheckpointer)
    registry._runs.clear()
    registry._active.clear()
    registry._seen.clear()
    # Process-wide state: a test must not start on another one's counts or marks.
    throttle.reset_all()
    tickets.reset()
    demo_limit.reset()
    user_auth._wrong_current.clear()
    admin_auth._wrong_current.clear()
    admin_reads._recorded.clear()
    user_accounts._closing.clear()
    account_delete._dropped.clear()
    # No late clean-up thread: it would wake after monkeypatch is undone and
    # delete from the real stores.
    monkeypatch.setattr(account_delete, "SWEEP_AFTER_SECONDS", ())
    monkeypatch.setattr(profile_routes, "REDROP_DELAYS_SECONDS", ())
    # The same for the index erase: a real one would rewrite the real Chroma file.
    ERASE_ASKED.clear()
    monkeypatch.setattr(index_erase, "request", lambda *args, **kwargs: ERASE_ASKED.append(1))
    yield
    # Retire every run this test started, while config is still patched. A
    # worker that outlives the test writes its log through save_log() into
    # whatever config.RUNS_DIR is by then (the real one, once monkeypatch
    # undoes it), and a parked one sits on its gate for the rest of the session.
    for run in list(registry._runs.values()):
        if not run["done"]:
            registry.abort(run)
    for run in list(registry._runs.values()):
        if run.get("thread") is not None:
            run["thread"].join(timeout=5)


@pytest.fixture
def client():
    from backend.app import app

    with TestClient(app) as c:
        yield c


def auth(token):
    return {"Authorization": f"Bearer {token}"}


SEEDED_CV: dict[str, str] = {}   # token -> the confirmed CV seeded for its account


class _HashEmbedder:
    """No-download embedder: hashed bag of words, normalised."""

    def embed(self, texts):
        out = []
        for text in texts:
            v = [0.0] * 64
            for tok in re.findall(r"[a-z0-9]+", text.lower()):
                v[int(hashlib.md5(tok.encode()).hexdigest(), 16) % 64] += 1.0
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
        return out


def seed_cv(token: str) -> str:
    """Give the token's account a confirmed CV, in backend/cv_store.py's own on-disk
    shape. A plain user can't start a run without one (design.md D-CV2), so
    every issued identity gets one; the stub graph never parses it."""
    profile_id = store.resolve_token(token)["profile_id"]
    cv_dir = config.CV_UPLOADS_DIR / profile_id / "cv"
    cv_dir.mkdir(parents=True, exist_ok=True)
    (cv_dir / "seededcv0001.pdf").write_bytes(b"%PDF-1.4 seeded for tests")
    write_json(cv_dir / "index.json", {"current_id": "seededcv0001", "cvs": {"seededcv0001": {
        "id": "seededcv0001", "filename": "cv.pdf", "size_bytes": 25, "pages": 1,
        "uploaded_at": "2026-10-12T00:00:00+00:00", "stored_name": "seededcv0001.pdf", "status": "confirmed"}}})
    SEEDED_CV[token] = str(cv_dir / "seededcv0001.pdf")
    return SEEDED_CV[token]


def issue_token(client, name="alice"):
    req = client.post("/api/auth/request-access", json={"identifier": name}).json()
    approved = client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN))
    assert approved.status_code == 200
    token = approved.json()["token"]
    seed_cv(token)
    return token


def _tail(run, k=6):
    """The run's last few events, short: what to look at when a wait fails."""
    return [(e["type"], e.get("node") or e.get("error") or e.get("reason") or "")
            for e in run["events"][-k:]]


def wait_for_gate(client, run_id, token, n=1, timeout=5.0):
    """Poll the run until its n-th gate_wait is open, and return that gate.

    Counted, not just "a gate is set": right after an answer the previous gate
    is still in run["gate"] until the worker wakes, so a bare check could hand
    back the gate that was just answered. Fails with the run's last events
    (including any run_error) rather than returning None.
    """
    run = registry.get(run_id)
    assert run is not None, f"unknown run {run_id}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        waits = [e for e in run["events"] if e["type"] == "gate_wait"]
        if len(waits) >= n and run["gate"]:
            return run["gate"]
        if run["done"]:
            raise AssertionError(f"run ended before gate {n} opened: {_tail(run)}")
        time.sleep(0.02)
    raise AssertionError(f"gate {n} never opened within {timeout}s: {_tail(run)}")


def answer(client, run_id, token, decision="approve", **extra):
    """Answer the open gate; a refused answer fails here, not as a later timeout."""
    resp = client.post(f"/api/runs/{run_id}/gate", json={"decision": decision, **extra},
                       headers=auth(token))
    assert resp.status_code == 200, (resp.status_code, resp.text)


def finish(run_id):
    """Join the run's worker; fail if it is still alive."""
    run = registry.get(run_id)
    run["thread"].join(timeout=5)
    assert not run["thread"].is_alive(), f"worker still running: {_tail(run)}"
    return run


# --- auth surface ------------------------------------------------------------
def test_health_is_the_only_open_read(client):
    assert client.get("/api/health").status_code == 200
    for path in ("/api/config", "/api/auth/me", "/api/runs", "/api/profile/entries", "/api/kb"):
        assert client.get(path).status_code == 401, path


def test_malformed_authorization_headers_401(client):
    for header in ({"Authorization": "Basic xyz"}, {"Authorization": "Bearer"},
                   {"Authorization": "Bearer   "}, {"Authorization": ADMIN}):
        assert client.get("/api/auth/me", headers=header).status_code == 401


def test_bearer_scheme_is_case_insensitive(client):
    assert client.get("/api/auth/me", headers={"Authorization": f"bEaReR {ADMIN}"}).status_code == 200


def test_admin_identity_shape(client):
    body = client.get("/api/auth/me", headers=auth(ADMIN)).json()
    assert body == {"identifier": "admin", "role": "admin",
                    "runs_remaining": None, "token_id": "__admin__", "profile_id": "p-__admin__"}


def test_login_returns_identity_and_401s_on_bad_token(client):
    token = issue_token(client)
    body = client.post("/api/auth/login", json={"token": token}).json()
    assert body["identifier"] == "alice"
    assert body["role"] == "user"
    assert body["runs_remaining"] == 2
    assert client.post("/api/auth/login", json={"token": "nope"}).status_code == 401


def test_request_access_is_open_but_floored(client):
    assert client.post("/api/auth/request-access", json={"identifier": "zoe"}).status_code == 200
    # duplicate pending
    assert client.post("/api/auth/request-access", json={"identifier": "zoe"}).status_code == 400
    assert client.post("/api/auth/request-access", json={"identifier": ""}).status_code == 400


def test_non_admin_gets_403_not_401_on_admin_routes(client):
    """403 is load-bearing: a 401 would trip the frontend's global logout."""
    token = issue_token(client)
    assert client.get("/api/auth/requests", headers=auth(token)).status_code == 403
    assert client.post("/api/auth/requests/x/approve", headers=auth(token)).status_code == 403


def test_requests_list_includes_resolved(client):
    issue_token(client, "bob")
    body = client.get("/api/auth/requests", headers=auth(ADMIN)).json()
    assert body["requests"][0]["status"] == "approved"
    for key in ("id", "identifier", "note", "status", "created", "resolved"):
        assert key in body["requests"][0]


def test_double_approve_409s(client):
    req = client.post("/api/auth/request-access", json={"identifier": "dup"}).json()
    assert client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN)).status_code == 200
    assert client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN)).status_code == 409


# --- runs --------------------------------------------------------------------
def test_demo_runs_never_spend_the_allowance(client):
    """Catches a demo start being charged again (DEC-299)."""
    token = issue_token(client)
    for _ in range(3):                                           # one more than the allowance
        assert client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token)).status_code == 200
    assert runs_left(client, token) == 2


def test_admin_runs_are_never_decremented(client, tmp_path, monkeypatch):
    sample = tmp_path / "sample_cv.pdf"          # the admin's shared sample CV is git-ignored and absent in CI (503 without it)
    sample.write_bytes(b"%PDF-1.4 stand-in")
    monkeypatch.setattr(config, "CV_DEFAULT_PATH", sample)
    for _ in range(4):
        assert client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(ADMIN)).status_code == 200
    assert client.get("/api/auth/me", headers=auth(ADMIN)).json()["runs_remaining"] is None


def test_final_gate_carries_document_as_artifact_node(client):
    """The whole point of the gate fix: the last gate reviews `document`."""
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0},
                         headers=auth(token)).json()["run_id"]
    seen = []
    for n in range(1, 5):
        gate = wait_for_gate(client, run_id, token, n=n)
        seen.append((gate["after"], gate["artifact_node"]))
        answer(client, run_id, token)
    events = finish(run_id)["events"]
    assert seen == [
        ("jd_analysis", "jd_analysis"),
        ("profile", "profile"),
        ("cv_link", "matching"),  # gate 3 opens after cv_link but reviews the fit (#52)
        ("verifier", "document"),
    ]
    # The stub's order, not the GATES table, decides where gate 3 sits: cv_link
    # must really have finished before the third gate_wait.
    kinds = [(e["type"], e.get("node")) for e in events]
    third_wait = [i for i, k in enumerate(kinds) if k[0] == "gate_wait"][2]
    assert kinds.index(("node_done", "cv_link")) < third_wait


def test_gate2_relays_gap_questions_and_answers(client):
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0},
                         headers=auth(token)).json()["run_id"]
    wait_for_gate(client, run_id, token, n=1)
    answer(client, run_id, token)
    wait_for_gate(client, run_id, token, n=2)
    run = registry.get(run_id)
    waits = [e for e in run["events"] if e["type"] == "gate_wait"]
    assert waits[0]["gap_questions"] == []          # only gate 2 is an interview
    assert waits[1]["gap_questions"] == GAP_QUESTIONS
    answer(client, run_id, token, gap_answers={"Kubernetes": "2 years"})
    wait_for_gate(client, run_id, token, n=3)
    done = [e for e in run["events"] if e["type"] == "gate_done"][1]
    assert done["gap_answers"] == {"Kubernetes": "2 years"}
    # The answer has to reach the graph, not just the event log: human_gate()
    # reads answer["gap_answers"] off the Command (bugs.md #29).
    assert len(BUILT) == 1
    assert BUILT[0].answers[1]["gap_answers"] == {"Kubernetes": "2 years"}


def test_completed_run_log_has_document_artifact_and_owner(client):
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0},
                         headers=auth(token)).json()["run_id"]
    for n in range(1, 5):
        wait_for_gate(client, run_id, token, n=n)
        answer(client, run_id, token)
    finish(run_id)

    resp = client.get(f"/api/runs/{run_id}/log", headers=auth(token))
    assert resp.status_code == 200, resp.text
    log = resp.json()
    assert log["owner"]
    doc = [e for e in log["events"] if e["type"] == "node_done" and e["node"] == "document"]
    assert doc and doc[0]["artifact"]["document"]["content"] == "THE CV BODY"
    # Placeholder agents are flagged for the UI from worker.STUB_NODES, and
    # document is real since 10-06.
    stub = {e["node"]: e["stub"] for e in log["events"] if e["type"] == "node_done"}
    assert stub == {node: node in worker.STUB_NODES for node in stub}
    assert stub["document"] is False
    # Every agent reached the UI (bugs.md #28/#41), each announced by a
    # node_start read off the Supervisor's decision; the gate node never is.
    done = [e["node"] for e in log["events"] if e["type"] == "node_done"]
    started = [e["node"] for e in log["events"] if e["type"] == "node_start"]
    assert set(done) == set(worker.AGENTS)
    assert started == done
    assert any(e["type"] == "run_done" for e in log["events"])
    # The worker starts the graph with the run id (snapshot dir, bugs.md #32)
    # and the server-side CV (cv_link raises without one).
    first = BUILT[0].first_input
    assert first.run_id == run_id
    assert first.job_description == "jd"
    assert first.cv_path == SEEDED_CV[token]                     # the account's own confirmed CV, not the sample


def test_gate_rejection_reopens_the_same_gate(client):
    """Since 08-31 a reject sends the work back to its producer (bugs.md #9/#10),
    so the run gets a second gate_wait for the same gate, not run_stopped."""
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0},
                         headers=auth(token)).json()["run_id"]
    wait_for_gate(client, run_id, token, n=1)
    answer(client, run_id, token, "reject")
    gate = wait_for_gate(client, run_id, token, n=2)
    run = registry.get(run_id)
    assert gate["gate"] == "gate1_requirements"
    assert run["done"] is False
    redone = [e for e in run["events"] if e["type"] == "node_done" and e["node"] == "jd_analysis"]
    assert len(redone) == 2
    assert not any(e["type"] == "run_stopped" for e in run["events"])

    # Only superseding (abort) ends a parked run.
    registry.abort(run)
    finish(run_id)
    resp = client.get(f"/api/runs/{run_id}/log", headers=auth(token))
    assert resp.status_code == 200, resp.text
    assert any(e["type"] == "run_stopped" for e in resp.json()["events"])


def _first_gate_at_round(monkeypatch, **numbers):
    """The stub's review 1 with these round numbers in its payload, and no others."""
    (nodes, payload), *rest = StubGraph.SEGMENTS
    bare = {k: v for k, v in payload.items() if k not in ("revision", "max_revisions")}
    monkeypatch.setattr(StubGraph, "SEGMENTS", [(nodes, {**bare, **numbers}), *rest])


@pytest.mark.parametrize("decision, numbers, said", [
    ("approve", {"revision": 0, "max_revisions": 2}, {"honoured": True}),
    ("reject", {"revision": 1, "max_revisions": 2}, {"honoured": True}),
    ("reject", {"revision": 2, "max_revisions": 2}, {"honoured": False}),
    ("approve", {"revision": 2, "max_revisions": 2}, {"honoured": True}),
    ("reject", {}, {}), ("reject", {"revision": 2}, {}),
], ids=["approve", "last-redo", "no-redo-left", "approve-at-the-cap", "old-payload", "half-a-payload"])
def test_the_log_says_whether_a_review_answer_was_followed(client, monkeypatch, decision, numbers, said):
    """Catches a log that says only "you rejected" though the run went on with that very version (#132.A1)."""
    _first_gate_at_round(monkeypatch, **numbers)
    token = issue_token(client)
    run_id = _start_run(client, token)
    wait_for_gate(client, run_id, token)
    answer(client, run_id, token, decision)
    wait_for_gate(client, run_id, token, n=2)
    for events in (registry.get(run_id)["events"], registry.load_log(run_id)["events"]):
        (done,) = [e for e in events if e["type"] == "gate_done"]
        assert (done["decision"], {k: v for k, v in done.items() if k == "honoured"}) == (decision, said)


def test_the_log_says_a_rejection_was_not_followed_after_a_restart_too(client, monkeypatch):
    """Catches the round numbers lost on the way through a resume."""
    first, (nodes, payload), *rest = StubGraph.SEGMENTS
    monkeypatch.setattr(StubGraph, "SEGMENTS", [first, (nodes, {**payload, "revision": 2}), *rest])
    token = issue_token(client)
    run_id = _parked_then_lost(client, token)
    assert _resume(client, run_id, token).status_code == 200
    wait_for_gate(client, run_id, token, n=2)
    answer(client, run_id, token, "reject")
    wait_for_gate(client, run_id, token, n=3)
    done = [e for e in registry.get(run_id)["events"] if e["type"] == "gate_done"]
    assert [(e["gate"], e["decision"], e["honoured"]) for e in done] == [
        ("gate1_requirements", "approve", True), ("gate2_evidence", "reject", False)]


def test_bad_gate_decision_422s(client):
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0},
                         headers=auth(token)).json()["run_id"]
    wait_for_gate(client, run_id, token)
    assert client.post(f"/api/runs/{run_id}/gate", json={"decision": "aprove"},
                       headers=auth(token)).status_code == 422


# --- ownership ---------------------------------------------------------------
def test_one_user_cannot_see_or_touch_anothers_run(client):
    alice = issue_token(client, "alice")
    bob = issue_token(client, "bob")
    run_id = client.post("/api/runs", json={"job_description": "secret jd", "pace_seconds": 0},
                         headers=auth(alice)).json()["run_id"]
    wait_for_gate(client, run_id, alice)

    assert client.post(f"/api/runs/{run_id}/gate", json={"decision": "approve"},
                       headers=auth(bob)).status_code == 403
    assert client.get(f"/api/runs/{run_id}/events?token={bob}").status_code == 403
    # End it so the log is written (a reject would only reopen the gate).
    registry.abort(registry.get(run_id))
    finish(run_id)

    assert client.get(f"/api/runs/{run_id}/log", headers=auth(bob)).status_code == 403
    assert [r["id"] for r in client.get("/api/runs", headers=auth(bob)).json()["runs"]] == []
    assert run_id in [r["id"] for r in client.get("/api/runs", headers=auth(alice)).json()["runs"]]
    assert run_id in [r["id"] for r in client.get("/api/runs", headers=auth(ADMIN)).json()["runs"]]


def test_a_new_run_does_not_abort_another_owners_run(client):
    alice = issue_token(client, "alice")
    bob = issue_token(client, "bob")
    a_run = client.post("/api/runs", json={"job_description": "a", "pace_seconds": 0},
                        headers=auth(alice)).json()["run_id"]
    wait_for_gate(client, a_run, alice)
    client.post("/api/runs", json={"job_description": "b", "pace_seconds": 0}, headers=auth(bob))
    time.sleep(0.2)
    assert registry.get(a_run)["done"] is False  # alice's run still parked on its gate
    assert registry.get(a_run)["aborted"] is False


def test_legacy_logs_without_owner_are_admin_only(client):
    from backend.jsonstore import write_json

    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    write_json(config.RUNS_DIR / "old99.json",
               {"id": "old99", "started": "2026-01-01T00:00:00+00:00", "mode": "offline",
                "job_description": "legacy", "events": []})
    token = issue_token(client)
    assert client.get("/api/runs", headers=auth(token)).json()["runs"] == []
    assert "old99" in [r["id"] for r in client.get("/api/runs", headers=auth(ADMIN)).json()["runs"]]
    assert client.get("/api/runs/old99/log", headers=auth(token)).status_code == 403
    assert client.get("/api/runs/old99/log", headers=auth(ADMIN)).status_code == 200


# --- SSE ---------------------------------------------------------------------
def test_sse_requires_a_valid_query_token(client):
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0},
                         headers=auth(token)).json()["run_id"]
    assert client.get(f"/api/runs/{run_id}/events").status_code == 401
    assert client.get(f"/api/runs/{run_id}/events?token=bogus").status_code == 401
    assert client.get(f"/api/runs/unknown/events?token={token}").status_code == 404


def test_sse_streams_events(client):
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0},
                         headers=auth(token)).json()["run_id"]
    wait_for_gate(client, run_id, token)
    # End the run first: the SSE stream only closes once the run is done, and a
    # reject would just reopen the gate.
    registry.abort(registry.get(run_id))
    finish(run_id)
    body = client.get(f"/api/runs/{run_id}/events?token={token}").text
    assert "gate_wait" in body and '"artifact_node": "jd_analysis"' in body
    assert "run_stopped" in body


# --- profile -----------------------------------------------------------------
def test_profile_entry_roundtrip(client, tmp_path, monkeypatch):
    from backend.routes import profile as profile_routes

    monkeypatch.setattr(profile_routes, "MANUAL_ENTRIES", tmp_path / "manual.json")
    created = client.post("/api/profile/entries",
                          json={"section": "skills", "record": {"name": "Python"}},
                          headers=auth(ADMIN)).json()
    updated = client.put(f"/api/profile/entries/{created['id']}",
                         json={"section": "skills", "record": {"name": "Rust"}},
                         headers=auth(ADMIN))
    assert updated.status_code == 200
    assert updated.json()["record"]["name"] == "Rust"
    assert client.put("/api/profile/entries/nope",
                      json={"section": "skills", "record": {}},
                      headers=auth(ADMIN)).status_code == 404


# =============================================================================
# Backend routing (2026-10-12): the route table and each route's auth class,
# the status-code discipline (401 / 403 / 404 / 405 / 409 / 413 / 415 / 422),
# request validation at the boundary, the app-wide 403 audit, CORS, and each
# router's own contract over real HTTP. The graph is the StubGraph; storage,
# the log plane, uploads and the vector store are all in tmp_path.
# =============================================================================
def bare_token(client, name):
    """An approved account with NO CV (issue_token seeds one)."""
    req = client.post("/api/auth/request-access", json={"identifier": name}).json()
    return client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN)).json()["token"]


def profile_of(token):
    return store.resolve_token(token)["profile_id"]


def audit_lines():
    path = logplane.LOG_DIR / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def runs_left(client, token):
    return client.get("/api/auth/me", headers=auth(token)).json()["runs_remaining"]


OPEN_ROUTES = {
    ("GET", "/api/health"), ("POST", "/api/auth/request-access"), ("POST", "/api/auth/login"),
    ("POST", "/api/admin/login"), ("POST", "/api/admin/logout"),
    ("GET", "/api/user/policy"), ("POST", "/api/user/register"), ("POST", "/api/user/login"), ("POST", "/api/user/logout"),
}
QUERY_TOKEN_ROUTES = {("GET", "/api/runs/{run_id}/events")}           # EventSource can't send headers
ADMIN_ROUTES = {
    ("GET", "/api/auth/requests"), ("POST", "/api/auth/requests/{request_id}/approve"),
    ("POST", "/api/auth/requests/{request_id}/reject"), ("GET", "/api/admin/logs"),
    ("GET", "/api/admin/users/{profile_id}/profile"), ("GET", "/api/admin/users/{profile_id}/cv"),
    ("GET", "/api/admin/me"), ("POST", "/api/admin/password"), ("GET", "/api/admin/summary"),
    ("GET", "/api/admin/tokens"), ("POST", "/api/admin/tokens"),
    ("POST", "/api/admin/tokens/{token_id}/revoke"), ("POST", "/api/admin/tokens/{token_id}/reissue"),
    ("GET", "/api/admin/accounts"), ("POST", "/api/admin/accounts/{profile_id}/grant-runs"),
    ("POST", "/api/admin/accounts/{profile_id}/delete"),
}
USER_ROUTES = {                                                       # any signed-in caller, the admin included
    ("GET", "/api/config"), ("POST", "/api/auth/request-more"), ("GET", "/api/auth/me"),
    ("GET", "/api/kb"), ("GET", "/api/kb/{store}/{file}"), ("POST", "/api/search"),
    ("POST", "/api/runs"), ("GET", "/api/runs"), ("POST", "/api/runs/{run_id}/gate"),
    ("POST", "/api/runs/{run_id}/resume"), ("POST", "/api/runs/{run_id}/stop"),
    ("POST", "/api/runs/{run_id}/stream-ticket"),
    ("GET", "/api/runs/{run_id}/document"), ("GET", "/api/runs/{run_id}/log"),
    ("DELETE", "/api/runs/{run_id}/document"), ("GET", "/api/me/export"),
    ("GET", "/api/profile/entries"), ("POST", "/api/profile/entries"), ("PUT", "/api/profile/entries/{entry_id}"),
    ("DELETE", "/api/profile/entries/{entry_id}"),
    ("GET", "/api/profile/cv"), ("POST", "/api/profile/cv"), ("POST", "/api/profile/cv/{cv_id}/confirm"),
    ("GET", "/api/profile/cv/older"),
    ("DELETE", "/api/profile/cv/{cv_id}"), ("GET", "/api/logs/mine"),
}
USER_ONLY_ROUTES = {                                                  # deps.require_user: the admin has no account row
    ("GET", "/api/user/me"), ("POST", "/api/user/password"), ("GET", "/api/user/state"), ("PUT", "/api/user/state"),
    ("POST", "/api/me/delete"),
}
AUTHED_ROUTES = ADMIN_ROUTES | USER_ROUTES | USER_ONLY_ROUTES


def _filled(path):
    return re.sub(r"\{(\w+)\}", lambda m: f"x-{m.group(1)}", path)


def _call(client, method, path, token=None, **kw):
    headers = auth(token) if token else {}
    if method in ("POST", "PUT") and "json" not in kw and "files" not in kw:
        kw["json"] = {}
    return client.request(method, _filled(path), headers=headers, **kw)


# --- the route table ----------------------------------------------------------
def test_the_route_table_is_exactly_the_classified_routes():
    # A new route must be added here with its auth class, deliberately.
    from backend.app import app

    table = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops}
    classes = (OPEN_ROUTES, QUERY_TOKEN_ROUTES, ADMIN_ROUTES, USER_ROUTES, USER_ONLY_ROUTES)
    assert table == set().union(*classes)
    assert len(table) == sum(len(c) for c in classes)                    # each route is in one class only
    assert all(path.startswith("/api/") for _, path in table)


@pytest.mark.parametrize("route", sorted(AUTHED_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
@pytest.mark.parametrize("header", [None, "Bearer nope"], ids=["no-token", "bad-token"])
def test_every_authed_route_401s_without_a_valid_token(client, route, header):
    method, path = route
    resp = client.request(method, _filled(path), headers={"Authorization": header} if header else {},
                          **({"json": {}} if method in ("POST", "PUT") else {}))
    assert resp.status_code == 401, (route, resp.status_code, resp.text)


@pytest.mark.parametrize("route", sorted(OPEN_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
def test_the_open_routes_never_ask_for_a_token(client, route):
    assert _call(client, *route).status_code != 401


@pytest.mark.parametrize("route", sorted(ADMIN_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
def test_every_admin_route_403s_a_user_and_the_403_is_audited(client, route):
    token = issue_token(client, "ursula")
    resp = _call(client, *route, token=token)
    assert resp.status_code == 403 and resp.json() == {"detail": "Admin access required"}
    (entry,) = [e for e in audit_lines() if e["event"] == "forbidden"]
    assert (entry["actor"], entry["profile_id"], entry["fields"]) == ("account", profile_of(token), {"path": _filled(route[1])})
    assert token not in json.dumps(audit_lines())


@pytest.mark.parametrize("route", sorted(USER_ONLY_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
def test_every_user_only_route_403s_the_admin_and_the_403_is_audited(client, route):
    """Catches the admin, who has no account row, reaching a write keyed on one; or a 401 that signs it out."""
    resp = _call(client, *route, token=ADMIN)
    assert resp.status_code == 403 and resp.json() == {"detail": "This is for user accounts, not the admin."}
    (entry,) = [e for e in audit_lines() if e["event"] == "forbidden"]
    assert (entry["actor"], entry["fields"]) == ("admin:@token", {"path": _filled(route[1])})
    assert ADMIN not in json.dumps(audit_lines())


def test_a_401_is_never_logged_as_forbidden(client):
    client.get("/api/auth/me")
    client.get("/api/auth/me", headers=auth("nope"))
    assert [e for e in audit_lines() if e["event"] == "forbidden"] == []


@pytest.mark.parametrize("method, path, status", [
    ("GET", "/api/nope", 404), ("DELETE", "/api/health", 405), ("GET", "/api/auth/login", 405),
    ("PUT", "/api/runs", 405), ("GET", "/api/profile/entries/x", 405),
])
def test_unknown_paths_404_and_wrong_methods_405(client, method, path, status):
    assert client.request(method, path, headers=auth(ADMIN)).status_code == status


def test_cors_answers_only_the_dashboards_own_origins(client):
    ok = client.get("/api/health", headers={"Origin": "http://localhost:3000"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert "access-control-allow-origin" not in client.get("/api/health", headers={"Origin": "https://evil.example"}).headers
    pre = client.options("/api/runs", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
                                                "Access-Control-Request-Headers": "authorization"})
    assert pre.status_code == 200 and pre.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_config_is_behind_auth_and_shows_only_whether_keys_exist(client, monkeypatch):
    monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_super_secret_value")
    body = client.get("/api/config", headers=auth(issue_token(client))).json()
    assert body["keys_present"]["groq"] is True and "gsk_super_secret_value" not in json.dumps(body)
    assert set(client.get("/api/health").json()) == {"ok", "test_mode", "offline_default", "started"}


# --- POST /api/runs: validation before anything is spent -----------------------
@pytest.mark.parametrize("body", [
    {}, {"job_description": ""}, {"job_description": "x" * 20_001}, {"job_description": "jd", "mode": "Live"},
    {"job_description": "jd", "pace_seconds": -1}, {"job_description": "jd", "pace_seconds": 6},
    {"job_description": "jd", "client_request_id": "short"}, {"job_description": "jd", "client_request_id": "x" * 65},
], ids=["no-jd", "empty-jd", "huge-jd", "mode-case", "pace-negative", "pace-huge", "id-short", "id-long"])
def test_a_bad_run_request_is_a_422_that_spends_nothing(client, body):
    token = issue_token(client)
    assert client.post("/api/runs", json=body, headers=auth(token)).status_code == 422
    assert runs_left(client, token) == 2 and registry._runs == {}


@pytest.mark.parametrize("key", ["", "a-key"], ids=["no-key", "key-set"])
def test_a_users_live_start_is_a_403_whatever_keys_are_set(client, monkeypatch, key):
    """Catches live runs opening to users, or the refusal telling them about keys (DEC-355)."""
    for name in ("GROQ_API_KEY", "GOOGLE_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setattr(config, name, key)
    token = issue_token(client)
    resp = client.post("/api/runs", json={"job_description": "jd", "mode": "live"}, headers=auth(token))
    assert resp.status_code == 403 and resp.json() == {"detail": "Live runs are limited to admins for now."}
    assert runs_left(client, token) == 2 and registry._runs == {}
    (entry,) = [e for e in audit_lines() if e["event"] == "forbidden"]
    assert (entry["profile_id"], entry["fields"]) == (profile_of(token), {"path": "/api/runs"})


def test_live_mode_without_a_key_is_a_400_for_the_admin(client, monkeypatch):
    # Every lane needs at least one keyed provider (#70 item 2), so blank them all, not just Groq's.
    for key in ("GROQ_API_KEY", "GOOGLE_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setattr(config, key, "")
    resp = client.post("/api/runs", json={"job_description": "jd", "mode": "live"}, headers=auth(ADMIN))
    assert resp.status_code == 400 and registry._runs == {}


def test_a_user_without_a_cv_gets_409_and_keeps_the_allowance(client):
    token = bare_token(client, "nocv")
    resp = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token))
    assert resp.status_code == 409 and "CV" in resp.json()["detail"]
    assert runs_left(client, token) == 2 and registry._runs == {}


def test_the_admin_without_a_cv_runs_on_the_labelled_sample(client, tmp_path, monkeypatch):
    sample = tmp_path / "sample_cv.pdf"          # the admin's shared sample CV is git-ignored and absent in CI (503 without it)
    sample.write_bytes(b"%PDF-1.4 stand-in")
    monkeypatch.setattr(config, "CV_DEFAULT_PATH", sample)
    resp = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(ADMIN))
    assert resp.status_code == 200
    body = resp.json()
    assert (body["sample"], body["cv"]) == (True, None)
    run = registry.get(body["run_id"])
    assert run["cv_path"] == str(config.CV_DEFAULT_PATH) and run["sample_cv"] is True


def test_a_user_run_starts_on_their_own_cv(client):
    token = issue_token(client)
    body = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token)).json()
    assert body["sample"] is False and body["cv"]["id"] == "seededcv0001"
    assert registry.get(body["run_id"])["cv_path"] == SEEDED_CV[token]


def test_a_retried_start_returns_the_same_run(client):
    token = issue_token(client)
    req = {"job_description": "jd", "pace_seconds": 0, "client_request_id": "retry-0001"}
    first = client.post("/api/runs", json=req, headers=auth(token)).json()["run_id"]
    assert client.post("/api/runs", json=req, headers=auth(token)).json()["run_id"] == first
    assert runs_left(client, token) == 2                                 # demo runs are free
    other = issue_token(client, "otto")
    assert client.post("/api/runs", json=req, headers=auth(other)).json()["run_id"] != first   # keyed per account


def test_a_demo_start_that_fails_neither_charges_nor_refunds(client, monkeypatch):
    """Catches a failed demo start giving back a run it never took: 3 left (DEC-299)."""
    token = issue_token(client)

    def broken_start(*a, **kw):
        raise RuntimeError("worker could not start")

    monkeypatch.setattr(registry, "start", broken_start)
    with pytest.raises(RuntimeError):
        client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token))
    assert runs_left(client, token) == 2


def test_runs_list_shows_your_runs_and_the_admin_sees_all(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    for run_id, token, hour in (("r-a", alice, "01"), ("r-b", bob, "02")):
        registry.save_log({"id": run_id, "job_description": "jd", "mode": "offline",
                           "started": f"2026-10-12T{hour}:00:00+00:00", "owner": profile_of(token),
                           "token_id": "t", "cv": None, "sample_cv": False, "events": []})
    assert [r["id"] for r in client.get("/api/runs", headers=auth(alice)).json()["runs"]] == ["r-a"]
    assert [r["id"] for r in client.get("/api/runs", headers=auth(ADMIN)).json()["runs"]] == ["r-b", "r-a"]


@pytest.mark.parametrize("path", ["/api/runs/unknown/log", "/api/runs/unknown/document"])
def test_an_unknown_run_is_a_404(client, path):
    assert client.get(path, headers=auth(issue_token(client))).status_code == 404


def test_a_document_in_an_unknown_format_is_a_422(client):
    assert client.get("/api/runs/x/document?fmt=pdf", headers=auth(ADMIN)).status_code == 422


# --- POST /api/runs/{id}/gate --------------------------------------------------
@pytest.mark.parametrize("body", [
    {"decision": "approve", "feedback": "x" * 2001},
    {"decision": "approve", "gap_answers": {f"k{i}": "a" for i in range(21)}},
    {"decision": "approve", "gap_answers": {"k" * 201: "a"}},
    {"decision": "approve", "gap_answers": {"": "a"}},
    {"decision": "approve", "gap_answers": {"k": "a" * 2001}},
    {"decision": "edit", "edited_content": "x" * 50_001},
    {"feedback": "no decision"},
], ids=["feedback", "too-many-answers", "long-key", "empty-key", "long-answer", "huge-edit", "no-decision"])
def test_a_malformed_gate_answer_is_a_422_before_any_run_lookup(client, body):
    assert client.post("/api/runs/unknown/gate", json=body, headers=auth(ADMIN)).status_code == 422


def test_answering_an_unknown_run_is_a_404(client):
    assert client.post("/api/runs/unknown/gate", json={"decision": "approve"}, headers=auth(ADMIN)).status_code == 404


def test_the_gate_route_refuses_answers_that_do_not_fit_the_open_gate(client):
    token = issue_token(client)
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token)).json()["run_id"]
    gate = wait_for_gate(client, run_id, token, n=1)
    assert gate["gate"] == "gate1_requirements"
    post = lambda **body: client.post(f"/api/runs/{run_id}/gate", json=body, headers=auth(token))   # noqa: E731
    assert post(decision="approve", gate="gate3_fit").status_code == 409                    # a stale form
    assert post(decision="approve", gap_answers={"Kubernetes": "yes"}).status_code == 422    # not the gap gate
    assert post(decision="approve", edited_content="my cv").status_code == 422               # not the final gate
    answer(client, run_id, token)
    wait_for_gate(client, run_id, token, n=2)
    assert post(decision="approve", gap_answers={"Not asked": "x"}).status_code == 422       # unknown key at gate 2


def _parked(client, token, gate):
    """A run record parked in the registry with `gate` as its open gate: no
    worker, so nothing races the answer."""
    run = {"id": "parked01", "owner": profile_of(token), "gate": gate, "gate_answer": None,
           "lock": threading.Lock(), "gate_event": threading.Event(), "done": False, "events": []}
    registry._runs[run["id"]] = run
    return run


@pytest.mark.parametrize("gate, detail", [
    (None, "No gate is waiting on this run"),
    ({"gate": "gate1_requirements", "answered": True}, "This review was already answered"),
], ids=["between-gates", "already-answered"])
def test_an_answer_with_nothing_to_answer_is_a_409_that_changes_nothing(client, gate, detail):
    token = issue_token(client)
    run = _parked(client, token, gate)
    resp = client.post("/api/runs/parked01/gate", json={"decision": "reject"}, headers=auth(token))
    assert resp.status_code == 409 and resp.json()["detail"] == detail
    assert run["gate_answer"] is None and not run["gate_event"].is_set()


# --- /api/auth: top-ups over HTTP ----------------------------------------------
def test_a_topup_goes_through_request_more_and_lands_on_the_same_token(client):
    token = issue_token(client)
    client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token))
    req = client.post("/api/auth/request-more", json={"note": "more please"}, headers=auth(token))
    assert req.status_code == 200 and req.json()["kind"] == "topup"
    assert client.post("/api/auth/request-more", json={}, headers=auth(token)).status_code == 400   # one at a time
    approved = client.post(f"/api/auth/requests/{req.json()['id']}/approve", headers=auth(ADMIN)).json()
    assert "token" not in approved                                       # nothing new is minted
    assert runs_left(client, token) == 2 + config.DEFAULT_RUN_ALLOWANCE


def test_auth_bodies_are_validated_at_the_boundary(client):
    assert client.post("/api/auth/request-access", json={}).status_code == 422
    assert client.post("/api/auth/login", json={}).status_code == 422
    assert client.post("/api/auth/request-access", json={"identifier": "x" * 65}).status_code == 400


# --- /api/profile/entries + /api/kb + /api/search --------------------------------
def test_a_profile_entry_is_scoped_over_http_and_a_refused_edit_is_audited(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    created = client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}},
                          headers=auth(alice)).json()
    assert created["owner"] == profile_of(alice)
    assert client.get("/api/profile/entries", headers=auth(bob)).json() == {"entries": []}
    resp = client.put(f"/api/profile/entries/{created['id']}", json={"section": "skills", "record": {"name": "x"}},
                      headers=auth(bob))
    assert resp.status_code == 403
    assert [e["profile_id"] for e in audit_lines() if e["event"] == "forbidden"] == [profile_of(bob)]
    assert client.post("/api/profile/entries", json={"section": "skills"}, headers=auth(alice)).status_code == 422
    # The save reached the (fake) index under a stable id, synchronously.
    assert f"skill:{created['id']}" in set(backend_vectorstore._store._collection("profile").get()["ids"])


def test_an_unknown_profile_section_is_refused(client):
    resp = client.post("/api/profile/entries", json={"section": "hobbies", "record": {"name": "chess"}},
                       headers=auth(issue_token(client)))
    assert resp.status_code == 422


def test_the_kb_mirror_of_manual_entries_is_scoped_too(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "A"}}, headers=auth(alice))
    # kb_file reads KB_DIR/profile/; point it at the same tmp file the profile routes use.
    kb_routes_dir = profile_routes.MANUAL_ENTRIES.parent.parent
    with pytest.MonkeyPatch.context() as m:
        m.setattr(kb_routes, "KB_DIR", kb_routes_dir)
        body = client.get("/api/kb/profile/manual_entries", headers=auth(bob)).json()
        assert body["total"] == 0 and body["records"] == []
        assert client.get("/api/kb/profile/manual_entries", headers=auth(alice)).json()["total"] == 1


def _case_insensitive_fs() -> bool:
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "probe.txt").write_text("x", encoding="utf-8")
        return (Path(d) / "PROBE.TXT").exists()


def test_no_spelling_of_manual_entries_skips_the_owner_scope(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "alice-only"}}, headers=auth(alice))
    with pytest.MonkeyPatch.context() as m:
        m.setattr(kb_routes, "KB_DIR", profile_routes.MANUAL_ENTRIES.parent.parent)
        resp = client.get("/api/kb/profile/MANUAL_ENTRIES", headers=auth(bob))
    assert resp.status_code == 404 or "alice-only" not in resp.text


@pytest.mark.parametrize("path", ["/api/kb/profile/..%2Fauth%2Ftokens", "/api/kb/auth/tokens", "/api/kb/profile/%2E%2E"])
def test_the_kb_browser_never_serves_outside_its_stores_over_http(client, path):
    assert client.get(path, headers=auth(issue_token(client))).status_code == 404


def test_search_validates_its_body(client):
    token = issue_token(client)
    assert client.post("/api/search", json={}, headers=auth(token)).status_code == 422
    assert client.post("/api/search", json={"query": "x", "k": "five"}, headers=auth(token)).status_code == 422


def test_search_never_returns_another_accounts_entries(client):
    """Catches a search that shows one account's own words to another (DEC-264)."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "zebra wrangling"}},
                headers=auth(alice))
    found = {}
    for name, token in (("alice", alice), ("bob", bob)):
        resp = client.post("/api/search", json={"query": "zebra wrangling", "collection": "profile", "k": 5},
                           headers=auth(token))
        assert resp.status_code == 200, resp.text
        found[name] = [h for h in resp.json()["hits"] if "zebra" in h["text"]]
    assert len(found["alice"]) == 1                                      # indexed, so bob's empty answer means something
    assert found["bob"] == []


# --- /api/profile/cv -------------------------------------------------------------
def test_no_cv_yet_is_a_null_never_a_404(client):
    resp = client.get("/api/profile/cv", headers=auth(bare_token(client, "fresh")))
    assert resp.status_code == 200 and resp.json() == {"cv": None}


@pytest.mark.parametrize("content, status", [
    (b"PK\x03\x04 a docx really", 415),
    (b"%PDF-" + b"0" * (5 * 1024 * 1024), 413),
], ids=["not-a-pdf", "over-5mb"])
def test_an_upload_is_checked_by_magic_bytes_and_size_first(client, monkeypatch, content, status):
    called = []
    monkeypatch.setattr(cv_store, "ingest_upload", lambda *a: called.append(a))
    resp = client.post("/api/profile/cv", files={"file": ("cv.pdf", content, "application/pdf")},
                       headers=auth(bare_token(client, "up")))
    assert resp.status_code == status and called == []                   # never parsed


@pytest.mark.parametrize("error, status, detail", [
    (cv_store.CvTooManyPages(9), 422, "too_many_pages"), (cv_store.CvNoText(), 422, "no_text"),
    (cv_store.CvNoSections(), 422, "no_sections"), (cv_store.CvUnreadable("bad xref"), 415, None),
    (cv_store.CvAccountClosing(), 409, user_accounts.CLOSING),
], ids=["pages", "no-text", "no-sections", "unreadable", "account-being-deleted"])
def test_each_parse_failure_maps_to_its_status(client, monkeypatch, error, status, detail):
    def fail(*a):
        raise error

    monkeypatch.setattr(cv_store, "ingest_upload", fail)
    resp = client.post("/api/profile/cv", files={"file": ("cv.pdf", b"%PDF-1.4 x", "application/pdf")},
                       headers=auth(bare_token(client, "up")))
    assert resp.status_code == status and (detail is None or resp.json()["detail"] == detail)


def test_an_accepted_upload_is_201_with_its_preview(client, monkeypatch):
    token = bare_token(client, "up")
    seen = []

    def fake_ingest(owner, content, filename, max_pages):
        seen.append((owner, filename, max_pages))
        return {"id": "abc"}, {"sections": [], "warnings": []}, "pending"

    monkeypatch.setattr(cv_store, "ingest_upload", fake_ingest)
    resp = client.post("/api/profile/cv", files={"file": ("My CV.pdf", b"%PDF-1.4 x", "application/pdf")},
                       headers=auth(token))
    assert resp.status_code == 201 and resp.json() == {
        "cv": {"id": "abc"}, "preview": {"sections": [], "warnings": []}, "stored": "pending"}
    assert seen == [(profile_of(token), "My CV.pdf", 4)]                  # the caller's own account, the page cap


def test_confirming_an_upload_makes_it_the_current_cv(client):
    """Catches a confirm that answers 200 while the next run would still use the old CV."""
    token = issue_token(client)                                          # seededcv0001 is confirmed and current
    cv_dir = config.CV_UPLOADS_DIR / profile_of(token) / "cv"
    index = json.loads((cv_dir / "index.json").read_text(encoding="utf-8"))
    summary = {"id": "pendingcv001", "filename": "new.pdf", "size_bytes": 9, "pages": 2,
               "uploaded_at": "2026-12-24T00:00:00+00:00"}
    index["cvs"]["pendingcv001"] = {**summary, "stored_name": "pendingcv001.pdf", "status": "pending"}
    write_json(cv_dir / "index.json", index)
    (cv_dir / "pendingcv001.pdf").write_bytes(b"%PDF-1.4 ")
    current = lambda: client.get("/api/profile/cv", headers=auth(token)).json()["cv"]["id"]   # noqa: E731
    assert current() == "seededcv0001"                                   # waiting, so not used yet
    resp = client.post("/api/profile/cv/pendingcv001/confirm", headers=auth(token))
    assert (resp.status_code, resp.json()) == (200, {"cv": summary})     # no server file name in it
    assert current() == "pendingcv001"
    assert cv_store.resolve_path(profile_of(token))[0] == cv_dir / "pendingcv001.pdf"


@pytest.mark.parametrize("then", ["confirm", "delete"])
def test_an_unconfirmed_upload_is_shown_to_its_owner_until_it_is_settled(client, then):
    """Catches an upload left unconfirmed that its owner cannot see, another account seeing it, or the plain reply changed (DEC-411)."""
    token, other = bare_token(client, "alice"), bare_token(client, "bob")
    get = lambda tok, query="": client.get(f"/api/profile/cv{query}", headers=auth(tok)).json()   # noqa: E731
    assert get(token, "?with_pending=1") == {"cv": None, "pending": None}    # nothing uploaded yet
    cv_dir = config.CV_UPLOADS_DIR / profile_of(token) / "cv"
    cv_dir.mkdir(parents=True)
    summary = {"id": "pendingcv001", "filename": "new.pdf", "size_bytes": 9, "pages": 2,
               "uploaded_at": "2026-12-24T00:00:00+00:00"}
    write_json(cv_dir / "index.json", {"current_id": None, "cvs": {
        "pendingcv001": {**summary, "stored_name": "pendingcv001.pdf", "status": "pending"}}})
    (cv_dir / "pendingcv001.pdf").write_bytes(b"%PDF-1.4 ")
    assert get(token, "?with_pending=1") == {"cv": None, "pending": summary}  # no server file name in it
    assert get(token) == {"cv": None}                                         # the plain reply keeps its shape
    assert get(other, "?with_pending=1") == {"cv": None, "pending": None}
    if then == "confirm":
        assert client.post("/api/profile/cv/pendingcv001/confirm", headers=auth(token)).status_code == 200
        assert get(token, "?with_pending=1") == {"cv": summary, "pending": None}
    else:
        assert client.delete("/api/profile/cv/pendingcv001", headers=auth(token)).status_code == 204
        assert get(token, "?with_pending=1") == {"cv": None, "pending": None}
        assert not (cv_dir / "pendingcv001.pdf").exists()


def test_another_accounts_cv_id_is_a_403_and_their_cv_survives(client):
    alice = issue_token(client, "alice")
    bob = bare_token(client, "bob")
    assert client.post("/api/profile/cv/seededcv0001/confirm", headers=auth(bob)).status_code == 403
    assert client.delete("/api/profile/cv/seededcv0001", headers=auth(bob)).status_code == 403
    assert client.get("/api/profile/cv", headers=auth(alice)).json()["cv"]["id"] == "seededcv0001"


def _cv_index(token, current, **statuses):
    """An index with one CV per name=status, and their files."""
    folder = config.CV_UPLOADS_DIR / profile_of(token) / "cv"
    folder.mkdir(parents=True, exist_ok=True)
    for cv_id in statuses:
        (folder / f"{cv_id}.pdf").write_bytes(b"%PDF-1.4 ")
    write_json(folder / "index.json", {"current_id": current, "replaced": ["gone01"], "cvs": {
        cv_id: {"id": cv_id, "filename": "a.pdf", "size_bytes": 9, "pages": 1, "status": status,
                "uploaded_at": "2026-12-24T00:00:00+00:00", "stored_name": f"{cv_id}.pdf"}
        for cv_id, status in statuses.items()}})
    return folder


def test_deleting_an_older_cv_never_takes_one_that_is_in_use_again(client):
    """Catches a stale page deleting the CV another tab made current, or an upload waiting to be confirmed (DEC-423)."""
    token = bare_token(client, "alice")
    folder = _cv_index(token, "now01", now01="confirmed", old01="confirmed", wait01="pending")
    before = (folder / "index.json").read_bytes()
    for cv_id in ("now01", "wait01"):
        resp = client.delete(f"/api/profile/cv/{cv_id}?older_only=1", headers=auth(token))
        assert resp.status_code == 409 and "was not deleted" in resp.json()["detail"]
    assert (folder / "index.json").read_bytes() == before
    assert client.delete("/api/profile/cv/old01?older_only=1", headers=auth(token)).status_code == 204
    assert sorted(p.name for p in folder.glob("*.pdf")) == ["now01.pdf", "wait01.pdf"]
    assert client.delete("/api/profile/cv/other1?older_only=1", headers=auth(token)).status_code == 403


def test_a_cv_cannot_become_current_while_it_is_being_deleted(client, monkeypatch):
    """Catches a confirm landing between the older-CV check and the delete: the CV in use would go (DEC-423)."""
    from backend.runs import erase

    token, replies = bare_token(client, "alice"), []
    _cv_index(token, None, old01="confirmed")
    confirm = threading.Thread(target=lambda: replies.append(
        client.post("/api/profile/cv/old01/confirm", headers=auth(token)).status_code))

    def while_erasing(owner, cv_id):
        confirm.start()
        confirm.join(timeout=0.5)
        assert replies == []                                             # it waits for the delete
        return 0

    monkeypatch.setattr(erase, "erase_cv", while_erasing)
    assert client.delete("/api/profile/cv/old01?older_only=1", headers=auth(token)).status_code == 204
    confirm.join(timeout=5)
    assert replies == [403]


def test_an_upload_a_newer_one_replaced_is_not_somebody_elses(client):
    """Catches a tab told "Not your CV", and a false refusal in the audit log, for its own replaced upload (DEC-424)."""
    token, other = bare_token(client, "alice"), bare_token(client, "bob")
    _cv_index(token, None, wait01="pending")
    resp = client.post("/api/profile/cv/gone01/confirm", headers=auth(token))
    assert resp.status_code == 409 and "newer upload replaced" in resp.json()["detail"]
    assert client.delete("/api/profile/cv/gone01?pending_only=1", headers=auth(token)).status_code == 204
    assert not [e for e in audit_lines() if e["event"] in ("forbidden", "cv_deleted")]
    assert client.post("/api/profile/cv/gone01/confirm", headers=auth(other)).status_code == 403
    assert client.delete("/api/profile/cv/gone01?pending_only=1", headers=auth(other)).status_code == 403


def test_deleting_your_own_cv_is_a_204_with_no_body(client):
    token = issue_token(client)
    resp = client.delete("/api/profile/cv/seededcv0001", headers=auth(token))
    assert resp.status_code == 204 and resp.content == b""
    assert client.get("/api/profile/cv", headers=auth(token)).json() == {"cv": None}


# --- /api/logs + /api/admin/users ------------------------------------------------
def test_my_logs_show_only_my_entries_and_the_admin_sees_everyone(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    for token in (alice, bob):
        client.post("/api/auth/login", json={"token": token})
    mine = client.get("/api/logs/mine", headers=auth(alice)).json()["entries"]
    assert mine and {e["event"] for e in mine} <= {"login_ok", "request_approved"}
    assert all("profile_id" not in e and "actor" not in e for e in mine)
    everyone = client.get("/api/admin/logs?event=login_ok", headers=auth(ADMIN)).json()["entries"]
    assert {e["profile_id"] for e in everyone} == {profile_of(alice), profile_of(bob)}
    assert client.get("/api/logs/mine?limit=abc", headers=auth(alice)).status_code == 422


def test_admin_vault_access_is_audited_first_and_scoped_to_that_account(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "A"}}, headers=auth(alice))
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "B"}}, headers=auth(bob))
    got = client.get(f"/api/admin/users/{profile_of(alice)}/profile", headers=auth(ADMIN)).json()["entries"]
    assert [e["record"]["name"] for e in got] == ["A"]                    # that one account, not everyone's
    assert client.get(f"/api/admin/users/{profile_of(alice)}/cv", headers=auth(ADMIN)).json()["cv"]["id"] == "seededcv0001"
    access = [e for e in audit_lines() if e["event"] == "admin_data_access"]
    assert [(e["profile_id"], e["fields"]["resource"]) for e in access] == [(profile_of(alice), "profile"),
                                                                           (profile_of(alice), "cv")]
    seen = client.get("/api/logs/mine", headers=auth(alice)).json()["entries"]
    assert {"resource": "cv"} in [e["fields"] for e in seen if e["event"] == "admin_data_access"]   # the user sees it


@pytest.mark.parametrize("profile_id", ["p-00000000", "..%2F..%2Fauth", "p-__admin__"])
def test_an_unknown_account_on_the_admin_route_is_a_404(client, profile_id):
    assert client.get(f"/api/admin/users/{profile_id}/cv", headers=auth(ADMIN)).status_code == 404
    assert [e for e in audit_lines() if e["event"] == "admin_data_access"] == []   # nothing opened, nothing logged


def test_admin_vault_access_is_refused_when_the_audit_cannot_be_written(client, monkeypatch, tmp_path):
    alice = issue_token(client, "alice")
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(logplane, "LOG_DIR", blocker / "logplane")     # every write now fails
    resp = client.get(f"/api/admin/users/{profile_of(alice)}/cv", headers=auth(ADMIN))
    assert resp.status_code == 503 and "seededcv0001" not in resp.text


def test_a_403_on_the_events_route_is_attributed_to_its_caller(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    run_id = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(alice)).json()["run_id"]
    assert client.get(f"/api/runs/{run_id}/events?token={bob}").status_code == 403
    (entry,) = [e for e in audit_lines() if e["event"] == "forbidden"]
    assert entry["profile_id"] == profile_of(bob)


# =============================================================================
# Backend authentication over HTTP (2026-10-13): what every 401 says, which
# door takes which credential, revocation and rotation, the one time a raw
# token is shown, body fields that try to aim a request at someone else, one
# account behind two tokens, scope from the token alone, and where a
# credential may and may not end up.
# =============================================================================
UNAUTHENTICATED = {"detail": "Invalid or missing access token"}


def _drop_token(token):
    """Revoke the token through the store, as the admin console does."""
    store.revoke_token(store.resolve_token(token)["id"], by="test")


def _start(client, token):
    return client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token)).json()["run_id"]


def test_every_401_reads_the_same_so_a_caller_learns_nothing(client):
    live, gone = issue_token(client, "live"), issue_token(client, "gone")
    run_id = _start(client, live)
    _drop_token(gone)
    refused = [client.get("/api/auth/me", headers=h) for h in (
        {}, {"Authorization": "Basic eDp5"}, {"Authorization": "Bearer"}, {"Authorization": "Bearer never-issued"},
        {"Authorization": f"Bearer {gone}"}, {"Authorization": f"Bearer {live}x"})]
    refused += [client.get(f"/api/runs/{rid}/events{q}") for rid in (run_id, "no-such-run")
                for q in ("", "?token=never-issued", f"?token={gone}", "?ticket=never-minted")]   # no run-existence oracle either
    # A dead header or ticket is refused, never passed over for the live ?token= beside it.
    refused.append(client.get(f"/api/runs/{run_id}/events?token={live}", headers=auth(gone)))
    refused.append(client.get(f"/api/runs/{run_id}/events?ticket=never-minted&token={live}"))
    for resp in refused:
        assert (resp.status_code, resp.json()) == (401, UNAUTHENTICATED), resp.request.url
    login = [client.post("/api/auth/login", json={"token": t}) for t in ("never-issued", gone)]
    assert {r.status_code for r in login} == {401} and login[0].json() == login[1].json()


@pytest.mark.parametrize("route", sorted(AUTHED_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
def test_a_query_token_opens_no_route_but_the_event_stream(client, route):
    # A URL token lands in access logs and browser history, so only the route
    # EventSource forces into it takes one (deps.identity_from_query_token).
    method, path = route
    resp = client.request(method, _filled(path), params={"token": ADMIN},
                          **({"json": {}} if method in ("POST", "PUT") else {}))
    assert resp.status_code == 401, (route, resp.status_code)


def test_the_event_stream_takes_the_bearer_header(client):
    """Catches a script having to put its token in the URL, where access logs keep it (DEC-242)."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    run_id = _start(client, alice)
    wait_for_gate(client, run_id, alice)
    registry.abort(registry.get(run_id))
    finish(run_id)                                                       # ended, so the stream closes by itself
    resp = client.get(f"/api/runs/{run_id}/events", headers=auth(alice))
    assert resp.status_code == 200
    types = [json.loads(line[len("data: "):])["type"] for line in resp.text.splitlines() if line.startswith("data: ")]
    assert types == [e["type"] for e in registry.get(run_id)["events"]]
    assert client.get(f"/api/runs/{run_id}/events", headers=auth(bob)).status_code == 403


@pytest.mark.parametrize("header", ["Bearer stale-token", "Basic eDp5", "garbage"])
def test_the_open_routes_ignore_a_stale_authorization_header(client, header):
    # The login screen can still hold a dead token; it must never block a sign-in.
    token = issue_token(client)
    stale = {"Authorization": header}
    assert client.get("/api/health", headers=stale).status_code == 200
    assert client.post("/api/auth/request-access", json={"identifier": "newcomer"}, headers=stale).status_code == 200
    resp = client.post("/api/auth/login", json={"token": token}, headers=stale)
    assert resp.status_code == 200 and resp.json()["profile_id"] == profile_of(token)


def test_revoking_a_token_or_rotating_the_admin_token_bites_on_the_next_request(client, monkeypatch):
    token = issue_token(client, "rev")
    assert client.get("/api/auth/me", headers=auth(token)).status_code == 200
    _drop_token(token)                                                   # no session is cached anywhere
    assert client.get("/api/auth/me", headers=auth(token)).status_code == 401
    assert client.post("/api/auth/login", json={"token": token}).status_code == 401
    monkeypatch.setattr(config, "ADMIN_TOKEN", "rotated-admin-secret")
    assert client.get("/api/auth/requests", headers=auth(ADMIN)).status_code == 401
    assert client.get("/api/auth/me", headers=auth("rotated-admin-secret")).json()["role"] == "admin"


def _auth_store() -> dict:
    """Every row of every table in accounts.db, plus any other file in its folder. tokens.last_used_at
    is left out: signing in moves it on purpose."""
    with db.reading() as conn:
        tables = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        rows = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}
    for row in rows["tokens"]:
        del row["last_used_at"]
    return {**rows, "other files": sorted(p.name for p in config.KB_AUTH_DIR.iterdir()
                                          if not p.name.startswith("accounts.db"))}


def test_login_is_me_and_writes_nothing_but_its_audit_line(client):
    token = issue_token(client)
    before = _auth_store()
    assert len(before["tokens"]) == 1                                    # the comparison below has something to compare
    for raw in (token, ADMIN):
        login = client.post("/api/auth/login", json={"token": raw})
        assert login.status_code == 200 and login.json() == client.get("/api/auth/me", headers=auth(raw)).json()
    assert _auth_store() == before                                       # mints and spends nothing
    for body in ({"token": 123}, {"token": None}, {"token": ["x"]}, {"tok": token}):
        assert client.post("/api/auth/login", json=body).status_code == 422, body
    assert client.post("/api/auth/login", json={"token": ""}).status_code == 401
    logins = [(e["event"], e["profile_id"]) for e in audit_lines() if e["event"].startswith("login")]
    assert logins == [("login_ok", profile_of(token)), ("login_ok", store.ADMIN_PROFILE_ID), ("login_failed", None)]


def test_an_approval_shows_the_raw_token_once_and_nowhere_after(client):
    req = client.post("/api/auth/request-access", json={"identifier": "gil"}).json()
    raw = client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN)).json()["token"]
    later = [
        client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN)),   # the retried click
        client.get("/api/auth/requests", headers=auth(ADMIN)),
        client.get("/api/auth/me", headers=auth(raw)),
        client.post("/api/auth/login", json={"token": raw}),
        client.post("/api/auth/request-more", json={}, headers=auth(raw)),
        client.get("/api/admin/logs", headers=auth(ADMIN)),
        client.get("/api/logs/mine", headers=auth(raw)),
    ]
    assert later[0].status_code == 409
    for resp in later:
        assert raw not in resp.text, resp.request.url
    approved = client.post(f"/api/auth/requests/{later[4].json()['id']}/approve", headers=auth(ADMIN)).json()
    assert "token" not in approved and raw not in json.dumps(approved)  # a top-up mints nothing to show


def test_body_fields_cannot_aim_a_signup_at_another_account(client):
    victim = issue_token(client, "victim")
    smuggled = {"identifier": "mallory", "kind": "topup", "token_id": store.resolve_token(victim)["id"],
                "status": "approved", "role": "admin", "runs_remaining": 999, "id": "fixed001",
                "profile_id": profile_of(victim)}
    req = client.post("/api/auth/request-access", json=smuggled).json()
    assert (req["kind"], req["token_id"], req["status"]) == ("signup", None, "pending") and req["id"] != "fixed001"
    raw = client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN)).json()["token"]
    me = client.get("/api/auth/me", headers=auth(raw)).json()
    assert (me["role"], me["runs_remaining"]) == ("user", config.DEFAULT_RUN_ALLOWANCE)
    assert me["profile_id"] not in (profile_of(victim), store.ADMIN_PROFILE_ID)
    assert runs_left(client, victim) == config.DEFAULT_RUN_ALLOWANCE      # the victim's account never moved


def test_body_fields_cannot_aim_a_topup_at_another_account(client):
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    smuggled = {"note": "", "token_id": store.resolve_token(bob)["id"], "identifier": "bob", "kind": "signup"}
    req = client.post("/api/auth/request-more", json=smuggled, headers=auth(alice)).json()
    assert (req["kind"], req["identifier"], req["token_id"]) == ("topup", "alice", store.resolve_token(alice)["id"])
    client.post(f"/api/auth/requests/{req['id']}/approve", headers=auth(ADMIN))
    assert (runs_left(client, alice), runs_left(client, bob)) == \
        (2 * config.DEFAULT_RUN_ALLOWANCE, config.DEFAULT_RUN_ALLOWANCE)


def test_one_account_is_one_vault_whichever_of_its_tokens_is_used(client):
    # The account is profile_id; a re-issued token is a new credential on the
    # same account (backend §1). The run allowance stays on the credential.
    first = issue_token(client, "ava")
    record = store.resolve_token(first)
    second = "SECOND-CREDENTIAL-FOR-AVA"
    # Written as a row: the store itself keeps one live token per account.
    with db.transaction() as conn:
        store._insert_token(conn, {**record, "id": "t-5ec0d001", "token": second, "runs_remaining": 1,
                                   "request_id": "reissue"}, 1)
    me = client.get("/api/auth/me", headers=auth(second)).json()
    assert (me["profile_id"], me["token_id"]) == (record["profile_id"], "t-5ec0d001")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(first))
    assert [e["record"]["name"] for e in client.get("/api/profile/entries", headers=auth(second)).json()["entries"]] == ["Go"]
    assert client.get("/api/profile/cv", headers=auth(second)).json()["cv"]["id"] == "seededcv0001"
    run_id = _start(client, second)
    wait_for_gate(client, run_id, second)
    registry.abort(registry.get(run_id))
    finish(run_id)
    assert run_id in [r["id"] for r in client.get("/api/runs", headers=auth(first)).json()["runs"]]
    assert client.get(f"/api/runs/{run_id}/log", headers=auth(first)).json()["token_id"] == "t-5ec0d001"   # the trail
    assert (runs_left(client, first), runs_left(client, second)) == (config.DEFAULT_RUN_ALLOWANCE, 1)


def test_scope_comes_from_the_token_never_from_the_query(client):
    alice, bob = issue_token(client, "alice"), bare_token(client, "bob")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "alice-only"}}, headers=auth(alice))
    registry.save_log({"id": "r-alice", "job_description": "alice-jd", "mode": "offline",
                       "started": "2026-10-13T01:00:00+00:00", "owner": profile_of(alice),
                       "token_id": "t", "cv": None, "sample_cv": False, "events": []})
    for token in (alice, bob):
        client.post("/api/auth/login", json={"token": token})
    widen = {"profile_id": profile_of(alice), "owner": profile_of(alice), "role": "admin"}
    for path in ("/api/logs/mine", "/api/profile/entries", "/api/profile/cv", "/api/runs"):
        plain = client.get(path, headers=auth(bob))
        assert client.get(path, params=widen, headers=auth(bob)).json() == plain.json(), path
        assert not {"alice-only", "alice-jd", "seededcv0001"} & set(re.findall(r"[\w-]+", plain.text)), path


def test_no_credential_appears_in_any_response_or_any_file(client, tmp_path):
    """Catches a raw token stored or logged anywhere: the auth store keeps only its hash."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    credentials = (alice, bob, ADMIN)
    client.post("/api/auth/login", json={"token": alice})
    client.post("/api/auth/login", json={"token": "a-wrong-guess-" + bob})   # a failed sign-in that contains one
    client.post("/api/auth/request-more", json={"note": "more"}, headers=auth(alice))
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(alice))
    run_id = _start(client, alice)
    wait_for_gate(client, run_id, alice)
    assert client.get(f"/api/runs/{run_id}/events?token={bob}").status_code == 403   # a URL token on a refused call
    registry.abort(registry.get(run_id))
    finish(run_id)
    pid = profile_of(alice)
    responses = [client.get(path, headers=auth(token)) for path, token in (
        ("/api/config", alice), ("/api/auth/me", alice), ("/api/runs", alice), (f"/api/runs/{run_id}/log", alice),
        ("/api/profile/entries", alice), ("/api/profile/cv", alice), ("/api/logs/mine", alice), ("/api/logs/mine", bob),
        ("/api/auth/me", ADMIN), ("/api/auth/requests", ADMIN), ("/api/runs", ADMIN), ("/api/admin/logs", ADMIN),
        (f"/api/admin/users/{pid}/profile", ADMIN), (f"/api/admin/users/{pid}/cv", ADMIN))]
    responses.append(client.get(f"/api/runs/{run_id}/events", params={"token": alice}))
    for resp in responses:
        assert resp.status_code == 200, resp.request.url
        assert not [c for c in credentials if c in resp.text], resp.request.url
    stored = [p for p in tmp_path.rglob("*") if p.is_file()]             # accounts.db and its -wal included
    assert {p.parent.name for p in stored} >= {"auth", "logplane", "runs", "cv"}   # the crawl reached every store
    for path in stored:
        data = path.read_bytes()
        assert not [c for c in credentials if c.encode() in data], path.relative_to(tmp_path)


def test_without_an_admin_token_the_app_warns_and_no_credential_is_admin(monkeypatch, caplog):
    from backend.app import app

    monkeypatch.setattr(config, "ADMIN_TOKEN", "")
    with caplog.at_level(logging.WARNING, logger="backend"), TestClient(app) as c:
        assert any("No admin account and ADMIN_TOKEN is empty" in r.getMessage() for r in caplog.records)
        assert c.post("/api/auth/request-access", json={"identifier": "early"}).status_code == 200   # still open
        for header in ("Bearer", "Bearer   ", 'Bearer ""', "Bearer admin-secret", "Bearer None"):
            assert c.get("/api/auth/requests", headers={"Authorization": header}).status_code == 401, header
        for raw in ("", "admin-secret", "None"):
            assert c.post("/api/auth/login", json={"token": raw}).status_code == 401, raw


def test_the_admin_cannot_queue_a_topup_it_can_never_be_granted(client):
    resp = client.post("/api/auth/request-more", json={}, headers=auth(ADMIN))
    assert resp.status_code == 400
    assert client.get("/api/auth/requests", headers=auth(ADMIN)).json()["requests"] == []


def test_a_rejected_topup_shows_in_that_accounts_own_log(client):
    token = issue_token(client, "tess")
    req = client.post("/api/auth/request-more", json={}, headers=auth(token)).json()
    assert client.post(f"/api/auth/requests/{req['id']}/reject", headers=auth(ADMIN)).status_code == 200
    events = [e["event"] for e in client.get("/api/logs/mine", headers=auth(token)).json()["entries"]]
    assert "request_more" in events and "request_rejected" in events


def test_a_legacy_token_under_a_name_the_new_rule_refuses_can_still_sign_in():
    from backend.app import app

    write_json(config.KB_AUTH_DIR / "tokens.json", [
        {"id": "t-1e9ac701", "token": "LEGACY-ROOT-TOKEN", "identifier": "root", "role": "user",
         "runs_remaining": 2, "created": "2026-09-01T00:00:00+00:00", "request_id": "r-old"}])
    with TestClient(app, raise_server_exceptions=False) as c:
        login = c.post("/api/auth/login", json={"token": "LEGACY-ROOT-TOKEN"})
        me = c.get("/api/auth/me", headers=auth("LEGACY-ROOT-TOKEN"))
    assert (login.status_code, me.status_code) == (200, 200)
    assert re.fullmatch(r"p-[0-9a-f]{8}", me.json()["profile_id"])


# =============================================================================
# Third pass (2026-10-14, Instruction-test.md §5.13, §5.17)
# =============================================================================
# - POST /api/runs/{run_id}/resume had no test. StubGraph now keeps per-thread
#   checkpoints and answers get_state, as a real graph on SQLite does, so a run can be
#   picked up on a NEW graph after its worker is gone, and a finished run is closed
#   (close_run) instead of failing silently on a missing get_state.
# - The stub is held to the worker's real calls and to the real gate's payload.
# - The frontend's calls are read as text and held to the backend's route table (no npm).
import ast
import inspect

_REPO = Path(__file__).resolve().parent.parent


def _start_run(client, token, jd="jd"):
    resp = client.post("/api/runs", json={"job_description": jd, "pace_seconds": 0}, headers=auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()["run_id"]


def _parked_then_lost(client, token):
    """A run parked at gate 2 whose process is gone: its log ends on the open gate, its checkpoint stays, and
    nothing in memory knows it. The worker is retired by an abort, so the run_stopped that adds is taken out
    again: a log that ends on it is an ended run, which resume refuses."""
    run_id = _start_run(client, token)
    wait_for_gate(client, run_id, token, n=1)
    answer(client, run_id, token)
    wait_for_gate(client, run_id, token, n=2)
    registry.abort(registry.get(run_id))
    run = finish(run_id)
    assert run["events"].pop()["type"] == "run_stopped"
    assert run["events"][-1]["type"] == "gate_wait", _tail(run)
    registry.save_log(run)
    registry._runs.pop(run_id)
    registry._active.pop(run["owner"], None)
    return run_id


def _resume(client, run_id, token):
    return client.post(f"/api/runs/{run_id}/resume", headers=auth(token))


def test_a_run_whose_worker_died_resumes_at_its_gate_and_finishes(client):
    """Catches a resume that restarts the run, spends a run again, or loses the gate it was parked on."""
    token = issue_token(client)
    run_id = _parked_then_lost(client, token)
    left = runs_left(client, token)
    resp = _resume(client, run_id, token)
    assert resp.status_code == 200 and resp.json() == {"run_id": run_id}
    assert runs_left(client, token) == left                                  # never charged twice
    assert wait_for_gate(client, run_id, token, n=2)["gate"] == "gate2_evidence"
    answer(client, run_id, token)
    for n in (3, 4):
        wait_for_gate(client, run_id, token, n=n)
        answer(client, run_id, token)
    events = finish(run_id)["events"]
    assert [e["type"] for e in events].count("run_started") == 1
    assert [e.get("node") for e in events if e["type"] == "node_done"].count("jd_analysis") == 1
    resumed = BUILT[-1]
    assert resumed.first_input is None and resumed.answers[0]["decision"] == "approve"   # picked up, not restarted
    done = [e for e in events if e["type"] == "run_done"][-1]
    assert done["final"]["review"]["approved"] is True
    assert (config.OUTPUTS_DIR / done["final"]["export"]["md"]).is_file()
    assert any(line.get("event") == "run_resumed" and line.get("run_id") == run_id for line in audit_lines())


def test_resume_refuses_an_unknown_run_and_someone_elses(client):
    """Catches a resume that drives another account's run, or reveals whether a run exists."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    run_id = _parked_then_lost(client, alice)
    assert _resume(client, "nope0001", alice).status_code == 404
    assert _resume(client, run_id, bob).status_code == 403
    assert registry.get(run_id) is None                                      # nothing restarted


def test_resume_refuses_a_run_its_worker_is_still_driving(client):
    """Catches two workers on one run: both would answer the same gate."""
    token = issue_token(client)
    run_id = _start_run(client, token)
    wait_for_gate(client, run_id, token, n=1)
    resp = _resume(client, run_id, token)
    assert resp.status_code == 409 and resp.json()["detail"] == "A worker is already driving this run"


def test_resume_refuses_a_finished_run(client):
    """Catches a finished run being reopened (and its CV re-exported) by a stray resume."""
    token = issue_token(client)
    run_id = _start_run(client, token)
    for n in range(1, 5):
        wait_for_gate(client, run_id, token, n=n)
        answer(client, run_id, token)
    finish(run_id)
    resp = _resume(client, run_id, token)
    assert resp.status_code == 409 and resp.json()["detail"] == "This run has already ended"


def test_resume_refuses_while_another_run_of_the_owner_is_active(client):
    """Catches a resume clobbering the owner's one active slot (the start/resume race the lock prevents)."""
    token = issue_token(client)
    lost = _parked_then_lost(client, token)
    other = _start_run(client, token, jd="second")
    wait_for_gate(client, other, token, n=1)
    resp = _resume(client, lost, token)
    assert resp.status_code == 409 and resp.json()["detail"] == "Another run is already active for this owner"
    assert registry.get(other)["done"] is False


def test_resume_refuses_a_log_from_before_ownership(client):
    """Catches a legacy run resumed into a slot no account owns."""
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    write_json(config.RUNS_DIR / "old98.json", {"id": "old98", "started": "2026-01-01T00:00:00+00:00",
                                                "mode": "offline", "job_description": "legacy", "events": []})
    resp = _resume(client, "old98", ADMIN)
    assert resp.status_code == 409 and "predates ownership" in resp.json()["detail"]


def test_a_finished_run_is_closed_and_its_cv_saved_under_its_owner(client):
    """Catches the run close failing silently (it did, while the stub had no get_state)."""
    token = issue_token(client)
    run_id = _start_run(client, token)
    for n in range(1, 5):
        wait_for_gate(client, run_id, token, n=n)
        answer(client, run_id, token)
    done = [e for e in finish(run_id)["events"] if e["type"] == "run_done"][-1]
    assert "final_error" not in done
    assert done["final"]["export"]["md"]
    resp = client.get(f"/api/runs/{run_id}/document?fmt=md", headers=auth(token))   # served to its owner
    assert resp.status_code == 200 and "THE CV BODY" in resp.text


# --- the stub is held to the real graph -------------------------------------------------
def _graph_calls_in_worker() -> set[str]:
    tree = ast.parse((_REPO / "backend" / "runs" / "worker.py").read_text(encoding="utf-8"))
    return {n.func.attr for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "graph"}


def test_the_stub_answers_every_call_the_worker_makes_on_the_real_graph():
    """Catches the worker starting to use a graph method the stub lacks (tests would then pass on an except path)."""
    from langgraph.pregel import Pregel

    calls = _graph_calls_in_worker()
    assert {"stream", "get_state"} <= calls
    for name in calls:
        assert callable(getattr(StubGraph, name, None)), name
        assert callable(getattr(Pregel, name, None)), name
    assert {"config", "stream_mode"} <= set(inspect.signature(Pregel.stream).parameters)
    build = next(n for n in ast.parse((_REPO / "agents" / "supervisor.py").read_text(encoding="utf-8")).body
                 if isinstance(n, ast.FunctionDef) and n.name == "build_graph")
    assert "checkpointer" in [a.arg for a in build.args.args]               # worker calls BUILD_GRAPH(checkpointer=...)


def test_the_stub_pauses_with_exactly_the_payload_the_real_gate_sends(monkeypatch):
    """Catches a stub payload missing a key the real gate sends (gate 4's diff), or one it never sends."""
    from state.state import GraphState
    from utils import human_gate as gate_mod

    sent = {}

    def capture(payload):
        sent[payload["gate"]] = set(payload)
        return {"decision": "approve"}

    monkeypatch.setattr(gate_mod, "log_state_snapshot", lambda state, label: "(not written)")
    monkeypatch.setattr(gate_mod, "interrupt", capture)
    for gate in worker.GATES:
        gate_mod.human_gate(GraphState(), gate)
    stub = {payload["gate"]: set(payload) for _, payload in StubGraph.SEGMENTS if payload}
    assert stub == sent


# --- the frontend's calls, read as text ---------------------------------------------------
_JS_CALL = re.compile(r"\b(get|post|put|del|upload|useFetch|downloadFromApi|download)\(\s*([`\"])(/[^`\"]*)\2")
_JS_METHOD = {"get": "GET", "useFetch": "GET", "downloadFromApi": "GET", "download": "GET",
              "post": "POST", "upload": "POST", "put": "PUT", "del": "DELETE"}


def _frontend_calls() -> set[tuple[str, str, str]]:
    calls = set()
    for path in sorted((_REPO / "frontend" / "src").rglob("*.js*")):
        text = path.read_text(encoding="utf-8")
        for verb, _, url in _JS_CALL.findall(text):
            calls.add((_JS_METHOD[verb], url, path.name))
        for url in re.findall(r"new EventSource\(`/api(/[^`]*)`", text):
            calls.add(("GET", url, path.name))
    return calls


def _segments(url: str) -> list[str]:
    url = url.split("?")[0]
    parts = url.strip("/").split("/")
    return [p if p.startswith("${") else re.sub(r"\$\{[^}]*\}$", "", p) for p in parts]   # "events${query}"


def _served_by(method: str, url: str, routes: set[tuple[str, str]]) -> bool:
    mine = _segments(url)
    for m, path in routes:
        theirs = path[len("/api"):].strip("/").split("/")
        if m == method and len(theirs) == len(mine) and all(
                a.startswith("${") or b.startswith("{") or a == b for a, b in zip(mine, theirs)):
            return True
    return False


def test_every_call_the_frontend_makes_has_a_backend_route_with_that_method():
    """Catches a renamed or removed route the UI still calls (a 404/405 found only by clicking)."""
    from backend.app import app

    routes = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops}
    calls = _frontend_calls()
    assert len(calls) >= 20                                                    # the regex really found them
    missing = sorted((m, u, f) for m, u, f in calls if not _served_by(m, u, routes))
    assert missing == []


def test_every_agent_the_bridge_relays_has_a_title_in_the_ui():
    """Catches a node shown by its raw name (the cv_link gap of #41) or a title for a node that no longer exists."""
    src = (_REPO / "frontend" / "src" / "components" / "AgentGraph.jsx").read_text(encoding="utf-8")
    block = re.search(r"export const AGENT_TITLES = \{(.*?)\n\};", src, re.S).group(1)
    titled = set(re.findall(r"^\s*(\w+):", block, re.M))
    assert titled == set(worker.AGENTS)


# =============================================================================
# Parts 1 to 4 (2026-12-23): live runs for admins only (DEC-355), free demo runs
# (DEC-299), an admin's reads of other accounts recorded before they are sent
# (DEC-400), and a deleted CV's text erased from its finished runs (DEC-401).
# Most P4 cases use hand-made saved logs; the stub graph runs only where the
# worker's own trail or threads are the point.
# =============================================================================
import contextvars
from datetime import datetime, timedelta, timezone

from langgraph.checkpoint.base import empty_checkpoint

from backend.routes import cv as cv_routes
from backend.runs import erase
from utils.checkpointer import make_checkpointer

_P14_LINE = "Cut Zanzibar ledger drift by 37 percent"      # stands for a line of the CV
_P14_KEY = "ab12cd34ef56ab12"                              # a planner cache key
_P14_CV = "seededcv0001"                                   # the CV seed_cv() gives every account
_P14_T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _p14_ev(type_, seconds=0, **fields):
    return {"type": type_, "ts": (_P14_T0 + timedelta(seconds=seconds)).isoformat(), **fields}


def _p14_ended(text=_P14_LINE):
    """The trail of a run that finished, with CV text in it."""
    return [_p14_ev("run_started", 0), _p14_ev("node_start", 10, node="document"),
            _p14_ev("node_done", 20, node="document", stub=False,
                    artifact={"stage": "critic", "document": {"kind": "cv", "content": text}}),
            _p14_ev("run_done", 30, final=None)]


def _p14_save(run_id, owner, events, cv_id=_P14_CV):
    """A saved run log that no worker in this process holds."""
    registry.save_log({"id": run_id, "job_description": "jd", "mode": "offline", "started": _P14_T0.isoformat(),
                       "owner": owner, "token_id": "t", "cv": {"id": cv_id, "filename": "cv.pdf"},
                       "sample_cv": False, "events": list(events)})
    return run_id


def _p14_plan(key, text=_P14_LINE):
    config.PLAN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = config.PLAN_CACHE_DIR / f"{key}.json"
    path.write_text(json.dumps({"reason": text}), encoding="utf-8")
    return path


def _p14_snapshot(run_id, owner, with_profile=True):
    """A gate 4 snapshot as state_utils.log_state_snapshot names it, with the CV text and the plan key."""
    state = {"run_id": run_id, "cv_path": str(config.CV_UPLOADS_DIR / owner / "cv" / f"{_P14_CV}.pdf"),
             "document_plan_key": _P14_KEY, "document": {"content": _P14_LINE}}
    if with_profile:
        state["profile_id"] = owner
    path = config.BASE_DIR / "logs" / run_id / "20261201T090000.000000Z-0001_gate4_document.json"
    write_json(path, state)
    return path


def _p14_index(owner, cvs, current):
    """This account's CV index and files: {cv id: uploaded_at}, all confirmed."""
    folder = config.CV_UPLOADS_DIR / owner / "cv"
    folder.mkdir(parents=True, exist_ok=True)
    for cv_id in cvs:
        (folder / f"{cv_id}.pdf").write_bytes(b"%PDF-1.4 for tests")
    write_json(folder / "index.json", {"current_id": current, "cvs": {cv_id: {
        "id": cv_id, "filename": "cv.pdf", "size_bytes": 18, "pages": 1, "uploaded_at": at,
        "stored_name": f"{cv_id}.pdf", "status": "confirmed"} for cv_id, at in cvs.items()}})


def _p14_tree(*tops):
    """Every file under these folders of the test's root, with its bytes."""
    return {str(p.relative_to(config.BASE_DIR)): p.read_bytes()
            for top in tops for p in (config.BASE_DIR / top).rglob("*") if p.is_file()}


_P14_KEPT = ("runs", "logs", "plan_cache", "uploads")      # everything a CV delete may touch


def _p14_delete(client, token, cv_id=_P14_CV, query=""):
    return client.delete(f"/api/profile/cv/{cv_id}{query}", headers=auth(token))


def _p14_current(client, token):
    cv = client.get("/api/profile/cv", headers=auth(token)).json()["cv"]
    return cv and cv["id"]


def _p14_log(run_id):
    return json.loads((config.RUNS_DIR / f"{run_id}.json").read_text(encoding="utf-8"))


def _p14_audit(event):
    return [e for e in audit_lines() if e["event"] == event]


def _p14_run_events():
    """The names in the log plane's `run` file (audit_lines reads only `audit`)."""
    path = logplane.LOG_DIR / "run.jsonl"
    return [json.loads(line)["event"] for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _p14_cv_text_in_the_run(monkeypatch):
    """Make the stub's nodes and gate 4 carry CV text where the real ones do."""
    segments = [(list(nodes), payload) for nodes, payload in StubGraph.SEGMENTS]
    segments[2][0][-1] = ("cv_link", {"line_links": [{"text": _P14_LINE, "status": "matched"}], "stage": "document"})
    segments[3] = ([("document", {"document": {"kind": "cv", "content": _P14_LINE},
                                  "document_plan_key": _P14_KEY, "stage": "critic"}),
                    ("critic", {"critique": {"verdict": "pass", "notes": _P14_LINE}, "stage": "verifier"}),
                    ("verifier", {"verifier_report": {"status": "pass", "quote": _P14_LINE}, "stage": "evaluation"})],
                   {**segments[3][1], "changes": [{"before": _P14_LINE}], "standing_verdict": {"reason": _P14_LINE}})
    monkeypatch.setattr(StubGraph, "SEGMENTS", segments)


def test_the_run_log_masks_contact_details_in_the_lines_matched_to_the_cv(client, monkeypatch):
    """Catches a phone or email in a CV line reaching the run log and the page through `line_links` (#149, DEC-428)."""
    links = [{"node_id": "n1", "text": "Built dashboards for sales", "status": "matched"},
             {"node_id": "n2", "text": "Jane | jane.doe@example.com | +1 919 555 0123", "status": "unmatched"}]
    segments = [(list(nodes), payload) for nodes, payload in StubGraph.SEGMENTS]
    segments[2][0][-1] = ("cv_link", {"line_links": links, "stage": "document"})
    monkeypatch.setattr(StubGraph, "SEGMENTS", segments)
    alice = issue_token(client)
    run_id = _start_run(client, alice)
    for n in (1, 2):
        wait_for_gate(client, run_id, alice, n=n)
        answer(client, run_id, alice)
    wait_for_gate(client, run_id, alice, n=3)
    (event,) = [e for e in registry.get(run_id)["events"] if e["type"] == "node_done" and e["node"] == "cv_link"]
    assert "jane.doe" not in json.dumps(event) and "555" not in json.dumps(event)
    shown = event["artifact"]["line_links"]
    assert shown[0] == links[0]                                          # an ordinary line is unchanged
    assert [(l["node_id"], l["status"]) for l in shown] == [("n1", "matched"), ("n2", "unmatched")]
    assert (event["match_counts"]["matched"], event["match_counts"]["unmatched"]) == (1, 1)


def _p14_finished_run(client, token, feedback=""):
    """A run driven through all four reviews; `feedback` is typed at the last one."""
    run_id = _start_run(client, token)
    for n in range(1, 5):
        wait_for_gate(client, run_id, token, n=n)
        answer(client, run_id, token, feedback=feedback if n == 4 else "")
    finish(run_id)
    return run_id


# --- P1 and P2: who may start what, and what it costs ---------------------------
def test_p1_an_admin_starts_a_live_run(client, tmp_path, monkeypatch):
    """Catches the live check refusing admins too, or the run started in another mode (DEC-355)."""
    for key in config.PROVIDER_KEY.values():
        monkeypatch.setattr(config, key, "a-key")
    sample = tmp_path / "sample_cv.pdf"
    sample.write_bytes(b"%PDF-1.4 stand-in")
    monkeypatch.setattr(config, "CV_DEFAULT_PATH", sample)
    started = []

    def fake_start(job_description, mode, pace, identity, **kw):          # no worker, so no model is called
        started.append((mode, identity["role"], kw["cv_path"]))
        return {"id": "live0001"}

    monkeypatch.setattr(registry, "start", fake_start)
    resp = client.post("/api/runs", json={"job_description": "jd", "mode": "live"}, headers=auth(ADMIN))
    assert resp.status_code == 200 and resp.json() == {"run_id": "live0001", "cv": None, "sample": True}
    assert started == [("live", "admin", str(sample))]


def test_p2_a_user_with_no_runs_left_still_starts_a_demo_run(client):
    """Catches the allowance being checked, or a spend logged, for a free run (DEC-299)."""
    token = issue_token(client)
    for _ in range(2):
        assert store.consume_run(store.resolve_token(token)["id"])
    assert runs_left(client, token) == 0
    run_id = _start_run(client, token)
    wait_for_gate(client, run_id, token)
    assert runs_left(client, token) == 0
    names = _p14_run_events()
    assert "run_started" in names and "allowance_spent" not in names      # the file was written, without a spend


def _demo_start(client, token, request_id=None):
    body = {"job_description": "jd", "pace_seconds": 0, **({"client_request_id": request_id} if request_id else {})}
    return client.post("/api/runs", json=body, headers=auth(token))


def test_demo_starts_past_the_hourly_limit_wait_and_harm_nothing(client, monkeypatch):
    """Catches no limit, one shared by all accounts, or a refusal that ends the open run or refuses a resend (DEC-409)."""
    monkeypatch.setattr(demo_limit, "STARTS_PER_HOUR", 2)
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    assert _demo_start(client, alice).status_code == 200
    second = _demo_start(client, alice, "start-0002").json()["run_id"]
    wait_for_gate(client, second, alice)
    refused = _demo_start(client, alice, "start-0003")
    body = refused.json()
    assert refused.status_code == 429 and body["detail"] == runs_routes.DEMO_LIMIT
    assert set(body) == {"detail", "retry_after"} and 3500 < body["retry_after"] <= 3601
    assert refused.headers["retry-after"] == str(body["retry_after"])
    assert registry.get(second)["done"] is False and registry.get(second)["aborted"] is False
    assert _demo_start(client, alice, "start-0002").json()["run_id"] == second   # a resend of a start that worked
    assert _demo_start(client, bob).status_code == 200
    assert runs_left(client, alice) == 2                                     # refused, and nothing spent


def test_a_failed_demo_start_does_not_count_toward_the_limit(client, monkeypatch):
    monkeypatch.setattr(demo_limit, "STARTS_PER_HOUR", 1)
    token = issue_token(client)
    with monkeypatch.context() as broken:
        broken.setattr(registry, "start", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no worker")))
        with pytest.raises(RuntimeError):
            _demo_start(client, token)
    assert [_demo_start(client, token).status_code for _ in range(2)] == [200, 429]


def test_the_demo_limit_covers_admins_and_leaves_live_starts_alone(client, tmp_path, monkeypatch):
    """Catches an admin with no demo limit (T37), or a live start counted or refused by it (DEC-409)."""
    for key in config.PROVIDER_KEY.values():
        monkeypatch.setattr(config, key, "a-key")
    sample = tmp_path / "sample_cv.pdf"
    sample.write_bytes(b"%PDF-1.4 stand-in")
    monkeypatch.setattr(config, "CV_DEFAULT_PATH", sample)
    monkeypatch.setattr(demo_limit, "STARTS_PER_HOUR", 1)
    monkeypatch.setattr(registry, "start", lambda *a, **kw: {"id": "fake0001"})    # no worker, so no model is called

    def start(mode):
        return client.post("/api/runs", json={"job_description": "jd", "mode": mode}, headers=auth(ADMIN)).status_code

    assert [start(m) for m in ("live", "live", "offline", "offline", "live")] == [200, 200, 200, 429, 200]


def test_p2_parallel_demo_starts_leave_one_active_run(client):
    """Catches starts of one account overlapping: a run nobody superseded would sit at its gate for ever."""
    token = issue_token(client)
    for _ in range(2):
        store.consume_run(store.resolve_token(token)["id"])
    barrier, replies = threading.Barrier(4, timeout=10), []

    def start():
        barrier.wait()
        replies.append(client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token)))

    threads = [threading.Thread(target=start, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert [r.status_code for r in replies] == [200] * 4
    ids = {r.json()["run_id"] for r in replies}
    assert len(ids) == 4 and runs_left(client, token) == 0
    active = registry._active[profile_of(token)]["id"]
    for run_id in ids - {active}:
        assert finish(run_id)["events"][-1]["type"] == "run_stopped"
    wait_for_gate(client, active, token)
    assert [r["id"] for r in registry._runs.values() if not r["done"]] == [active]


@pytest.mark.parametrize("mode, fake", [("live", False), ("offline", True), (None, True), ("Live", True)])
def test_p1_only_exactly_live_drives_real_models(monkeypatch, mode, fake):
    """Catches a resumed log with a missing or damaged mode calling paid models (DEC-355)."""
    monkeypatch.setattr(config, "USE_FAKE_LLM", False)
    run, seen = {"id": "drive001", "owner": "p-x", "mode": mode, "pace": 0, "events": []}, []
    # In a copied context: _drive sets context variables this thread must not keep.
    contextvars.copy_context().run(worker._drive, run, None, lambda graph, cfg: seen.append(config.fake_llm_active()))
    assert seen == [fake] and run["events"] == [] and run["done"] is True


# --- P3: an admin's read of another account is on record first -------------------
def test_p3_each_admin_open_of_a_users_run_log_is_one_line_the_user_sees(client):
    """Catches an open with no line, one line for many opens, or the user being told which admin (DEC-400)."""
    alice = issue_token(client, "alice")
    _p14_save("r-alice", profile_of(alice), _p14_ended())
    for _ in range(2):
        assert client.get("/api/runs/r-alice/log", headers=auth(ADMIN)).status_code == 200
    lines = _p14_audit("admin_data_access")
    assert [(e["actor"], e["profile_id"], e["run_id"], e["fields"]) for e in lines] == \
        [("admin:@token", profile_of(alice), "r-alice", {"resource": "run"})] * 2
    seen = [e for e in client.get("/api/logs/mine", headers=auth(alice)).json()["entries"]
            if e["event"] == "admin_data_access"]
    assert [(e["run_id"], e["fields"]) for e in seen] == [("r-alice", {"resource": "run"})] * 2
    assert all("actor" not in e for e in seen) and "admin:@token" not in json.dumps(seen)


def test_p3_opening_your_own_run_writes_no_line(client):
    """Catches a line for every ordinary read, which would bury the ones that matter."""
    alice = issue_token(client, "alice")
    _p14_save("r-alice", profile_of(alice), _p14_ended())
    _p14_save("r-admin", store.ADMIN_PROFILE_ID, _p14_ended())
    assert client.get("/api/runs/r-alice/log", headers=auth(alice)).status_code == 200
    assert client.get("/api/runs/r-admin/log", headers=auth(ADMIN)).status_code == 200
    assert _p14_audit("admin_data_access") == []


def test_p3_a_run_log_from_before_ownership_is_recorded_with_no_account(client):
    """Catches an ownerless run opened with no trail: `None` is not the admin's own."""
    write_json(config.RUNS_DIR / "old97.json", {"id": "old97", "started": "2026-01-01T00:00:00+00:00",
                                                "mode": "offline", "job_description": "legacy", "events": []})
    assert client.get("/api/runs/old97/log", headers=auth(ADMIN)).status_code == 200
    (line,) = _p14_audit("admin_data_access")
    assert (line["profile_id"], line["run_id"], line["fields"]) == (None, "old97", {"resource": "run"})


def test_p3_a_stream_is_recorded_once_per_ticket_or_header(client):
    """Catches a browser's stream counted twice, or a script's (by header) not at all (DEC-400)."""
    alice = issue_token(client, "alice")
    run_id = _start_run(client, alice)
    wait_for_gate(client, run_id, alice)
    registry.abort(registry.get(run_id))
    finish(run_id)                                                       # ended, so the stream closes by itself
    assert client.post(f"/api/runs/{run_id}/stream-ticket", headers=auth(alice)).status_code == 200
    assert _p14_audit("admin_data_access") == []                         # the owner's own ticket
    ticket = client.post(f"/api/runs/{run_id}/stream-ticket", headers=auth(ADMIN)).json()["ticket"]
    assert len(_p14_audit("admin_data_access")) == 1
    opened = client.get(f"/api/runs/{run_id}/events", params={"ticket": ticket})
    assert opened.status_code == 200 and "run_stopped" in opened.text
    assert len(_p14_audit("admin_data_access")) == 1                     # recorded when it was minted
    assert client.get(f"/api/runs/{run_id}/events", headers=auth(ADMIN)).status_code == 200
    lines = _p14_audit("admin_data_access")
    assert [(e["actor"], e["profile_id"], e["run_id"]) for e in lines] == [("admin:@token", profile_of(alice), run_id)] * 2
    assert ticket not in json.dumps(audit_lines())


def test_p3_no_line_no_data_on_every_route_an_admin_reads_users_through(client, tmp_path, monkeypatch):
    """Catches a route that sends the data first, or that locks users out of their own (DEC-400)."""
    alice = issue_token(client, "alice")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "zebra wrangling"}},
                headers=auth(alice))
    run_id = _p14_finished_run(client, alice)
    _p14_save("r-admin", store.ADMIN_PROFILE_ID, _p14_ended())
    monkeypatch.setattr(kb_routes, "KB_DIR", profile_routes.MANUAL_ENTRIES.parent.parent)
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(logplane, "LOG_DIR", blocker / "logplane")       # every write now fails
    calls = [("GET", f"/api/runs/{run_id}/log", {}), ("POST", f"/api/runs/{run_id}/stream-ticket", {}),
             ("GET", f"/api/runs/{run_id}/events", {}), ("GET", f"/api/runs/{run_id}/document", {}),
             ("GET", "/api/profile/entries", {}), ("GET", "/api/kb/profile/manual_entries", {}),
             ("GET", "/api/runs", {}), ("POST", "/api/search", {"json": {"query": "zebra wrangling"}})]
    for method, path, kw in calls:
        refused = client.request(method, path, headers=auth(ADMIN), **kw)
        assert (refused.status_code, refused.json()) == (503, {"detail": admin_reads.NOT_RECORDED}), path
        assert client.request(method, path, headers=auth(alice), **kw).status_code == 200, path
    own = client.get("/api/runs?mine=1", headers=auth(ADMIN))            # nothing of anyone else's: no line needed
    assert own.status_code == 200 and [r["id"] for r in own.json()["runs"]] == ["r-admin"]


def test_p3_the_admin_log_view_is_closed_while_its_line_cannot_be_written(client, monkeypatch):
    """Catches the log plane itself being readable with no trace, filtered or not."""
    alice = issue_token(client, "alice")                                 # her approval is a line about her

    def broken(*a, **kw):
        raise OSError("disk full")

    paths = (f"/api/admin/logs?profile_id={profile_of(alice)}", "/api/admin/logs")
    with monkeypatch.context() as m:
        m.setattr(logplane, "write", broken)
        for path in paths:
            resp = client.get(path, headers=auth(ADMIN))
            assert (resp.status_code, resp.json()) == (503, {"detail": admin_reads.NOT_RECORDED}), path
        assert client.get("/api/logs/mine", headers=auth(alice)).status_code == 200
    for path in paths:
        assert client.get(path, headers=auth(ADMIN)).status_code == 200, path
    # Narrowed to an account: about that account, so it sees it. Not narrowed: about nobody.
    assert [(e["profile_id"], e["fields"]) for e in _p14_audit("admin_data_access")] == \
        [(profile_of(alice), {"resource": "logs"}), (None, {"resource": "logs"})]


def test_p3_entries_are_recorded_per_account_and_again_after_ten_minutes(client, monkeypatch):
    """Catches one line for the whole list, a line per refresh, or a memory that never ends."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    for token in (alice, bob, alice):
        client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(token))
    clock = [5000.0]
    monkeypatch.setattr(admin_reads, "time", SimpleNamespace(monotonic=lambda: clock[0]))   # this module's clock only

    def read():
        assert client.get("/api/profile/entries", headers=auth(ADMIN)).status_code == 200
        return sorted(e["profile_id"] for e in _p14_audit("admin_data_access"))

    each = sorted([profile_of(alice), profile_of(bob)])
    assert read() == each                                                # alice has two entries, one line
    clock[0] += admin_reads.REPEAT_SECONDS - 1
    assert read() == each
    clock[0] += 2
    assert read() == sorted(each * 2)
    assert {e["fields"]["resource"] for e in _p14_audit("admin_data_access")} == {"profile"}


def test_p3_a_line_that_failed_is_not_remembered_as_written(client, tmp_path, monkeypatch):
    """Catches the ten-minute memory stamped before the write: the next read would go unrecorded."""
    alice = issue_token(client, "alice")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(alice))
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(logplane, "LOG_DIR", blocker / "logplane")
        assert client.get("/api/profile/entries", headers=auth(ADMIN)).status_code == 503
    assert _p14_audit("admin_data_access") == []
    assert client.get("/api/profile/entries", headers=auth(ADMIN)).status_code == 200
    assert [e["profile_id"] for e in _p14_audit("admin_data_access")] == [profile_of(alice)]


def test_p3_an_admin_search_records_the_accounts_among_its_hits(client):
    """Catches users' entries read through search with no trail, or a line for a shared record."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    for token in (alice, bob):
        client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "zebra wrangling"}},
                    headers=auth(token))
    backend_vectorstore._store.add("profile", ["project:seed0001"], ["zebra wrangling, a shared record"], [{"type": "project"}])
    hits = client.post("/api/search", json={"query": "zebra wrangling"}, headers=auth(ADMIN)).json()["hits"]
    assert len(hits) == 3 and "project:seed0001" in {h["id"] for h in hits}
    lines = _p14_audit("admin_data_access")
    assert {e["profile_id"] for e in lines} == {profile_of(alice), profile_of(bob)} and len(lines) == 2
    assert [e["fields"] for e in lines] == [{"resource": "search"}] * 2  # never the query


def test_p3_the_run_list_is_recorded_only_when_it_holds_others_runs(client):
    """Catches a line for an admin's own list, `?mine=1` leaking other rows, or a line naming one user of many."""
    alice = issue_token(client, "alice")
    ids = lambda path: [r["id"] for r in client.get(path, headers=auth(ADMIN)).json()["runs"]]   # noqa: E731
    _p14_save("r-admin", store.ADMIN_PROFILE_ID, _p14_ended())
    assert ids("/api/runs") == ["r-admin"] and _p14_audit("admin_data_access") == []
    _p14_save("r-alice", profile_of(alice), _p14_ended())
    assert ids("/api/runs?mine=1") == ["r-admin"] and _p14_audit("admin_data_access") == []
    assert set(ids("/api/runs")) == {"r-admin", "r-alice"}
    (line,) = _p14_audit("admin_data_access")
    assert (line["profile_id"], line["run_id"], line["fields"]) == (None, None, {"resource": "run_list"})


# --- P4: deleting a CV erases its text from the runs that used it -----------------
def test_p4_deleting_a_cv_erases_its_text_and_keeps_the_runs_story(client, monkeypatch):
    """Catches a place the text survives (log, memory, snapshot, checkpoint, planner cache), or history lost with it."""
    _p14_cv_text_in_the_run(monkeypatch)
    token = issue_token(client)
    run_id = _p14_finished_run(client, token, feedback=f"keep: {_P14_LINE}")
    snapshot, plan, other_plan = _p14_snapshot(run_id, profile_of(token)), _p14_plan(_P14_KEY), _p14_plan("f" * 16, "x")
    before, memory = _p14_log(run_id), registry.get(run_id)
    (row,) = client.get("/api/runs", headers=auth(token)).json()["runs"]
    assert json.dumps(before).count(_P14_LINE) >= 7 and _P14_LINE in json.dumps(memory["events"])
    assert run_id in StubGraph.CHECKPOINTS and row["cv_erased_at"] is None and row["saved"] is True

    resp = _p14_delete(client, token)
    assert resp.status_code == 204, resp.text
    after = client.get(f"/api/runs/{run_id}/log", headers=auth(token)).json()
    assert _P14_LINE not in (config.RUNS_DIR / f"{run_id}.json").read_text(encoding="utf-8")
    assert _P14_LINE not in json.dumps(memory["events"]) and memory["gate_answer"] is None
    assert not snapshot.parent.exists() and not plan.exists() and run_id not in StubGraph.CHECKPOINTS
    assert other_plan.exists()                                           # a finished step names its file: no sweep by time
    assert _p14_current(client, token) is None and not Path(SEEDED_CV[token]).exists()

    story = lambda log: [(e["type"], e["ts"], e.get("node"), e.get("gate"), e.get("decision")) for e in log["events"]]   # noqa: E731
    assert story(after) == story(before)
    assert after["events"][-1]["final"] == before["events"][-1]["final"]
    by_node = lambda log, node: next(e for e in log["events"] if e["type"] == "node_done" and e["node"] == node)   # noqa: E731
    for node in ("jd_analysis", "profile", "matching"):                  # not built from the CV
        assert by_node(after, node) == by_node(before, node), node
    assert by_node(after, "cv_link")["match_counts"] == {"matched": 1, "partial": 0, "unmatched": 0}
    assert after["cv_erased_at"] and memory["cv_erased_at"] == after["cv_erased_at"]
    (now,) = client.get("/api/runs", headers=auth(token)).json()["runs"]
    assert now == {**row, "cv_erased_at": after["cv_erased_at"]}         # outcome, review, saved: unchanged


def test_p4_deleting_a_cv_keeps_what_its_runs_taught_the_agents(client):
    """Catches agent memory going with one CV: only deleting the account removes it (owner C28, DEC-420)."""
    token = issue_token(client)
    owner, run_id = profile_of(token), _p14_finished_run(client, token)
    learning_store.append_feedback("document", {"run_id": run_id, "feedback": "shorter lines"}, owner=owner)
    before = learning_store.account_memory(owner)
    assert [r["feedback"] for r in before["document"]["feedback"]] == ["shorter lines"]
    assert _p14_delete(client, token).status_code == 204
    assert _p14_log(run_id)["cv_erased_at"] and learning_store.account_memory(owner) == before


def test_p4_the_saved_tailored_cv_outlives_the_uploaded_one(client, monkeypatch):
    """Catches the erase taking a document the user approved and saved, or breaking that document's own delete."""
    _p14_cv_text_in_the_run(monkeypatch)
    token = issue_token(client)
    run_id = _p14_finished_run(client, token)
    assert _p14_delete(client, token).status_code == 204
    saved = client.get(f"/api/runs/{run_id}/document", headers=auth(token))
    assert saved.status_code == 200 and _P14_LINE in saved.text
    assert client.delete(f"/api/runs/{run_id}/document", headers=auth(token)).status_code == 204
    assert client.get(f"/api/runs/{run_id}/document", headers=auth(token)).status_code == 404
    assert [p for p in config.OUTPUTS_DIR.rglob("*") if p.is_file()] == []


def _p14_checkpoint(saver, run_id, text):
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"document": text}
    where = saver.put({"configurable": {"thread_id": run_id, "checkpoint_ns": ""}}, checkpoint,
                      {"source": "loop", "step": 1}, {})
    saver.put_writes(where, [("document", text)], "task-1")


def test_p4_a_real_checkpoint_database_holds_no_byte_of_the_erased_run(client, monkeypatch):
    """Catches rows only marked free: SQLite keeps their bytes in the file and its log (DEC-401)."""
    def opened():
        saver = make_checkpointer()
        saver.conn.execute("PRAGMA secure_delete=OFF")                   # some builds default to ON and would hide a lost PRAGMA
        return saver

    monkeypatch.setattr(worker, "MAKE_CHECKPOINTER", opened)
    token = issue_token(client)
    owner = profile_of(token)
    _p14_index(owner, {"cvgone000001": _P14_T0.isoformat(), "cvkept000001": _P14_T0.isoformat()}, "cvgone000001")
    _p14_save("r-gone", owner, _p14_ended(), cv_id="cvgone000001")
    _p14_save("r-kept", owner, _p14_ended(), cv_id="cvkept000001")
    gone, kept = f"{_P14_LINE} " * 400, "A line of the other CV " * 400  # several pages each
    database = config.CHECKPOINT_DB
    wal = database.with_name(database.name + "-wal")
    keeper = worker._open_checkpointer()                                 # as a run opens it; stays open, or closing would drop the -wal file
    try:
        _p14_checkpoint(keeper, "r-gone", gone)
        _p14_checkpoint(keeper, "r-kept", kept)
        keeper.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        _p14_checkpoint(keeper, "r-gone", gone)
        raw = _P14_LINE.encode()
        assert raw in database.read_bytes() and raw in wal.read_bytes()  # in both files, so both are tested
        assert _p14_delete(client, token, "cvgone000001").status_code == 204
        assert wal.exists() and raw not in wal.read_bytes()
        assert raw not in database.read_bytes()
    finally:
        keeper.conn.close()
    fresh = make_checkpointer()
    try:
        for table in ("checkpoints", "writes"):
            assert fresh.conn.execute(f"SELECT thread_id, COUNT(*) FROM {table} GROUP BY thread_id").fetchall() == \
                [("r-kept", 1)], table
        state = fresh.get_tuple({"configurable": {"thread_id": "r-kept", "checkpoint_ns": ""}})
        assert state.checkpoint["channel_values"] == {"document": kept}
    finally:
        fresh.conn.close()
    assert _p14_log("r-kept")["events"] == _p14_ended() and "cv_erased_at" not in _p14_log("r-kept")
    assert _p14_log("r-gone")["cv_erased_at"]


def _p14_refused_as_in_use(client, token):
    """The delete is a 409 that changed no file."""
    before = _p14_tree(*_P14_KEPT)
    resp = _p14_delete(client, token)
    assert (resp.status_code, resp.json()) == (409, {"detail": cv_routes.CV_IN_USE})
    assert _p14_tree(*_P14_KEPT) == before and _p14_current(client, token) == _P14_CV
    assert _p14_audit("cv_deleted") == []


@pytest.mark.parametrize("last", [
    _p14_ev("gate_wait", 40, gate="gate1_requirements", node="jd_analysis"),
    _p14_ev("node_start", 40, node="matching"),
], ids=["interrupted", "lost"])
def test_p4_a_cv_of_a_run_no_worker_holds_is_kept_until_the_run_is_stopped(client, last):
    """Catches an interrupted or lost run read as finished, so its trail is erased under a Resume."""
    token = issue_token(client)
    _p14_save("r-old", profile_of(token), [_p14_ev("run_started"), last])
    _p14_save("r-done", profile_of(token), _p14_ended())                 # a finished one beside it is not erased either
    _p14_refused_as_in_use(client, token)
    stopped = client.post("/api/runs/r-old/stop", headers=auth(token))
    assert stopped.json() == {"run_id": "r-old", "status": "stopped"}
    assert _p14_delete(client, token).status_code == 204
    assert _p14_log("r-old")["cv_erased_at"] and _p14_log("r-done")["cv_erased_at"]


def test_p4_a_cv_of_a_run_at_a_review_is_kept_until_the_run_has_ended(client):
    """Catches a CV deleted under a run a worker still holds."""
    token = issue_token(client)
    run_id = _start_run(client, token)
    wait_for_gate(client, run_id, token)
    deadline = time.time() + 5                                           # the review opens just before its log is saved
    while _p14_log(run_id)["events"][-1]["type"] != "gate_wait" and time.time() < deadline:
        time.sleep(0.02)
    _p14_refused_as_in_use(client, token)
    stopping = client.post(f"/api/runs/{run_id}/stop", headers=auth(token))
    assert stopping.json() == {"run_id": run_id, "status": "stopping"}
    assert finish(run_id)["done"] is True
    assert _p14_delete(client, token).status_code == 204


def test_p4_a_cv_of_an_approved_run_not_saved_yet_needs_a_resume_first(client):
    """Catches the erase taking a CV the user approved, in the gap a restart left before it was saved (#145.3)."""
    token = issue_token(client)
    run_id = _p14_finished_run(client, token)
    log = _p14_log(run_id)                                               # as if the process died right after the approval
    last_answer = max(i for i, e in enumerate(log["events"]) if e["type"] == "gate_done")
    registry.save_log({**log, "events": log["events"][:last_answer + 1]})
    registry._runs.pop(run_id)
    registry._active.pop(log["owner"])
    for path in [p for p in config.OUTPUTS_DIR.rglob("*") if p.is_file()]:
        path.unlink()                                                    # ... and before the export
    _p14_refused_as_in_use(client, token)
    assert client.post(f"/api/runs/{run_id}/stop", headers=auth(token)).status_code == 409
    assert _resume(client, run_id, token).status_code == 200
    assert finish(run_id)["events"][-1]["type"] == "run_done"
    assert _p14_delete(client, token).status_code == 204
    assert client.get(f"/api/runs/{run_id}/document", headers=auth(token)).status_code == 200   # saved by the resume


def test_p4_a_cv_of_a_run_still_saving_waits_for_it(client):
    """Catches the delete, or a stop, cutting into a run that is saving its approved CV."""
    token = issue_token(client)
    run = _parked(client, token, None)                                   # no worker: it stays in this moment
    run.update(cv={"id": _P14_CV}, final_accepted=True,
               events=[_p14_ev("gate_done", gate="gate4_document", decision="approve", feedback=_P14_LINE)])
    _p14_refused_as_in_use(client, token)
    assert client.post("/api/runs/parked01/stop", headers=auth(token)).status_code == 409
    assert run["events"][0]["feedback"] == _P14_LINE and run.get("aborted") is not True
    run["events"].append(_p14_ev("run_done", 5, final=None))
    run["done"] = True
    assert _p14_delete(client, token).status_code == 204
    assert _P14_LINE not in json.dumps(run["events"])


def test_p4_a_failed_erase_keeps_the_cv_and_can_be_pressed_again(client, monkeypatch, caplog):
    """Catches a 204, a deleted CV or a blanked log while checkpoints still hold the text."""
    token = issue_token(client)
    _p14_save("r-done", profile_of(token), _p14_ended())
    _p14_snapshot("r-done", profile_of(token))
    before = _p14_tree("runs", "logs", "uploads")

    def broken(run_ids):
        raise OSError(f"database is locked near {_P14_LINE}")

    with monkeypatch.context() as m:
        m.setattr(erase, "erase_checkpoints", broken)
        resp = _p14_delete(client, token)
    assert (resp.status_code, resp.json()) == (503, {"detail": cv_routes.CV_NOT_ERASED})
    assert "OSError" in caplog.text and _P14_LINE not in caplog.text     # the class only: the text can quote the CV
    assert _p14_tree("runs", "logs", "uploads") == before                # what says which run it was is still there
    assert _p14_current(client, token) == _P14_CV and _p14_audit("cv_deleted") == []
    assert _p14_delete(client, token).status_code == 204
    assert _P14_LINE not in json.dumps(_p14_log("r-done")) and _p14_tree("logs", "uploads").keys() == \
        {f"uploads/{profile_of(token)}/cv/index.json"}


def test_p4_a_run_log_that_cannot_be_opened_stops_the_delete(client):
    """Catches a log skipped because it cannot be read: its text would stay behind a 204."""
    token = issue_token(client)
    _p14_save("r-done", profile_of(token), _p14_ended())
    unreadable = config.RUNS_DIR / "r-shut.json"
    unreadable.mkdir()                                                   # opening it raises an OSError, for root too
    before = _p14_tree(*_P14_KEPT)
    resp = _p14_delete(client, token)
    assert (resp.status_code, resp.json()) == (503, {"detail": cv_routes.CV_NOT_ERASED})
    assert _p14_tree(*_P14_KEPT) == before and _p14_current(client, token) == _P14_CV
    unreadable.rmdir()
    assert _p14_delete(client, token).status_code == 204
    assert _p14_log("r-done")["cv_erased_at"]


def test_p4_a_cv_file_that_will_not_go_is_a_503_and_the_retry_counts_the_erased_runs(client, monkeypatch):
    """Catches a 500 for a disk error, or an audit line saying 0 runs because the first try had erased them."""
    token = issue_token(client)
    for run_id in ("r-1", "r-2"):
        _p14_save(run_id, profile_of(token), _p14_ended())

    def broken(*a, **kw):
        raise OSError("read-only file system")

    with monkeypatch.context() as m:
        m.setattr(cv_store, "delete", broken)
        resp = _p14_delete(client, token)
    assert (resp.status_code, resp.json()) == (503, {"detail": cv_routes.CV_NOT_DELETED})
    assert _p14_current(client, token) == _P14_CV and _p14_audit("cv_deleted") == []
    erased_at = _p14_log("r-1")["cv_erased_at"]
    assert _p14_delete(client, token).status_code == 204
    assert [e["fields"] for e in _p14_audit("cv_deleted")] == [{"runs": 2}]
    assert _p14_log("r-1")["cv_erased_at"] == erased_at                  # counted, not erased twice


def test_p4_a_cv_delete_is_one_audit_line_with_a_count_and_no_names(client):
    """Catches the file name or the CV id in the log, or a run on another CV counted."""
    token = issue_token(client)
    owner = profile_of(token)
    _p14_index(owner, {_P14_CV: _P14_T0.isoformat(), "othercv00001": _P14_T0.isoformat()}, _P14_CV)
    _p14_save("r-1", owner, _p14_ended())
    _p14_save("r-2", owner, _p14_ended())
    _p14_save("r-other", owner, _p14_ended(), cv_id="othercv00001")
    assert _p14_delete(client, token).status_code == 204
    (line,) = _p14_audit("cv_deleted")
    assert (line["actor"], line["profile_id"], line["run_id"], line["fields"]) == ("account", owner, None, {"runs": 2})
    assert "cv.pdf" not in json.dumps(line) and _P14_CV not in json.dumps(line)
    assert _p14_log("r-other")["events"] == _p14_ended()


def _older(client, token):
    resp = client.get("/api/profile/cv/older", headers=auth(token))
    assert resp.status_code == 200 and set(resp.json()) == {"cvs"}
    return resp.json()["cvs"]


def test_a_replaced_cv_is_listed_for_its_owner_only(client):
    """Catches a CV its owner cannot find to delete, a path sent to the page, or another account's CVs (DEC-410)."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    owner = profile_of(alice)
    _p14_index(owner, {"oldest000001": "2026-11-01T09:00:00+00:00", "newest000001": "2026-11-03T09:00:00+00:00",
                       "middle000001": "2026-11-02T09:00:00+00:00", "waiting00001": "2026-11-04T09:00:00+00:00",
                       "hidden000001": "2026-10-01T09:00:00+00:00"}, "newest000001")

    path = config.CV_UPLOADS_DIR / owner / "cv" / "index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["cvs"]["waiting00001"]["status"] = "pending"                   # the upload screen's, not an older CV
    index["cvs"]["hidden000001"]["status"] = "deleted"                   # deleted before DEC-401: its file is still here
    write_json(path, index)
    listed = _older(client, alice)
    assert [cv["id"] for cv in listed] == ["middle000001", "oldest000001", "hidden000001"]
    assert set(listed[0]) == {"id", "filename", "size_bytes", "pages", "uploaded_at"}
    assert _older(client, bob) == [] and _older(client, ADMIN) == []
    assert _p14_delete(client, bob, "middle000001").status_code == 403
    assert _p14_delete(client, alice, "newest000001").status_code == 204     # the current one goes: the others are still found
    assert [cv["id"] for cv in _older(client, alice)] == ["middle000001", "oldest000001", "hidden000001"]
    assert _p14_delete(client, alice, "hidden000001").status_code == 204
    assert not (config.CV_UPLOADS_DIR / owner / "cv" / "hidden000001.pdf").exists()


def test_deleting_a_replaced_cv_erases_its_runs_and_leaves_the_current_one(client):
    """Catches the current CV cleared, its runs erased, or the old CV's text left in its own runs (DEC-410)."""
    token = issue_token(client)
    owner = profile_of(token)
    _p14_index(owner, {"oldcv0000001": "2026-11-01T09:00:00+00:00", _P14_CV: "2026-11-02T09:00:00+00:00"}, _P14_CV)
    _p14_save("r-old", owner, _p14_ended(), cv_id="oldcv0000001")
    _p14_save("r-now", owner, _p14_ended())
    assert _p14_delete(client, token, "oldcv0000001").status_code == 204
    assert _older(client, token) == [] and _p14_current(client, token) == _P14_CV
    folder = config.CV_UPLOADS_DIR / owner / "cv"
    assert not (folder / "oldcv0000001.pdf").exists() and (folder / f"{_P14_CV}.pdf").exists()
    assert _P14_LINE not in json.dumps(_p14_log("r-old")) and _p14_log("r-old")["cv_erased_at"]
    assert _p14_log("r-now")["events"] == _p14_ended()


def test_a_replaced_cv_that_an_open_run_uses_is_kept_until_that_run_ends(client):
    """Catches the file taken from under a run that started before the CV was replaced."""
    token = issue_token(client)
    owner = profile_of(token)
    run_id = _start_run(client, token)
    wait_for_gate(client, run_id, token)
    _p14_index(owner, {_P14_CV: "2026-11-01T09:00:00+00:00", "newcv0000001": "2026-11-02T09:00:00+00:00"}, "newcv0000001")
    resp = _p14_delete(client, token)
    assert (resp.status_code, resp.json()) == (409, {"detail": cv_routes.CV_IN_USE})
    assert [cv["id"] for cv in _older(client, token)] == [_P14_CV]
    assert client.post(f"/api/runs/{run_id}/stop", headers=auth(token)).status_code == 200
    finish(run_id)
    assert _p14_delete(client, token).status_code == 204
    assert _older(client, token) == [] and _p14_current(client, token) == "newcv0000001"


def test_p4_cancelling_an_upload_never_touches_a_confirmed_cv_or_its_runs(client):
    """Catches `?pending_only=1` erasing the trail of a CV another tab confirmed (DEC-290)."""
    token = issue_token(client)
    _p14_save("r-done", profile_of(token), _p14_ended())
    _p14_snapshot("r-done", profile_of(token))
    _p14_plan(_P14_KEY)
    before = _p14_tree(*_P14_KEPT)
    assert _p14_delete(client, token, query="?pending_only=1").status_code == 204
    assert _p14_tree(*_P14_KEPT) == before and _p14_current(client, token) == _P14_CV
    assert _p14_audit("cv_deleted") == []


def test_p4_the_same_pdf_in_two_accounts_is_erased_from_one(client):
    """Catches the erase matching by CV id alone: one PDF has one id in every account."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    for run_id, token in (("r-alice", alice), ("r-bob", bob)):
        _p14_save(run_id, profile_of(token), _p14_ended())
        _p14_snapshot(run_id, profile_of(token))
        StubGraph.CHECKPOINTS[run_id] = {"at": 4, "paused": None, "values": {"gate_feedback": []}}
    bobs = {k: v for k, v in _p14_tree("runs", "logs", "uploads").items() if "r-bob" in k or profile_of(bob) in k}
    assert len(bobs) == 4                                                # log, snapshot, index, PDF
    assert _p14_delete(client, alice).status_code == 204
    left = _p14_tree("runs", "logs", "uploads")
    assert {k: left.get(k) for k in bobs} == bobs and set(StubGraph.CHECKPOINTS) == {"r-bob"}
    assert _p14_current(client, bob) == _P14_CV and _p14_log("r-alice")["cv_erased_at"]


def test_p4_deleting_the_same_pdf_again_erases_only_the_newer_run(client):
    """Catches an old run erased, stamped or counted a second time when its PDF comes back."""
    token = issue_token(client)
    first = _p14_finished_run(client, token)
    assert _p14_delete(client, token).status_code == 204
    before = _p14_log(first)
    _p14_index(profile_of(token), {_P14_CV: datetime.now(timezone.utc).isoformat()}, _P14_CV)   # uploaded and confirmed again
    second = _p14_finished_run(client, token)
    assert _p14_delete(client, token).status_code == 204
    assert _p14_log(first) == before and registry.get(first)["cv_erased_at"] == before["cv_erased_at"]
    assert _p14_log(second)["cv_erased_at"] > before["cv_erased_at"]
    assert [e["fields"] for e in _p14_audit("cv_deleted")] == [{"runs": 1}, {"runs": 1}]


@pytest.mark.parametrize("with_profile", [True, False], ids=["owner-named", "owner-from-cv-path"])
@pytest.mark.parametrize("damaged", ['{"id": "r-dam', "[]", None], ids=["truncated", "not-an-object", "log-gone"])
def test_p4_a_damaged_run_is_removed_whole_by_its_owners_delete_only(client, damaged, with_profile):
    """Catches a run nobody can open keeping the CV text for good, or being removed by someone else's delete."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    if damaged is not None:
        (config.RUNS_DIR / "r-dam.json").write_text(damaged, encoding="utf-8")
    _p14_snapshot("r-dam", profile_of(alice), with_profile)
    _p14_plan(_P14_KEY)
    StubGraph.CHECKPOINTS["r-dam"] = {"at": 4, "paused": None, "values": {"gate_feedback": []}}
    before = _p14_tree("runs", "logs", "plan_cache")
    assert _p14_delete(client, bob).status_code == 204                   # the same CV id, another account
    assert _p14_tree("runs", "logs", "plan_cache") == before and "r-dam" in StubGraph.CHECKPOINTS
    assert _p14_delete(client, alice).status_code == 204
    assert _p14_tree("runs", "logs", "plan_cache") == {} and "r-dam" not in StubGraph.CHECKPOINTS
    assert [(e["profile_id"], e["fields"]) for e in _p14_audit("cv_deleted")] == \
        [(profile_of(bob), {"runs": 0}), (profile_of(alice), {"runs": 1})]


def test_p4_a_run_whose_first_log_cannot_be_saved_ends_and_frees_the_cv(client, monkeypatch):
    """Catches a worker dying with `done` unset: the account could neither delete the CV nor see why."""
    token = issue_token(client)

    def broken(run):
        raise OSError("no space left on /srv/private")

    with monkeypatch.context() as m:
        m.setattr(registry, "save_log", broken)
        run_id = _start_run(client, token)
        run = finish(run_id)                                             # inside the patch: the worker reads it late
    assert run["done"] is True and [e["type"] for e in run["events"]] == ["run_started", "run_error"]
    assert (run["events"][-1]["error"], run["events"][-1]["node"]) == ("OSError", None)
    assert "/srv/private" not in json.dumps(run["events"])
    assert BUILT == []                                                   # no graph was even built
    assert _p14_delete(client, token).status_code == 204


def test_p4_a_run_whose_thread_cannot_start_holds_nothing(client, monkeypatch):
    """Catches a run no worker will ever end left in memory: it would block the CV and count as active."""
    token = issue_token(client)

    class NoThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    with monkeypatch.context() as m:
        # The registry's own name only: the test client needs real threads.
        m.setattr(registry, "threading", SimpleNamespace(Thread=NoThread, Lock=threading.Lock, Event=threading.Event))
        with pytest.raises(RuntimeError, match="can't start new thread"):
            client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token))
    assert registry._runs == {} and registry._active == {}
    assert _p14_delete(client, token).status_code == 204


# =============================================================================
# Deleting an account (DEC-402), over HTTP: POST /api/me/delete and
# POST /api/admin/accounts/{profile_id}/delete, with backend/account_delete.py
# behind them. Every delete runs here and not in test_backend_auth.py, because
# only this file replaces the vector store and the checkpointer with fakes.
# accounts.db is searched by its rows, never by its raw bytes.
# =============================================================================
from backend.auth import admins, crypto
from backend.routes import me as me_routes
from backend.runs import erase

_P5_PASSWORD = "p5-right-password"
_P5_SHARED = ("profile/manual_entries.json", "logplane/audit.jsonl", "logplane/run.jsonl")   # hold every account's rows


@pytest.fixture
def _p5_sweeps(monkeypatch):
    """The late sweeps a delete schedules, recorded instead of started: (function, args)."""
    asked = []

    def thread(target=None, args=(), name=None, daemon=None):
        return SimpleNamespace(start=lambda: asked.append((target, args)))

    monkeypatch.setattr(account_delete, "threading", SimpleNamespace(Thread=thread))
    return asked


def _p5_sql(statement, values=()):
    with db.transaction() as conn:
        conn.execute(statement, values)


def _p5_vectors():
    """id -> text of everything in the live profile collection."""
    held = backend_vectorstore._store
    if not held.exists("profile"):
        return {}
    got = held._collection("profile").get()
    return dict(zip(got["ids"], got["documents"]))


def _p5_add_vector(vector_id, text):
    backend_vectorstore._store.add("profile", [vector_id], [text], [{"type": vector_id.split(":")[0]}])


def _p5_files(root):
    """Every file's bytes, but for accounts.db (read by its rows), the unused chroma folder and the empty lock files."""
    found = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_file() and not rel.startswith(("auth/accounts.db", "chroma/")) and path.suffix != ".lock":
            found[rel] = path.read_bytes()
    return found


def _p5_photo(root):
    return {"files": _p5_files(root), "rows": _auth_store(), "vectors": _p5_vectors(),
            "checkpoints": sorted(StubGraph.CHECKPOINTS)}


def _p5_where(needle, root):
    """Every place that still names `needle`: file and folder names, file contents, tables, vectors, checkpoints."""
    files = _p5_files(root)
    places = {rel for rel, data in files.items() if needle.encode() in data}
    places |= {p.relative_to(root).as_posix() for p in root.rglob("*") if needle in p.relative_to(root).as_posix()}
    places |= {f"table {name}" for name, rows in _auth_store().items() if needle in json.dumps(rows)}
    places |= {f"vector {vid}" for vid, text in _p5_vectors().items() if needle in f"{vid} {text}"}
    places |= {f"checkpoint {run_id}" for run_id in StubGraph.CHECKPOINTS if needle in run_id}
    return sorted(places)


def _p5_session(token, monkeypatch):
    """A password on the token's account and a session signed in with it. Few KDF rounds: the count is stored
    in each hash, so the real check still runs, only faster."""
    monkeypatch.setattr(crypto, "PASSWORD_ITERATIONS", 1000)
    pid = profile_of(token)
    user_accounts.set_password(pid, _P5_PASSWORD)
    return user_accounts.create_session(pid, user_accounts.password_hash(pid))["session"]


def _p5_finished_run(client, token, jd):
    run_id = _start_run(client, token, jd)
    for n in range(1, 5):
        wait_for_gate(client, run_id, token, n=n)
        answer(client, run_id, token)
    return finish(run_id)


def _p5_account(client, name, key):
    """An account with one of everything a delete has to find. `needles`: every string that is only this account's."""
    token = issue_token(client, name)
    record = store.resolve_token(token)
    pid = record["profile_id"]
    entry = client.post("/api/profile/entries", json={"section": "skills", "record": {"name": f"skill-of-{name}"}},
                        headers=auth(token)).json()
    topup = client.post("/api/auth/request-more", json={"note": f"note-of-{name}"}, headers=auth(token)).json()
    saved = client.put("/api/user/state", json={"state": {"tab": f"state-of-{name}"}}, headers=auth(token))
    assert saved.status_code == 200, saved.text
    run = _p5_finished_run(client, token, f"job-of-{name}")
    # What the real graph adds and the stub does not: the planner's cached answer (its key is in the document
    # event), a review snapshot, and a half-written copy of the log.
    done = next(e for e in run["events"] if e["type"] == "node_done" and e["node"] == "document")
    done["artifact"]["document_plan_key"] = key
    registry.save_log(run)
    write_json(config.PLAN_CACHE_DIR / f"{key}.json", {"reason": f"plan-of-{name}"})
    write_json(config.BASE_DIR / "logs" / run["id"] / "20261223_gate4_document.json",
               {"profile_id": pid, "job_description": f"job-of-{name}"})
    learning_store.append_feedback("document", {"run_id": run["id"], "feedback": f"taught-by-{name}"}, owner=pid)
    (config.RUNS_DIR / f".{run['id']}.json.dead.tmp").write_text(f"job-of-{name}", encoding="utf-8")
    needles = [pid, name, record["id"], crypto.hash_secret(token), record["request_id"], topup["id"], entry["id"],
               run["id"], key]                      # skill-of-, note-of-, state-of-, job-of- and plan-of- end in the name
    return {"token": token, "pid": pid, "token_id": record["id"], "entry_id": entry["id"], "run_id": run["id"],
            "needles": needles}


def _p5_assert_only_hers_gone(root, her, before, actor="account"):
    """Nothing names her but the one account_deleted line, and everything else is exactly what it was."""
    def hers(text):
        return any(needle in text for needle in her["needles"])

    def lines(photo, rel):
        return photo["files"].get(rel, b"").splitlines(keepends=True)

    def others(photo):
        return {rel: data for rel, data in photo["files"].items() if rel not in _P5_SHARED}

    left = {needle: _p5_where(needle, root) for needle in her["needles"]}
    assert left == {needle: ["logplane/audit.jsonl"] if needle == her["pid"] else [] for needle in her["needles"]}
    after = _p5_photo(root)
    assert others(after) == {rel: data for rel, data in others(before).items()
                             if not hers(rel) and not hers(data.decode("utf-8"))}
    manual = _P5_SHARED[0]
    assert (json.loads(after["files"][manual])
            == [e for e in json.loads(before["files"][manual]) if not hers(json.dumps(e))])
    run_log, audit = _P5_SHARED[2], _P5_SHARED[1]
    assert lines(after, run_log) == [line for line in lines(before, run_log) if not hers(line.decode())]
    *kept, last = lines(after, audit)
    assert kept == [line for line in lines(before, audit) if not hers(line.decode())]
    entry = json.loads(last)
    assert entry.pop("ts") and entry == {"kind": "audit", "event": "account_deleted", "profile_id": her["pid"],
                                         "run_id": None, "actor": actor, "fields": {}}
    assert after["rows"] == {table: [row for row in rows if not hers(json.dumps(row))]
                             for table, rows in before["rows"].items()}
    assert after["vectors"] == {vid: text for vid, text in before["vectors"].items() if not hers(f"{vid} {text}")}
    assert after["checkpoints"] == [run_id for run_id in before["checkpoints"] if run_id != her["run_id"]]


def _p5_delete(client, token):
    """The signed-in token holder deletes their own account."""
    return client.post("/api/me/delete", json={"token": token}, headers=auth(token))


def _p5_admin_delete(client, pid, confirm, credential=ADMIN):
    return client.post(f"/api/admin/accounts/{pid}/delete", json={"confirm": confirm}, headers=auth(credential))


def _p5_deleted_lines():
    return [e for e in audit_lines() if e["event"] == "account_deleted"]


# --- completeness --------------------------------------------------------------
def test_p5_delete_account_removes_every_trace_and_nothing_of_the_others(client, tmp_path, monkeypatch):
    """Catches a store the delete forgets, or one it clears of another account's data too."""
    alice = _p5_account(client, "alice-p5x", "a11ce0a11ce0")
    bob = _p5_account(client, "bob-p5x", "b0bb1eb0bb1e")
    for account in (alice, bob):
        session = _p5_session(account["token"], monkeypatch)
        account["needles"].append(crypto.hash_secret(session))
    before = _p5_photo(tmp_path)
    for account in (alice, bob):                                         # the search below really finds each of them
        assert [n for n in account["needles"] if not _p5_where(n, tmp_path)] == []
    for rel in ("uploads/{pid}/cv/seededcv0001.pdf", "outputs/{pid}", "runs/{run_id}.json", "logs/{run_id}",
                "learning/accounts/{pid}/document/feedback.jsonl"):
        assert (tmp_path / rel.format(**alice)).exists(), rel
    assert len(before["rows"]["user_credentials"]) == len(before["rows"]["user_state"]) == 2

    resp = _p5_delete(client, alice["token"])

    assert resp.status_code == 200 and resp.json() == {"ok": True}
    _p5_assert_only_hers_gone(tmp_path, alice, before)
    assert ERASE_ASKED == [1]                                            # her entry's text leaves the index file too
    assert registry.live_for_owner(alice["pid"]) == [] and registry.get(bob["run_id"]) is not None
    assert client.get("/api/auth/me", headers=auth(alice["token"])).status_code == 401
    assert client.get("/api/auth/me", headers=auth(bob["token"])).status_code == 200


def test_p5_delete_account_takes_a_run_owned_by_a_token_id_and_its_ownerless_answers(client):
    """Catches data from before accounts existed staying behind: such a run names a token, such an answer nobody."""
    accounts = {name: issue_token(client, name) for name in ("alice", "bob")}
    for name, token in accounts.items():
        token_id = store.resolve_token(token)["id"]
        export = config.OUTPUTS_DIR / token_id / "old.md"
        export.parent.mkdir(parents=True)
        export.write_text(f"old cv of {name}", encoding="utf-8")
        write_json(config.RUNS_DIR / f"old-{name}.json", {
            "id": f"old-{name}", "owner": token_id, "started": "2026-09-02T00:00:00+00:00",
            "events": [{"type": "run_done", "final": {"export": {"md": f"{token_id}/old.md"}}}]})
        _p5_add_vector(f"gap_answer:gap-{name}", f"gap text of {name}")
    _p5_add_vector("gap_answer:gap-cli", "gap text of nobody")
    write_json(profile_routes.MANUAL_ENTRIES, [
        {"id": f"gap-{name}", "section": "gap_answers", "run_id": run_id, "record": {"gap_answer_id": f"gap-{name}"}}
        for name, run_id in (("alice", "old-alice"), ("bob", "old-bob"), ("cli", None))])
    alice_id, bob_id = (store.resolve_token(accounts[name])["id"] for name in ("alice", "bob"))

    assert _p5_delete(client, accounts["alice"]).status_code == 200

    assert sorted(p.name for p in config.RUNS_DIR.glob("*.json")) == ["old-bob.json"]
    assert not (config.OUTPUTS_DIR / alice_id / "old.md").exists()
    assert (config.OUTPUTS_DIR / bob_id / "old.md").read_text(encoding="utf-8") == "old cv of bob"
    assert [e["id"] for e in json.loads(profile_routes.MANUAL_ENTRIES.read_text(encoding="utf-8"))] == ["gap-bob", "gap-cli"]
    assert sorted(_p5_vectors()) == ["gap_answer:gap-bob", "gap_answer:gap-cli"]


def _p5_damaged_runs(alice, bob):
    """For each account a run whose log is cut short, and for Alice one with no log at all: only the review
    snapshots say whose they are, one by its `profile_id`, one by the folder its CV was in."""
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    for run_id, pid, state in (
            ("cut-alice", alice, {"cv_path": f"/srv/uploads/{alice}/cv/x.pdf", "document_plan_key": "aaaaaaaaaaaa"}),
            ("nolog-alice", alice, {"cv_path": "/srv/x/cv/x.pdf", "profile_id": alice}),
            ("cut-bob", bob, {"cv_path": f"/srv/uploads/{bob}/cv/x.pdf", "document_plan_key": "bbbbbbbbbbbb"})):
        write_json(config.BASE_DIR / "logs" / run_id / "20261223_gate4_document.json", state)
        if run_id.startswith("cut"):
            (config.RUNS_DIR / f"{run_id}.json").write_text('{"id": "cut', encoding="utf-8")
            write_json(config.PLAN_CACHE_DIR / f"{state['document_plan_key']}.json", {})


def _p5_damaged_left():
    return (sorted(p.name for p in config.RUNS_DIR.glob("*.json")),
            sorted(p.name for p in (config.BASE_DIR / "logs").iterdir()),
            sorted(p.name for p in config.PLAN_CACHE_DIR.iterdir()))


def test_p5_delete_account_finds_a_damaged_run_log_by_its_snapshots(client):
    """Catches a log nobody can read being skipped, which leaves the CV text in its snapshots for good."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    _p5_damaged_runs(profile_of(alice), profile_of(bob))
    assert _p5_delete(client, alice).status_code == 200
    assert _p5_damaged_left() == (["cut-bob.json"], ["cut-bob"], ["bbbbbbbbbbbb.json"])


def test_p5_delete_account_finds_a_damaged_run_again_after_the_next_step_failed(client):
    """Catches the snapshots going before the damaged log: a retry then has nothing left that says whose log it is."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    _p5_damaged_runs(profile_of(alice), profile_of(bob))
    calls = []

    def second_call_fails(step):
        def run(run_id):
            calls.append(run_id)
            if len(calls) == 2:                                          # whichever of the two comes second
                raise OSError("disk")
            step(run_id)
        return run

    with pytest.MonkeyPatch.context() as patch:
        for name in ("_drop_log", "_drop_snapshots"):
            patch.setattr(erase, name, second_call_fails(getattr(erase, name)))
        assert _p5_delete(client, alice).status_code == 503
    assert calls == ["cut-alice", "cut-alice"]                           # the first step was done, the second was not
    assert _p5_delete(client, alice).status_code == 200
    assert _p5_damaged_left() == (["cut-bob.json"], ["cut-bob"], ["bbbbbbbbbbbb.json"])


def test_p5_delete_account_keeps_a_damaged_log_line_byte_for_byte(client):
    """Catches the rewrite of a log dropping or re-encoding a line it cannot read."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    path = logplane.LOG_DIR / "audit.jsonl"
    damaged = b'{"event": "cut \xff ' + profile_of(alice).encode() + b"\n"
    with path.open("ab") as fh:
        fh.write(damaged)
    client.post("/api/auth/login", json={"token": bob})                  # a whole line after it
    bobs = [line for line in path.read_bytes().splitlines(keepends=True) if profile_of(bob).encode() in line]
    assert _p5_delete(client, alice).status_code == 200
    after = path.read_bytes().splitlines(keepends=True)
    assert after.count(damaged) == 1
    assert len(bobs) == 2 and [line for line in after if profile_of(bob).encode() in line] == bobs


def test_p5_delete_account_leaves_a_waiting_signup_under_its_name_which_then_gets_an_empty_account(client):
    """Catches another person's waiting sign-up going too, or the reused name getting the old account's data."""
    token = issue_token(client, "alice")
    old = profile_of(token)
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(token))
    client.put("/api/user/state", json={"state": {"tab": "runs"}}, headers=auth(token))
    decided = client.post("/api/auth/request-access", json={"identifier": "ALICE"}).json()["id"]
    assert client.post(f"/api/auth/requests/{decided}/reject", headers=auth(ADMIN)).status_code == 200
    waiting = client.post("/api/auth/request-access", json={"identifier": "Alice"}).json()["id"]

    assert _p5_delete(client, token).status_code == 200

    assert [(r["id"], r["status"]) for r in store.list_requests()] == [(waiting, "pending")]
    named = {e["fields"].get("request_id") for e in audit_lines()}
    assert waiting in named and decided not in named
    approved = client.post(f"/api/auth/requests/{waiting}/approve", headers=auth(ADMIN))
    assert approved.status_code == 200, approved.text
    fresh = approved.json()["token"]
    assert profile_of(fresh) != old
    assert client.get("/api/profile/entries", headers=auth(fresh)).json() == {"entries": []}
    assert client.get("/api/profile/cv", headers=auth(fresh)).json() == {"cv": None}
    assert client.get("/api/runs", headers=auth(fresh)).json() == {"runs": []}
    assert client.get("/api/user/state", headers=auth(fresh)).json() == {"state": {}, "updated": None}


def test_p5_delete_account_takes_an_unused_legacy_token_of_the_same_name(client):
    """Catches an old token not linked to the account yet: its next use would bring the deleted name back."""
    token = issue_token(client, "alice")
    for token_id, raw, name in (("t-legacy01", "LEGACY-ALICE", " ALICE "), ("t-legacy02", "LEGACY-CAROL", "carol")):
        _p5_sql("INSERT INTO tokens (id, token_hash, token_prefix, identifier, role, runs_remaining, created, request_id) "
                "VALUES (?, ?, 'LEGACY', ?, 'user', 2, '2026-09-01T00:00:00+00:00', 'r-old')",
                (token_id, crypto.hash_secret(raw), name))
    assert _p5_delete(client, token).status_code == 200
    assert client.get("/api/auth/me", headers=auth("LEGACY-ALICE")).status_code == 401
    assert _auth_store()["profiles"] == []                               # that 401 created nothing
    assert client.get("/api/auth/me", headers=auth("LEGACY-CAROL")).json()["identifier"] == "carol"


# --- a step fails, then the user tries again -----------------------------------
_P5_FAILURE = "p5-failure-text"      # stands for a path or a CV line quoted by an exception
_P5_STEPS = ("vectors", "entries", "uploads", "log lines", "checkpoints", "sign-in rows", "audit line")


def _p5_break(patch, step):
    """Make one step of the delete raise. Returns the list of times it was reached."""
    reached = []

    def broken(*args, **kwargs):
        reached.append(step)
        raise OSError(_P5_FAILURE)

    where = {"vectors": (profile_routes, "_drop_vectors"), "entries": (account_delete, "update_json"),
             "uploads": (cv_store, "delete_all"), "log lines": (logplane, "forget"),
             "checkpoints": (erase, "erase_checkpoints"), "sign-in rows": (store, "delete_account")}
    if step in where:
        patch.setattr(*where[step], broken)
        return reached
    write = logplane.write

    def broken_line(kind, **entry):
        if entry["event"] == "account_deleted":
            broken()
        write(kind, **entry)

    patch.setattr(logplane, "write", broken_line)
    return reached


@pytest.mark.parametrize("step", _P5_STEPS)
def test_p5_delete_account_that_fails_part_way_can_be_pressed_again(client, tmp_path, caplog, step):
    """Catches a failed step that signs the user out, keeps the account locked, or hides its data from the retry."""
    alice = _p5_account(client, "alice-p5x", "a11ce0a11ce0")
    _p5_account(client, "bob-p5x", "b0bb1eb0bb1e")
    before = _p5_photo(tmp_path)
    caplog.set_level(logging.INFO)

    with pytest.MonkeyPatch.context() as patch:
        reached = _p5_break(patch, step)
        failed = _p5_delete(client, alice["token"])

    assert reached == [step]
    assert failed.status_code == 503 and failed.json() == {"detail": me_routes.DELETE_STOPPED}
    assert _P5_FAILURE not in failed.text and _P5_FAILURE not in caplog.text
    assert _auth_store() == before["rows"]                               # no sign-in row went
    assert _p5_deleted_lines() == []
    assert [(e["profile_id"], e["actor"]) for e in audit_lines() if e["event"] == "account_delete_started"] == [
        (alice["pid"], "account")]                                       # a delete that broke off is still on record
    assert not user_accounts.is_closing(alice["pid"])
    assert client.get("/api/auth/me", headers=auth(alice["token"])).status_code == 200
    if step == "vectors":                                                # still listed while still searchable
        assert alice["entry_id"] in profile_routes.MANUAL_ENTRIES.read_text(encoding="utf-8")
    if step == "log lines":                                              # the runs go after what is found through them
        assert registry.load_log(alice["run_id"]) is not None

    assert _p5_delete(client, alice["token"]).status_code == 200
    _p5_assert_only_hers_gone(tmp_path, alice, before)


def test_p5_delete_account_erases_nothing_when_its_start_cannot_be_recorded(client, tmp_path):
    """Catches content erased with nothing on record to say who began it (DEC-421)."""
    alice = _p5_account(client, "alice-p5x", "a11ce0a11ce0")
    before, write, critical = _p5_photo(tmp_path), logplane.write, []

    def no_start(kind, **entry):
        if entry["event"] == "account_delete_started":
            critical.append(entry.get("critical"))                       # without it the real write only logs a failure
            raise OSError("disk full")
        write(kind, **entry)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(logplane, "write", no_start)
        assert _p5_delete(client, alice["token"]).status_code == 503
    assert critical == [True] and _p5_photo(tmp_path) == before and ERASE_ASKED == []
    assert _p5_delete(client, alice["token"]).status_code == 200


@pytest.mark.parametrize("first_try_fails", [False, True])
def test_p5_delete_account_takes_an_entry_a_rebuild_put_back_meanwhile(client, first_try_fails):
    """Catches a vector re-added between the first drop and the file write staying searchable (#151.2)."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    hers, his = (client.post("/api/profile/entries", json={"section": "skills", "record": {"name": name}},
                             headers=auth(owner)).json()["id"] for name, owner in (("Go", alice), ("Rust", bob)))
    real_update, real_drop, drops = account_delete.update_json, profile_routes._drop_vectors, []

    def rebuild_lands(path, fn, default=None):
        result = real_update(path, fn, default)
        if not drops[1:]:
            _p5_add_vector(f"skill:{hers}", "Go")
        return result

    def drop(ids):
        drops.append(ids)
        if first_try_fails and len(drops) == 2:                          # the row is gone from the file by now
            raise OSError("index unavailable")
        real_drop(ids)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(account_delete, "update_json", rebuild_lands)
        patch.setattr(profile_routes, "_drop_vectors", drop)
        if first_try_fails:
            assert _p5_delete(client, alice).status_code == 503
        assert _p5_delete(client, alice).status_code == 200
    assert sorted(_p5_vectors()) == [f"skill:{his}"] and ERASE_ASKED == [1]


def test_p5_delete_account_whose_commit_failed_leaves_one_deleted_line_after_the_retry(client):
    """Catches the first try's account_deleted line, false while the account lived on, staying beside the second."""
    token, bob = issue_token(client, "alice"), issue_token(client, "bob")
    pid, rows = profile_of(token), _auth_store()
    real = store.delete_account

    def commit_fails(profile_id, before_commit):
        with db.transaction():                                           # the real one joins it; this raise undoes both
            real(profile_id, before_commit=before_commit)
            raise OSError("disk full")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "delete_account", commit_fails)
        assert _p5_delete(client, token).status_code == 503
    assert _auth_store() == rows and len(_p5_deleted_lines()) == 1       # the line was written, the rows came back
    assert _p5_delete(client, token).status_code == 200
    assert [(e["profile_id"], e["actor"]) for e in _p5_deleted_lines()] == [(pid, "account")]
    assert client.get("/api/auth/me", headers=auth(bob)).status_code == 200


def test_p5_delete_account_stops_before_erasing_when_a_run_log_cannot_be_opened(client, tmp_path):
    """Catches a log the disk will not give being skipped behind a 200: it may be this account's."""
    token = issue_token(client, "alice")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(token))
    unreadable = config.RUNS_DIR / "stuck.json"
    unreadable.mkdir(parents=True)                                       # reading a folder is an OSError
    before = _p5_photo(tmp_path)
    assert _p5_delete(client, token).status_code == 503
    assert _p5_photo(tmp_path) == before
    unreadable.rmdir()
    assert _p5_delete(client, token).status_code == 200


# --- proof: signed in with a token ---------------------------------------------
def test_p5_delete_account_refuses_every_token_but_this_accounts(client, tmp_path, monkeypatch):
    """Catches a delete that takes any valid credential as proof, or answers 401 and signs the user out."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    session = _p5_session(alice, monkeypatch)
    before = _p5_photo(tmp_path)
    for body, detail in (
            ({}, "Paste your access token."), ({"token": ""}, "Paste your access token."),
            ({"password": _P5_PASSWORD}, "Paste your access token."),    # signed in with a token: a password is no proof
            ({"token": "   "}, "That is not this account's access token."),
            ({"token": "never-issued"}, "That is not this account's access token."),
            ({"token": bob}, "That is not this account's access token."),
            ({"token": ADMIN}, "That is not this account's access token."),
            ({"token": session}, "That is not this account's access token.")):
        resp = client.post("/api/me/delete", json=body, headers=auth(alice))
        assert (resp.status_code, resp.json()) == (400, {"detail": detail}), detail
    assert _p5_photo(tmp_path) == before
    assert client.get("/api/auth/me", headers=auth(alice)).status_code == 200


def test_p5_delete_account_takes_another_live_token_of_the_same_account(client):
    """Catches the pasted token being compared to the one signed in with, or pasted white space refused."""
    first, bob = issue_token(client, "alice"), issue_token(client, "bob")
    second = "SECOND-CREDENTIAL-FOR-ALICE"
    with db.transaction() as conn:                                       # a row: the store keeps one live token per account
        store._insert_token(conn, {**store.resolve_token(first), "id": "t-5ec0d002", "token": second}, 1)
    resp = client.post("/api/me/delete", json={"token": f" {second}\n"}, headers=auth(first))
    assert resp.status_code == 200, resp.text
    assert [client.get("/api/auth/me", headers=auth(t)).status_code for t in (first, second, bob)] == [401, 401, 200]


# --- proof: signed in with a password ------------------------------------------
def test_p5_delete_account_with_the_right_password(client, monkeypatch):
    """Catches a password holder being unable to delete, or the password reaching a reply or a log."""
    token, bob = issue_token(client, "alice"), issue_token(client, "bob")
    pid, session = profile_of(token), _p5_session(token, monkeypatch)
    resp = client.post("/api/me/delete", json={"password": _P5_PASSWORD}, headers=auth(session))
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    assert [client.get("/api/auth/me", headers=auth(c)).status_code for c in (session, token, bob)] == [401, 401, 200]
    assert [(e["profile_id"], e["actor"]) for e in _p5_deleted_lines()] == [(pid, "account")]
    written = (logplane.LOG_DIR / "audit.jsonl").read_text(encoding="utf-8")
    assert not [secret for secret in (_P5_PASSWORD, session, token) if secret in written]


@pytest.mark.parametrize("use_token", [False, True], ids=["nothing", "a-token-instead"])
def test_p5_delete_account_in_a_password_session_needs_the_password(client, tmp_path, monkeypatch, use_token):
    """Catches a stolen session deleting the account with no password, or with the token it may also hold."""
    token = issue_token(client, "alice")
    session = _p5_session(token, monkeypatch)
    before = _p5_photo(tmp_path)
    resp = client.post("/api/me/delete", json={"token": token} if use_token else {}, headers=auth(session))
    assert (resp.status_code, resp.json()) == (400, {"detail": "Enter your password."})
    assert _p5_photo(tmp_path) == before


def test_p5_delete_account_ends_the_session_at_the_third_wrong_password(client, monkeypatch):
    """Catches unlimited guesses here, a first typo that signs the user out, or a guess that ends up in the log."""
    token = issue_token(client, "alice")
    pid, session = profile_of(token), _p5_session(token, monkeypatch)
    before = _auth_store()
    seen = []
    for n in range(3):
        throttle.USER_LOGIN.reset()                                      # the per-name delay has its own test
        resp = client.post("/api/me/delete", json={"password": f"wrong-guess-{n}"}, headers=auth(session))
        seen.append((resp.status_code, "session has been ended" in resp.json()["detail"],
                     client.get("/api/auth/me", headers=auth(session)).status_code))
        assert "wrong-guess" not in resp.text
    assert seen == [(400, False, 200), (400, False, 200), (400, True, 401)]
    assert _auth_store() == {**before, "user_sessions": []}              # only the session went
    assert [e["profile_id"] for e in audit_lines() if e["event"] == "user_session_locked"] == [pid]
    assert "wrong-guess" not in (logplane.LOG_DIR / "audit.jsonl").read_text(encoding="utf-8")


def test_p5_delete_account_guesses_count_together_with_the_password_page(client, monkeypatch):
    """Catches a second door giving a stolen session three more guesses."""
    token = issue_token(client, "alice")
    session = _p5_session(token, monkeypatch)
    change = ("/api/user/password", {"current": "wrong-guess-1", "new": "p5-another-password"})
    remove = ("/api/me/delete", {"password": "wrong-guess-2"})
    ended = []
    for path, body in (change, remove, change):
        throttle.USER_LOGIN.reset()
        resp = client.post(path, json=body, headers=auth(session))
        assert resp.status_code == 400, resp.text
        ended.append("session has been ended" in resp.json()["detail"])
    assert ended == [False, False, True]
    assert client.get("/api/auth/me", headers=auth(session)).status_code == 401


def test_p5_delete_account_waits_out_the_name_delay_after_a_wrong_password(client, monkeypatch):
    """Catches guesses at full speed: after a miss even the right password waits, and nothing is deleted."""
    token = issue_token(client, "alice")
    pid, session = profile_of(token), _p5_session(token, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(throttle, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def attempt(password):
        return client.post("/api/me/delete", json={"password": password}, headers=auth(session))

    assert attempt("wrong-guess-1").status_code == 400
    for _ in range(2):
        refused = attempt(_P5_PASSWORD)
        assert refused.status_code == 429 and refused.json()["retry_after"] == 1
        assert refused.headers["Retry-After"] == "1"
    (line,) = [e for e in audit_lines() if e["event"] == "throttled"]    # one line, however often it is refused
    assert (line["actor"], line["profile_id"], line["fields"]["route"]) == ("account", pid, "account_delete")
    assert _p5_deleted_lines() == []
    now[0] += 1.5
    assert attempt(_P5_PASSWORD).status_code == 200


# --- the admin's route -----------------------------------------------------------
def test_p5_admin_delete_account_refuses_a_wrong_name_and_an_unknown_account(client, tmp_path):
    """Catches a delete on a near-miss name, of the admin itself, or of an account that is not there."""
    alice, bob = issue_token(client, "Alice Wonder"), issue_token(client, "bob")
    pid = profile_of(alice)
    before = _p5_photo(tmp_path)
    for confirm in ("", "alice wonder", "Alice", "bob", pid):
        resp = _p5_admin_delete(client, pid, confirm)
        assert (resp.status_code, resp.json()) == (400, {"detail": "The name does not match this account."}), confirm
    assert client.post(f"/api/admin/accounts/{pid}/delete", json={}, headers=auth(ADMIN)).status_code == 422
    unknown = _p5_admin_delete(client, "p-00000000", "Alice Wonder")
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "No such account."})
    assert _p5_photo(tmp_path) == before
    itself = _p5_admin_delete(client, store.ADMIN_PROFILE_ID, "admin")
    assert (itself.status_code, itself.json()) == (403, {"detail": "The admin account can't be deleted here."})
    assert _auth_store() == before["rows"]
    assert [client.get("/api/auth/me", headers=auth(t)).status_code for t in (alice, bob, ADMIN)] == [200, 200, 200]


def test_p5_admin_delete_account_names_the_admin_who_did_it(client, monkeypatch):
    """Catches a line that says `account` did it, or that cannot tell the shared token from a named admin."""
    monkeypatch.setattr(crypto, "PASSWORD_ITERATIONS", 1000)
    alice, bob, carol = (issue_token(client, name) for name in ("Alice Wonder", "bob", "carol"))
    alice_id, bob_id = profile_of(alice), profile_of(bob)
    admins.create_admin("dana", _P5_PASSWORD)
    session = admins.login("dana", _P5_PASSWORD)["session"]
    assert _p5_admin_delete(client, alice_id, "  Alice   Wonder ").json() == {"ok": True}
    assert _p5_admin_delete(client, bob_id, "bob", credential=session).json() == {"ok": True}
    assert [(e["profile_id"], e["actor"]) for e in _p5_deleted_lines()] == [
        (alice_id, "admin:@token"), (bob_id, "admin:dana")]
    assert [client.get("/api/auth/me", headers=auth(t)).status_code for t in (alice, bob, carol)] == [401, 401, 200]
    assert session not in json.dumps(audit_lines())


def test_p5_admin_delete_account_with_no_name_takes_its_id(client):
    """Catches an account with an empty name being deletable by an empty confirmation, or not at all."""
    pid = profile_of(issue_token(client, "alice"))
    _p5_sql("UPDATE profiles SET display = '' WHERE profile_id = ?", (pid,))
    assert _p5_admin_delete(client, pid, " ").status_code == 400
    assert [r["profile_id"] for r in _auth_store()["profiles"]] == [pid]
    assert _p5_admin_delete(client, pid, pid).status_code == 200
    assert _auth_store()["profiles"] == []


# --- runs that are still going -----------------------------------------------------
def _p5_block_step(monkeypatch, node):
    """Runs built from now on stop inside `node`. Returns (entered, release)."""
    entered, release = threading.Event(), threading.Event()

    class Slow(StubGraph):
        def stream(self, stream_input, config=None, stream_mode=None):
            for update in super().stream(stream_input, config=config, stream_mode=stream_mode):
                if node in update:
                    entered.set()
                    release.wait(10)
                yield update

    monkeypatch.setattr(worker, "BUILD_GRAPH", lambda checkpointer=None: Slow(checkpointer))
    return entered, release


def test_p5_delete_account_stops_a_run_parked_at_a_review(client):
    """Catches a parked run blocking the delete, its worker saving the log again, or another account's run stopped."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    hers, his = _start_run(client, alice), _start_run(client, bob)
    wait_for_gate(client, hers, alice)
    wait_for_gate(client, his, bob)
    run = registry.get(hers)
    assert _p5_delete(client, alice).status_code == 200
    assert not run["thread"].is_alive()
    assert (run["events"][-1]["type"], run["events"][-1]["reason"]) == ("run_stopped", registry.STOP_REASON)
    assert [p.name for p in config.RUNS_DIR.glob("*.json")] == [f"{his}.json"]
    assert set(StubGraph.CHECKPOINTS) == {his}
    assert (registry.get(his)["aborted"], registry.get(his)["done"]) == (False, False)


def test_p5_delete_account_erases_nothing_while_a_step_is_still_running(client, tmp_path, monkeypatch):
    """Catches data erased under a working step, which then writes it back, or a second try that never succeeds."""
    entered, release = _p5_block_step(monkeypatch, "jd_analysis")
    monkeypatch.setattr(account_delete, "STOP_WAIT_SECONDS", 0.1)
    token = issue_token(client, "alice")
    run_id = _start_run(client, token)
    run = registry.get(run_id)
    try:
        assert entered.wait(5)
        before = _p5_photo(tmp_path)
        resp = _p5_delete(client, token)
        assert (resp.status_code, resp.json()) == (503, {"detail": me_routes.RUN_STILL_ENDING})
        assert _p5_photo(tmp_path) == before
        assert client.get("/api/auth/me", headers=auth(token)).status_code == 200   # not left closing
    finally:
        release.set()
    finish(run_id)
    types = [e["type"] for e in run["events"]]
    assert types[-1] == "run_stopped" and "gate_wait" not in types       # it ended after the step it was in
    assert _p5_delete(client, token).status_code == 200
    assert _p5_files(tmp_path).keys() == {"logplane/audit.jsonl", "logplane/run.jsonl"}


def test_p5_delete_account_waits_for_an_approved_cv_to_be_saved_and_takes_it_too(client, monkeypatch):
    """Catches an accepted run being aborted, or its CV written just after the folder was erased."""
    entered, release = _p5_block_step(monkeypatch, "evaluation")
    token = issue_token(client, "alice")
    run_id = _start_run(client, token)
    run = registry.get(run_id)
    try:
        for n in range(1, 5):
            wait_for_gate(client, run_id, token, n=n)
            answer(client, run_id, token)
        assert entered.wait(5)
        real = run["thread"]

        def join(timeout=None):                                          # reached only once stopping it was decided
            release.set()
            real.join(timeout)

        run["thread"] = SimpleNamespace(join=join, is_alive=real.is_alive)
        assert _p5_delete(client, token).status_code == 200
    finally:
        release.set()
    assert run["aborted"] is False and run["events"][-1]["type"] == "run_done"
    export = run["events"][-1]["final"]["export"]                        # it was written before it was erased
    assert set(export) == {"md", "txt"} and not [p for p in export.values() if (config.OUTPUTS_DIR / p).exists()]
    assert list(config.RUNS_DIR.glob("*.json")) == []


# --- while an account is being deleted ----------------------------------------------
def test_p5_closing_account_is_refused_on_every_route_it_can_call(client, tmp_path):
    """Catches a route that still writes for an account being deleted, or a 401 that would sign the user out."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    pid = profile_of(alice)
    before = _p5_photo(tmp_path)
    assert user_accounts.begin_closing(pid)
    for route in sorted(USER_ROUTES | USER_ONLY_ROUTES):
        resp = _call(client, *route, token=alice)
        assert (resp.status_code, resp.json()) == (409, {"detail": user_accounts.CLOSING}), route
    assert _p5_photo(tmp_path) == before
    assert client.get("/api/auth/me", headers=auth(bob)).status_code == 200
    user_accounts.end_closing(pid)
    assert client.get("/api/auth/me", headers=auth(alice)).status_code == 200


def _p5_at_the_owner_lock(patch, pid, act):
    """Run `act` when a request, already past the sign-in check, comes to wait for this account's lock."""
    real = registry.owner_lock

    def owner_lock(owner):
        if owner == pid:
            act()
        return real(owner)

    patch.setattr(registry, "owner_lock", owner_lock)


def test_p5_closing_account_cannot_start_a_run_that_was_waiting_for_the_lock(client, tmp_path):
    """Catches a run started after the delete looked for runs to stop."""
    token = issue_token(client, "alice")
    pid = profile_of(token)
    before = _p5_photo(tmp_path)
    with pytest.MonkeyPatch.context() as patch:
        _p5_at_the_owner_lock(patch, pid, lambda: user_accounts.begin_closing(pid))
        resp = client.post("/api/runs", json={"job_description": "jd", "pace_seconds": 0}, headers=auth(token))
    assert (resp.status_code, resp.json()) == (409, {"detail": user_accounts.CLOSING})
    assert registry.live_for_owner(pid) == [] and BUILT == []
    assert _p5_photo(tmp_path) == before


@pytest.mark.parametrize("finished, status, detail", [
    (False, 409, user_accounts.CLOSING), (True, 404, "Unknown run")], ids=["being-deleted", "already-deleted"])
def test_p5_closing_account_cannot_resume_a_run_that_was_waiting_for_the_lock(client, finished, status, detail):
    """Catches a resume that puts a deleted run's worker, and with it the run's log, back."""
    token = issue_token(client, "alice")
    pid, run_id = profile_of(token), _parked_then_lost(client, token)
    log_file = config.RUNS_DIR / f"{run_id}.json"
    saved = log_file.read_bytes()

    def act():
        user_accounts.begin_closing(pid)
        if finished:
            log_file.unlink()

    with pytest.MonkeyPatch.context() as patch:
        _p5_at_the_owner_lock(patch, pid, act)
        resp = _resume(client, run_id, token)
    assert (resp.status_code, resp.json()) == (status, {"detail": detail})
    assert registry.get(run_id) is None
    assert not log_file.exists() if finished else log_file.read_bytes() == saved


def test_p5_closing_account_cannot_save_an_entry_already_past_the_sign_in_check(client, tmp_path, monkeypatch):
    """Catches an entry added after the delete swept the file: nobody could find or remove it again."""
    token = issue_token(client, "alice")
    pid = profile_of(token)
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(token))
    before = _p5_photo(tmp_path)
    real = profile_routes.update_json

    def update_json(*args, **kwargs):
        user_accounts.begin_closing(pid)
        return real(*args, **kwargs)

    monkeypatch.setattr(profile_routes, "update_json", update_json)
    resp = client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Rust"}}, headers=auth(token))
    assert (resp.status_code, resp.json()) == (409, {"detail": user_accounts.CLOSING})
    assert _p5_photo(tmp_path) == before


def test_p5_delete_account_twice_at_once_is_one_200_and_one_409(client, monkeypatch):
    """Catches two deletes running together, or the refused one lifting the first one's closing mark."""
    token = issue_token(client, "alice")
    pid = profile_of(token)
    inside, go_on = threading.Event(), threading.Event()
    real = registry.end_all_for

    def held(owner, wait_seconds):
        inside.set()
        go_on.wait(10)
        return real(owner, wait_seconds)

    monkeypatch.setattr(registry, "end_all_for", held)
    first = []
    thread = threading.Thread(target=lambda: first.append(_p5_delete(client, token)), daemon=True)
    thread.start()
    try:
        assert inside.wait(5)
        second = _p5_admin_delete(client, pid, "alice")                  # her own second call stops at the sign-in check
        assert (second.status_code, second.json()) == (409, {"detail": user_accounts.CLOSING})
        assert user_accounts.is_closing(pid)
    finally:
        go_on.set()
    thread.join(timeout=10)
    assert not thread.is_alive() and [r.status_code for r in first] == [200]
    assert [e["actor"] for e in _p5_deleted_lines()] == ["account"]
    assert user_accounts.is_closing(pid)                                 # still refuses a request signed in before it


# --- what a request already under way writes afterwards ---------------------------------
def _p5_write_late(pid):
    """One of each thing such a request can leave behind. Returns the paths that must go."""
    late = [config.CV_UPLOADS_DIR / pid / "cv" / "late.pdf", config.OUTPUTS_DIR / pid / "late.md"]
    for path in late:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"late")
    learning_store.append_feedback("document", {"feedback": "late"}, owner=pid)
    late.append(config.KB_LEARNING_DIR / "accounts" / pid)
    logplane.write("audit", event="user_logout", actor="account", profile_id=pid)
    entries = json.loads(profile_routes.MANUAL_ENTRIES.read_text(encoding="utf-8"))
    write_json(profile_routes.MANUAL_ENTRIES, [*entries, {"id": "late0001", "owner": pid, "section": "skills", "record": {}}])
    _p5_add_vector("skill:late0001", "late")
    return late


def test_p5_late_sweep_removes_what_was_written_after_the_delete(client, tmp_path, monkeypatch, _p5_sweeps):
    """Catches a late upload, line or entry staying for good, or the sweep taking the account_deleted line too."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    pid = profile_of(alice)
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(bob))
    assert _p5_delete(client, alice).status_code == 200
    before = _p5_photo(tmp_path)
    late = _p5_write_late(pid)
    ((sweep, args),) = _p5_sweeps
    assert args == (pid,)
    monkeypatch.setattr(account_delete, "SWEEP_AFTER_SECONDS", (0,))
    sweep(*args)
    assert not [p for p in late if p.exists()]
    assert _p5_photo(tmp_path) == before and len(_p5_deleted_lines()) == 1


@pytest.mark.parametrize("had_entry, asked", [(True, [1, 1]), (False, [])], ids=["entry", "no-entry"])
def test_p5_late_sweeps_ask_for_one_more_index_erase_at_the_end(client, monkeypatch, _p5_sweeps, had_entry, asked):
    """Catches a rewrite of the index file per sweep or for an account with nothing in it, or none after a rebuild (DEC-420)."""
    alice, slept = issue_token(client, "alice"), []
    if had_entry:
        client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(alice))
    assert _p5_delete(client, alice).status_code == 200
    assert ERASE_ASKED == asked[:1]
    ((sweep, args),) = _p5_sweeps
    monkeypatch.setattr(account_delete, "SWEEP_AFTER_SECONDS", (5, 60, 600))
    monkeypatch.setattr(account_delete, "time", SimpleNamespace(sleep=slept.append))
    sweep(*args)
    assert slept == [5, 55, 540] and ERASE_ASKED == asked


def test_p5_delete_account_takes_agent_memory_kept_under_its_token_id(client):
    """Catches what a run from before accounts taught the agents staying behind (DEC-420)."""
    alice, bob = (store.resolve_token(issue_token(client, name)) for name in ("alice", "bob"))
    for owner in (alice["id"], alice["profile_id"], bob["id"], bob["profile_id"]):
        learning_store.append_feedback("document", {"feedback": "ok"}, owner=owner)
    assert _p5_admin_delete(client, alice["profile_id"], "alice").status_code == 200
    left = sorted(p.name for p in (config.KB_LEARNING_DIR / "accounts").iterdir())
    assert left == sorted([bob["id"], bob["profile_id"]])


def test_p5_delete_account_that_failed_shows_the_user_that_it_began_not_who_asked(client):
    """Catches a failed admin delete hidden from the user, or naming the admin to them (DEC-421)."""
    alice = issue_token(client, "alice")
    with pytest.MonkeyPatch.context() as patch:
        _p5_break(patch, "uploads")
        assert _p5_admin_delete(client, profile_of(alice), "alice").status_code == 503
    (line,) = [e for e in audit_lines() if e["event"] == "account_delete_started"]
    assert line["actor"] != "account"                                    # on record for the admins
    mine = client.get("/api/logs/mine", headers=auth(alice)).json()["entries"]
    (seen,) = [e for e in mine if e["event"] == "account_delete_started"]
    assert seen["fields"] == {} and "actor" not in seen


def test_starting_the_server_finishes_what_a_restart_cut_off(monkeypatch):
    """Catches either clean-up written but never called at boot, or the erase run before the server is up (DEC-420, DEC-421)."""
    from backend.app import app

    asked = []
    monkeypatch.setattr(index_erase, "request", lambda **kwargs: asked.append(kwargs))
    config.VECTORDB_DIR.mkdir(parents=True, exist_ok=True)
    index_erase._marker().touch()
    for event in ("account_delete_started", "account_deleted"):
        logplane.write("audit", event=event, actor="account", profile_id="p-0000dead")
    with TestClient(app):
        assert asked == [{"after": index_erase.START_AFTER_SECONDS}]
        assert [e["event"] for e in audit_lines() if e["profile_id"] == "p-0000dead"] == ["account_deleted"]


def test_p5_late_sweep_goes_on_after_one_step_fails(client, monkeypatch, _p5_sweeps):
    """Catches an unreachable vector store keeping the late files and lines alive."""
    token, bob = issue_token(client, "alice"), issue_token(client, "bob")
    pid = profile_of(token)
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(bob))
    assert _p5_delete(client, token).status_code == 200
    late = _p5_write_late(pid)
    ((sweep, args),) = _p5_sweeps
    monkeypatch.setattr(account_delete, "SWEEP_AFTER_SECONDS", (0,))
    with pytest.MonkeyPatch.context() as patch:
        _p5_break(patch, "vectors")
        sweep(*args)
    assert not [p for p in late if p.exists()]
    assert [e["event"] for e in audit_lines() if e["profile_id"] == pid] == ["account_deleted"]


def test_p5_late_sweep_still_knows_the_vectors_of_a_first_try_that_failed(client, monkeypatch, _p5_sweeps):
    """Catches a vector an index rebuild brings back staying searchable: the retry no longer sees its file row."""
    token, bob = issue_token(client, "alice"), issue_token(client, "bob")
    pid = profile_of(token)
    ids = [client.post("/api/profile/entries", json={"section": "skills", "record": {"name": name}},
                       headers=auth(owner)).json()["id"] for name, owner in (("Go", token), ("Rust", bob))]
    with pytest.MonkeyPatch.context() as patch:
        _p5_break(patch, "uploads")                                      # the entries are gone by then
        assert _p5_delete(client, token).status_code == 503
    assert _p5_delete(client, token).status_code == 200
    _p5_add_vector(f"skill:{ids[0]}", "Go")                              # a rebuild that read the file before the delete
    ((sweep, args),) = _p5_sweeps
    monkeypatch.setattr(account_delete, "SWEEP_AFTER_SECONDS", (0,))
    sweep(*args)
    assert sorted(_p5_vectors()) == [f"skill:{ids[1]}"]
    assert pid not in account_delete._dropped                            # nothing is remembered after the last sweep


# =============================================================================
# User accounts and the admin console over HTTP (2026-12-23): /api/user/*,
# /api/admin/summary|tokens|accounts, the request queue's filters and refusals,
# and the account export. Covers B5, B7, DEC-265..283, DEC-287, DEC-297,
# DEC-351, DEC-352 and DEC-405.
# =============================================================================
import io
import zipfile

from backend.auth import admins, crypto
from backend.routes import me as me_routes

_ACC_PW = "correct horse 1"
_ACC_NEW_PW = "battery staple 2"
_ACC_PAST = "2020-01-01T00:00:00+00:00"
_ACC_LOGIN_FAILED = {"detail": "Wrong name or password."}


@pytest.fixture
def _acc_fast_kdf(monkeypatch):
    """Cheap password hashes. The dummy hash is made afresh too, or a cheap one would outlive the test."""
    monkeypatch.setattr(crypto, "PASSWORD_ITERATIONS", 1000)
    monkeypatch.setattr(crypto, "_DUMMY_HASH", None)


@pytest.fixture
def _acc_clock(monkeypatch):
    """The throttle's clock, moved by hand: _acc_clock[0] is now. The server's own clock is untouched."""
    now = [1000.0]
    monkeypatch.setattr(throttle, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


@pytest.fixture
def _acc_kdf_calls(_acc_fast_kdf, monkeypatch):
    """One item per password hash computed (the shared dummy hash is made first, so it is not counted)."""
    crypto._dummy_hash()
    calls, real = [], crypto._derive
    monkeypatch.setattr(crypto, "_derive", lambda *a: (calls.append(1), real(*a))[1])
    return calls


# Accounts are made at the store: no throttled door is used up and no audit line is written.
def _acc_password_account(name: str, password: str = _ACC_PW) -> dict:
    return store.approve_request(store.register_password_request(name, password)["id"])


def _acc_token_account(name: str) -> dict:
    """The approved token record, raw `token` included."""
    return store.approve_request(store.create_request(name)["id"])


def _acc_session(name: str, password: str = _ACC_PW) -> str:
    opened, reason = store.user_login(name, password)
    assert reason is None
    return opened["session"]


def _acc_admin_session(name: str = "boss") -> str:
    admins.create_admin(name, _ACC_PW)
    return admins.login(name, _ACC_PW)["session"]


def _acc_extra_token(account: dict, created: str, runs: int = 1, **columns) -> str:
    """One more token row on an account, which no store call makes while another is live. Returns its id."""
    with db.transaction() as conn:
        token_id = f"t-extra{conn.execute('SELECT COUNT(*) FROM tokens').fetchone()[0]:03d}"
        store._insert_token(conn, {"id": token_id, "token": f"RAW-{token_id}", "identifier": account["identifier"],
                                   "profile_id": account["profile_id"], "role": "user", "runs_remaining": runs,
                                   "created": created, "request_id": None}, runs)
        for column, value in columns.items():
            conn.execute(f"UPDATE tokens SET {column} = ? WHERE id = ?", (value, token_id))
    return token_id


def _acc_rows(table: str) -> list[dict]:
    with db.reading() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def _acc_token_row(token_id: str) -> dict:
    return next(t for t in _acc_rows("tokens") if t["id"] == token_id)


def _acc_sql(statement: str, values: tuple = ()) -> None:
    with db.transaction() as conn:
        conn.execute(statement, values)


def _acc_events(*names: str) -> list[tuple]:
    return [(e["event"], e["actor"], e["profile_id"], e["fields"]) for e in audit_lines() if e["event"] in names]


def _acc_login(client, name: str, password: str = _ACC_PW):
    return client.post("/api/user/login", json={"identifier": name, "password": password})


def _acc_keys(value) -> set[str]:
    """Every key at any depth of a JSON value."""
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _acc_keys(v)}
    return {k for v in value for k in _acc_keys(v)} if isinstance(value, list) else set()


def _acc_failing_audit(monkeypatch_context) -> None:
    """Only the lines that must be written fail, as on a full disk; the best-effort ones are swallowed anyway."""
    real = logplane.write

    def write(kind, **kw):
        if kw.get("critical"):
            raise OSError("no space left on device")
        real(kind, **kw)

    monkeypatch_context.setattr(logplane, "write", write)


# --- sign-up, sign-in, sign-out ------------------------------------------------------
def test_acc_user_a_password_signup_goes_from_register_to_a_run_to_logout(client, _acc_fast_kdf):
    """Catches a broken link anywhere on the way in, or a credential shown to the admin or left alive after logout."""
    sent = client.post("/api/user/register", json={"identifier": "Paula", "password": _ACC_PW, "note": "hello"})
    assert sent.status_code == 200 and sent.json() == {"ok": True, "status": "pending"}   # never signs in
    (row,) = client.get("/api/auth/requests", headers=auth(ADMIN)).json()["requests"]
    assert (row["identifier"], row["has_password"], row["status"]) == ("Paula", True, "pending")
    approved = client.post(f"/api/auth/requests/{row['id']}/approve", headers=auth(ADMIN))
    pid = approved.json()["profile_id"]
    assert approved.status_code == 200 and approved.json() == {
        "ok": True, "status": "approved", "password_account": True, "id": _acc_rows("tokens")[0]["id"],
        "identifier": "Paula", "profile_id": pid, "runs_remaining": config.DEFAULT_RUN_ALLOWANCE}
    login = _acc_login(client, " PAULA ")                                 # any spelling of the name
    assert login.status_code == 200 and set(login.json()) == {"session", "expires_at", "identity"}
    session = login.json()["session"]
    assert session.startswith("us_")
    assert client.get("/api/auth/me", headers=auth(session)).json() == login.json()["identity"]
    seed_cv(session)
    run_id = _start_run(client, session)
    wait_for_gate(client, run_id, session)
    assert registry.get(run_id)["owner"] == pid
    registry.abort(registry.get(run_id))
    finish(run_id)
    assert client.post("/api/user/logout", headers=auth(session)).json() == {"ok": True}
    gone = client.get("/api/auth/me", headers=auth(session))
    assert (gone.status_code, gone.json()) == (401, UNAUTHENTICATED)
    assert _acc_events("account_registered", "request_approved", "user_login_ok", "user_logout") == [
        ("account_registered", "anonymous", None, {"request_id": row["id"]}),
        ("request_approved", "admin:@token", pid, {"request_id": row["id"]}),
        ("user_login_ok", "account", pid, {}), ("user_logout", "account", pid, {})]


def test_acc_user_signup_answers_a_free_a_waiting_and_a_taken_name_alike(client, _acc_fast_kdf):
    """Catches the open sign-up telling a stranger which names have an account (DEC-267)."""
    _acc_password_account("taken")
    waiting = store.register_password_request("waiting", _ACC_PW)["id"]
    replies = [client.post("/api/user/register", json={"identifier": n, "password": _ACC_NEW_PW})
               for n in ("free", "WAITING", "Taken")]
    assert {(r.status_code, r.text) for r in replies} == {(200, replies[0].text)}
    assert len({frozenset(set(r.headers) - {"date"}) for r in replies}) == 1
    listed = client.get("/api/auth/requests?status=pending", headers=auth(ADMIN))
    by_name = {r["identifier"]: r for r in listed.json()["requests"]}      # the admin does see every claimant
    assert {n: r["same_name_pending"] for n, r in by_name.items()} == {"free": 0, "waiting": 1, "WAITING": 1, "Taken": 0}
    assert all(r["has_password"] for r in by_name.values()) and "pbkdf2" not in listed.text
    lines = json.dumps([e for e in audit_lines() if e["event"] == "account_registered"])
    assert "WAITING" not in lines and _ACC_NEW_PW not in lines
    # One of the two claimants gets the name; the other and "Taken" are refused, then rejected.
    assert client.post(f"/api/auth/requests/{by_name['WAITING']['id']}/approve", headers=auth(ADMIN)).status_code == 200
    for request_id in (waiting, by_name["Taken"]["id"]):
        refused = client.post(f"/api/auth/requests/{request_id}/approve", headers=auth(ADMIN))
        assert (refused.status_code, refused.json()["detail"]) == (409, "An account already exists for that name.")
    assert crypto.verify_password(_ACC_NEW_PW, user_accounts.password_hash(profile_of(_acc_session("waiting", _ACC_NEW_PW))))
    kept = {r["request_id"] for r in _acc_rows("request_passwords")}
    assert kept == {by_name["free"]["id"], waiting, by_name["Taken"]["id"]}   # a refused approval keeps the hash
    assert client.post(f"/api/auth/requests/{waiting}/reject", headers=auth(ADMIN)).status_code == 200
    assert waiting not in {r["request_id"] for r in _acc_rows("request_passwords")}
    assert _acc_events("request_rejected") == [("request_rejected", "admin:@token", None, {"request_id": waiting})]


@pytest.mark.parametrize("name, password, status", [
    ("", _ACC_PW, 400), ("Admin", _ACC_PW, 400), ("a:b", _ACC_PW, 400), ("Jose\u0301", _ACC_PW, 400),
    ("x" * 65, _ACC_PW, 400), ("x" * 257, _ACC_PW, 422), ("paula", "short-pw1", 400), ("paula", "p" * 129, 400),
], ids=["empty", "reserved", "colon", "accent", "65-chars", "257-chars", "9-char-password", "129-char-password"])
def test_acc_user_a_bad_signup_is_refused_queues_nothing_and_echoes_no_password(client, _acc_fast_kdf, name, password, status):
    """Catches a rule missing at the open door, or a refusal that repeats the typed password."""
    resp = client.post("/api/user/register", json={"identifier": name, "password": password})
    assert resp.status_code == status and password not in resp.text
    assert _acc_rows("requests") == [] and _acc_rows("request_passwords") == []
    assert _acc_events("account_registered") == []


def test_acc_user_a_full_signup_queue_is_a_503_and_leaves_topups_open(client, _acc_fast_kdf, monkeypatch):
    """Catches a full queue blamed on the name, or a sign-up flood that stops accounts asking for runs (#146.1)."""
    token = _acc_token_account("asker")["token"]
    monkeypatch.setattr(store, "MAX_PENDING", 1)
    store.register_password_request("first", _ACC_PW)
    for name in ("first", "second"):
        assert client.post("/api/user/register", json={"identifier": name, "password": _ACC_PW}).status_code == 503
    assert client.post("/api/auth/request-more", json={}, headers=auth(token)).status_code == 200


def test_acc_user_a_token_request_does_not_reveal_a_waiting_password_signup(client, _acc_fast_kdf):
    """Catches the older open form's duplicate message giving away what the sign-up form hides (DEC-267)."""
    store.register_password_request("zed", _ACC_PW)
    ask = lambda: client.post("/api/auth/request-access", json={"identifier": "ZED"}).status_code   # noqa: E731
    assert [ask(), ask()] == [200, 400]                                    # only its own duplicate is refused


def test_acc_user_signups_past_the_hourly_limit_are_a_429_with_the_wait_and_one_log_line(client, _acc_clock, monkeypatch):
    """Catches an open sign-up form with no limit, a refusal that hides how long to wait, or a log line per try."""
    monkeypatch.setattr(throttle.USER_REGISTER, "_ip_cap", (2, 2))
    ask = lambda: client.post("/api/user/register", json={"identifier": "", "password": _ACC_PW})   # noqa: E731
    got = [ask() for _ in range(4)]
    assert [r.status_code for r in got] == [400, 400, 429, 429]
    assert got[2].json() == {"detail": "Too many attempts. Try again later.", "retry_after": 3600}
    assert got[2].headers["retry-after"] == "3600"
    assert _acc_events("throttled") == [("throttled", "anonymous", None, {"route": "user_register", "by": "ip", "count": 2})]
    _acc_clock[0] += 3600
    assert ask().status_code == 400


def test_acc_user_every_failed_sign_in_reads_the_same_and_costs_one_hash(client, _acc_kdf_calls):
    """Catches an answer, or a missing password hash, that tells a guesser which names have an account."""
    for name in ("right", "lapsed", "revoked"):
        account = _acc_password_account(name)
        if name == "lapsed":
            _acc_sql("UPDATE tokens SET expires_at = ? WHERE id = ?", (_ACC_PAST, account["id"]))
        if name == "revoked":
            store.revoke_token(account["id"], by="t")
    _acc_token_account("tokenonly")
    store.register_password_request("waiting", _ACC_PW)
    tries = {"nobody": (_ACC_PW, "unknown"), "a:b": (_ACC_PW, "unknown"), "waiting": (_ACC_PW, "unknown"),
             "tokenonly": (_ACC_PW, "unknown"), "revoked": (_ACC_PW, "unknown"),
             "right": ("wrong horse 99", "wrong_password"), "lapsed": (_ACC_PW, "no_live_token")}
    for name, (password, _) in tries.items():
        del _acc_kdf_calls[:]
        resp = _acc_login(client, name, password)
        assert (resp.status_code, resp.json()) == (401, _ACC_LOGIN_FAILED), name
        assert len(_acc_kdf_calls) == 1, name
    assert _acc_events("user_login_failed") == [                           # the reason is the admin's, and names nobody
        ("user_login_failed", "anonymous", None, {"reason": why}) for _, why in tries.values()]
    assert _acc_rows("user_sessions") == []
    mine = client.get("/api/logs/mine", headers=auth(_acc_session("right"))).json()["entries"]
    assert "user_login_failed" not in {e["event"] for e in mine}


def test_acc_user_a_wrong_password_makes_the_next_try_wait_whether_or_not_the_name_exists(client, _acc_kdf_calls, _acc_clock):
    """Catches a guesser going at full speed, a 429 that reveals a name, or a sign-in that clears the guesser's count."""
    _acc_password_account("alice")
    del _acc_kdf_calls[:]
    refused = []
    for name in ("alice", "ghost"):
        assert _acc_login(client, name, "wrong horse 99").status_code == 401
        refused.append(_acc_login(client, name))                           # the right password, too soon
    assert len(_acc_kdf_calls) == 2                                        # the refused tries hashed nothing
    for resp in refused:
        assert (resp.status_code, resp.json()["retry_after"], resp.headers["retry-after"]) == (429, 1, "1")
    assert refused[0].text == refused[1].text
    _acc_clock[0] += 1
    assert [_acc_login(client, "alice").status_code for _ in range(2)] == [200, 200]   # and no new wait after it
    assert _acc_login(client, "alice", "wrong horse 99").status_code == 401
    _acc_clock[0] += 1
    assert _acc_login(client, "alice").status_code == 429                  # the second guess waits 2 s, not 1
    assert _acc_events("throttled") == [
        ("throttled", "anonymous", None, {"route": "user_login", "by": "name", "count": 1})] * 2   # one per name


def test_acc_user_a_malformed_body_never_comes_back_with_the_password_in_it(client, _acc_fast_kdf):
    """Catches the default 422, which repeats the whole body it could not read (DEC-272)."""
    _acc_password_account("alice")
    session, secret = _acc_session("alice"), "typed-secret-9"
    refused = [
        client.post("/api/user/login", json={"password": secret}),
        client.post("/api/user/login", json={"identifier": "x" * 257, "password": secret}),
        client.post("/api/user/register", json={"password": secret}),
        client.post("/api/user/password", json={"current": secret}, headers=auth(session)),
        client.post("/api/user/password", json={"new": [secret]}, headers=auth(session)),
        client.post("/api/admin/login", json={"password": secret}),
        client.post("/api/auth/login", json={"token": [secret]}),
    ]
    for resp in refused:
        assert resp.status_code == 422 and secret not in resp.text, resp.request.url
        assert not {"input", "ctx"} & _acc_keys(resp.json()), resp.request.url


def test_acc_user_logout_ends_only_the_session_it_is_given(client, _acc_fast_kdf):
    """Catches a logout that ends a token or another device, refuses a stale copy, or logs a sign-out twice."""
    pid = _acc_password_account("alice")["profile_id"]
    here, there, stale = _acc_session("alice"), _acc_session("alice"), _acc_session("alice")
    token = _acc_token_account("bob")["token"]
    _acc_sql("UPDATE user_sessions SET expires_at = ? WHERE sid_hash = ?", (_ACC_PAST, crypto.hash_secret(stale)))
    for headers in ({}, auth("us_never-made"), auth(token), auth(here), auth(here), auth(stale), auth(stale)):
        resp = client.post("/api/user/logout", headers=headers)
        assert (resp.status_code, resp.json()) == (200, {"ok": True})
    assert [client.get("/api/auth/me", headers=auth(c)).status_code for c in (here, stale, there, token)] == [401, 401, 200, 200]
    assert _acc_events("user_logout") == [("user_logout", "account", pid, {})] * 2   # `here` once, the expired one once


def test_acc_user_the_policy_shown_to_a_signup_form_is_the_one_enforced(client):
    """Catches a form that accepts a password the server then refuses, or the reverse."""
    body = client.get("/api/user/policy").json()
    assert set(body) == {"password_min", "password_max", "name_max", "name_charset"}
    for length, ok in ((body["password_min"], True), (body["password_max"], True),
                       (body["password_min"] - 1, False), (body["password_max"] + 1, False)):
        if ok:
            crypto.check_password_policy("x" * length)
        else:
            with pytest.raises(crypto.PasswordError):
                crypto.check_password_policy("x" * length)
    assert store.create_request("n" * body["name_max"])["status"] == "pending"
    with pytest.raises(store.AuthError):
        store.create_request("n" * (body["name_max"] + 1))


# --- who a session is ---------------------------------------------------------------------
def test_acc_user_me_says_how_the_caller_signed_in(client, _acc_fast_kdf):
    """Catches the account page offering "change password" to someone who has none, or the reverse."""
    holder = _acc_token_account("holder")
    _acc_password_account("alice")
    login = _acc_login(client, "alice").json()
    by_token = client.get("/api/user/me", headers=auth(holder["token"])).json()
    by_session = client.get("/api/user/me", headers=auth(login["session"])).json()
    assert by_token == {**store.identity_of(holder), "via": "token", "expires_at": None, "has_password": False}
    assert by_session == {**login["identity"], "via": "session", "expires_at": login["expires_at"], "has_password": True}
    boss = client.get("/api/auth/me", headers=auth(_acc_admin_session())).json()
    assert boss == {"identifier": "boss", "role": "admin", "runs_remaining": None,
                    "token_id": store.ADMIN_TOKEN_ID, "profile_id": store.ADMIN_PROFILE_ID}


def test_acc_user_and_admin_sessions_never_open_each_others_routes(client, _acc_fast_kdf):
    """Catches a password session reaching the console, or an admin session writing as an account it is not."""
    pid = _acc_password_account("alice")["profile_id"]
    user, admin = _acc_session("alice"), _acc_admin_session()
    before = _auth_store()
    for route in sorted(ADMIN_ROUTES):
        assert _call(client, *route, token=user).status_code == 403, route
    for route in sorted(USER_ONLY_ROUTES):
        assert _call(client, *route, token=admin).status_code == 403, route
    assert _auth_store() == before
    who = [(actor, profile) for _, actor, profile, _ in _acc_events("forbidden")]
    assert who == [("account", pid)] * len(ADMIN_ROUTES) + [("admin:boss", store.ADMIN_PROFILE_ID)] * len(USER_ONLY_ROUTES)


def test_acc_user_a_session_reaches_its_own_account_and_no_other(client, _acc_fast_kdf):
    """Catches a session keyed on itself instead of the account: old work gone, or another account's shown."""
    alice, bob = _acc_token_account("alice"), _acc_password_account("bob")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(alice["token"]))
    client.put("/api/user/state", json={"state": {"tab": "runs"}}, headers=auth(alice["token"]))
    seed_cv(alice["token"])
    registry.save_log({"id": "r-alice", "job_description": "jd", "mode": "offline", "started": "2026-12-01T00:00:00+00:00",
                       "owner": alice["profile_id"], "token_id": alice["id"], "cv": None, "sample_cv": False, "events": []})
    user_accounts.set_password(alice["profile_id"], _ACC_PW)
    seen = {}
    for name in ("alice", "bob"):
        get = lambda path, h=auth(_acc_session(name)): client.get(path, headers=h)   # noqa: E731
        seen[name] = ([e["record"]["name"] for e in get("/api/profile/entries").json()["entries"]],
                      (get("/api/profile/cv").json()["cv"] or {}).get("id"),
                      [r["id"] for r in get("/api/runs").json()["runs"]],
                      get("/api/user/state").json()["state"], get("/api/runs/r-alice/log").status_code)
    assert seen == {"alice": (["Go"], "seededcv0001", ["r-alice"], {"tab": "runs"}, 200), "bob": ([], None, [], {}, 403)}


def test_acc_user_a_topup_asked_from_a_session_lands_on_the_newest_live_token(client, _acc_fast_kdf):
    """Catches runs added to a token the session does not spend (DEC-265)."""
    account = _acc_password_account("alice")
    newest = _acc_extra_token(account, "2099-01-01T00:00:00+00:00")
    session = _acc_session("alice")
    asked = client.post("/api/auth/request-more", json={}, headers=auth(session))
    assert (asked.status_code, asked.json()["token_id"]) == (200, newest)
    assert client.post("/api/auth/request-more", json={}, headers=auth(session)).status_code == 400   # one at a time
    assert client.post(f"/api/auth/requests/{asked.json()['id']}/approve", headers=auth(ADMIN)).status_code == 200
    assert _acc_token_row(newest)["runs_remaining"] == 1 + config.DEFAULT_RUN_ALLOWANCE == runs_left(client, session)
    assert _acc_token_row(account["id"])["runs_remaining"] == config.DEFAULT_RUN_ALLOWANCE


# --- /user/password -------------------------------------------------------------------------
def test_acc_user_password_a_token_sets_the_first_one_and_never_replaces_it(client, _acc_kdf_calls):
    """Catches a leaked token taking an account over by replacing its password (DEC-270)."""
    holder, other = _acc_token_account("tess"), _acc_password_account("alice")
    post = lambda new: client.post("/api/user/password", json={"new": new}, headers=auth(holder["token"]))   # noqa: E731
    del _acc_kdf_calls[:]
    assert post("short-pw1").status_code == 400 and _acc_kdf_calls == []
    first = post(_ACC_PW)
    assert (first.status_code, first.json()) == (200, {"ok": True, "reauth_required": False})
    assert client.get("/api/auth/me", headers=auth(holder["token"])).status_code == 200   # still signed in
    del _acc_kdf_calls[:]
    assert post(_ACC_NEW_PW).status_code == 409 and _acc_kdf_calls == []   # refused before the costly part
    assert crypto.verify_password(_ACC_PW, user_accounts.password_hash(holder["profile_id"]))
    assert _acc_login(client, "tess").json()["identity"]["profile_id"] == holder["profile_id"]
    assert _acc_events("user_password_set") == [("user_password_set", "account", holder["profile_id"], {})]
    assert crypto.verify_password(_ACC_PW, user_accounts.password_hash(other["profile_id"]))


def test_acc_user_password_an_account_nobody_can_type_the_name_of_gets_none(client, _acc_kdf_calls):
    """Catches a password saved for an old account whose name the sign-in form refuses: it could never be used."""
    _acc_sql("INSERT INTO tokens (id, token_hash, identifier, runs_remaining) VALUES ('t-0000001d', ?, 'admin', 2)",
             (crypto.hash_secret("LEGACY-ODD-NAME"),))
    resp = client.post("/api/user/password", json={"new": _ACC_PW}, headers=auth("LEGACY-ODD-NAME"))
    assert resp.status_code == 400 and "no sign-in name" in resp.json()["detail"]
    assert _acc_kdf_calls == [] and _acc_rows("user_credentials") == []


def test_acc_user_password_first_ones_past_the_limit_are_a_429_before_the_hash(client, _acc_clock, _acc_kdf_calls,
                                                                               monkeypatch):
    """Catches a pile of tokens used to keep the server busy hashing, or a refused try using up the shared limit."""
    monkeypatch.setattr(config, "THROTTLE_TRUST_IP", False, raising=False)
    first, second = _acc_token_account("tess"), _acc_token_account("omar")
    post = lambda who, new=_ACC_PW: client.post("/api/user/password", json={"new": new}, headers=auth(who["token"]))   # noqa: E731
    for _ in range(29):                                                  # all but one of the 30 a minute
        assert throttle.PASSWORD_SET.begin(None, "testclient").allowed
    assert post(first, "short-pw1").status_code == 400                   # hashes nothing, so it takes no place
    assert post(first).status_code == 200
    del _acc_kdf_calls[:]
    for _ in range(2):
        refused = post(second)
        assert (refused.status_code, refused.json()["retry_after"], refused.headers["retry-after"]) == (429, 60, "60")
    assert _acc_kdf_calls == [] and not user_accounts.has_password(second["profile_id"])
    assert _acc_events("throttled") == [("throttled", "account", second["profile_id"],
                                         {"route": "user_password_set", "by": "ip", "count": 30})]   # one line, not two
    _acc_clock[0] += 60
    assert post(second).status_code == 200


@pytest.mark.parametrize("end", ["revoke_token", "reissue_token"])
def test_acc_user_password_set_with_a_token_that_dies_meanwhile_is_not_kept(client, _acc_fast_kdf, monkeypatch, end):
    """Catches a leaker's password landing just after the admin ended the leaked token (DEC-269)."""
    holder = _acc_token_account("tess")
    real, ended = crypto.hash_password, []

    def hashed_while_the_admin_acts(password):
        result = real(password)
        ended.append(getattr(store, end)(holder["id"], by="t"))
        return result

    monkeypatch.setattr(crypto, "hash_password", hashed_while_the_admin_acts)
    resp = client.post("/api/user/password", json={"new": _ACC_PW}, headers=auth(holder["token"]))
    assert len(ended) == 1
    assert (resp.status_code, resp.json()) == (401, UNAUTHENTICATED)
    assert _acc_rows("user_credentials") == [] and _acc_events("user_password_set") == []


def test_acc_user_password_change_ends_every_session_of_that_account_only(client, _acc_fast_kdf):
    """Catches a stolen session surviving the owner's new password, or a change that signs other people out."""
    pid = _acc_password_account("alice")["profile_id"]
    _acc_password_account("bob")
    here, there, bob = _acc_session("alice"), _acc_session("alice"), _acc_session("bob")
    post = lambda **body: client.post("/api/user/password", json=body, headers=auth(here))   # noqa: E731
    assert post(new=_ACC_NEW_PW).status_code == 400                        # the current one is required
    assert post(new=_ACC_PW, current=_ACC_PW).status_code == 400           # and must really change
    assert post(new="short-pw1", current=_ACC_PW).status_code == 400
    assert client.get("/api/auth/me", headers=auth(there)).status_code == 200   # nothing ended so far
    done = post(new=_ACC_NEW_PW, current=_ACC_PW)
    assert (done.status_code, done.json()) == (200, {"ok": True, "reauth_required": True})
    assert [client.get("/api/auth/me", headers=auth(s)).status_code for s in (here, there, bob)] == [401, 401, 200]
    login = _acc_login(client, "alice", _ACC_NEW_PW)
    assert login.status_code == 200 and _acc_login(client, "alice", _ACC_PW).status_code == 401
    assert _acc_events("user_password_changed") == [("user_password_changed", "account", pid, {"sessions_ended": 2})]
    mine = client.get("/api/logs/mine", headers=auth(login.json()["session"])).json()["entries"]
    assert {"sessions_ended": 2} in [e["fields"] for e in mine if e["event"] == "user_password_changed"]


def test_acc_user_password_three_wrong_guesses_end_the_session(client, _acc_fast_kdf, _acc_clock):
    """Catches a stolen session used to guess the password without end, or without slowing the sign-in door."""
    pid = _acc_password_account("alice")["profile_id"]
    stolen, own = _acc_session("alice"), _acc_session("alice")
    stored = user_accounts.password_hash(pid)
    guess = lambda: client.post("/api/user/password", json={"new": _ACC_NEW_PW, "current": "wrong horse 99"},   # noqa: E731
                                headers=auth(stolen))
    assert guess().status_code == 400
    too_soon = guess()
    assert (too_soon.status_code, too_soon.json()["retry_after"]) == (429, 1)   # not counted as a guess
    _acc_clock[0] += 1
    second = guess()
    assert second.status_code == 400 and "has been ended" not in second.json()["detail"]
    _acc_clock[0] += 2
    third = guess()
    assert third.status_code == 400 and "has been ended" in third.json()["detail"]
    ended = guess()
    assert (ended.status_code, ended.json()) == (401, UNAUTHENTICATED)
    assert client.get("/api/auth/me", headers=auth(own)).status_code == 200    # the owner's other session stays
    assert user_accounts.password_hash(pid) == stored
    at_the_door = _acc_login(client, "alice")
    assert (at_the_door.status_code, at_the_door.json()["retry_after"]) == (429, 4)   # the same count guards both
    assert _acc_events("user_session_locked", "user_password_changed") == [("user_session_locked", "account", pid, {})]
    assert _acc_events("throttled") == [
        ("throttled", "account", pid, {"route": "user_password", "by": "name", "count": 1})]


# --- /user/state --------------------------------------------------------------------------------
def test_acc_user_state_round_trips_and_is_bounded_in_bytes(client):
    """Catches a limit counted in characters, a refused save that wipes the old one, or one account's state in another."""
    alice, bob = _acc_token_account("alice"), _acc_token_account("bob")
    put = lambda state, who=alice: client.put("/api/user/state", json={"state": state}, headers=auth(who["token"]))   # noqa: E731
    get = lambda who: client.get("/api/user/state", headers=auth(who["token"])).json()   # noqa: E731
    assert get(alice) == {"state": {}, "updated": None}
    fits = {"k": "é" * 2044}                                               # {"k":""} is 8 bytes, an é is 2: 4096
    saved = put(fits)
    assert saved.status_code == 200 and set(saved.json()) == {"updated"}
    assert get(alice) == {"state": fits, "updated": saved.json()["updated"]}
    over = put({"k": "é" * 2044 + "a"})
    assert over.status_code == 422 and "4097" in over.json()["detail"]
    assert put(["not", "an", "object"]).status_code == 422
    for number in ("NaN", "Infinity"):                                     # sent raw: a client library may refuse it
        resp = client.put("/api/user/state", content='{"state": {"x": %s}}' % number,
                          headers={**auth(alice["token"]), "Content-Type": "application/json"})
        assert resp.status_code == 422, number
    assert get(alice) == {"state": fits, "updated": saved.json()["updated"]}
    assert put({"tab": "kb"}, bob).status_code == 200
    assert (get(alice)["state"], get(bob)["state"]) == (fits, {"tab": "kb"})
    assert _acc_events("user_state_saved")[0] == ("user_state_saved", "account", alice["profile_id"], {"bytes": 4096})


def test_acc_user_state_saves_are_logged_at_most_once_per_window(client, monkeypatch):
    """Catches a client saving in a loop filling the audit log (#146.2), or one account silencing another's line."""
    now = [5000.0]
    monkeypatch.setattr(user_auth, "time", SimpleNamespace(monotonic=lambda: now[0]))
    alice, bob = _acc_token_account("alice"), _acc_token_account("bob")

    def save(who, tab):
        assert client.put("/api/user/state", json={"state": {"tab": tab}}, headers=auth(who["token"])).status_code == 200
        return [line[2] for line in _acc_events("user_state_saved")]

    a, b = alice["profile_id"], bob["profile_id"]
    assert save(alice, "one") == [a]
    now[0] += user_auth.STATE_AUDIT_WINDOW_SECONDS - 1
    assert save(alice, "two") == [a]
    assert save(bob, "one") == [a, b]
    assert user_accounts.get_state(a)["state"] == {"tab": "two"}           # saved all the same
    now[0] += 1
    assert save(alice, "three") == [a, b, a]


# --- the request queue ------------------------------------------------------------------------------
def test_acc_requests_filters_narrow_the_list_and_refuse_an_unknown_value(client, _acc_fast_kdf):
    """Catches a mistyped filter answered with an empty list, which reads as "nothing is waiting"."""
    approved = store.create_request("ana")
    ana = store.approve_request(approved["id"])
    topup = store.create_topup_request(store.identity_of(ana))
    with_password = store.register_password_request("ben", _ACC_PW)
    rejected = store.reject_request(store.create_request("cyd")["id"])
    get = lambda query="": client.get(f"/api/auth/requests{query}", headers=auth(ADMIN))   # noqa: E731
    ids = lambda query: {r["id"] for r in get(query).json()["requests"]}   # noqa: E731
    assert get().json() == {"requests": store.list_requests()} and len(get().json()["requests"]) == 4
    assert ids("?status=pending") == {topup["id"], with_password["id"]}
    assert ids("?kind=topup") == {topup["id"]}
    assert ids("?kind=signup") == {approved["id"], with_password["id"], rejected["id"]}
    assert ids("?status=pending&kind=signup") == {with_password["id"]}
    assert ids("?status=rejected&kind=topup") == set()
    for query in ("?status=waiting", "?kind=other", "?status=", "?status=pending&kind=Topup"):
        assert get(query).status_code == 400, query
    assert [r["identifier"] for r in get().json()["requests"] if r["has_password"]] == ["ben"]
    assert "pbkdf2" not in get().text


def test_acc_requests_an_unknown_id_is_a_404_and_a_decided_one_a_409(client):
    """Catches a mistyped id reported as already decided (DEC-297), or a decided request changing its mind."""
    done = store.create_request("ana")
    store.reject_request(done["id"])
    before = _auth_store()
    for action in ("approve", "reject"):
        unknown = client.post(f"/api/auth/requests/nope/{action}", headers=auth(ADMIN))
        assert (unknown.status_code, unknown.json()) == (404, {"detail": "No such request."})
        assert client.post(f"/api/auth/requests/{done['id']}/{action}", headers=auth(ADMIN)).status_code == 409
    assert _auth_store() == before and _acc_events("request_approved", "request_rejected") == []


def test_acc_a_token_pasted_with_spaces_and_a_newline_signs_in(client):
    """Catches a pasted token refused for the line break copied with it (DEC-297)."""
    tok = _acc_token_account("ana")
    resp = client.post("/api/auth/login", json={"token": f"  {tok['token']}\n"})
    assert resp.status_code == 200 and resp.json() == store.identity_of(tok)
    assert _acc_events("login_ok", "login_failed") == [("login_ok", "account", tok["profile_id"], {})]


def test_acc_a_password_signup_whose_approval_cannot_be_logged_stays_waiting(client, _acc_fast_kdf, monkeypatch):
    """Catches an account made with no record of who approved it, or its password lost in the refusal (DEC-287)."""
    request_id = store.register_password_request("ana", _ACC_PW)["id"]
    before = _auth_store()
    with monkeypatch.context() as m:
        _acc_failing_audit(m)
        resp = client.post(f"/api/auth/requests/{request_id}/approve", headers=auth(ADMIN))
    assert resp.status_code == 503 and "nothing was approved" in resp.json()["detail"]
    assert _auth_store() == before
    assert client.post(f"/api/auth/requests/{request_id}/approve", headers=auth(ADMIN)).status_code == 200
    assert _acc_session("ana")                                             # signs in with the password chosen at sign-up
    assert [line[3] for line in _acc_events("request_approved")] == [{"request_id": request_id}]


# --- the console: what it shows ---------------------------------------------------------------------------
def _acc_population() -> dict[str, dict]:
    """One account per token state, a reissued one, and three requests waiting."""
    people = {n: _acc_token_account(n) for n in ("active", "spent", "unknown", "expired", "revoked", "replaced")}
    _acc_sql("UPDATE tokens SET runs_remaining = 0 WHERE id = ?", (people["spent"]["id"],))
    _acc_sql("UPDATE tokens SET runs_remaining = NULL, runs_allowed = NULL WHERE id = ?", (people["unknown"]["id"],))
    _acc_sql("UPDATE tokens SET expires_at = ? WHERE id = ?", (_ACC_PAST, people["expired"]["id"]))
    store.revoke_token(people["revoked"]["id"], by="cli")
    people["new"] = store.reissue_token(people["replaced"]["id"], by="cli")
    user_accounts.set_password(people["active"]["profile_id"], _ACC_PW)
    store.create_topup_request(store.identity_of(people["active"]))
    store.create_request("waiting one")
    store.register_password_request("waiting two", _ACC_PW)
    return people


def test_acc_console_the_summary_counts_each_token_once_by_its_state(client, _acc_fast_kdf):
    """Catches a reissued account counted as two active tokens, or a badge that misses a kind of request."""
    _acc_population()
    lines = len(audit_lines())
    body = client.get("/api/admin/summary", headers=auth(ADMIN)).json()
    assert body.pop("generated_at")
    assert body == {"limits": {"max_grant_runs": store.MAX_GRANT_RUNS, "max_runs_balance": store.MAX_RUNS_BALANCE},
                    "requests": {"pending_signup": 2, "pending_topup": 1},
                    "tokens": {"active": 2, "used_up": 2, "revoked": 2, "expired": 1}, "accounts": 6}
    assert len(audit_lines()) == lines                                     # polled: it must not fill the log


def test_acc_console_token_rows_show_state_and_runs_and_filter_by_both(client, _acc_fast_kdf):
    """Catches a filter that disagrees with the state shown, a missing run total, or a search that matches a hash."""
    people = _acc_population()
    get = lambda **params: client.get("/api/admin/tokens", params=params, headers=auth(ADMIN))   # noqa: E731
    body = get().json()
    assert (body["total"], len(body["tokens"]), body["next_cursor"]) == (7, 7, None)
    rows = {r["id"]: r for r in body["tokens"]}
    assert set(rows[people["new"]["id"]]) == {
        "id", "prefix", "identifier", "profile_id", "role", "status", "runs_remaining", "runs_allowed", "created",
        "last_used_at", "expires_at", "revoked_at", "revoked_by"}
    want = {"active": ("active", 2, 2), "spent": ("used-up", 0, 2), "unknown": ("used-up", None, None),
            "expired": ("expired", 2, 2), "revoked": ("revoked", 2, 2), "replaced": ("revoked", 0, None), "new": ("active", 2, 2)}
    assert {n: (rows[p["id"]]["status"], rows[p["id"]]["runs_remaining"], rows[p["id"]]["runs_allowed"])
            for n, p in people.items()} == want
    for status in store.TOKEN_STATUSES:
        found = get(status=status).json()
        assert {r["id"] for r in found["tokens"]} == {people[n]["id"] for n, w in want.items() if w[0] == status}, status
        assert found["total"] == len(found["tokens"])
    ids = lambda q: {r["id"] for r in get(q=q).json()["tokens"]}           # noqa: E731
    active = people["active"]
    assert ids("ＡＣＴＩＶＥ") == ids(active["id"]) == {active["id"]}           # any spelling of the name, or the id
    assert active["id"] in ids(active["token"][:6])
    assert ids(_acc_token_row(active["id"])["token_hash"]) == ids(active["token"]) == set()
    assert get(status="used_up").status_code == get(cursor="not-a-cursor").status_code == 400


def test_acc_console_account_rows_describe_the_token_a_session_would_spend(client, _acc_fast_kdf):
    """Catches a row built from an old or dead token: the admin would read the wrong balance (DEC-405)."""
    people = _acc_population()
    get = lambda **params: client.get("/api/admin/accounts", params=params, headers=auth(ADMIN))   # noqa: E731
    body = get().json()
    assert (body["total"], body["next_cursor"]) == (6, None)
    rows = {r["display"]: r for r in body["accounts"]}
    row = lambda live, left, allowed, total, live_count, pending=0, password=False: {   # noqa: E731
        "live_token_id": live and people[live]["id"], "runs_remaining": left, "runs_allowed": allowed,
        "tokens_total": total, "tokens_live": live_count, "pending_requests": pending, "has_password": password}
    want = {"active": row("active", 2, 2, 1, 1, pending=1, password=True), "spent": row("spent", 0, 2, 1, 1),
            "unknown": row("unknown", None, None, 1, 1), "expired": row(None, None, None, 1, 0),
            "revoked": row(None, None, None, 1, 0), "replaced": row("new", 2, 2, 2, 1)}
    for name, expected in want.items():
        got = rows[name]
        assert (got.pop("profile_id"), got.pop("display")) == (people[name]["profile_id"], name)
        assert got.pop("created") and got == expected, name
    pid = people["spent"]["profile_id"]
    assert [r["profile_id"] for r in get(q=pid.upper()).json()["accounts"]] == [pid]
    assert [r["display"] for r in get(q="RePlaCed").json()["accounts"]] == ["replaced"]
    assert get(cursor="not-a-cursor").status_code == 400


@pytest.mark.parametrize("path, rows, key, table", [
    ("/api/admin/tokens", "tokens", "id", "tokens"), ("/api/admin/accounts", "accounts", "profile_id", "profiles")])
def test_acc_console_paging_shows_every_row_once_while_new_ones_arrive(client, path, rows, key, table):
    """Catches rows lost where several share a time, repeated when one is added, or an empty last page (DEC-280)."""
    for name in ("one", "two", "three", "four"):
        _acc_token_account(name)
    _acc_sql(f"UPDATE {table} SET created = '2020-12-01T00:00:00+00:00'")
    _acc_sql(f"UPDATE {table} SET created = '2020-11-01T00:00:00+00:00' WHERE rowid = 4")
    ids = [r[key] for r in _acc_rows(table)]
    get = lambda **params: client.get(path, params=params, headers=auth(ADMIN)).json()   # noqa: E731
    first = get(limit=2)
    assert [r[key] for r in first[rows]] == [ids[2], ids[1]] and first["total"] == 4
    _acc_token_account("late")                                             # lands above the first page
    second = get(limit=2, cursor=first["next_cursor"])
    assert [r[key] for r in second[rows]] == [ids[0], ids[3]] and second["next_cursor"] is None
    assert len(get(limit=0)[rows]) == 1 and len(get(limit=10_000)[rows]) == 5   # clamped, not refused


def _acc_console_replies(client) -> tuple[dict[str, object], list[str]]:
    """One good reply from every route that shows accounts or hands out a credential, and the raw credentials in them."""
    call = lambda method, path, **body: client.request(method, path, headers=auth(ADMIN),   # noqa: E731
                                                       **({"json": body} if method == "POST" else {}))
    _acc_password_account("alice")
    _acc_admin_session()
    replies = {"approve": call("POST", f"/api/auth/requests/{store.create_request('ana')['id']}/approve"),
               "user login": _acc_login(client, "alice"),
               "admin login": client.post("/api/admin/login", json={"username": "boss", "password": _ACC_PW}),
               "issue": call("POST", "/api/admin/tokens", identifier="ben", runs=3)}
    issued = replies["issue"].json()
    replies["grant"] = call("POST", f"/api/admin/accounts/{issued['profile_id']}/grant-runs", runs=1)
    replies["reissue"] = call("POST", f"/api/admin/tokens/{issued['token_id']}/reissue")
    replies["revoke"] = call("POST", f"/api/admin/tokens/{replies['reissue'].json()['token_id']}/revoke")
    for name in ("summary", "tokens", "accounts"):
        replies[name] = call("GET", f"/api/admin/{name}")
    raw = [replies[n].json()["token"] for n in ("approve", "issue", "reissue")]
    raw += [replies[n].json()["session"] for n in ("user login", "admin login")]
    return replies, raw


def test_acc_console_replies_are_never_cached_and_hold_no_stored_secret(client, _acc_fast_kdf):
    """Catches a hash or salt in any reply, a raw token outside the one that made it, or a cacheable credential."""
    replies, raw = _acc_console_replies(client)
    replies["requests"] = client.get("/api/auth/requests", headers=auth(ADMIN))
    stored = [t["token_hash"] for t in _acc_rows("tokens")] + [c["pw_hash"] for c in _acc_rows("user_credentials")]
    stored += [s["sid_hash"] for t in ("user_sessions", "admin_sessions") for s in _acc_rows(t)]
    assert len(stored) == 8                                                # 4 tokens, 1 password, 3 sessions
    minting = ("approve", "issue", "reissue")
    for name, resp in replies.items():
        assert resp.status_code in (200, 201), (name, resp.text)
        assert name == "requests" or resp.headers["cache-control"] == "no-store", name
        keys = _acc_keys(resp.json())
        assert not {"token_hash", "pw_hash", "sid_hash", "salt", "identifier_norm"} & keys, name
        assert ("token" in keys) == (name in minting), name
        assert not [s for s in stored if s in resp.text], name
        assert len([r for r in raw if r in resp.text]) == (name in minting + ("user login", "admin login")), name
    log = json.dumps(audit_lines())
    assert not [s for s in raw + stored if s in log]


def test_acc_console_run_totals_stay_out_of_the_users_and_one_time_replies(client, _acc_fast_kdf):
    """Catches runs_allowed added to a reply whose shape is fixed (DEC-405: the two admin lists only)."""
    replies, raw = _acc_console_replies(client)
    replies["me"] = client.get("/api/auth/me", headers=auth(raw[0]))
    replies["user me"] = client.get("/api/user/me", headers=auth(raw[3]))
    assert replies["me"].status_code == replies["user me"].status_code == 200
    assert {n for n, r in replies.items() if "runs_allowed" in _acc_keys(r.json())} == {"tokens", "accounts"}


# --- the console: what it changes --------------------------------------------------------------------------
def test_acc_console_issue_makes_a_new_account_with_a_working_token(client):
    """Catches a token that does not sign in, a run count other than the one asked for, or an unlogged issue."""
    resp = client.post("/api/admin/tokens", json={"identifier": "  Ana   Silva ", "runs": 5}, headers=auth(ADMIN))
    assert resp.status_code == 201
    body = resp.json()
    assert set(body) == {"token", "token_id", "profile_id", "identifier", "runs_remaining"}
    assert (body["identifier"], body["runs_remaining"]) == ("Ana Silva", 5)
    me = client.get("/api/auth/me", headers=auth(body["token"])).json()
    assert me == {"identifier": "Ana Silva", "role": "user", "runs_remaining": 5, "token_id": body["token_id"],
                  "profile_id": body["profile_id"]}
    assert _acc_events("token_issued") == [
        ("token_issued", "admin:@token", body["profile_id"], {"token_id": body["token_id"], "runs": 5})]
    mine = client.get("/api/logs/mine", headers=auth(body["token"])).json()["entries"]
    assert [(e["event"], e["fields"]) for e in mine] == [("token_issued", {"runs": 5})]   # which token, and who, stay hidden


def test_acc_console_issue_refuses_what_it_should_and_writes_nothing(client):
    """Catches a typed name attached to an existing account, or a run count that slips past the limits (DEC-277)."""
    taken = _acc_token_account("Ana Silva")
    before = _auth_store()
    for body, status in [
        ({"runs": 1}, 422), ({"identifier": "ben", "profile_id": taken["profile_id"], "runs": 1}, 422),
        ({"identifier": "ben"}, 422), ({"identifier": "ben", "runs": True}, 422), ({"identifier": "ben", "runs": "5"}, 422),
        ({"identifier": "ben", "runs": 2.0}, 422), ({"identifier": "ben", "runs": 0}, 400),
        ({"identifier": "ben", "runs": store.MAX_GRANT_RUNS + 1}, 400), ({"identifier": "", "runs": 1}, 400),
        ({"identifier": "ROOT", "runs": 1}, 400), ({"identifier": "a:b", "runs": 1}, 400),
        ({"identifier": "bén", "runs": 1}, 400),
        ({"identifier": "ANA  silva", "runs": 1}, 409), ({"profile_id": "p-00000000", "runs": 1}, 404),
        ({"profile_id": taken["profile_id"], "runs": 1}, 409),
    ]:
        resp = client.post("/api/admin/tokens", json=body, headers=auth(ADMIN))
        assert resp.status_code == status, (body, resp.status_code, resp.text)
    assert taken["id"] in resp.json()["detail"]                            # the last one names the live token
    assert _auth_store() == before and _acc_events("token_issued") == []


def test_acc_console_issue_to_a_locked_out_account_keeps_it_and_settles_its_topups(client):
    """Catches a second account for the same person, or a waiting top-up nobody could ever approve (DEC-277)."""
    ana, bob = _acc_token_account("Ana"), _acc_token_account("Bob")
    newer = _acc_extra_token(ana, "2026-12-02T00:00:00+00:00")
    asks = [store.create_topup_request({**store.identity_of(ana), "token_id": t}) for t in (ana["id"], newer)]
    his = store.create_topup_request(store.identity_of(bob))
    for ask, day in zip(asks, ("01", "02")):
        _acc_sql("UPDATE requests SET created = ? WHERE id = ?", (f"2026-12-{day}T00:00:00+00:00", ask["id"]))
    for token_id in (ana["id"], newer):
        store.revoke_token(token_id, by="t")
    resp = client.post("/api/admin/tokens", json={"profile_id": ana["profile_id"], "runs": 1}, headers=auth(ADMIN))
    body = resp.json()
    assert resp.status_code == 201 and set(body) == {"token", "token_id", "profile_id", "identifier", "runs_remaining"}
    assert (body["profile_id"], body["identifier"]) == (ana["profile_id"], "Ana") and len(_acc_rows("profiles")) == 2
    requests = {r["id"]: (r["status"], r["token_id"]) for r in _acc_rows("requests") if r["kind"] == "topup"}
    assert requests == {asks[0]["id"]: ("rejected", ana["id"]), asks[1]["id"]: ("pending", body["token_id"]),
                        his["id"]: ("pending", bob["id"])}
    assert _acc_events("request_rejected") == [
        ("request_rejected", "admin:@token", ana["profile_id"], {"request_id": asks[0]["id"]})]
    assert client.post(f"/api/auth/requests/{asks[1]['id']}/approve", headers=auth(ADMIN)).status_code == 200
    assert runs_left(client, body["token"]) == 1 + config.DEFAULT_RUN_ALLOWANCE


def test_acc_console_reissue_moves_the_account_to_a_new_token(client, _acc_fast_kdf):
    """Catches a reissue that loses the runs or the saved work, or leaves the old token or password working (DEC-221)."""
    ana, bob = _acc_token_account("Ana"), _acc_token_account("Bob")
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Go"}}, headers=auth(ana["token"]))
    user_accounts.set_password(ana["profile_id"], _ACC_PW)
    session = _acc_session("Ana")
    store.consume_run(ana["id"])
    ask = store.create_topup_request(store.identity_of(ana))
    resp = client.post(f"/api/admin/tokens/{ana['id']}/reissue", headers=auth(ADMIN))
    body = resp.json()
    new, new_id = body.pop("token"), body.pop("token_id")
    assert resp.status_code == 200 and body == {"profile_id": ana["profile_id"], "identifier": "Ana", "runs_remaining": 1,
                                                "replaced": ana["id"], "had_password": True}
    assert [client.get("/api/auth/me", headers=auth(c)).status_code for c in (ana["token"], session, new, bob["token"])] \
        == [401, 401, 200, 200]
    assert _acc_login(client, "Ana").status_code == 401
    assert [e["record"]["name"] for e in client.get("/api/profile/entries", headers=auth(new)).json()["entries"]] == ["Go"]
    row = _acc_token_row(new_id)
    assert (row["runs_remaining"], row["runs_allowed"]) == (1, 2)
    assert client.post(f"/api/auth/requests/{ask['id']}/approve", headers=auth(ADMIN)).status_code == 200   # it moved too
    assert runs_left(client, new) == 1 + config.DEFAULT_RUN_ALLOWANCE
    assert _acc_events("token_reissued") == [
        ("token_reissued", "admin:@token", ana["profile_id"], {"token_id": ana["id"], "new_token_id": new_id})]


def test_acc_console_reissue_refuses_a_token_already_replaced(client):
    """Catches a second click making a second live token with no runs, by reissuing a revoked or expired one (DEC-283)."""
    ana, bob = _acc_token_account("Ana"), _acc_token_account("Bob")
    live = store.reissue_token(ana["id"], by="t")["id"]
    _acc_sql("UPDATE tokens SET expires_at = ? WHERE id = ?", (_ACC_PAST, bob["id"]))
    his_live = _acc_extra_token(bob, "2026-12-02T00:00:00+00:00")
    before = _auth_store()
    for token_id, status, says in ((ana["id"], 409, live), (bob["id"], 409, his_live), ("t-nope", 404, "No such token."),
                                   (store.ADMIN_TOKEN_ID, 409, "environment")):
        resp = client.post(f"/api/admin/tokens/{token_id}/reissue", headers=auth(ADMIN))
        assert resp.status_code == status and says in resp.json()["detail"], token_id
    assert _auth_store() == before and _acc_events("token_reissued") == []


@pytest.mark.parametrize("action", ["issue", "issue-existing", "reissue"])
def test_acc_console_a_token_that_cannot_be_logged_is_not_made(client, _acc_fast_kdf, monkeypatch, action):
    """Catches a credential made with no record, or a failed reissue that already ended the old token (DEC-279)."""
    ana, gone = _acc_token_account("Ana"), _acc_token_account("Gone")
    user_accounts.set_password(ana["profile_id"], _ACC_PW)
    session = _acc_session("Ana")
    store.revoke_token(gone["id"], by="t")
    path, body, made = {
        "issue": ("/api/admin/tokens", {"identifier": "ben", "runs": 1}, 201),
        "issue-existing": ("/api/admin/tokens", {"profile_id": gone["profile_id"], "runs": 1}, 201),
        "reissue": (f"/api/admin/tokens/{ana['id']}/reissue", None, 200)}[action]
    before = _auth_store()
    with monkeypatch.context() as m:
        _acc_failing_audit(m)
        resp = client.post(path, json=body, headers=auth(ADMIN))
    assert resp.status_code == 503 and "nothing was issued" in resp.json()["detail"]
    assert _auth_store() == before
    assert store.resolve_token(ana["token"])["id"] == store.resolve_token(session)["id"] == ana["id"]
    assert client.post(path, json=body, headers=auth(ADMIN)).status_code == made
    assert len(_acc_events("token_issued", "token_reissued")) == 1


def test_acc_console_revoke_signs_the_holder_out_now(client, _acc_fast_kdf):
    """Catches a revoked token, or a password set with it, still working on the next request (DEC-269, DEC-282)."""
    ana, bob = _acc_token_account("Ana"), _acc_token_account("Bob")
    user_accounts.set_password(ana["profile_id"], _ACC_PW)
    session = _acc_session("Ana")
    resp = client.post(f"/api/admin/tokens/{ana['id']}/revoke", headers=auth(ADMIN))
    body = resp.json()
    assert resp.status_code == 200 and set(body) == {"ok", "revoked", "had_password"} and body["had_password"] is True
    assert (body["revoked"]["id"], body["revoked"]["profile_id"]) == (ana["id"], ana["profile_id"])
    assert "had_password" not in body["revoked"] and "token" not in _acc_keys(body)
    seen = [client.get("/api/auth/me", headers=auth(c)).status_code for c in (ana["token"], session, bob["token"])]
    assert seen == [401, 401, 200]
    assert _acc_token_row(ana["id"])["revoked_by"] == "admin:@token"
    before = _auth_store()
    for token_id, status in ((ana["id"], 409), ("t-nope", 404), (store.ADMIN_TOKEN_ID, 409)):
        assert client.post(f"/api/admin/tokens/{token_id}/revoke", headers=auth(ADMIN)).status_code == status, token_id
    assert _auth_store() == before
    assert _acc_events("token_revoked") == [("token_revoked", "admin:@token", ana["profile_id"], {"token_id": ana["id"]})]


def test_acc_console_grant_adds_runs_the_holder_can_see(client):
    """Catches a grant that lands on another account, or that its holder cannot see in their own log (DEC-278)."""
    ana, bob = _acc_token_account("Ana"), _acc_token_account("Bob")
    resp = client.post(f"/api/admin/accounts/{ana['profile_id']}/grant-runs", json={"runs": 5}, headers=auth(ADMIN))
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "profile_id": ana["profile_id"], "token_id": ana["id"], "runs_remaining": 7}
    assert (runs_left(client, ana["token"]), runs_left(client, bob["token"])) == (7, 2)
    assert _acc_events("runs_granted") == [
        ("runs_granted", "admin:@token", ana["profile_id"], {"token_id": ana["id"], "runs": 5})]
    mine = client.get("/api/logs/mine", headers=auth(ana["token"])).json()["entries"]
    assert [(e["event"], e["fields"]) for e in mine] == [("runs_granted", {"runs": 5})]


def test_acc_console_grant_refuses_what_could_not_be_spent_or_was_mistyped(client):
    """Catches runs granted to a dead token, to one of two at random, or past the ceiling (DEC-278)."""
    ana, two, dead, rich = (_acc_token_account(n) for n in ("Ana", "Two", "Dead", "Rich"))
    second = _acc_extra_token(two, "2026-12-02T00:00:00+00:00")
    store.revoke_token(dead["id"], by="t")
    _acc_sql("UPDATE tokens SET runs_remaining = ? WHERE id = ?", (store.MAX_RUNS_BALANCE - 1, rich["id"]))
    ask = store.create_topup_request(store.identity_of(rich))
    before = _auth_store()
    grant = lambda who, runs: client.post(f"/api/admin/accounts/{who}/grant-runs", json={"runs": runs},   # noqa: E731
                                          headers=auth(ADMIN))
    for who, runs, status in ((ana, 0, 400), (ana, -1, 400), (ana, store.MAX_GRANT_RUNS + 1, 400), (ana, True, 422),
                              (ana, "5", 422), (ana, None, 422), (dead, 1, 409), (two, 1, 409), (rich, 2, 409)):
        assert grant(who["profile_id"], runs).status_code == status, (who["identifier"], runs)
    named = grant(two["profile_id"], 1).json()["detail"]
    assert two["id"] in named and second in named
    assert grant("p-00000000", 1).status_code == 404
    assert client.post(f"/api/auth/requests/{ask['id']}/approve", headers=auth(ADMIN)).status_code == 409   # same ceiling
    assert _auth_store() == before and _acc_events("runs_granted", "request_approved") == []
    assert grant(rich["profile_id"], 1).json()["runs_remaining"] == store.MAX_RUNS_BALANCE   # up to it, not past it


def test_acc_console_every_change_names_the_admin_who_made_it(client, _acc_fast_kdf):
    """Catches a change logged as just "admin", or a filter on "admin" that misses the named ones (DEC-279, DEC-281)."""
    boss = auth(_acc_admin_session())
    post = lambda path, body=None: client.post(path, json=body, headers=boss).json()   # noqa: E731
    issued = post("/api/admin/tokens", {"identifier": "ben", "runs": 1})
    post(f"/api/admin/accounts/{issued['profile_id']}/grant-runs", {"runs": 1})
    new = post(f"/api/admin/tokens/{issued['token_id']}/reissue")
    post(f"/api/admin/tokens/{new['token_id']}/revoke")
    post(f"/api/auth/requests/{store.create_request('cyd')['id']}/approve")
    post(f"/api/auth/requests/{store.create_request('dee')['id']}/reject")
    changes = ("token_issued", "runs_granted", "token_reissued", "token_revoked", "request_approved", "request_rejected")
    assert [(event, actor) for event, actor, _, _ in _acc_events(*changes)] == [(c, "admin:boss") for c in changes]
    assert {t["revoked_by"] for t in _acc_rows("tokens")} == {"admin:boss", None}
    for actor in ("admin", "admin:@token", "administrator", "cli", "account"):   # "admin" is how old lines say it
        logplane.write("audit", event="login_ok", actor=actor)
    found = lambda actor: [e["actor"] for e in client.get(   # noqa: E731
        "/api/admin/logs", params={"actor": actor, "events": ",".join(("login_ok", *changes))}, headers=boss).json()["entries"]]
    assert sorted(found("admin")) == sorted(["admin", "admin:@token"] + ["admin:boss"] * len(changes))
    assert found("admin:@token") == ["admin:@token"] and found("cli") == ["cli"]


# --- the account's own export ----------------------------------------------------------------------------------
def _acc_export(client, credential: str) -> dict[str, bytes]:
    resp = client.get("/api/me/export", headers=auth(credential))
    assert resp.status_code == 200, resp.text
    assert (resp.headers["content-type"], resp.headers["cache-control"]) == ("application/zip", "no-store")
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert len(zf.namelist()) == len(set(zf.namelist()))
        return {name: zf.read(name) for name in zf.namelist()}


def _acc_vault(client, name: str) -> dict:
    """A token account with a CV, an entry, a run with a saved CV (and a crafted path in its record)."""
    account = _acc_token_account(name)
    pid, token = account["profile_id"], account["token"]
    seed_cv(token)
    client.post("/api/profile/entries", json={"section": "skills", "record": {"name": f"{name}-skill"}}, headers=auth(token))
    saved = config.OUTPUTS_DIR / pid / f"{name}.md"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(f"{name}-document", encoding="utf-8")
    (config.OUTPUTS_DIR.parent / "outside.txt").write_text("outside-the-folder", encoding="utf-8")
    registry.save_log({"id": f"r-{name}", "job_description": f"{name}-jd", "mode": "offline",
                       "started": "2026-12-01T00:00:00+00:00", "owner": pid, "token_id": account["id"], "cv": None,
                       "sample_cv": False, "events": [{"type": "run_done", "final": {"export": {
                           "md": f"{pid}/{name}.md", "txt": "../outside.txt"}}}]})
    return account


def test_acc_export_holds_everything_of_one_account_and_nothing_of_another(client, _acc_fast_kdf):
    """Catches the download missing a store it promises, or carrying another account's data or any credential."""
    ana, bob = _acc_vault(client, "ana"), _acc_vault(client, "bob")
    client.put("/api/user/state", json={"state": {"tab": "ana-tab"}}, headers=auth(ana["token"]))
    user_accounts.set_password(ana["profile_id"], _ACC_PW)
    for account, word in ((ana, "ana-lesson"), (bob, "bob-lesson")):
        learning_store.append_feedback("document", {"run_id": "r-1", "feedback": word}, owner=account["profile_id"])
    learning_store.append_feedback("document", {"feedback": "a shared example"})
    session = _acc_session("ana")
    files = _acc_export(client, session)                                   # by password: the same account as the token
    assert set(files) == {"account.json", "profile_entries.json", "cv/index.json", "cv/seededcv0001.pdf",
                          "runs/r-ana.json", "documents/ana.md", "agent_memory.json", "ui_state.json",
                          "logs.json"}
    assert json.loads(files["account.json"])["profile_id"] == ana["profile_id"]
    assert [e["record"]["name"] for e in json.loads(files["profile_entries.json"])] == ["ana-skill"]
    assert json.loads(files["ui_state.json"])["state"] == {"tab": "ana-tab"}
    assert files["documents/ana.md"] == b"ana-document"
    memory = json.loads(files["agent_memory.json"])
    assert list(memory) == ["document"] and [r["feedback"] for r in memory["document"]["feedback"]] == ["ana-lesson"]
    everything = b"\n".join(files.values())
    secrets = [ana["token"], session, bob["profile_id"], "bob-", "outside-the-folder", "pbkdf2",
               *(t["token_hash"] for t in _acc_rows("tokens"))]
    assert not [s for s in secrets if s.encode() in everything]
    assert "ui_state.json" not in _acc_export(client, bob["token"])        # nothing saved, so no empty file (#145.8)
    assert [(actor, pid) for _, actor, pid, _ in _acc_events("account_exported")] == [
        ("account", ana["profile_id"]), ("account", bob["profile_id"])]


def test_acc_export_with_damaged_agent_memory_still_holds_the_rest_and_says_so(client):
    """Catches one half-written line costing the account its whole export (DEC-420)."""
    ana = _acc_vault(client, "ana")
    learning_store.append_feedback("document", {"feedback": "ok"}, owner=ana["profile_id"])
    path = config.KB_LEARNING_DIR / "accounts" / ana["profile_id"] / "document" / "feedback.jsonl"
    path.write_text(path.read_text(encoding="utf-8") + '{"half', encoding="utf-8")
    files = _acc_export(client, ana["token"])
    memory = json.loads(files["agent_memory.json"])
    assert "1 damaged part" in memory["error"]                               # one line is missing, not all of it (DEC-715)
    assert "ok" in [r["feedback"] for r in memory["document"]["feedback"]]
    assert files["documents/ana.md"] == b"ana-document" and "logs.json" in files


def test_acc_export_by_an_admin_is_the_admins_own_account_only(client):
    """Catches an admin's export widening to everyone's data, as the admin's lists do."""
    _acc_vault(client, "ana")
    files = _acc_export(client, ADMIN)
    assert set(files) == {"account.json", "profile_entries.json", "logs.json"}
    assert json.loads(files["profile_entries.json"]) == [] and b"ana-" not in b"\n".join(files.values())
    assert [(actor, pid) for _, actor, pid, _ in _acc_events("account_exported")] == [("admin:@token", store.ADMIN_PROFILE_ID)]


def test_acc_export_holds_the_whole_log_past_one_page(client):
    """Catches the export stopping at the log's page limit without saying so (DEC-281)."""
    ana, bob = _acc_token_account("ana"), _acc_token_account("bob")
    count = logplane.MAX_LIMIT + 3
    logplane.LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (logplane.LOG_DIR / "audit.jsonl").open("a", encoding="utf-8") as fh:
        for i in range(count * 2):
            fh.write(json.dumps({"ts": f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}+00:00", "kind": "audit", "event": "login_ok",
                                 "profile_id": (ana, bob)[i % 2]["profile_id"], "run_id": None, "actor": "account",
                                 "fields": {}}) + "\n")
    log = json.loads(_acc_export(client, ana["token"])["logs.json"])
    assert len(log["entries"]) == count and log["next_cursor"] is None


def test_acc_export_too_large_is_a_413_and_not_logged_as_done(client, monkeypatch):
    """Catches an export that takes the server's memory, or a log line for a file nobody received."""
    ana = _acc_vault(client, "ana")
    monkeypatch.setattr(me_routes, "MAX_EXPORT_BYTES", 600)
    resp = client.get("/api/me/export", headers=auth(ana["token"]))
    assert resp.status_code == 413 and "ana-skill" not in resp.text
    assert _acc_events("account_exported") == []


# =============================================================================
# Admin sign-in, audit actors, stream tickets, and the runs' stop / resume /
# supersede / save rules, over HTTP (B3, B4, B6, B8, B2, DEC-205..354), plus the
# Build-Profile entry and search fixes. The graph is still the stub; `_run_hold`
# stops it inside one step, so every race is staged, never waited for.
# =============================================================================
import sqlite3

from backend.auth import admins, crypto
from backend.jsonstore import read_json
from backend.routes import runs as runs_routes

_RUN_PASSWORD = "first pass phrase"
_RUN_NEW_PASSWORD = "second pass phrase"
_RUN_PAST = "2026-01-01T00:00:00+00:00"
_RUN_BUSY = "Too many attempts. Try again later."


@pytest.fixture
def _run_admins(client, monkeypatch):
    """The client, with two password admins (ann, ben). Real hashing at 1000 rounds; the cached dummy hash is put back."""
    monkeypatch.setattr(crypto, "PASSWORD_ITERATIONS", 1000)
    monkeypatch.setattr(crypto, "_DUMMY_HASH", None)
    for name in ("ann", "ben"):
        admins.create_admin(name, _RUN_PASSWORD)
    return client


def _run_throttle_clock(monkeypatch) -> SimpleNamespace:
    """Only the throttle sees this clock: its own name `time` is replaced, never the global module."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(throttle, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def _run_sign_in(client, name="ann", password=_RUN_PASSWORD):
    return client.post("/api/admin/login", json={"username": name, "password": password})


def _run_session(client, name="ann") -> str:
    resp = _run_sign_in(client, name)
    assert resp.status_code == 200, resp.text
    return resp.json()["session"]


def _run_change(client, session, current, new=_RUN_NEW_PASSWORD):
    return client.post("/api/admin/password", json={"current": current, "new": new}, headers=auth(session))


def _run_audit(*events) -> list[dict]:
    return [e for e in audit_lines() if e["event"] in events]


def _run_no_log(monkeypatch, tmp_path) -> None:
    """Every log-plane write fails from here on."""
    (tmp_path / "blocker").write_text("x", encoding="utf-8")
    monkeypatch.setattr(logplane, "LOG_DIR", tmp_path / "blocker" / "logplane")


# --- admin sign-in over HTTP (B4) ------------------------------------------------
def test_admin_login_opens_the_console_as_that_named_admin(_run_admins):
    """Catches a sign-in reply that loses a field the UI reads, may be cached, or is logged as an unnamed admin."""
    client = _run_admins
    resp = _run_sign_in(client)
    body = resp.json()
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    assert set(body) == {"session", "username", "expires_at", "identity"} and body["username"] == "ann"
    assert body["identity"] == {"identifier": "ann", "role": "admin", "runs_remaining": None,
                                "token_id": store.ADMIN_TOKEN_ID, "profile_id": store.ADMIN_PROFILE_ID}
    assert client.get("/api/auth/requests", headers=auth(body["session"])).status_code == 200
    assert client.get("/api/admin/me", headers=auth(body["session"])).json() == {
        "username": "ann", "display": "ann", "via": "session", "expires_at": body["expires_at"]}
    assert client.get("/api/admin/me", headers=auth(ADMIN)).json() == {
        "username": "admin", "display": "admin", "via": "admin_token", "expires_at": None}
    assert [(e["event"], e["actor"], e["profile_id"]) for e in audit_lines()] == [("admin_login_ok", "admin:ann", None)]
    assert body["session"] not in json.dumps(audit_lines())


def test_admin_login_says_the_same_for_a_wrong_name_and_a_wrong_password(_run_admins, monkeypatch):
    """Catches a reply that tells which admin names exist, or a refused retry that still costs a password hash."""
    client, clock, checks = _run_admins, _run_throttle_clock(monkeypatch), []
    real = crypto.check_password
    monkeypatch.setattr(crypto, "check_password", lambda p, s: checks.append(1) or real(p, s))
    wrong = [_run_sign_in(client, name, "typed by mistake") for name in ("ann", "nobody")]
    assert [(r.status_code, r.json()) for r in wrong] == [(401, {"detail": "Wrong name or password."})] * 2
    retried = [_run_sign_in(client, name) for name in ("ann", "nobody", "ann")]       # ann's real password: still too soon
    assert [(r.status_code, r.json(), r.headers["retry-after"]) for r in retried] == [
        (429, {"detail": _RUN_BUSY, "retry_after": 1}, "1")] * 3
    assert len(checks) == 2
    clock.now += 1
    assert _run_sign_in(client).status_code == 200
    lines = audit_lines()
    line = {"route": "admin_login", "by": "name", "count": 1}
    assert [(e["event"], e["actor"], e["fields"]) for e in lines] == [
        ("admin_login_failed", "anonymous", {}), ("admin_login_failed", "anonymous", {}),
        ("throttled", "anonymous", line), ("throttled", "anonymous", line), ("admin_login_ok", "admin:ann", {})]
    assert not any(typed in json.dumps(lines) for typed in ("nobody", "typed by mistake", "testclient"))


def test_admin_logout_ends_one_session_and_logs_it_once(_run_admins):
    """Catches a logout that signs out another admin, leaves the session usable, or logs a stale copy again."""
    client = _run_admins
    ann, stale, ben = _run_session(client), _run_session(client), _run_session(client, "ben")
    with db.transaction() as conn:
        conn.execute("UPDATE admin_sessions SET expires_at = ? WHERE sid_hash = ?", (_RUN_PAST, crypto.hash_secret(stale)))
    replies = [client.post("/api/admin/logout", headers=h) for h in (auth(ann), auth(ann), auth(stale), auth("made-up"), {})]
    assert {(r.status_code, r.json()["ok"]) for r in replies} == {(200, True)}
    assert [e["actor"] for e in _run_audit("admin_logout")] == ["admin:ann", "admin:ann"]      # the live and the expired one
    dead = client.get("/api/admin/me", headers=auth(ann))
    assert (dead.status_code, dead.json()) == (401, UNAUTHENTICATED)
    assert client.get("/api/admin/me", headers=auth(ben)).status_code == 200


def test_admin_password_change_signs_that_admin_out_everywhere(_run_admins):
    """Catches a stolen session surviving a password change, or the break-glass token 'changing' a password."""
    client = _run_admins
    here, elsewhere, ben = _run_session(client), _run_session(client), _run_session(client, "ben")
    refused = _run_change(client, ADMIN, _RUN_PASSWORD)
    assert refused.status_code == 403 and "has no password" in refused.json()["detail"]
    changed = _run_change(client, here, _RUN_PASSWORD)
    assert (changed.status_code, changed.json()) == (200, {"ok": True, "reauth_required": True})
    assert [client.get("/api/admin/me", headers=auth(s)).status_code for s in (here, elsewhere, ben)] == [401, 401, 200]
    assert _run_sign_in(client, password=_RUN_NEW_PASSWORD).status_code == 200
    assert _run_sign_in(client).status_code == 401                           # the old one is gone
    assert [(e["actor"], e["fields"]) for e in _run_audit("admin_password_changed")] == [("admin:ann", {"sessions_ended": 2})]


def test_admin_password_three_wrong_guesses_end_the_session(_run_admins, monkeypatch):
    """Catches a stolen session used to guess the real password without limit (DEC-222)."""
    client, clock = _run_admins, _run_throttle_clock(monkeypatch)
    ann, ben = _run_session(client), _run_session(client, "ben")
    replies = []
    for wait in (0, 1, 2):                                                   # each guess waits out the name's delay
        clock.now += wait
        replies.append(_run_change(client, ann, "a wrong guess"))
    assert [r.status_code for r in replies] == [400] * 3                     # never 401: the UI signs out on that
    assert [r.json()["detail"] for r in replies[:2]] == ["The current password is not correct."] * 2
    assert "this session has been ended" in replies[2].json()["detail"]
    assert client.get("/api/admin/me", headers=auth(ann)).status_code == 401
    assert client.get("/api/admin/me", headers=auth(ben)).status_code == 200
    assert [e["actor"] for e in _run_audit("admin_session_locked")] == ["admin:ann"]
    assert _run_audit("admin_password_changed") == []
    clock.now += 4
    assert _run_sign_in(client).status_code == 200                           # the password itself was not touched


def test_admin_password_guesses_and_the_login_form_share_one_wait(_run_admins, monkeypatch):
    """Catches the password form as a second, unthrottled place to guess (DEC-262)."""
    client, checks = _run_admins, []
    _run_throttle_clock(monkeypatch)
    ann = _run_session(client)
    short = _run_change(client, ann, _RUN_PASSWORD, new="short")
    assert short.status_code == 400 and "at least" in short.json()["detail"]
    assert _run_sign_in(client).status_code == 200                           # a right password costs no wait
    assert _run_change(client, ann, "a wrong guess").status_code == 400
    monkeypatch.setattr(crypto, "check_password", lambda p, s: checks.append(1) or False)
    again, login = _run_change(client, ann, _RUN_PASSWORD), _run_sign_in(client)
    assert [(r.status_code, r.json()) for r in (again, login)] == [(429, {"detail": _RUN_BUSY, "retry_after": 1})] * 2
    assert again.headers["retry-after"] == "1" and checks == []              # refused before any hash
    assert [(e["actor"], e["fields"]) for e in _run_audit("throttled")] == [
        ("admin:ann", {"route": "admin_password", "by": "name", "count": 1})]


def test_admin_break_glass_still_answers_who_it_is_when_the_database_is_damaged(client, monkeypatch):
    """Catches the emergency token depending on the very file it is there to repair (DEC-213)."""
    def damaged():
        raise sqlite3.DatabaseError("file is not a database")

    with monkeypatch.context() as m:
        m.setattr(db, "reading", damaged)
        m.setattr(db, "transaction", damaged)
        resp = client.get("/api/admin/me", headers=auth(ADMIN))
    assert resp.status_code == 200 and resp.json()["via"] == "admin_token"


@pytest.mark.parametrize("door, path, body, route", [
    ("REQUEST_ACCESS", "/api/auth/request-access", lambda i: {"identifier": f"person {i}"}, "request_access"),
    ("TOKEN_LOGIN", "/api/auth/login", lambda i: {"token": f"guess-{i}"}, "token_login"),
])
def test_throttle_open_doors_answer_429_and_log_it_once(client, monkeypatch, door, path, body, route):
    """Catches an open form that can be flooded, or a flood that floods the log too."""
    monkeypatch.setattr(getattr(throttle, door), "_ip_cap", (2, 2))
    replies = [client.post(path, json=body(i)) for i in range(4)]
    assert 429 not in [r.status_code for r in replies[:2]]
    for resp in replies[2:]:
        assert resp.status_code == 429 and resp.json()["detail"] == _RUN_BUSY
        assert resp.headers["retry-after"] == str(resp.json()["retry_after"]) != "0"
    (line,) = _run_audit("throttled")
    assert (line["actor"], line["profile_id"], line["fields"]) == ("anonymous", None, {"route": route, "by": "ip", "count": 2})
    assert len(store.list_requests()) == (2 if door == "REQUEST_ACCESS" else 0)                # the refused ones queued nothing


# --- approvals (B8, DEC-287, DEC-297) ----------------------------------------------
def test_approval_is_not_made_when_its_audit_line_cannot_be_written(client, monkeypatch, tmp_path):
    """Catches a token or runs handed out with no record of who approved them."""
    alice = issue_token(client, "alice")
    topup = client.post("/api/auth/request-more", json={}, headers=auth(alice)).json()["id"]
    signup = client.post("/api/auth/request-access", json={"identifier": "bob"}).json()["id"]
    with monkeypatch.context() as m:
        _run_no_log(m, tmp_path)
        replies = [client.post(f"/api/auth/requests/{i}/approve", headers=auth(ADMIN)) for i in (signup, topup)]
    assert [(r.status_code, r.json()) for r in replies] == [
        (503, {"detail": "Could not record the audit entry, so nothing was approved. Try again."})] * 2
    assert {r["id"]: r["status"] for r in store.list_requests() if r["id"] in (signup, topup)} == {
        signup: "pending", topup: "pending"}
    assert runs_left(client, alice) == 2 and len(_auth_store()["tokens"]) == 1 and len(_auth_store()["profiles"]) == 1
    again = client.post(f"/api/auth/requests/{signup}/approve", headers=auth(ADMIN))
    assert again.status_code == 200 and again.headers["cache-control"] == "no-store"           # it carries a raw token
    assert client.get("/api/auth/me", headers=auth(again.json()["token"])).status_code == 200


def test_approval_of_a_topup_for_a_revoked_token_says_what_to_do_and_waits(client):
    """Catches runs approved onto a token whose holder gets 401 everywhere, or a refusal with no way out."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    topup = client.post("/api/auth/request-more", json={}, headers=auth(alice)).json()["id"]
    _drop_token(alice)
    resp = client.post(f"/api/auth/requests/{topup}/approve", headers=auth(ADMIN))
    assert resp.status_code == 409 and "Reissue it in Tokens" in resp.json()["detail"]
    assert next(r for r in store.list_requests() if r["id"] == topup)["status"] == "pending"
    assert runs_left(client, bob) == 2


def test_request_ids_that_do_not_exist_are_404_and_a_pasted_newline_still_signs_in(client):
    """Catches 'already resolved' said about a request that never was, or a token refused for its line break."""
    token = issue_token(client)
    for action in ("approve", "reject"):
        assert client.post(f"/api/auth/requests/none0000/{action}", headers=auth(ADMIN)).status_code == 404
    resp = client.post("/api/auth/login", json={"token": f"  {token}\n"})
    assert resp.status_code == 200 and resp.json()["profile_id"] == profile_of(token)


# --- who the audit log names (B8, DEC-284) --------------------------------------------
def _run_through(client, token, gates: int) -> str:
    """A run with its first `gates` reviews approved."""
    run_id = _start_run(client, token)
    for n in range(1, gates + 1):
        wait_for_gate(client, run_id, token, n=n)
        answer(client, run_id, token)
    return run_id


@pytest.mark.parametrize("who", ["break-glass", "named"])
def test_audit_names_the_admin_behind_each_action_and_files_it_under_the_account(_run_admins, who):
    """Catches an admin's action logged as the account's own, as a bare 'admin', or where its owner cannot see it."""
    client = _run_admins
    credential, actor = (ADMIN, "admin:@token") if who == "break-glass" else (_run_session(client), "admin:ann")
    head, started = auth(credential), len(audit_lines())
    signup = client.post("/api/auth/request-access", json={"identifier": "alice"}).json()["id"]
    alice = client.post(f"/api/auth/requests/{signup}/approve", headers=head).json()["token"]
    seed_cv(alice)
    pid = profile_of(alice)
    entry = client.post("/api/profile/entries", json={"section": "skills", "record": {"name": "Rust"}}, headers=auth(alice)).json()
    saved = _run_through(client, alice, gates=4)
    finish(saved)
    lost = _parked_then_lost(client, alice)

    calls = [client.get(f"/api/admin/users/{pid}/profile", headers=head),
             client.get(f"/api/admin/users/{pid}/cv", headers=head),
             client.put(f"/api/profile/entries/{entry['id']}", json={"section": "skills", "record": {"name": "Go"}}, headers=head),
             client.delete(f"/api/profile/entries/{entry['id']}", headers=head),
             client.get(f"/api/runs/{saved}/document", headers=head),
             client.delete(f"/api/runs/{saved}/document", headers=head),
             _resume(client, lost, credential),
             client.post(f"/api/runs/{lost}/stop", headers=head)]
    assert [r.status_code for r in calls] == [200, 200, 200, 204, 200, 204, 200, 200], [r.text for r in calls]
    finish(lost)
    turned_down = client.post("/api/auth/request-access", json={"identifier": "bob"}).json()["id"]
    assert client.post(f"/api/auth/requests/{turned_down}/reject", headers=head).status_code == 200
    assert client.get("/api/me/export", headers=head).status_code == 200
    assert client.put("/api/user/state", json={"state": {}}, headers=head).status_code == 403
    assert client.post("/api/auth/login", json={"token": credential}).status_code == 200

    by_admin = [e for e in audit_lines()[started:] if e["actor"] not in ("account", "anonymous")]
    assert {e["actor"] for e in by_admin} == {actor}
    own = store.ADMIN_PROFILE_ID
    assert [(e["event"], e["profile_id"]) for e in by_admin] == [
        ("request_approved", pid), ("admin_data_access", pid), ("admin_data_access", pid), ("profile_entry_edited", pid),
        ("profile_entry_deleted", pid), ("document_downloaded", pid),
        ("document_deleted", pid), ("run_resumed", pid), ("run_stop_requested", pid), ("request_rejected", None),
        ("account_exported", own), ("forbidden", own), ("login_ok", own)]
    mine = client.get("/api/logs/mine?kind=audit", headers=auth(alice)).json()["entries"]
    assert {"admin_data_access", "profile_entry_edited", "profile_entry_deleted", "document_deleted", "run_resumed"} <= {e["event"] for e in mine}
    assert not any("actor" in e for e in mine) and "admin:" not in json.dumps(mine)            # that it happened, not who


@pytest.mark.parametrize("who", ["break-glass", "named"])
def test_audit_names_the_admin_who_answered_a_users_review(_run_admins, who):
    """Catches an admin's decision on a user's CV logged as the user's own, or what they typed in a log (DEC-414)."""
    client = _run_admins
    credential, actor = (ADMIN, "admin:@token") if who == "break-glass" else (_run_session(client), "admin:ann")
    alice = issue_token(client)
    run_id = _start_run(client, alice)
    wait_for_gate(client, run_id, alice)
    answer(client, run_id, credential, "reject", feedback=_P14_LINE)
    wait_for_gate(client, run_id, alice, n=2)
    refused = client.post(f"/api/runs/{run_id}/gate", json={"decision": "approve", "gate": "gate4_document"}, headers=auth(credential))
    assert refused.status_code == 409                                        # an answer not taken is not logged
    answer(client, run_id, alice)
    wait_for_gate(client, run_id, alice, n=3)
    (line,) = _run_audit("review_answered")                                  # the user's own answer adds no audit line
    assert (line["actor"], line["profile_id"], line["run_id"], line["fields"]) == (
        actor, profile_of(alice), run_id, {"gate": "gate1_requirements", "decision": "reject"})
    logged = [json.loads(row) for row in (logplane.LOG_DIR / "run.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["actor"] for e in logged if e["event"] == "gate_decided"] == [actor, "account"]
    assert _P14_LINE not in json.dumps([line, *logged])
    assert "answered_by" not in json.dumps(registry.load_log(run_id)) and not any("answered_by" in a for a in BUILT[-1].answers)
    mine = client.get("/api/logs/mine?kind=audit", headers=auth(alice)).json()["entries"]
    (seen,) = [e for e in mine if e["event"] == "review_answered"]
    assert "actor" not in seen and "admin:" not in json.dumps(mine)          # that it happened, not who


def test_audit_a_users_own_downloads_say_account_and_are_never_cached(client):
    """Catches a CV or a whole account export kept by a shared cache, or a user's own action blamed on an admin."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    run_id = _run_through(client, alice, gates=4)
    finish(run_id)
    for path in (f"/api/runs/{run_id}/document?fmt=txt", "/api/me/export"):
        resp = client.get(path, headers=auth(alice))
        assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store", path
    assert client.get(f"/api/runs/{run_id}/document", headers=auth(bob)).status_code == 403
    lines = _run_audit("document_downloaded", "account_exported")
    assert [(e["event"], e["actor"], e["profile_id"]) for e in lines] == [
        ("document_downloaded", "account", profile_of(alice)), ("account_exported", "account", profile_of(alice))]
    assert lines[0]["fields"] == {"fmt": "txt"}


def test_admin_summary_carries_the_limits_the_grant_form_enforces(client):
    """Catches a console offering a grant the server then refuses."""
    limits = client.get("/api/admin/summary", headers=auth(ADMIN)).json()["limits"]
    assert limits == {"max_grant_runs": store.MAX_GRANT_RUNS, "max_runs_balance": store.MAX_RUNS_BALANCE}


# --- stream tickets over HTTP (B6, DEC-220, DEC-242) ------------------------------------
def _run_ended(client, token) -> str:
    """A run stopped at its first review: its stream closes by itself."""
    run_id = _start_run(client, token)
    wait_for_gate(client, run_id, token)
    registry.abort(registry.get(run_id))
    finish(run_id)
    return run_id


def _run_stream_types(resp) -> list[str]:
    return [json.loads(line[len("data: "):])["type"] for line in resp.text.splitlines() if line.startswith("data: ")]


def test_stream_ticket_over_http_opens_one_stream_of_its_owners_run(client):
    """Catches a ticket handed to somebody else, used twice, or outliving the token that asked for it."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    run_id, bobs = _run_ended(client, alice), _run_ended(client, bob)
    mint = f"/api/runs/{run_id}/stream-ticket"
    refused = [client.post(mint, headers=auth(bob)), client.post("/api/runs/none0000/stream-ticket", headers=auth(alice))]
    assert [(r.status_code, r.json()["detail"]) for r in refused] == [(403, "Not your run"), (404, "Unknown run")]
    resp = client.post(mint, headers=auth(alice))
    assert resp.status_code == 200 and set(resp.json()) == {"ticket", "expires_in"} and resp.json()["expires_in"] == 60
    ticket = resp.json()["ticket"]
    opened = client.get(f"/api/runs/{run_id}/events?ticket={ticket}")
    assert opened.status_code == 200
    assert _run_stream_types(opened) == [e["type"] for e in registry.get(run_id)["events"]]

    elsewhere, late = (client.post(mint, headers=auth(alice)).json()["ticket"] for _ in range(2))
    replies = [client.get(f"/api/runs/{run_id}/events?ticket={ticket}"), client.get(f"/api/runs/{bobs}/events?ticket={elsewhere}")]
    _drop_token(alice)
    replies.append(client.get(f"/api/runs/{run_id}/events?ticket={late}"))
    assert [(r.status_code, r.json()) for r in replies] == [(401, UNAUTHENTICATED)] * 3        # used, other run, revoked since


def test_stream_ticket_over_http_a_looping_client_is_told_to_wait(client, monkeypatch):
    """Catches a 401 or 403 there: the page would sign the user out over its own reconnect loop."""
    monkeypatch.setattr(tickets, "MINTS_PER_MIN", 2)
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    run_id, bobs = _run_ended(client, alice), _run_ended(client, bob)
    replies = [client.post(f"/api/runs/{run_id}/stream-ticket", headers=auth(alice)) for _ in range(3)]
    assert [r.status_code for r in replies] == [200, 200, 429]
    body = replies[2].json()
    assert set(body) == {"detail", "retry_after"} and body["detail"] == _RUN_BUSY and body["retry_after"] >= 1
    assert replies[2].headers["retry-after"] == str(body["retry_after"])
    assert client.post(f"/api/runs/{bobs}/stream-ticket", headers=auth(bob)).status_code == 200


def test_stream_takes_a_token_from_the_url_only_while_the_switch_is_on(client, monkeypatch):
    """Catches the switch-off not working: tokens would keep landing in access logs."""
    alice = issue_token(client)
    run_id = _run_ended(client, alice)
    monkeypatch.setattr(config, "STREAM_ALLOW_TOKEN_QUERY", True, raising=False)
    assert client.get(f"/api/runs/{run_id}/events?token={alice}").status_code == 200
    monkeypatch.setattr(config, "STREAM_ALLOW_TOKEN_QUERY", False, raising=False)
    resp = client.get(f"/api/runs/{run_id}/events?token={alice}")
    assert (resp.status_code, resp.json()) == (401, UNAUTHENTICATED)
    ticket = client.post(f"/api/runs/{run_id}/stream-ticket", headers=auth(alice)).json()["ticket"]
    assert client.get(f"/api/runs/{run_id}/events?ticket={ticket}").status_code == 200
    assert client.get(f"/api/runs/{run_id}/events", headers=auth(alice)).status_code == 200


@pytest.mark.parametrize("how", ["revoked", "cannot-be-checked"])
def test_stream_already_open_ends_once_its_token_is_dead(client, monkeypatch, how):
    """Catches an open stream that keeps sending CV text after its token was revoked (DEC-220)."""
    alice = issue_token(client)
    token_id = store.resolve_token(alice)["id"]
    run_id = _start_run(client, alice)
    wait_for_gate(client, run_id, alice)                                     # several events wait to be sent, and the run stays open
    real, calls = store.resolve_token, []

    def resolve(raw):
        calls.append(1)
        if len(calls) == 4:                                                  # opened, first look, event 1, then before event 2
            if how == "cannot-be-checked":
                raise RuntimeError("the auth store is damaged")
            store.revoke_token(token_id, by="test")
        return real(raw)

    monkeypatch.setattr(runs_routes, "STREAM_RECHECK_SECONDS", 0)
    monkeypatch.setattr(store, "resolve_token", resolve)
    unstick = threading.Timer(4, registry.abort, args=(registry.get(run_id),))                 # a stream that never ends fails, not hangs
    unstick.daemon = True
    unstick.start()
    try:
        resp = client.get(f"/api/runs/{run_id}/events", headers=auth(alice))
    finally:
        unstick.cancel()
    assert resp.status_code == 200 and _run_stream_types(resp) == ["run_started"]
    assert registry.get(run_id)["done"] is False                             # the run itself goes on


# --- stopping, superseding and saving a run ------------------------------------------------
@pytest.fixture
def _run_hold(monkeypatch):
    """The stub graph with a hand on it: when the step `node` is about to finish it sets `entered`, then waits for
    `release` (or raises `error` at once, or `fail_after` once released). `last` is the update most recently handed to the worker."""
    hold = SimpleNamespace(node=None, error=None, fail_after=None, last=None, entered=threading.Event(), release=threading.Event())

    class HeldGraph(StubGraph):
        def stream(self, stream_input, config=None, stream_mode=None):
            for update in super().stream(stream_input, config=config, stream_mode=stream_mode):
                hold.last = next(iter(update))
                if hold.last == hold.node:
                    hold.entered.set()
                    if hold.error is not None:
                        raise hold.error
                    assert hold.release.wait(4), "the test never released the held step"
                    if hold.fail_after is not None:
                        raise hold.fail_after
                yield update

    def build(checkpointer=None):
        BUILT.append(HeldGraph(checkpointer))
        return BUILT[-1]

    monkeypatch.setattr(worker, "BUILD_GRAPH", build)
    yield hold
    hold.release.set()                                                       # before `isolated` joins the workers


def _run_stop(client, run_id, token):
    return client.post(f"/api/runs/{run_id}/stop", headers=auth(token))


def _run_after_last(run, type_) -> list[tuple]:
    """(type, node) of every event after the last `type_` event."""
    events = run["events"]
    at = max(i for i, e in enumerate(events) if e["type"] == type_)
    return [(e["type"], e.get("node")) for e in events[at + 1:]]


def _run_row(client, run_id, token) -> dict:
    return next(r for r in client.get("/api/runs", headers=auth(token)).json()["runs"] if r["id"] == run_id)


def test_stop_during_a_step_keeps_that_steps_result_and_starts_no_other(client, _run_hold):
    """Catches a stopped run that goes on spending, or that throws away the step it already paid for (DEC-294, DEC-296)."""
    alice = issue_token(client)
    _run_hold.node = "profile"
    run_id = _run_through(client, alice, gates=1)
    assert _run_hold.entered.wait(5)
    resp = _run_stop(client, run_id, alice)
    assert (resp.status_code, resp.json()) == (200, {"run_id": run_id, "status": "stopping"})
    _run_hold.release.set()
    run = finish(run_id)
    assert _run_after_last(run, "gate_done") == [
        ("routing", None), ("node_start", "profile"), ("node_done", "profile"), ("run_stopped", None)]
    assert run["events"][-1]["reason"] == "stopped on request"
    assert registry.load_log(run_id)["events"][-1]["type"] == "run_stopped"
    assert [(e["actor"], e["profile_id"], e["run_id"]) for e in _run_audit("run_stop_requested")] == [
        ("account", profile_of(alice), run_id)]
    assert runs_left(client, alice) == 2                                     # neither charged nor refunded


@pytest.fixture
def _run_retrying(monkeypatch):
    """The stub graph whose step `node` first waits to retry a model call, as agents/base.py does after a 429.
    `before(run_id)` is called as that wait begins; `waits` lists the runs that reached it."""
    # Longer than finish() allows (5 s), so a stop nobody sees fails; short enough that the worker still ends inside
    # the teardown's own 5 s, and never writes into the real logs.
    retry = SimpleNamespace(node=None, seconds=8, before=lambda run_id: None, waits=[])

    class RetryingGraph(StubGraph):
        def stream(self, stream_input, config=None, stream_mode=None):
            for update in super().stream(stream_input, config=config, stream_mode=stream_mode):
                if retry.node in update:
                    run_id = config["configurable"]["thread_id"]
                    retry.before(run_id)
                    retry.waits.append(run_id)
                    agents_base._pause(retry.seconds)
                yield update

    monkeypatch.setattr(agents_base, "STOP_POLL_SECONDS", 0.02)
    monkeypatch.setattr(worker, "BUILD_GRAPH", lambda checkpointer=None: RetryingGraph(checkpointer))
    return retry


def _run_until(condition, what):
    deadline = time.time() + 5
    while not condition():
        assert time.time() < deadline, what
        time.sleep(0.01)


def test_stop_ends_a_step_that_is_only_waiting_to_retry_and_no_other_run(client, _run_retrying):
    """Catches a stop that sits through minutes of retry waits, shows as a failed run, or stops someone else's (#146.3)."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    _run_retrying.node = "profile"
    hers, his = _run_through(client, alice, gates=1), _run_through(client, bob, gates=1)
    _run_until(lambda: sorted(_run_retrying.waits) == sorted([hers, his]), "both steps should be waiting")
    assert _run_stop(client, hers, alice).json()["status"] == "stopping"
    run = finish(hers)                                                       # the wait is 8 s, finish() allows 5
    assert _run_after_last(run, "gate_done") == [("routing", None), ("node_start", "profile"), ("run_stopped", None)]
    assert run["events"][-1]["reason"] == "stopped on request"
    assert registry.load_log(hers)["events"][-1]["type"] == "run_stopped"
    assert registry.get(his)["done"] is False and registry.get(his)["events"][-1]["type"] == "node_start"


@pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "not-stopped"])
def test_a_step_that_fails_after_a_stop_ends_the_run_as_stopped(client, _run_hold, stopped):
    """Catches a stop during the last try of a model call shown as a failed run, or a real failure hidden (DEC-412)."""
    alice = issue_token(client)
    _run_hold.node = "profile"
    run_id = _run_through(client, alice, gates=1)
    assert _run_hold.entered.wait(5)
    if stopped:
        assert _run_stop(client, run_id, alice).json()["status"] == "stopping"
    _run_hold.fail_after = RuntimeError("the last provider gave up")
    _run_hold.release.set()
    run = finish(run_id)
    end = "run_stopped" if stopped else "run_error"
    assert _run_after_last(run, "gate_done")[-1][0] == end
    assert registry.load_log(run_id)["events"][-1]["type"] == end
    assert _p14_run_events()[-1] == end and _run_row(client, run_id, alice)["outcome"] == ("stopped" if stopped else "error")


def test_a_step_that_fails_after_an_approved_final_review_still_saves_the_cv(client, _run_hold):
    """Catches the stop check reading the bare abort flag: the approved CV would be lost (DEC-295)."""
    alice = issue_token(client)
    _run_hold.node = "evaluation"
    run_id = _run_through(client, alice, gates=4)
    assert _run_hold.entered.wait(5)
    registry.abort(registry.get(run_id))
    _run_hold.fail_after = RuntimeError("evaluation broke")
    _run_hold.release.set()
    last = finish(run_id)["events"][-1]
    assert last["type"] == "run_error" and (config.OUTPUTS_DIR / last["final"]["export"]["md"]).is_file()


def test_stop_never_cancels_a_retry_wait_past_an_accepted_final_review(client, _run_retrying):
    """Catches the check reading the bare abort flag: the approved CV would be dropped while it is saved (DEC-295)."""
    alice = issue_token(client)
    _run_retrying.node, _run_retrying.seconds = "evaluation", 0.05
    _run_retrying.before = lambda run_id: registry.abort(registry.get(run_id))
    run_id = _run_through(client, alice, gates=4)
    last = finish(run_id)["events"][-1]
    assert _run_retrying.waits == [run_id] and registry.get(run_id)["aborted"] is True
    assert last["type"] == "run_done" and last["final"]["review"]["approved"] is True


def test_stop_landing_in_the_pause_before_a_step_announces_no_step(client, _run_hold, monkeypatch):
    """Catches a node_start for a step that never runs: the page would show it working for ever (#143.2)."""
    alice = issue_token(client)
    me, stop_next, landed = {"role": "user", "profile_id": profile_of(alice)}, [], []

    def pause(_seconds):
        if stop_next and _run_hold.last == "supervisor":
            landed.append(registry.stop(stop_next.pop(), me)["status"])

    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=pause, monotonic=time.monotonic))
    run_id = _start_run(client, alice)
    wait_for_gate(client, run_id, alice)
    stop_next.append(run_id)
    answer(client, run_id, alice)
    run = finish(run_id)
    assert landed == ["stopping"] and _run_after_last(run, "gate_done") == [("run_stopped", None)]


def test_stop_refuses_what_is_not_yours_not_there_or_already_over(client):
    """Catches one account ending another's run, or a second end written onto a finished one."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    run_id = _start_run(client, alice)
    wait_for_gate(client, run_id, alice)
    refused = [_run_stop(client, run_id, bob), _run_stop(client, "none0000", alice)]
    assert [(r.status_code, r.json()["detail"]) for r in refused] == [(403, "Not your run"), (404, "Unknown run")]
    assert registry.get(run_id)["aborted"] is False and _run_audit("run_stop_requested") == []
    assert _run_stop(client, run_id, alice).json()["status"] == "stopping"   # parked at a review: ends at once
    before = [e["type"] for e in finish(run_id)["events"]]
    assert before[-1] == "run_stopped"
    late = _run_stop(client, run_id, alice)
    assert (late.status_code, late.json()["detail"]) == (409, "This run has already ended")
    assert [e["type"] for e in registry.load_log(run_id)["events"]] == before
    assert len(_run_audit("run_stop_requested")) == 1


def test_stop_ends_a_run_a_restart_left_behind(client):
    """Catches a parked run nobody can get rid of, or one that can still be resumed after it was stopped."""
    alice = issue_token(client)
    lost, other = _parked_then_lost(client, alice), _run_ended(client, alice)
    assert _run_row(client, lost, alice)["interrupted"] is True
    resp = _run_stop(client, lost, alice)
    assert (resp.status_code, resp.json()) == (200, {"run_id": lost, "status": "stopped"})
    assert registry.load_log(lost)["events"][-1]["reason"] == "stopped on request"
    row = _run_row(client, lost, alice)
    assert (row["interrupted"], row["lost"], row["outcome"]) == (False, False, "stopped")
    for resp in (_resume(client, lost, alice), _run_stop(client, lost, alice)):
        assert (resp.status_code, resp.json()["detail"]) == (409, "This run has already ended")
    assert registry.load_log(other)["events"][-1]["reason"] == "superseded by a new run"       # nobody asked to stop that one


@pytest.mark.parametrize("body, accepted", [
    ({"decision": "approve"}, True), ({"decision": "edit", "edited_content": "MY OWN TEXT"}, True), ({"decision": "reject"}, False),
], ids=["approve", "edit", "reject"])
def test_stop_right_after_the_final_review_never_drops_an_accepted_cv(client, body, accepted):
    """Catches an approve answered 200 and then thrown away by a stop that came before the worker woke (#145.2)."""
    alice = issue_token(client)
    run = _parked(client, alice, {"gate": "gate4_document"})                 # no worker: exactly that window
    assert client.post("/api/runs/parked01/gate", json=body, headers=auth(alice)).status_code == 200
    resp = _run_stop(client, "parked01", alice)
    if accepted:
        assert (resp.status_code, resp.json()["detail"]) == (
            409, "This run is saving its approved CV and will finish on its own")
        assert not run.get("aborted") and _run_audit("run_stop_requested") == []
    else:
        assert (resp.status_code, resp.json()["status"]) == (200, "stopping") and run["aborted"] is True


def test_stop_first_then_an_answer_is_refused_not_swallowed(client):
    """Catches an approve answered 200 on a run that is already ending (#145.2)."""
    alice = issue_token(client)
    run = _parked(client, alice, {"gate": "gate4_document"})
    assert _run_stop(client, "parked01", alice).status_code == 200
    resp = client.post("/api/runs/parked01/gate", json={"decision": "approve"}, headers=auth(alice))
    assert (resp.status_code, resp.json()["detail"]) == (409, "This run was stopped")
    assert run["gate_answer"] is None and "final_accepted" not in run


def test_stop_and_a_newer_run_both_let_an_approved_run_save_its_cv(client, _run_hold):
    """Catches the approved CV lost because the user pressed Stop or Start while it was being saved (DEC-295)."""
    alice = issue_token(client)
    _run_hold.node = "evaluation"
    first = _run_through(client, alice, gates=4)
    assert _run_hold.entered.wait(5)
    assert _run_stop(client, first, alice).status_code == 409
    second = _start_run(client, alice, jd="another job")
    assert registry.get(first)["done"] is False and registry.get(first)["aborted"] is False
    _run_hold.release.set()
    last = finish(first)["events"][-1]
    assert last["type"] == "run_done" and last["final"]["review"]["approved"] is True
    assert (config.OUTPUTS_DIR / last["final"]["export"]["md"]).is_file()
    assert wait_for_gate(client, second, alice)["gate"] == "gate1_requirements"


@pytest.mark.parametrize("stop_first", [False, True])
def test_stop_while_a_finished_run_is_being_saved_is_refused_not_ignored(client, monkeypatch, stop_first):
    """Catches a stop answered "stopping" on a run that then ends as done (DEC-425)."""
    alice, saving = issue_token(client), []
    run = _parked(client, alice, None)                                       # no approved review, so only `closing` can tell
    monkeypatch.setattr(worker, "_drain", lambda *args: None)                # the graph has ended

    def close(*args):
        saving.append(_run_stop(client, "parked01", alice))
        return {"final": None}

    monkeypatch.setattr(worker, "_close", close)
    if stop_first:
        assert _run_stop(client, "parked01", alice).status_code == 200
    worker._run_loop(run, None, {})
    assert [e["type"] for e in run["events"]] == ["run_stopped" if stop_first else "run_done"]
    if stop_first:
        assert saving == []
    else:
        ((status, detail),) = [(r.status_code, r.json()["detail"]) for r in saving]
        assert status == 409 and "will end on its own" in detail
        assert not run.get("aborted") and len(_run_audit("run_stop_requested")) == 0


def test_an_answer_to_a_review_whose_run_failed_is_refused(client, monkeypatch):
    """Catches an approve answered 200 on a run that has already ended with its review still open (DEC-425)."""
    alice, answers = issue_token(client), []
    run = _parked(client, alice, {"gate": "gate1_requirements"})
    run["mode"] = "offline"

    def post():
        resp = client.post("/api/runs/parked01/gate", json={"decision": "approve"}, headers=auth(alice))
        answers.append((resp.status_code, resp.json()["detail"]))
        return {}

    def fails(graph, cfg):
        raise OSError("disk full")

    monkeypatch.setattr(worker, "_close", lambda *args: post())              # while the failure is being written up
    thread = threading.Thread(target=worker._drive, args=(run, None, fails))   # its own thread: it sets per-run modes
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive() and run["done"] and run["gate"] is None
    post()
    assert answers == [(409, "This run has already ended"), (409, "No gate is waiting on this run")]
    assert run["gate_answer"] is None and [e["type"] for e in run["events"]] == ["run_error"]


def test_an_approval_reaches_the_graph_when_its_log_line_cannot_be_saved(client, monkeypatch):
    """Catches an approved CV lost because the run log could not be written at that moment (DEC-425)."""
    alice, real, failed = issue_token(client), registry.save_log, []

    def save(run):
        last = run["events"][-1]
        if last["type"] == "gate_done" and last["gate"] == "gate4_document":
            failed.append(last["decision"])
            raise OSError("disk full")
        real(run)

    monkeypatch.setattr(registry, "save_log", save)
    last = finish(_run_through(client, alice, gates=4))["events"][-1]
    assert failed == ["approve"] and last["type"] == "run_done"
    assert (config.OUTPUTS_DIR / last["final"]["export"]["md"]).is_file()


def test_stop_in_the_instant_a_run_ends_never_contradicts_its_log(client, monkeypatch):
    """Catches `done` set before the final log is on disk: a stop would write run_stopped after run_done (#145.7)."""
    alice, seen, real = issue_token(client), [], registry.save_log

    def save(run):
        if run["events"][-1]["type"] == "run_done":
            seen.append((run["done"], run["lock"].locked()))
        real(run)

    monkeypatch.setattr(registry, "save_log", save)
    run_id = _run_through(client, alice, gates=4)
    finish(run_id)
    assert seen == [(False, True)]                                           # saved first, under the lock stop() takes
    assert registry.load_log(run_id)["events"][-1]["type"] == "run_done"
    run = _parked(client, alice, None)
    run["events"].append({"type": "run_done"})                               # its end is out, its log is being saved
    resp = _run_stop(client, "parked01", alice)
    assert (resp.status_code, resp.json()["detail"]) == (409, "This run has already ended")
    assert not run.get("aborted") and [e["type"] for e in run["events"]] == ["run_done"]


def test_start_answers_at_once_while_the_old_run_is_still_in_a_step(client, _run_hold):
    """Catches Start hanging behind the old run, or a run stopped while it waited still starting its graph (DEC-354)."""
    alice = issue_token(client)
    _run_hold.node = "jd_analysis"
    first = _start_run(client, alice)
    assert _run_hold.entered.wait(5)
    second = _start_run(client, alice, jd="another job")
    assert registry.get(first)["done"] is False                              # answered without waiting for it
    assert _run_stop(client, second, alice).json()["status"] == "stopping"   # and the account is not locked meanwhile
    assert registry.get(first)["done"] is False
    _run_hold.release.set()
    assert [e["type"] for e in finish(second)["events"]] == ["run_started", "run_stopped"]
    assert registry.get(second)["events"][-1]["reason"] == "stopped on request"
    assert finish(first)["events"][-1]["reason"] == "superseded by a new run"
    assert len(BUILT) == 1                                                   # the second never built a graph


def test_start_while_a_run_waits_at_a_review_ends_that_run_and_opens_its_own(client):
    """Catches two open runs in one account, or an answer still taken by the run that was replaced (DEC-354)."""
    alice = issue_token(client)
    first = _start_run(client, alice)
    wait_for_gate(client, first, alice)
    second = _start_run(client, alice, jd="another job")
    assert second != first and finish(first)["events"][-1]["reason"] == "superseded by a new run"
    assert registry.load_log(first)["events"][-1]["type"] == "run_stopped"
    late = client.post(f"/api/runs/{first}/gate", json={"decision": "approve"}, headers=auth(alice))
    assert late.status_code == 409
    assert wait_for_gate(client, second, alice)["gate"] == "gate1_requirements"
    assert _run_audit("run_stop_requested") == []                            # a new start is not a stop request


def test_a_cv_delete_is_answered_while_a_new_run_waits_for_the_old_one(client, _run_hold):
    """Catches the account locked for up to 15 s after Start, or the CV of the waiting run deleted under it (DEC-354)."""
    alice = issue_token(client)
    _p14_index(profile_of(alice), {"oldcv0000001": "2026-11-01T09:00:00+00:00", _P14_CV: "2026-11-02T09:00:00+00:00"}, _P14_CV)
    _run_hold.node = "jd_analysis"
    first = _start_run(client, alice)
    assert _run_hold.entered.wait(5)
    second = _start_run(client, alice, jd="another job")
    assert _p14_delete(client, alice, "oldcv0000001").status_code == 204
    assert _p14_delete(client, alice).status_code == 409
    assert registry.get(first)["done"] is False                              # both answered before the old run had ended
    _run_until(lambda: registry.get(second)["events"], "the new run never announced itself")
    assert len(BUILT) == 1 and [e["type"] for e in registry.get(second)["events"]] == ["run_started"]
    _run_hold.release.set()
    assert wait_for_gate(client, second, alice)["gate"] == "gate1_requirements"
    assert registry.get(first)["done"] is True and _p14_current(client, alice) == _P14_CV


def test_a_new_run_does_not_wait_for_ever_for_a_step_that_hangs(client, _run_hold, monkeypatch):
    """Catches one hanging model call keeping every later run of that account from starting (DEC-354)."""
    monkeypatch.setattr(worker, "SUPERSEDE_WAIT_SECONDS", 0.05)
    alice = issue_token(client)
    _run_hold.node = "profile"
    first = _run_through(client, alice, gates=1)
    assert _run_hold.entered.wait(5)
    second = _start_run(client, alice, jd="another job")
    assert wait_for_gate(client, second, alice, timeout=3)["gate"] == "gate1_requirements"
    assert registry.get(first)["done"] is False
    _run_hold.release.set()
    assert finish(first)["events"][-1]["reason"] == "superseded by a new run"
    assert registry.get(second)["done"] is False and registry.get(second)["aborted"] is False


# --- resuming and retrying ---------------------------------------------------------------------
def _run_edit_log(run_id, change) -> None:
    data = registry.load_log(run_id)
    change(data)
    write_json(config.RUNS_DIR / f"{run_id}.json", data)


def _run_gate_done(gate, node) -> dict:
    return {"type": "gate_done", "ts": _RUN_PAST, "gate": gate, "node": node, "decision": "approve",
            "feedback": "", "gap_answers": {}, "edited": False}


def test_resume_finishes_and_saves_a_cv_approved_just_before_the_restart(client):
    """Catches an approved CV lost because the server restarted while it was being saved (#145.3)."""
    alice = issue_token(client)
    run_id = _run_through(client, alice, gates=3)
    wait_for_gate(client, run_id, alice, n=4)
    registry.abort(registry.get(run_id))
    owner = finish(run_id)["owner"]
    registry._runs.pop(run_id)
    registry._active.pop(owner)

    def approved(data):
        assert data["events"].pop()["type"] == "run_stopped"
        data["events"].append(_run_gate_done("gate4_document", "verifier"))

    _run_edit_log(run_id, approved)
    checkpoint = StubGraph.CHECKPOINTS[run_id]                               # the graph took the answer; only evaluation is left
    checkpoint.update(at=4, paused=None)
    checkpoint["values"]["gate_feedback"].append({"gate": "gate4_document", "decision": "approve"})

    row = _run_row(client, run_id, alice)
    assert (row["interrupted"], row["lost"], row["outcome"], row["saved"]) == (True, False, None, False)
    stopped = _run_stop(client, run_id, alice)
    assert stopped.status_code == 409 and "Resume it to save it" in stopped.json()["detail"]
    assert registry.load_log(run_id)["events"][-1]["type"] == "gate_done"
    assert _resume(client, run_id, alice).status_code == 200
    events = finish(run_id)["events"]
    assert events[-1]["type"] == "run_done" and events[-1]["final"]["review"]["approved"] is True
    assert (config.OUTPUTS_DIR / events[-1]["final"]["export"]["md"]).is_file()
    assert [e["type"] for e in events].count("gate_wait") == 4               # nothing was asked again
    row = _run_row(client, run_id, alice)
    assert (row["interrupted"], row["outcome"], row["saved"]) == (False, "done", True)


def test_resume_an_answer_is_on_disk_before_the_next_step_finishes(client, _run_hold):
    """Catches a restart in the middle of a step reading as 'waiting for your review' (#143.1)."""
    alice = issue_token(client)
    _run_hold.node = "profile"
    run_id = _run_through(client, alice, gates=1)
    assert _run_hold.entered.wait(5)
    last = registry.load_log(run_id)["events"][-1]
    assert (last["type"], last["gate"], last["decision"]) == ("gate_done", "gate1_requirements", "approve")


def test_resume_reopens_a_review_whose_answer_the_graph_never_took(client):
    """Catches a resumed run with no form on screen: it could never be answered (#143.1)."""
    alice = issue_token(client)
    run_id = _parked_then_lost(client, alice)
    _run_edit_log(run_id, lambda data: data["events"].append(_run_gate_done("gate2_evidence", "profile")))
    assert _resume(client, run_id, alice).status_code == 200
    reopened = registry.get(run_id)["events"][-1]
    assert (reopened["type"], reopened["gate"], reopened["gap_questions"]) == ("gate_wait", "gate2_evidence", GAP_QUESTIONS)
    assert wait_for_gate(client, run_id, alice, n=3)["gate"] == "gate2_evidence"
    answer(client, run_id, alice)
    assert wait_for_gate(client, run_id, alice, n=4)["gate"] == "gate3_fit"


def test_retry_of_a_start_finds_its_run_after_a_restart(client):
    """Catches a retried Start that begins, and for a live run pays for, a second run after a restart (#144.B1)."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")

    def start(token):
        resp = client.post("/api/runs", headers=auth(token), json={
            "job_description": "jd", "pace_seconds": 0, "client_request_id": "retry-0001"})
        assert resp.status_code == 200, resp.text
        return resp.json()["run_id"]

    first = start(alice)
    wait_for_gate(client, first, alice)
    registry.abort(registry.get(first))
    finish(first)
    for table in (registry._runs, registry._active, registry._seen):         # the restart
        table.clear()
    assert start(alice) == first and len(BUILT) == 1
    assert start(bob) != first                                               # ids are per account
    _run_edit_log(first, lambda data: data.update(started=_RUN_PAST))
    assert start(alice) != first                                             # ten minutes on, it is a new start


# --- what the run pages are told ----------------------------------------------------------------
def test_runs_list_says_what_is_running_and_which_files_are_saved(client):
    """Catches a dead run shown as working, or a file name that carries the account's folder (DEC-291, DEC-292)."""
    alice = issue_token(client)
    saved = _run_through(client, alice, gates=4)
    export = finish(saved)["events"][-1]["final"]["export"]
    parked = _start_run(client, alice)
    wait_for_gate(client, parked, alice)
    row = _run_row(client, saved, alice)
    assert row["running"] is False and row["export_names"] == {fmt: Path(rel).name for fmt, rel in export.items()}
    assert set(row["export_names"]) == {"md", "txt"} and profile_of(alice) not in json.dumps(row["export_names"])
    row = _run_row(client, parked, alice)
    assert (row["running"], row["export_names"], row["mine"], row["outcome"]) == (True, {}, True, None)
    assert _run_row(client, parked, ADMIN)["mine"] is False
    assert client.delete(f"/api/runs/{saved}/document", headers=auth(alice)).status_code == 204
    row = _run_row(client, saved, alice)
    assert (row["export_names"], row["saved"], row["outcome"]) == ({}, False, "done")


def test_run_error_tells_the_user_what_to_do_and_only_the_admin_the_details(client, _run_hold):
    """Catches a server path shown to a user, or an admin left with nothing to work from (DEC-254)."""
    alice = issue_token(client)
    _run_hold.node, _run_hold.error = "profile", FileNotFoundError("No such file: /srv/private/cv.pdf")
    run = finish(_run_through(client, alice, gates=1))
    event = run["events"][-1]
    assert (event["type"], event["error"], event["node"]) == ("run_error", "FileNotFoundError", "profile")
    assert event["message"].startswith("A file this run needs is missing.")
    mine = client.get("/api/logs/mine?kind=run", headers=auth(alice)).json()["entries"]
    (entry,) = [e for e in mine if e["event"] == "run_error"]
    assert entry["fields"] == {"message": event["message"], "error": "FileNotFoundError", "node": "profile"}
    assert "/srv/private" not in json.dumps([run["events"], registry.load_log(run["id"]), mine])
    logs = client.get("/api/admin/logs?kind=run&event=run_error", headers=auth(ADMIN)).json()["entries"]
    assert ["/srv/private/cv.pdf" in e["fields"]["error_detail"] for e in logs] == [True]


def test_gap_answers_are_stored_under_the_question_that_was_asked(client):
    """Catches an answer lost over a capital or a space, or a blank stored as an answer (DEC-298)."""
    alice = issue_token(client)
    gate = {"gate": "gate2_evidence", "gap_questions": [{"requirement": "Kubernetes"}, {"requirement": "Cloud  cost"}]}
    run = _parked(client, alice, gate)

    def post(answers):
        return client.post("/api/runs/parked01/gate", json={"decision": "approve", "gap_answers": answers}, headers=auth(alice))

    for bad in ({"Kubernetes": "ran it", "Helm": "x"}, {"Kubernetes": "ran it", "   ": "x"}, {"Kubernetes": "ran it", "": "x"}):
        assert post(bad).status_code == 422, bad
    assert "Helm" in post({"Kubernetes": "ran it", "Helm": "x"}).json()["detail"]
    assert run["gate_answer"] is None and "answered" not in gate             # nothing half-taken
    assert post({" kubernetes ": "ran it", "CLOUD COST": "   "}).status_code == 200
    assert run["gate_answer"]["gap_answers"] == {"Kubernetes": "ran it"}


# --- Build-Profile entries: edit and delete -------------------------------------------------------
def _run_add_entry(client, token, name) -> str:
    resp = client.post("/api/profile/entries", json={"section": "skills", "record": {"name": name}}, headers=auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _run_add_gap_answer(token, row_id="gaprow01", answer_id="gapans01") -> None:
    """A checkpoint answer as learning/profile_store.py leaves it: its vector is named after the answer, not the row."""
    rows = read_json(profile_routes.MANUAL_ENTRIES)
    rows.append({"id": row_id, "owner": profile_of(token), "section": "gap_answers",
                 "record": {"gap_answer_id": answer_id, "requirement": "Kubernetes", "content": "ran a cluster"}})
    write_json(profile_routes.MANUAL_ENTRIES, rows)
    backend_vectorstore._store.add("profile", [f"gap_answer:{answer_id}"], ["ran a cluster"],
                                   [{"type": "gap_answer", "source_id": answer_id}])


def _run_vector_ids(collection="profile") -> set[str]:
    return set(backend_vectorstore._store._collection(collection).get()["ids"])


def _run_entry_ids() -> set[str]:
    return {e["id"] for e in read_json(profile_routes.MANUAL_ENTRIES)}


def test_profile_entry_edit_keeps_its_section_and_never_rewrites_a_checkpoint_answer(client):
    """Catches a record saved under the wrong section, or an answer replaced while its old text stays searchable (#145.5)."""
    alice = issue_token(client)
    entry = _run_add_entry(client, alice, "Pascal")
    _run_add_gap_answer(alice)
    before = read_json(profile_routes.MANUAL_ENTRIES)

    def put(entry_id, section):
        return client.put(f"/api/profile/entries/{entry_id}", json={"section": section, "record": {"name": "Rust"}}, headers=auth(alice))

    refused = [put(entry, "projects"), put("gaprow01", "skills")]
    assert [r.status_code for r in refused] == [422, 422]
    assert "section cannot be changed" in refused[0].json()["detail"] and "checkpoint answer" in refused[1].json()["detail"]
    assert read_json(profile_routes.MANUAL_ENTRIES) == before and _run_audit("profile_entry_edited") == []
    assert put(entry, "skills").status_code == 200
    (line,) = _run_audit("profile_entry_edited")
    assert (line["actor"], line["profile_id"], line["fields"]) == ("account", profile_of(alice), {"section": "skills"})
    mine = client.get("/api/logs/mine", headers=auth(alice)).json()["entries"]
    assert [e["fields"] for e in mine if e["event"] == "profile_entry_edited"] == [{"section": "skills"}]


@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize("record", [
    '{"gpa": 1e999}', '{"gpa": NaN}', '{"years": [{"gpa": -Infinity}]}', r'{"name": "\ud800"}', r'{"\ud800": "x"}',
], ids=["overflow", "nan", "nested-infinity", "lone-surrogate", "surrogate-in-a-key"])
def test_profile_entry_that_is_not_plain_json_is_refused_and_nothing_is_saved(client, method, record):
    """Catches a value no reply can carry reaching the shared file: every list with that row was a 500 (DEC-415)."""
    alice = issue_token(client)
    path = "/api/profile/entries" + (f"/{_run_add_entry(client, alice, 'Pascal')}" if method == "PUT" else "")
    _run_add_gap_answer(alice)                                               # so there is a file to damage either way
    before = profile_routes.MANUAL_ENTRIES.read_bytes()

    def send(record):                                                        # raw: a client library refuses these values
        return client.request(method, path, content='{"section": "skills", "record": %s}' % record,
                              headers={**auth(alice), "Content-Type": "application/json"})

    resp = send(record)
    assert resp.status_code == 422 and "plain JSON" in resp.json()["detail"][0]["msg"]
    assert profile_routes.MANUAL_ENTRIES.read_bytes() == before
    assert _run_audit("profile_entry_edited") == []
    for who in (alice, ADMIN):
        assert client.get("/api/profile/entries", headers=auth(who)).status_code == 200
    assert send('{"gpa": 3.9}').status_code == 200                           # it was the value, not the way it was sent


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_profile_entry_of_16384_bytes_is_saved_and_one_byte_more_is_not(client, method):
    """Catches a limit counted in characters or on escaped text, moved by one, or missing on an edit (DEC-415)."""
    def record(size):
        room = size - len('{"name":""}')
        made = {"name": "é" * (room // 2) + "x" * (room % 2)}                # an é is 2 bytes
        assert len(json.dumps(made, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) == size
        return made

    alice = issue_token(client)
    path = "/api/profile/entries" + (f"/{_run_add_entry(client, alice, 'Pascal')}" if method == "PUT" else "")
    _run_add_gap_answer(alice)
    before = profile_routes.MANUAL_ENTRIES.read_bytes()
    send = lambda made: client.request(method, path, json={"section": "skills", "record": made}, headers=auth(alice))   # noqa: E731
    over = send(record(16_385))
    assert over.status_code == 422 and "16385" in over.json()["detail"][0]["msg"]
    assert "é" not in over.json()["detail"][0]["msg"] and profile_routes.MANUAL_ENTRIES.read_bytes() == before
    fits = send(record(16_384))
    assert fits.status_code == 200, fits.text
    saved = {e["id"]: e["record"] for e in read_json(profile_routes.MANUAL_ENTRIES)}
    assert saved[fits.json()["id"]] == record(16_384)


def test_profile_entries_stop_at_the_most_one_account_can_hold(client, monkeypatch):
    """Catches one account filling the shared file, or its limit counting other people's or checkpoint answers (DEC-422)."""
    monkeypatch.setattr(profile_routes, "MAX_ENTRIES_PER_ACCOUNT", 2)
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    _run_add_entry(client, bob, "lion taming")
    _run_add_gap_answer(alice)
    first, _ = _run_add_entry(client, alice, "one"), _run_add_entry(client, alice, "two")
    before, body = read_json(profile_routes.MANUAL_ENTRIES), {"section": "skills", "record": {"name": "three"}}
    resp = client.post("/api/profile/entries", json=body, headers=auth(alice))
    assert (resp.status_code, resp.json()["detail"]) == (409, profile_routes.ENTRIES_FULL)
    assert read_json(profile_routes.MANUAL_ENTRIES) == before
    assert client.put(f"/api/profile/entries/{first}", json=body, headers=auth(alice)).status_code == 200   # editing is not adding
    _run_add_entry(client, bob, "bear feeding")
    assert client.delete(f"/api/profile/entries/{first}", headers=auth(alice)).status_code == 204
    _run_add_entry(client, alice, "three")


def test_profile_entries_two_saves_at_once_cannot_pass_the_owners_limit_of_100(client):
    """Catches a changed limit, or two saves that both read 99 and both add one (DEC-422, owner: 100)."""
    alice, body = issue_token(client, "alice"), {"section": "skills", "record": {"name": "last one"}}
    pid = profile_of(alice)
    write_json(profile_routes.MANUAL_ENTRIES, [
        {"id": f"row{n:05}", "owner": pid, "section": "skills", "record": {"name": f"skill {n}"}} for n in range(99)])
    go, replies = threading.Barrier(2), []

    def save():
        go.wait(5)
        replies.append(client.post("/api/profile/entries", json=body, headers=auth(alice)))

    threads = [threading.Thread(target=save) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(r.status_code for r in replies) == [200, 409]
    refused = next(r for r in replies if r.status_code == 409)
    assert "100 saved entries" in refused.json()["detail"]
    assert len(read_json(profile_routes.MANUAL_ENTRIES)) == 100


def test_profile_entry_delete_takes_the_row_and_the_vector_of_that_entry_only(client):
    """Catches a deleted entry that search still finds, or an account deleting another's (DEC-293)."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    entry, bobs = _run_add_entry(client, alice, "zebra wrangling"), _run_add_entry(client, bob, "lion taming")
    _run_add_gap_answer(alice)
    assert _run_vector_ids() == {f"skill:{entry}", f"skill:{bobs}", "gap_answer:gapans01"}
    refused = [client.delete(f"/api/profile/entries/{i}", headers=auth(t)) for i, t in ((entry, bob), ("none0000", alice))]
    assert [r.status_code for r in refused] == [403, 404]
    assert _run_entry_ids() == {entry, bobs, "gaprow01"} and _run_audit("profile_entry_deleted") == []
    assert ERASE_ASKED == []                                                 # a refused delete rewrites no index
    for entry_id in (entry, "gaprow01"):
        resp = client.delete(f"/api/profile/entries/{entry_id}", headers=auth(alice))
        assert resp.status_code == 204 and resp.content == b""
    assert _run_entry_ids() == {bobs} and _run_vector_ids() == {f"skill:{bobs}"}
    assert ERASE_ASKED                                                       # and the text leaves the index file (DEC-420)
    lines = _run_audit("profile_entry_deleted")
    assert [(e["actor"], e["profile_id"], e["fields"]) for e in lines] == [
        ("account", profile_of(alice), {"section": s}) for s in ("skills", "gap_answers")]
    assert "zebra" not in json.dumps(audit_lines())
    mine = client.get("/api/logs/mine", headers=auth(alice)).json()["entries"]
    assert [e["fields"] for e in mine if e["event"] == "profile_entry_deleted"] == [{"section": "gap_answers"}, {"section": "skills"}]


def test_profile_entry_delete_that_cannot_reach_the_index_deletes_nothing(client, monkeypatch):
    """Catches an entry gone from the list while search still finds it."""
    alice = issue_token(client)
    entry = _run_add_entry(client, alice, "zebra wrangling")

    def broken(*_args):
        raise RuntimeError("index unavailable")

    with monkeypatch.context() as m:
        m.setattr(backend_vectorstore._store, "delete", broken)
        resp = client.delete(f"/api/profile/entries/{entry}", headers=auth(alice))
    assert resp.status_code == 503 and "Nothing was deleted" in resp.json()["detail"]
    assert _run_entry_ids() == {entry} and _run_vector_ids() == {f"skill:{entry}"}
    assert _run_audit("profile_entry_deleted") == []
    assert client.delete(f"/api/profile/entries/{entry}", headers=auth(alice)).status_code == 204


def test_profile_entry_delete_reaches_the_copy_a_rebuild_left_behind(client):
    """Catches a deleted entry coming back when the old copy of the index is renamed into place."""
    alice = issue_token(client)
    entry, vectors = _run_add_entry(client, alice, "zebra wrangling"), backend_vectorstore._store
    vectors.reset("profile__old")                                            # in-memory Chroma is shared by the whole session
    try:
        vectors.add("profile__old", [f"skill:{entry}", "skill:seed1"], ["zebra wrangling", "SQL"], [{"type": "skill"}] * 2)
        assert client.delete(f"/api/profile/entries/{entry}", headers=auth(alice)).status_code == 204
        assert _run_vector_ids("profile__old") == {"skill:seed1"}
    finally:
        vectors.reset("profile__old")


class _RunInlineThread:
    """threading.Thread for the late clean-up: runs in start(), so nothing outlives the test."""

    def __init__(self, target, args=(), name=None, daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def _run_inline_redrop(monkeypatch, delays, sleep) -> None:
    monkeypatch.setattr(profile_routes, "threading", SimpleNamespace(Thread=_RunInlineThread, Lock=threading.Lock))
    monkeypatch.setattr(profile_routes, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(profile_routes, "REDROP_DELAYS_SECONDS", delays)


def test_profile_entry_vector_brought_back_by_a_rebuild_is_dropped_again(client, monkeypatch):
    """Catches a rebuild that read the file before the delete making the entry searchable by everyone (#145.1)."""
    alice = issue_token(client)
    entry = _run_add_entry(client, alice, "zebra wrangling")
    slept = []

    def rebuild_lands(seconds):
        slept.append(seconds)
        backend_vectorstore._store.add("profile", [f"skill:{entry}"], ["zebra wrangling"], [{"type": "skill"}])

    _run_inline_redrop(monkeypatch, (0, 30), rebuild_lands)
    assert client.delete(f"/api/profile/entries/{entry}", headers=auth(alice)).status_code == 204
    assert slept == [30] and _run_vector_ids() == set()
    assert ERASE_ASKED == [1, 1]                                             # what the rebuild wrote leaves the file too (DEC-420)


def test_profile_entry_redrop_retries_a_failure_and_never_touches_a_live_entry(client, monkeypatch):
    """Catches one failed clean-up ending the schedule, or the schedule deleting an entry that is back."""
    alice = issue_token(client)
    live, vectors = _run_add_entry(client, alice, "lion taming"), backend_vectorstore._store
    vectors.add("profile", ["skill:gone0001"], ["zebra wrangling"], [{"type": "skill"}])
    real, tries = vectors.delete, []

    def fails_once(collection, ids):
        tries.append(collection)
        if len(tries) == 1:
            raise RuntimeError("index unavailable")
        return real(collection, ids)

    _run_inline_redrop(monkeypatch, (0, 0), lambda seconds: None)
    monkeypatch.setattr(vectors, "delete", fails_once)
    profile_routes._redrop_later("gone0001", ["skill:gone0001"])
    assert len(tries) > 1 and _run_vector_ids() == {f"skill:{live}"}
    tries[:] = ["not the first"]
    ERASE_ASKED.clear()
    profile_routes._redrop_later("gone0002", [])
    assert ERASE_ASKED == []                                                 # nothing was indexed: no index rewrite
    profile_routes._redrop_later(live, [f"skill:{live}"])
    assert tries == ["not the first"] and _run_vector_ids() == {f"skill:{live}"}


def test_profile_entry_delete_gets_past_two_index_failures_once_the_row_is_gone(client, monkeypatch):
    """Catches a schedule that gives up after a failure: the vector a rebuild brought back would stay searchable (DEC-353).
    A failure before the row goes is a 503 that deletes nothing, tested above."""
    alice = issue_token(client)
    entry, vectors = _run_add_entry(client, alice, "zebra wrangling"), backend_vectorstore._store
    real, tries, slept = vectors.delete, [], []

    def delete(collection, ids):
        if collection != "profile":
            return real(collection, ids)
        tries.append(list(ids))
        if len(tries) in (2, 3):
            raise RuntimeError("index unavailable")
        done = real(collection, ids)
        if len(tries) == 1:                                                  # a rebuild that read the file before goes live
            vectors.add("profile", [f"skill:{entry}"], ["zebra wrangling"], [{"type": "skill"}])
        return done

    _run_inline_redrop(monkeypatch, (0, 30, 300), slept.append)
    monkeypatch.setattr(vectors, "delete", delete)
    assert client.delete(f"/api/profile/entries/{entry}", headers=auth(alice)).status_code == 204
    assert tries == [[f"skill:{entry}"]] * 4 and slept == [30, 300]
    assert _run_vector_ids() == set() and _run_entry_ids() == set()


def test_profile_entry_added_again_before_a_later_redrop_keeps_its_vector(client, monkeypatch):
    """Catches the file checked once at the start of the schedule only: a live entry would vanish from search (DEC-353)."""
    alice = issue_token(client)
    entry, slept = _run_add_entry(client, alice, "zebra wrangling"), []
    rows = read_json(profile_routes.MANUAL_ENTRIES)

    def comes_back(seconds):
        slept.append(seconds)
        write_json(profile_routes.MANUAL_ENTRIES, rows)
        backend_vectorstore._store.add("profile", [f"skill:{entry}"], ["zebra wrangling"], [{"type": "skill"}])

    _run_inline_redrop(monkeypatch, (0, 30, 300), comes_back)
    assert client.delete(f"/api/profile/entries/{entry}", headers=auth(alice)).status_code == 204
    assert slept == [30] and _run_vector_ids() == {f"skill:{entry}"}


# --- search scope (DEC-264) ----------------------------------------------------------------------------
def _run_search(client, token, k=10, collection="profile"):
    return client.post("/api/search", json={"query": "zebra wrangling", "collection": collection, "k": k}, headers=auth(token))


def test_search_scope_hides_a_users_words_that_have_no_owner_on_file(client):
    """Catches the vector of a deleted entry shown to everybody, or the shared records hidden with it."""
    alice, vectors = issue_token(client), backend_vectorstore._store
    own = _run_add_entry(client, alice, "zebra wrangling")
    vectors.add("profile", ["skill:seed1", "skill:ghost1", "gap_answer:ghost2"], ["zebra care", "zebra riding", "zebra feeding"],
                [{"type": "skill"}, {"type": "skill", "source": "build_profile"}, {"type": "gap_answer"}])
    found = {name: {h["id"] for h in _run_search(client, token).json()["hits"]} for name, token in (("alice", alice), ("admin", ADMIN))}
    assert found == {"alice": {f"skill:{own}", "skill:seed1"},
                     "admin": {f"skill:{own}", "skill:seed1", "skill:ghost1", "gap_answer:ghost2"}}
    vectors.reset("documents")                                               # in-memory Chroma is shared by the whole session
    try:
        vectors.add("documents", ["skill:ghost1"], ["zebra notes"], [{"source": "build_profile"}])
        hits = _run_search(client, alice, collection="documents").json()["hits"]
        assert [h["id"] for h in hits] == ["skill:ghost1"]                   # seed data only: never filtered
    finally:
        vectors.reset("documents")


def test_search_scope_still_finds_your_own_entries_behind_closer_foreign_ones(client):
    """Catches an empty answer because other accounts' better matches used up all k places."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    for _ in range(6):
        _run_add_entry(client, bob, "zebra wrangling")
    own = {_run_add_entry(client, alice, f"zebra wrangling plus {extra} and many other words here") for extra in ("cooking", "sailing")}
    hits = _run_search(client, alice, k=2).json()["hits"]
    assert {h["id"] for h in hits} == {f"skill:{i}" for i in own}


def test_search_scope_fails_closed_when_the_owner_list_cannot_be_read(client):
    """Catches an unfiltered answer, the leak itself, when the file naming the owners is damaged."""
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    _run_add_entry(client, bob, "zebra wrangling")
    profile_routes.MANUAL_ENTRIES.write_text("{damaged", encoding="utf-8")
    for token in (alice, bob, ADMIN):
        resp = _run_search(client, token)
        assert (resp.status_code, resp.json()) == (503, {"detail": "Search is unavailable right now."})


# =============================================================================
# Every route has a test (S16, 136.P1)
# =============================================================================
def test_the_kb_overview_counts_only_the_callers_own_entries(client, tmp_path, monkeypatch):
    """Catches a user being told how many entries the other accounts have."""
    monkeypatch.setattr(kb_routes, "KB_DIR", tmp_path)                   # manual_entries.json is in tmp_path/profile
    write_json(tmp_path / "profile" / "projects.json", [{"id": "p1"}, {"id": "p2"}])
    alice, bob = issue_token(client, "alice"), issue_token(client, "bob")
    for token, name in ((alice, "Go"), (alice, "SQL"), (bob, "Rust")):
        _run_add_entry(client, token, name)
    bodies = {}
    for who, token in (("alice", alice), ("bob", bob), ("admin", ADMIN)):
        resp = client.get("/api/kb", headers=auth(token))
        assert resp.status_code == 200, resp.text
        bodies[who] = resp.json()
    assert {who: {f["file"]: f["records"] for f in body["stores"]["profile"]} for who, body in bodies.items()} == {
        "alice": {"manual_entries": 2, "projects": 2}, "bob": {"manual_entries": 1, "projects": 2},
        "admin": {"manual_entries": 3, "projects": 2}}
    assert all(set(b) == {"stores", "vectors"} and set(b["stores"]) == set(kb_routes.STORES) for b in bodies.values())


# Each route, how deep its tests go, and the tests where it does its job (not only refuses).
# smoke: it answers. contract: the shape of the answer. deep: its rules and failures too.
ROUTE_TESTS = {
    ("GET", "/api/health"): ("smoke", "test_health_is_the_only_open_read"),
    ("GET", "/api/config"): ("contract", "test_config_is_behind_auth_and_shows_only_whether_keys_exist"),
    ("GET", "/api/kb"): ("contract", "test_the_kb_overview_counts_only_the_callers_own_entries"),
    ("GET", "/api/kb/{store}/{file}"): ("deep", "test_the_kb_mirror_of_manual_entries_is_scoped_too"),
    ("POST", "/api/search"): ("deep", "test_search_never_returns_another_accounts_entries",
                              "test_search_scope_still_finds_your_own_entries_behind_closer_foreign_ones"),
    # signing in with a token, and the request queue
    ("POST", "/api/auth/login"): ("deep", "test_login_returns_identity_and_401s_on_bad_token"),
    ("GET", "/api/auth/me"): ("contract", "test_admin_identity_shape", "test_login_is_me_and_writes_nothing_but_its_audit_line"),
    ("POST", "/api/auth/request-access"): ("deep", "test_an_approval_shows_the_raw_token_once_and_nowhere_after"),
    ("POST", "/api/auth/request-more"): ("deep", "test_a_topup_goes_through_request_more_and_lands_on_the_same_token"),
    ("GET", "/api/auth/requests"): ("contract", "test_requests_list_includes_resolved"),
    ("POST", "/api/auth/requests/{request_id}/approve"): ("deep", "test_an_approval_shows_the_raw_token_once_and_nowhere_after",
                                                          "test_approval_is_not_made_when_its_audit_line_cannot_be_written"),
    ("POST", "/api/auth/requests/{request_id}/reject"): ("contract", "test_a_rejected_topup_shows_in_that_accounts_own_log"),
    # password accounts
    ("GET", "/api/user/policy"): ("smoke", "test_acc_user_the_policy_shown_to_a_signup_form_is_the_one_enforced"),
    ("POST", "/api/user/register"): ("deep", "test_acc_user_a_password_signup_goes_from_register_to_a_run_to_logout"),
    ("POST", "/api/user/login"): ("deep", "test_acc_user_a_password_signup_goes_from_register_to_a_run_to_logout",
                                  "test_acc_user_every_failed_sign_in_reads_the_same_and_costs_one_hash"),
    ("POST", "/api/user/logout"): ("contract", "test_acc_user_logout_ends_only_the_session_it_is_given"),
    ("GET", "/api/user/me"): ("contract", "test_acc_user_me_says_how_the_caller_signed_in"),
    ("POST", "/api/user/password"): ("deep", "test_acc_user_password_a_token_sets_the_first_one_and_never_replaces_it",
                                     "test_acc_user_password_change_ends_every_session_of_that_account_only"),
    ("GET", "/api/user/state"): ("contract", "test_acc_user_state_round_trips_and_is_bounded_in_bytes"),
    ("PUT", "/api/user/state"): ("contract", "test_acc_user_state_round_trips_and_is_bounded_in_bytes"),
    ("GET", "/api/me/export"): ("deep", "test_acc_export_holds_everything_of_one_account_and_nothing_of_another"),
    ("POST", "/api/me/delete"): ("deep", "test_p5_delete_account_removes_every_trace_and_nothing_of_the_others"),
    ("GET", "/api/logs/mine"): ("contract", "test_my_logs_show_only_my_entries_and_the_admin_sees_everyone"),
    # profile entries and CVs
    ("GET", "/api/profile/entries"): ("contract", "test_one_account_is_one_vault_whichever_of_its_tokens_is_used"),
    ("POST", "/api/profile/entries"): ("deep", "test_profile_entry_roundtrip"),
    ("PUT", "/api/profile/entries/{entry_id}"): ("deep", "test_profile_entry_edit_keeps_its_section_and_never_rewrites_a_checkpoint_answer"),
    ("DELETE", "/api/profile/entries/{entry_id}"): ("deep", "test_profile_entry_delete_takes_the_row_and_the_vector_of_that_entry_only"),
    ("GET", "/api/profile/cv"): ("contract", "test_confirming_an_upload_makes_it_the_current_cv"),
    ("GET", "/api/profile/cv/older"): ("contract", "test_a_replaced_cv_is_listed_for_its_owner_only"),
    ("POST", "/api/profile/cv"): ("deep", "test_an_accepted_upload_is_201_with_its_preview", "test_each_parse_failure_maps_to_its_status"),
    ("POST", "/api/profile/cv/{cv_id}/confirm"): ("contract", "test_confirming_an_upload_makes_it_the_current_cv"),
    ("DELETE", "/api/profile/cv/{cv_id}"): ("deep", "test_deleting_your_own_cv_is_a_204_with_no_body",
                                            "test_p4_deleting_a_cv_erases_its_text_and_keeps_the_runs_story"),
    # runs
    ("GET", "/api/runs"): ("contract", "test_runs_list_shows_your_runs_and_the_admin_sees_all"),
    ("POST", "/api/runs"): ("deep", "test_a_user_run_starts_on_their_own_cv", "test_a_retried_start_returns_the_same_run"),
    ("POST", "/api/runs/{run_id}/gate"): ("deep", "test_gate2_relays_gap_questions_and_answers", "test_gate_rejection_reopens_the_same_gate"),
    ("POST", "/api/runs/{run_id}/resume"): ("deep", "test_a_run_whose_worker_died_resumes_at_its_gate_and_finishes"),
    ("POST", "/api/runs/{run_id}/stop"): ("deep", "test_stop_during_a_step_keeps_that_steps_result_and_starts_no_other"),
    ("POST", "/api/runs/{run_id}/stream-ticket"): ("deep", "test_stream_ticket_over_http_opens_one_stream_of_its_owners_run"),
    ("GET", "/api/runs/{run_id}/events"): ("deep", "test_sse_streams_events", "test_stream_already_open_ends_once_its_token_is_dead"),
    ("GET", "/api/runs/{run_id}/log"): ("contract", "test_completed_run_log_has_document_artifact_and_owner"),
    ("GET", "/api/runs/{run_id}/document"): ("deep", "test_a_finished_run_is_closed_and_its_cv_saved_under_its_owner"),
    ("DELETE", "/api/runs/{run_id}/document"): ("deep", "test_p4_the_saved_tailored_cv_outlives_the_uploaded_one"),
    # the admin console
    ("POST", "/api/admin/login"): ("deep", "test_admin_login_opens_the_console_as_that_named_admin",
                                   "test_admin_login_says_the_same_for_a_wrong_name_and_a_wrong_password"),
    ("POST", "/api/admin/logout"): ("contract", "test_admin_logout_ends_one_session_and_logs_it_once"),
    ("GET", "/api/admin/me"): ("contract", "test_admin_login_opens_the_console_as_that_named_admin"),
    ("POST", "/api/admin/password"): ("deep", "test_admin_password_change_signs_that_admin_out_everywhere"),
    ("GET", "/api/admin/summary"): ("contract", "test_acc_console_the_summary_counts_each_token_once_by_its_state"),
    ("GET", "/api/admin/tokens"): ("contract", "test_acc_console_token_rows_show_state_and_runs_and_filter_by_both"),
    ("POST", "/api/admin/tokens"): ("deep", "test_acc_console_issue_makes_a_new_account_with_a_working_token"),
    ("POST", "/api/admin/tokens/{token_id}/revoke"): ("deep", "test_acc_console_revoke_signs_the_holder_out_now"),
    ("POST", "/api/admin/tokens/{token_id}/reissue"): ("deep", "test_acc_console_reissue_moves_the_account_to_a_new_token"),
    ("GET", "/api/admin/accounts"): ("contract", "test_acc_console_account_rows_describe_the_token_a_session_would_spend"),
    ("POST", "/api/admin/accounts/{profile_id}/grant-runs"): ("deep", "test_acc_console_grant_adds_runs_the_holder_can_see"),
    ("POST", "/api/admin/accounts/{profile_id}/delete"): ("deep", "test_p5_admin_delete_account_names_the_admin_who_did_it"),
    ("GET", "/api/admin/logs"): ("contract", "test_my_logs_show_only_my_entries_and_the_admin_sees_everyone"),
    ("GET", "/api/admin/users/{profile_id}/profile"): ("deep", "test_admin_vault_access_is_audited_first_and_scoped_to_that_account"),
    ("GET", "/api/admin/users/{profile_id}/cv"): ("deep", "test_admin_vault_access_is_audited_first_and_scoped_to_that_account"),
}
# These go over every route and only see it refuse. Naming one here would let any route pass.
_SWEEPING_TESTS = {
    "test_every_authed_route_401s_without_a_valid_token", "test_the_open_routes_never_ask_for_a_token",
    "test_every_admin_route_403s_a_user_and_the_403_is_audited", "test_every_user_only_route_403s_the_admin_and_the_403_is_audited",
    "test_p5_closing_account_is_refused_on_every_route_it_can_call",
}


def test_every_route_names_a_test_of_its_own():
    """Catches a route added or renamed with no test, and a test that was renamed or removed while still named here."""
    from backend.app import app

    served = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops}
    assert set(ROUTE_TESTS) == served
    for route, (depth, *names) in ROUTE_TESTS.items():
        assert depth in ("smoke", "contract", "deep") and names, route
        for name in names:
            assert name.startswith("test_") and callable(globals().get(name)), (route, name)
            assert name not in _SWEEPING_TESTS, (route, name)
    assert all(callable(globals().get(name)) for name in _SWEEPING_TESTS)   # a rename must not empty the list above


# --- the web page's side of the wire (frontend session, 2026-12-24) ------------------
# The page's own behaviour is tested in frontend/tests/. These two hold the parts
# that only fail once both halves meet.

_WEB = Path(__file__).resolve().parents[1] / "frontend"
_WEB_CALL = re.compile(
    r"""\b(get|post|put|del|upload|download)\(\s*(?:"(/[^"]*)"|`(/(?:\$\{[^}]*\}|[^`$])*)`)""")
_WEB_VERB = {"get": "get", "download": "get", "post": "post", "upload": "post",
             "put": "put", "del": "delete"}
# A trailing ${query} is a query string, not a path part (api.queryString).
_WEB_QUERY = re.compile(r"\$\{query\}")


def _web_calls():
    for path in sorted((_WEB / "src").rglob("*.js*")):
        for name, quoted, templated in _WEB_CALL.findall(path.read_text(encoding="utf-8")):
            url = _WEB_QUERY.sub("", quoted or templated).split("?")[0]
            yield path.name, _WEB_VERB[name], url


def test_every_request_the_web_page_makes_is_a_route_the_server_has():
    from backend.app import app

    routes = app.openapi()["paths"]
    calls = list(_web_calls())
    assert len(calls) > 40, "the scan found too little: has api.js changed shape?"

    def served(verb, url):
        # `${...}` in the page matches any one segment; a route's {name} likewise.
        wanted = ["*" if "${" in part else part for part in ("/api" + url).split("/")]
        for route, methods in routes.items():
            parts = route.split("/")
            if verb in methods and len(parts) == len(wanted) and all(
                    r.startswith("{") or w == "*" or r == w for r, w in zip(parts, wanted)):
                return True
        return False

    missing = sorted({(f, v, u) for f, v, u in calls if not served(v, u)})
    assert not missing, missing


def test_the_web_server_config_keeps_credentials_out_of_its_logs():
    conf = (_WEB / "nginx.conf.template").read_text(encoding="utf-8")
    log_format = re.search(r"log_format\s+agentic\s+(.*?);", conf, re.S).group(1)
    assert "$uri" in log_format
    for leaks in ("$request ", '$request"', "$request_uri", "$args", "$query_string", "$http_"):
        assert leaks not in log_format
    assert re.search(r"access_log\s+\S+\s+agentic;", conf)
    # A dropped run stream is logged with its whole request line: not below crit.
    stream = re.search(r"location ~ \^/api/runs/\[\^/\]\+/events\$ \{(.*?)\}\s*\n\s*\}", conf, re.S)
    assert stream and "error_log /var/log/nginx/error.log crit;" in conf
    # nginx must overwrite the client's own X-Forwarded-For, never append to it.
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in conf
    assert "$proxy_add_x_forwarded_for;" not in conf


def test_the_runbook_script_that_clears_old_shared_memory(tmp_path, monkeypatch, capsys):
    """context/Deploy.md section 11 step 8 (C9). Its body is run here against a
    stub `config`, so it can only reach tmp_path."""
    runbook = Path(__file__).resolve().parent.parent / "context" / "Deploy.md"
    if not runbook.exists():
        pytest.skip("context/Deploy.md is git-ignored and not in this checkout")
    found = re.search(r"\*\*Old shared agent memory \(C9\).*?<<'EOF'\n(.*?)\nEOF\n",
                      runbook.read_text(encoding="utf-8"), re.S)
    assert found, "the C9 script is no longer where the runbook had it"
    script = found.group(1)
    assert re.findall(r"^DELETE = (\w+)$", script, re.M) == ["False"]   # ships counting only
    assert "knowledge_base" not in script       # no path of its own: only config's

    learning = tmp_path / "c9" / "learning"     # its own folder, apart from the fixture's
    real = Path(__file__).resolve().parent.parent / "knowledge_base"
    assert real not in learning.resolve().parents
    seed, by_run, by_owner = {"note": "seed"}, {"note": "a", "run_id": "r1"}, {"note": "b", "owner": "p-1"}
    mixed = [seed, by_run, by_owner]
    as_lines = "".join(json.dumps(row) + "\n" for row in mixed)

    def put(name, text):
        path = learning / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    put("critic/exemplars.json", json.dumps(mixed))
    put("critic/feedback.jsonl", as_lines)
    # Odd spacing and non-ASCII text: any rewrite changes these bytes.
    put("document/exemplars.json", '[ {"note":"s\u00e9ed"} ]\n\n')
    put("document/feedback.jsonl", '{"note":"s\u00e9ed"}\n\n')
    put("document/corrections.json", "")
    put("accounts/p-1/critic/corrections.json", json.dumps(mixed))
    put("accounts/p-1/critic/feedback.jsonl", as_lines)
    put("agent_learnings.json", json.dumps([by_run]))

    def snapshot():
        return {p.relative_to(learning).as_posix(): p.read_bytes()
                for p in learning.rglob("*") if p.is_file()}

    stub = ModuleType("config")
    stub.KB_LEARNING_DIR = learning

    def run(source):
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "config", stub)
            exec(compile(source, "runbook-c9", "exec"), {"__name__": "__main__"})
        return capsys.readouterr().out.splitlines()

    changed = ["critic/exemplars.json", "critic/feedback.jsonl"]
    counted = [f"{learning / name} live rows: 2 seed rows kept: 1" for name in changed]

    before = snapshot()
    assert sorted(run(script)) == counted
    assert snapshot() == before

    assert sorted(run(script.replace("DELETE = False", "DELETE = True"))) == counted
    after = snapshot()
    assert json.loads(after["critic/exemplars.json"]) == [seed]
    assert [json.loads(x) for x in after["critic/feedback.jsonl"].decode().splitlines()] == [seed]
    assert {k: v for k, v in after.items() if k not in changed} == {
        k: v for k, v in before.items() if k not in changed}
