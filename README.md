# Multi-Agent CV Tailoring System

💻 **Live link:** http://3.25.67.6  
To open it and run anything, you need an account. Ask the owner for access. Approved accounts sign in with the password they set; admins also have an access token, which is not in the UI.  
To do a run: sign in, upload your CV, paste a job description, pick Demo or Live, then start it.  
At each of the four gates you can approve, edit or reject. At the end, download your patched CV.  
The frontend has a live pipeline view, evidence search, a Build Profile page, a CV screen, an account page (with data export and account deletion), and an audit trail for every run.

Give it a job description and your own CV. A team of agents works through it in
order:

1. Read the job's requirements.
2. Pull matching evidence from your profile knowledge base.
3. Score how well you fit.
4. Improve the parts of your CV that should change.
5. Review the result.

Built on LangGraph. A human can approve, edit or reject the work at each step,
and every claim must trace back to a real profile record.

---

## How it works

### 1. The pipeline

📊 **Diagram: Architecture**

![Architecture: supervisor, human gates, agents and the knowledge layer](docs/diagrams/architecture.svg)

- **Hub and spokes.** The Supervisor is plain routing code with no LLM. It
  sends work to one agent at a time, and every agent hands its result back to
  it. Agents never call each other.
- **Agents, in order:** `jd_analysis` → `profile` → `profile_enrich` →
  `matching` → `cv_link` → `document` → `critic` → `verifier` → `evaluation`
  (`verifier` and `evaluation` are placeholders for now).
  - `cv_link` isn't drawn in the diagram. It isn't an agent and makes no LLM
    call: it turns your CV PDF into a tree and links every line to the profile
    record behind it.
- **Four human gates.** These are LangGraph `interrupt()` pauses. Each paused
  run is saved to SQLite (`logs/checkpoints.sqlite`), so it survives a restart
  and can be resumed from another process; the web UI has a Resume action for a
  run parked at a gate. A rejected gate sends the work back to the agent that
  produced it.
- **Knowledge layer.** `profile` and `profile_enrich` use it today.
  - **Retrieval:** hybrid search (semantic plus keyword), re-ranked by a
    cross-encoder. Each account searches only its own entries and the shared seed data.
  - **Storage:** a Chroma vector store with `bge-base` embeddings, built from a
    JSON knowledge base that is the source of truth.
  - **Learning:** corrections from gate 4 are written per account. They are not
    read back into prompts yet.
  - **Do-not-claim:** an exact-match guard runs inside the Document writer. The
    Verifier's half of the check is not built.

### 2. What each agent writes

📊 **Diagram: GraphState**

![GraphState: which agent fills which field](docs/diagrams/graph_state.svg)

- **Shared state.** All agents share one typed state object, `GraphState`. It's
  saved at every step, so it doubles as the audit trail.
- **Each agent fills its own field.** `profile` fills two: `evidence` and
  `gap_questions`.
- **Gate 2 is the only gate that adds content.** It adds the gap-interview
  answers, which `profile_enrich` polishes, saves to the knowledge base and
  adds to the evidence.
- **The Document agent patches your CV instead of writing a new one.**
  - **Call 1, the planner:** grades each section, entry and line `keep`,
    `refine` or `rewrite`. The answer is cached on disk, so it isn't paid for
    twice.
  - **Call 2, the writer:** rewrites only the flagged lines, one section at a
    time.
  - **Guards in code:** reject any edit that cites no evidence, invents a
    number, or breaks the bullet rules. The original line is kept.

### 3. The review loop

📊 **Diagram: Review loop**

![Review loop: agents decide, the supervisor routes](docs/diagrams/review_loop.svg)

- **Agents decide.**
  - `critic` judges the draft: pass or revise.
  - `verifier` judges its claims: pass or fail.
  - A human judges the result at Gate 4.
- **The Supervisor routes.** It only reads those verdicts and a
  `revision_count`, then either sends the draft back to `document` or moves on.
- **One counter covers every redo,** whether it comes from a critique or a gate
  reject. It is capped at `max_revisions = 2`, so a run produces at most three
  drafts.

---

## Status

| Part | State |
|------|-------|
| `jd_analysis`, `profile`, `profile_enrich`, `matching`, `critic` | Real, one LLM call each. |
| `document` (CV patcher) + `cv_link` | Built, run offline only. Two LLM calls, plan answer cached. On a redo it reads the critic's and verifier's findings. Not yet seen against a live model. |
| `verifier`, `evaluation` | Placeholders, labelled as such. `verifier` always passes. `evaluation` checks only the keyword ATS score. The Verifier is out of scope for Stage 0 (decided 2026-10-07). |
| Supervisor routing, 4 gates, revision cap, SQLite checkpointing | Built and verified. |
| Retrieval (hybrid + re-rank) over Chroma | Built and test-covered. Results are limited to the account's own entries (unrun). |
| CV parsing + line-to-record linking | Built. Run 3 on the test CV: 73 of 74 lines matched, 1 partial. Matching fixes M1, M3, M4 and part of M5/M6 are in; M2 is open. |
| Backend (FastAPI) + frontend (React/Vite) | Built. Accounts and tokens are in SQLite (`knowledge_base/auth/accounts.db`). Admin and user password sign-in, per-user CV uploads, runs, audit and run logs, and account and CV deletion. A parked run survives a restart. Changes since 10-27 are unrun. |
| Live LLM runs | Partly proven: Groq works for four agents (10-24 round). Gemini and the fallback providers need re-testing. Gemini calls have a daily budget; past the limit, the next provider answers. |
| Docker + CI + deploy | Images are built by GitHub Actions. Deployed on AWS over plain HTTP since 2026-10-27: offline tests, then image build, then deploy on each green push to `main`. |
| Learning store | Gate-4 corrections are written per account (unrun). Reading them back into prompts (`build_context`) is not built. |
| Do-not-claim check | Exact-match guard in the Document writer. The Verifier's detector and grounding pass are not built. |
| Gate 5 (critique review) | Designed, not built. |

**Known gaps**
- **The redo loop has not run live.** `document` reads the critic's and verifier's
  findings on a redo, but neither the Critic nor the Document writer has been seen
  against a live model.
- **The Supervisor doesn't wait for the verifier.** It acts on the critic's
  verdict before the verifier runs. The agreed design is to decide only after
  both have finished.
- **Offline runs never exercise the Document writer.** Matching's offline
  fixture produces an empty fit report, so `document` makes no edits. Use
  `scripts/run_agent.py document` to exercise it.
- **Live runs are unfinished.** The Critic's findings and the Document writer
  have not been seen against a live model, and the planner tends to answer
  `keep` for every node.
- **Tests.** The last saved full test run (2026-10-27) was green. The work since
  then has not been run in the full suite, so expect failures until `pytest` is
  run. The suite is saved per run in `logs/testruns/`.
- **Most "fixed" claims in the bug log are offline-only:** they were checked by
  compiling or reading the code, not by a live run. The open and partly fixed
  bugs are listed in [`context/bugs_audit_fixed.md`](context/bugs_audit_fixed.md).
- **Account data is in SQLite; the profile index is still shared.** Accounts,
  tokens, credentials and per-user state are in `knowledge_base/auth/accounts.db`.
  The profile index is still one shared Chroma collection, and the per-profile
  vaults described under Next are not built. The old `profiles.json`,
  `tokens.json` and `requests.json` files are imported once and then frozen as a
  rollback.
- **Several server processes would split state.** The closing mark, the demo
  limit, the sign-in throttle and the run registry live in one process's memory.
  Run one worker.
- **`agents/CV_Link.py` has a capital letter in its name.** Every import spells it
  `CV_Link`, so it works on case-sensitive (Linux) filesystems too; keep that spelling
  in new imports.

**Next**
1. Run the full suite (`python scripts/dev.py test`) and fix what fails. The work
   since 10-27 has never been run.
2. Do a live run on the test CV to check both Document prompts and the Critic's
   findings.
3. Finish Stage 0 (approved 2026-09-27):
   - a per-profile data layer: one vault per account, with its own database and
     Chroma collection (designed, not built);
   - an intake interview for new users;
   - HTTPS and a domain;
   - a restore test for the server's backups (the runbook is in
     `context/Deploy.md` and has not been run).
4. Later: the Verifier, the learning selector (`build_context`), and the Verifier's
   half of the do-not-claim check.

---

## Models and configuration

All environment variables are read in one place: [`config.py`](config.py). The
template is [`.env.example`](.env.example).

Each agent's primary provider is set in `MODEL_CONFIG` in `config.py`. When a
call fails, `agents/base.py` moves to the next provider.

| Agent | Primary provider |
|-------|------------------|
| `jd_analysis`, `profile`, `matching`, `document_plan` (planner) | Groq Llama |
| `profile_enrich`, `verifier` | Cerebras Llama |
| `document` (writer), `critic` | Gemini Flash |
| `evaluation` | OpenRouter (free model) |

| Setting | What it does |
|---------|--------------|
| `TEST_MODE` | `dev` (default) or `eval`. Sets which provider keys the startup check requires. |
| `USE_FAKE_LLM=1` | Offline: a local fake LLM, no keys and no network. Overrides everything else. Can also be set per run from the UI. |
| `USE_OPENAI=1` | Sends every agent to `OPENAI_MODEL` (default `gpt-4o-mini`). |
| `GROQ_API_KEY`, `GOOGLE_API_KEY`, `OPENAI_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY` | Provider keys. |
| `EMBEDDING_MODEL`, `RERANKER_MODEL` | Local models: `bge-base-en-v1.5` and `bge-reranker-base`. |
| `CV_DEFAULT_PATH` | The sample CV, used as the admin and demo fallback when an account has uploaded none. Defaults to `knowledge_base/input/CV_test.pdf`. |
| `PLAN_CACHE` | `1` caches the Document planner's answer in `logs/plan_cache/`; `0` calls the model every time. |
| `ADMIN_TOKEN` | The admin credential for the web UI. Admins can also sign in with a password. |
| `DEFAULT_RUN_ALLOWANCE` | Starting run allowance for new non-admin accounts (default 2). Demo runs do not use it. |
| `GEMINI_DAILY_LIMIT`, `GEMINI_ALERT_THRESHOLD` | Gemini calls per day (default 1500; alert at 1200). Past the limit, the next provider answers (`agents/gemini_budget.py`). |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL`, `LANGFUSE_ENABLED` | Tracing runs when both keys are set. `LANGFUSE_ENABLED=0` turns it off even when they are set. |
| `THROTTLE_TRUST_IP` | Off by default. Trust the client address for the sign-in throttle only behind a proxy that sets it. |
| `STREAM_ALLOW_TOKEN_QUERY` | Default on: the run stream still accepts `?token=`. Set to `0` once no client uses it. |
| `KB_AUTH_DIR`, `CV_UPLOADS_DIR`, `RUNS_DIR`, `LOGPLANE_DIR`, `CHECKPOINT_DB`, `OUTPUTS_DIR` | Where account data, CV uploads, run logs, the log plane, checkpoints and exports are kept. The defaults are inside the project folder. |

**Defined in `config.py` but not used yet:**
- `DATABASE_URL`, kept for a future Postgres checkpointer (SQLite is what's in
  use).

---

## Project layout

```
.
├── agents/            # one node per agent + supervisor (routing, gates) + base (LLM calls) + gemini_budget
├── state/             # GraphState and every typed artifact (Pydantic)
├── prompts/           # one folder per agent, versioned system.yaml
├── vectordb/          # embeddings, Chroma store, retriever, re-ranker, ingest, erase
├── utils/             # human gates, checkpointer, CV parsing/editing (cv_handling/), final review, plan cache
├── knowledge_base/    # profile, documents, do_not_claim, instructions, learning, auth (accounts.db), chroma index
├── learning/          # learning store (account-scoped corrections and feedback); the selector is not built
├── evaluation/        # keyword ATS check, wired into the Evaluation node; other checks not built
├── backend/           # FastAPI: auth, runs, CV uploads, admin, log plane, gate relay to the UI
├── frontend/          # React + Vite single-page app (Docker/nginx image included)
├── scripts/           # runners: graph, single agent, dev launcher, KB build, storage and system checks, demos
├── tests/             # pytest suite
├── context/           # project docs: work log, per-role design notes, bug lists
├── docs/diagrams/     # the diagrams in this README
├── config.py          # the only place env vars are read
├── Dockerfile         # backend image (frontend has its own in frontend/)
├── docker-compose.yml # backend + frontend together
├── .github/workflows/ # CI: offline tests, image builds, deploy on green main
└── main.py            # config + prompt self-check, no API calls
```

---

## Setup

Requires **Python 3.12** (chromadb, spacy and torch have no wheels for 3.14 yet).
On macOS: `brew install python@3.12`.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m spacy download en_core_web_sm
cp .env.example .env        # then fill in the keys you need
python main.py              # prints the model assignment, which keys are set, and every prompt version
```

Build the knowledge base and vector index (synthetic data, seeded):

```bash
python scripts/generate_kb_data.py
python scripts/setup_kb_prep.py
python scripts/build_vectordb.py
```

## Run it

```bash
# whole graph offline: fake LLM, no API keys, approve every gate
USE_FAKE_LLM=1 python scripts/run_graph.py --auto-approve

# one agent on seeded inputs (the real offline check for the Document writer)
USE_FAKE_LLM=1 python scripts/run_agent.py document

# backend :8000 + frontend :5173 (add --offline for the fake LLM)
python scripts/dev.py up

# tests
python scripts/dev.py test

# read-only check of the stored data
python scripts/check_storage.py --scan
```

- **Docker:** `docker compose up --build` starts the backend and the nginx
  frontend. It defaults to the fake LLM; set `COMPOSE_USE_FAKE_LLM=0` to go live.
  `python scripts/dev.py up --docker` does the same for local development. CI
  builds the same images on each push. The choices behind it are in
  [`context/final_docker_descision.md`](context/final_docker_descision.md).
- **Smoke test a running backend:** `python scripts/dev.py smoke`.
- **Interactive run:** `run_graph.py` without `--auto-approve` stops at each gate
  and asks you in the terminal.
- **Resume a paused run:** pass `--thread <id> --resume`.
- **Exercise the review loop offline:** set `FAKE_CRITIC_VERDICT=revise`.

---

## Live deployment

The project is hosted at **`http://3.25.67.6`**. It is plain HTTP, with no HTTPS
or domain yet. The page you reach is the web UI, served by nginx. Port 80 is
the only published port, and the API sits behind it.

> **Live runs are admin-only for now.** Approved accounts can run in Demo mode.
> Everyone else requests access, and the owner approves it.

### 1. Get the admin token

The admin token is the `ADMIN_TOKEN` value in the server's `.env`. It is not
issued through the UI. Admins can also sign in with a password, set up with the
admin CLI (`python -m backend.admin_cli`).

- **Owner:** read it from the `.env` on the server. If it is empty, generate
  one, set it and restart the backend:
  ```bash
  python -c "import secrets; print(secrets.token_urlsafe(32))"
  ```
- **Everyone else:** you don't need the token. Request access on the sign-in
  screen and set a password; the owner approves the request.
- The owner must set `ADMIN_TOKEN`. With it empty, nobody can administer the
  system and no user can be approved.
- Treat it like a password. Never commit it or paste it into a shared chat.

### 2. Access it

1. Open `http://3.25.67.6` in a browser.
2. Sign in: an admin with the admin token or admin password, or an approved user
   with the password they set.
3. The Account page then shows your role, your runs, your CV and your data export.

### 3. Execute a run

1. Upload your CV on the CV screen. An admin without an upload uses the sample CV.
2. Open the run screen and paste a job description.
3. Choose the mode:
   - **Demo (offline):** a fake LLM, no provider keys used. Open to every
     approved account. It does not use the run allowance. Starts are capped at
     20 per hour per account.
   - **Live:** real models. Admin-only for now. The server needs its provider
     keys set, and it refuses a live run when they are missing.
4. Start the run, then work through the four human gates, approving, editing
   or rejecting at each.
5. Download the patched CV at the end.

**Which CV is used.** A run uses the CV the account uploaded. An admin with no
upload falls back to the shared sample CV, which is labelled as a sample.
Deleting a CV erases its text from past runs. If the sample file is missing on
the server, the run is refused with "No CV is configured on the server."

**Run limits.** The admin is never counted against an allowance. Other accounts
get a run allowance that the admin sets; `DEFAULT_RUN_ALLOWANCE` (default 2) is
the starting value. Demo runs do not use the allowance. Live runs do.

### 4. Other accounts

A visitor requests access and sets a password on the sign-in screen. The admin
approves the request. An approved account can sign in and run in Demo mode.
Live runs stay admin-only until the owner opens them.

---

## Further reading

- [`context/context.md`](context/context.md): full chronological work log.
- [`context/context_Agents+Orchestration.md`](context/context_Agents+Orchestration.md):
  agent design and build record.
- [`context/context_KB+Semantic+RAG.md`](context/context_KB+Semantic+RAG.md):
  retrieval stack.
- [`context/context_Eval_Learning loop.md`](context/context_Eval_Learning%20loop.md):
  Critic, Verifier and the planned loop.
- [`context/context_Pipeline Infra+Config+Testing.md`](context/context_Pipeline%20Infra+Config+Testing.md):
  config, tests, CI and deployment.
- [`context/bugs_audit_fixed.md`](context/bugs_audit_fixed.md): the master bug
  log, open and fixed.
- [`context/test_status.md`](context/test_status.md): the latest test results.
- [`explanations.md`](explanations.md): the vector layer, explained step by
  step.
