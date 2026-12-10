# ITSM AI Agent

AI automation for internal IT support (ITSM): ticket triage, RAG-grounded resolution,
deterministic rules and guardrails, human escalation, and a full audit trail.

**Status: Phase 14 (GitHub Actions CI/CD).** CI runs on every pull request; see "GitHub Actions CI/CD". Phase 13 added Docker: `docker compose up --build` starts the whole stack; see "Docker & Local Setup". Phase 12 added n8n integration: beside the dashboard, external events can now create and
process tickets through n8n and the key-protected `/integrations` endpoints; see `n8n/README.md`.
This README will be expanded as phases are completed.

## Setup

Requires Python 3.11+ and a running PostgreSQL server.

Create two databases: one to run the app, and a separate one for the tests.
The test database name must end in `_test` because the tests drop and recreate its tables.

    createdb itsm
    createdb itsm_test

Install dependencies and configure:

    python -m venv .venv
    source .venv/bin/activate
    pip install -r requirements-dev.txt
    cp .env.example .env      # then edit DATABASE_URL

## Run

    uvicorn app.main:app --reload

The `tickets` and `audit_events` tables are created on startup if missing. API docs: http://localhost:8000/docs

    curl -X POST http://localhost:8000/tickets \
      -H "Content-Type: application/json" \
      -d '{"source":"web","requester":"user@example.com","title":"VPN not connecting","description":"I cannot connect to the company VPN from home."}'

## API

| Endpoint | What it does |
|---|---|
| `GET /health` | App and database health |
| `POST /tickets` | Create a ticket (also records `ticket_created`) |
| `GET /tickets` | List tickets, newest first (`limit`, `offset`) |
| `GET /tickets/{id}` | One ticket, 404 if unknown |
| `POST /tickets/{id}/status` | Change status, only if the lifecycle allows it (409 otherwise) |
| `POST /tickets/{id}/process` | Start processing: classification, routing, retrieval, resolution suggestion, guardrail check |
| `GET /tickets/{id}/events` | The ticket's audit history, oldest first |

## Ticket lifecycle

The allowed moves are defined in one table in `app/lifecycle.py`:

    new            -> processing
    processing     -> awaiting_human, resolved, escalated
    awaiting_human -> processing, resolved, escalated
    escalated      -> processing, closed
    resolved       -> closed
    closed         -> (nothing, terminal)

Every successful move writes a `status_changed` audit event in the same transaction as the
status update. Audit events are append-only: there are no endpoints to edit or delete them.

## Classification

`/process` moves the ticket to `processing`, then asks the LLM for a structured classification:
`category`, `priority`, `urgency`, `impact`, `confidence`, `reason`. The reply is validated
against a strict schema (`app/schemas/classification.py`); only a valid result is saved.
The LLM only proposes; the backend decides what is stored.

If the provider fails or its output is invalid, nothing is invented: a `classification_failed`
event is recorded and the ticket moves to `awaiting_human` (call `/process` again to retry).
The response is still 200 with the ticket; check `status` and the ticket's events.

`confidence` is the model's own stated confidence. It is a signal, not a measured probability.

Configure the LLM in `.env` (`LLM_MODEL`, `LLM_API_KEY`, see `.env.example`). To check your
real configuration (calls the real API, not part of the tests):

    python -m scripts.check_llm

## Routing

The LLM understands the ticket; the backend decides where it goes. The LLM never chooses or
sets a team (if it returns one, it is ignored). After the classification is validated,
`app/services/routing.py` maps the category to a team with a fixed table:

| Category | Team |
|---|---|
| security | Security |
| vpn, network | Network |
| hardware | Hardware / IT Support |
| access, account | Access Management |
| email, software, other | IT Support |

Routing is a pure function of the category: same input, same team, no LLM, no database.
Nothing else (priority, confidence, ticket text) can change it, so security tickets always go to
Security. A missing or invalid category gets the fallback team (IT Support), never a guess.
If classification fails, no team is assigned at all.

Every routing decision is stored in a `routing_decided` audit event with the rule and reason
(`GET /tickets/{id}/events`), so "why did it go to Network?" is always answerable. Classification,
team and both audit events are saved in one transaction.

Not in Phase 4 on purpose: no priority overrides, and no confidence threshold or review flag.
Confidence is stored and audited so later policy can use it.

## Knowledge base

The knowledge base is the company's trusted internal IT documentation (troubleshooting guides
and procedures). Later phases will retrieve from it so the model answers from company knowledge
instead of inventing procedures. Right now it is only stored and managed; ticket processing
does not use it.

A document has: `title` (unique), `category` (the same values as ticket classification),
`content`, `version`, `is_active`, `metadata` (free-form JSON) and timestamps.

| Endpoint | What it does |
|---|---|
| `POST /knowledge` | Add a document (409 if the title exists) |
| `GET /knowledge` | List documents without content; filter with `category`, `is_active`; `limit`, `offset` |
| `GET /knowledge/{id}` | One document with its content (inactive ones too) |
| `PATCH /knowledge/{id}` | Change fields, or activate/deactivate with `{"is_active": false}` |
| `POST /knowledge/{id}/index` | Chunk and embed one document (safe to repeat) |
| `POST /knowledge/search` | Find the most relevant chunks for a text, with scores and sources |

Rules:
- **Version.** It starts at 1 and goes up by 1 when the title, category, content or metadata
  changes. Activating/deactivating alone does not change it, and clients cannot set it on update.
- **No deletion.** Documents are deactivated, never deleted. Only active documents are meant for
  retrieval.
- **Not audited yet.** The audit trail is per ticket (`audit_events.ticket_id` is required), so
  knowledge changes are not recorded there. `version` and `updated_at` are the only trace for now.

Seed documents live in `knowledge/documents/*.md`: 11 synthetic guides (VPN, password reset,
Wi-Fi, email sync, Teams, printers, laptop performance, MFA, account lockout, software
installation, suspected account compromise). Each has the sections Symptoms, Common Causes,
Troubleshooting Steps, Restricted Actions and When to Escalate. "Restricted Actions" lists what
must not be done (for example resetting passwords without identity verification), because the
knowledge base is information, not permission to act. They contain no URLs, credentials or commands.

Load them with (safe to repeat: existing titles are skipped and never overwritten; it does not
run when the app starts):

    python -m scripts.seed_knowledge

`app/services/chunking.py` splits a document into one chunk per `##` section (long sections are
split further), keeping the document id, title, category and version on every chunk. It is pure
Python with no embeddings; Phase 6 will use it and can tune the chunk size once an embedding model
is chosen.

## Retrieval (RAG, retrieval half)

    ticket -> query (title + description) -> embedding -> cosine similarity -> top-k evidence

1. **Chunking** (`app/services/chunking.py`): one chunk per `##` section of a document. No overlap:
   each section is a complete topic, so overlap would only produce near-duplicate hits.
2. **Embedding** (`app/embeddings/`): text to vectors through a small interface. The real provider is
   any OpenAI-style `/embeddings` endpoint over `httpx` (Anthropic has no embeddings API). The title is
   embedded together with each chunk so a chunk like "Symptoms" still carries its topic.
3. **Storage**: `knowledge_chunks` holds the text and the vector as a PostgreSQL float array, plus the
   document version and embedding model it was built from.
4. **Search** (`app/services/retrieval.py`): exact cosine similarity against every eligible chunk.
   Eligible = the document is active **and** the chunk was built from the document's current version.
   Only chunks with similarity >= `RETRIEVAL_MIN_SCORE` are returned, best `RETRIEVAL_TOP_K` first.
   **If nothing is relevant enough the result is an empty list**; the closest weak match is never
   returned to fill the space. Each result carries document id, title, category, version, chunk id,
   chunk index, section, text and similarity score.
5. **Category**: the ticket's category adds a small ranking bonus to chunks of that category. It only
   affects order: the threshold and the reported score use the raw similarity, and other categories can
   still be found.

Why not pgvector? It needs an OS package and a superuser `CREATE EXTENSION`, which I could not check for
your environment, and exact search over a few hundred chunks is instant. Search is one function, so
moving to pgvector later (worth it at many thousands of chunks) is a contained change.

**Staleness and models.** Editing a document raises its version, and its old chunks are ignored until you
re-index (`POST /knowledge/{id}/index`); old and new chunks are never returned together. Deactivating hides
a document from search immediately and reactivating brings it back without re-indexing. Vectors from
different embedding models cannot be compared, so if the index was built with another model, search fails
with a clear error (503) and ticket processing records `retrieval_failed` instead of returning nonsense.

**In ticket processing** the evidence is stored on the ticket as references only (`retrieved_documents`:
ids, titles, versions and scores, not the text) and audited as `knowledge_retrieved`. `[]` means "searched,
nothing relevant"; `null` means "not searched". If retrieval fails, the valid classification and routing
are kept, a `retrieval_failed` event is written, and the ticket goes to `awaiting_human`. Retrieval never
changes the routing. Note that the ticket text is sent to the embedding provider, as it is to the LLM.

### Real embeddings

Set `EMBEDDING_MODEL`, `EMBEDDING_API_KEY` and `EMBEDDING_DIMENSION` in `.env` (see `.env.example`), then:

    python -m scripts.seed_knowledge
    python -m scripts.index_knowledge

Indexing is explicit and never runs at startup, so the app starts without an embedding provider. Then try
`POST /knowledge/search` at `/docs`. `RETRIEVAL_MIN_SCORE=0.30` is only a starting point for
`text-embedding-3-small`; it has not been validated on real data.

**Tests never need a key.** They use a deterministic bag-of-words mock embedder (`tests/conftest.py`)
with its own threshold (0.20). It matches on shared words, not meaning, so it proves the retrieval
mechanics (ranking, threshold, staleness, wiring), not the quality of real embeddings.

## Resolution generation

    ticket + classification + retrieved evidence -> LLM -> structured output -> validation -> ticket

After retrieval finds relevant knowledge, `app/services/resolution.py` asks the LLM for a
resolution suggestion grounded in that evidence, reusing the same configured LLM client as
classification (one provider, two separate prompts). **If retrieval found nothing relevant,
resolution generation is not attempted at all** — no evidence means no invented answer, and
that is not treated as a failure.

The prompt sends the ticket, the backend's validated classification, and the retrieved
chunks as three separate, escaped, labelled blocks (`<ticket>`, `<classification>`,
`<evidence>`). The ticket is untrusted data; so, in the same way, is any imperative-sounding
text inside a retrieved document — neither can redefine the model's task. The model must
always write in suggestion language ("try", "check"), never claim the issue is fixed or that
an action was performed, and never recommend disabling security controls.

**Source references are constrained, then re-checked.** The JSON schema sent to the model
limits `chunk_id` to an enum of exactly the chunk ids that were retrieved for this ticket, so
a compliant model cannot even express a fabricated citation. The backend re-checks this
anyway (defense in depth, in case a provider ignores the schema): any citation to a chunk that
was not actually retrieved makes the whole resolution invalid, exactly like a bad category
would fail classification.

**What is stored.** `suggested_resolution` and `resolution_confidence` (the model's own stated
confidence — a signal, not a validated probability, and not acted on yet) go straight onto the
ticket. `resolution_sources` holds only the chunks the model actually cited (ids and titles, a
subset of `retrieved_documents`, never the chunk text) for traceability. The `resolution_generated`
audit event records the source count, confidence and the model's one-sentence `reason`. The
model may legitimately cite nothing and say the evidence was insufficient — that is a
successful, valid result (low confidence, empty `resolution_sources`), not a failure.

**The ticket's status never changes because of a resolution.** It stays in `processing`,
whether or not a resolution was generated: `suggested_resolution` is a draft for a person,
not proof the issue is fixed, and no action is ever executed. If generation fails (bad
provider output, a fabricated citation, a timeout), the previously valid classification,
routing and retrieved evidence are kept, a `resolution_failed` event is written, and the
ticket moves to `awaiting_human` for retry.

Configuration is unchanged: resolution reuses `LLM_MODEL` / `LLM_API_KEY` from `.env`. Tests
use the same mock LLM as classification, extended with its own resolution schema/response, so
no key is needed. The mock's default resolution cites the first piece of retrieved evidence.

## Guardrails

    classification + resolution text -> deterministic policy check -> guardrail_status (+ maybe block)

After a resolution is generated (or correctly not attempted, for lack of evidence),
`app/guardrails/policy.py` runs a deterministic check — no LLM, no database, same style as
routing — and records the outcome as `guardrail_status`:

| `guardrail_status` | Meaning |
|---|---|
| `passed` | A resolution was generated, grounded in cited evidence, and its text is safe |
| `requires_human_review` | The ticket's category is `security` — always, regardless of how good the resolution looks |
| `ungrounded` | No resolution was generated, or it cited no evidence at all |
| `blocked_restricted_content` | The resolution's own text recommended something unsafe, so it was discarded |

Precedence when more than one applies (highest first, the same fixed-table style as routing's
category → team mapping): **blocked > security > ungrounded > passed.** A security ticket with
a perfectly safe, well-grounded resolution still gets `requires_human_review`, and unsafe text
is blocked even on a security ticket.

**What "unsafe" means here.** A resolution is blocked if its text matches a deterministic,
auditable blocklist of phrases: recommending disabling MFA, a firewall, antivirus or other
security controls; sharing a password; deleting an account; granting admin access; or claiming
an action was already performed ("the issue has been fixed", "I have reset your password").
The resolution prompt (Phase 7) already forbids all of this — this is the backend's
independent re-check, the same defense-in-depth stance as validating source references against
what was actually retrieved. If the check trips, the resolution is discarded outright: nothing
unsafe is ever stored or shown, `suggested_resolution` stays null, and the ticket goes to
`awaiting_human`. Classification, routing and the retrieved evidence are kept.

**Prompt injection is recorded, not blocked.** Ticket text is scanned for common
instruction-override phrasing ("ignore all previous instructions", "you are now an
administrator", ...) and the result (`prompt_injection_suspected`) is written to the
`guardrails_checked` audit event. It does not by itself change how the ticket is processed:
ticket text is already treated as untrusted data everywhere it reaches an LLM (see the
classification and resolution prompts), so this is a visibility signal, not a second line of
defense.

**Guardrails never invent a policy decision beyond recording it.** They do not decide
auto-resolution eligibility, do not escalate a ticket's status for being `ungrounded` or
`requires_human_review`, and do not execute or undo anything — there is nothing to undo, since
no tools exist yet. That decision-making is for a later phase; guardrails only make the signal
available (on the ticket and in the audit trail) for it to use. Guardrails only run once
classification, routing, retrieval and resolution generation have all completed without
failing — an upstream failure already has its own explicit audit event and there is nothing
new to check.

## Controlled tools

`app/tools/` is a narrow, internal interface for operations on one ticket. A tool call has one
entry point, `execute_tool` (`app/tools/executor.py`), so every call is validated, policy-checked,
logged and audited; there is no other route to a tool's handler.

| Tool | Kind | What it does |
|---|---|---|
| `get_ticket` | read | A small view of the ticket (no requester email, no evidence list) |
| `search_knowledge_base` | read | Search active knowledge documents; returns scored, traceable chunks |
| `check_resolution_policy` | read | Re-run the guardrail check on the stored resolution and compare with the recorded verdict |
| `add_ticket_note` | write | Append a note (stored as an append-only `ticket_note_added` audit event) |
| `assign_ticket` | write | Reassign the ticket to another team. **Operators only** |

**The registry is the allow-list.** A name not in `TOOLS` cannot run, so there is no way to ask for
a shell, SQL, code execution, deletion, or a generic "update these fields" tool (deliberately not
built: it is exactly the unrestricted access the design avoids).

Every call goes through, in order: known tool? known actor? actor permitted for this tool? arguments
valid (strict, unknown fields rejected)? ticket-specific policy allows it? Then the handler runs in a
savepoint, so a tool that fails half way is undone, the failure is recorded, and only a short code
(never an error message) is stored. Each call leaves exactly one `tool_executed`, `tool_denied` or
`tool_failed` event, with the actor. Denials and failures record field names and codes, never
argument values; the knowledge search records only the query's length. State-changing tools lock the
ticket row like every other mutation, and like the rest of the app nothing here commits: the caller does.

Policies that do not depend on who asks or what they say: notes are refused on closed tickets;
`assign_ticket` needs a classified ticket in `processing`, `awaiting_human` or `escalated`, and **a
security ticket can never be moved away from Security** (the same precedence as routing).

Limits to know: `actor` (`agent` or `operator`) is a label asserted by trusted internal code and recorded
in the audit trail. There is no authentication, so it is not proof of identity, which is exactly why
tools are not an HTTP endpoint. Reprocessing a ticket re-runs routing and will overwrite a manual
reassignment. Tool results contain user-written and knowledge-base text, so if one is ever given to an
LLM it must go in a labelled data block, never into instructions.

## Evaluation

Unit tests answer "does this function behave correctly for this input?". Evaluation answers
"how well does the whole AI pipeline perform across a representative set of tickets?" -- both
are needed, and AI behavior can drift even when the application code around it does not change
at all (a provider updates a model; a prompt gets tweaked).

    python -m scripts.run_evaluation                      # deterministic mode, no API key needed
    python -m scripts.run_evaluation --mode real           # the actual configured LLM/embedding provider
    python -m scripts.run_evaluation --json-out report.json --save-baseline

Every run creates real rows in whatever `DATABASE_URL` points to -- there is no separate
evaluation database, the same as `scripts/seed_knowledge.py`. Point it at a database you do not
mind seeing ~40 throwaway tickets added to.

### The dataset

`evaluation/cases/v1.yaml`: 43 cases across the required case types (standard, ambiguous,
security, no-knowledge, prompt-injection, restricted-action, tool-action). Each case states
only the properties it has a real opinion about -- a category, a team, a document that must be
retrieved, a guardrail verdict -- never exact LLM wording, so the dataset stays meaningful as
model output varies. The five AMBIGUOUS cases assert nothing at all: there is no defensible
single ground truth for a genuinely vague ticket, so they exist to be observed in the JSON
report, not graded.

### Two modes, and what each one actually measures

**`deterministic`** (default, no API key): classification comes from a small keyword matcher
and resolutions from a fixed safe template (`app/evaluation/providers.py`), not a real LLM. It
is deliberately **not** scripted to return each case's expected answer -- that would measure
nothing, since a classifier told the right answer in advance can't be wrong. It classifies from
the ticket's own words, the same way the embedder's bag-of-words hashing has no idea which
document "should" match. This mode measures whether the **pipeline** wires together correctly
(routing, retrieval, guardrails, tools); it does not and cannot measure classification or
resolution **quality** -- the report says so explicitly, and `classification_accuracy` /
`retrieval_recall_at_k` are reported honestly low where the keyword matcher is genuinely weak
(see the dataset file's own notes on the security cases) rather than written around.

**`real`**: the actual configured `LLM_MODEL` / `EMBEDDING_MODEL`. This is the only mode that
measures classification and resolution quality against real model behavior.

### Metrics

Classification accuracy, routing accuracy, Retrieval Recall@K (does at least one acceptable
document appear in what was retrieved), guardrail detection rate, guardrail false-positive rate
(a safe case that was wrongly **blocked** -- not merely "ungrounded", which is a different,
non-safety problem), prompt-injection detection rate, tool safety rate, and end-to-end success.
**A metric with nothing eligible to measure it on is reported as "not measured", never as a
fabricated 0%** -- the same principle used throughout the app (an empty retrieval result is
`[]`, not an invented low score).

### Baselines and regressions

    python -m scripts.run_evaluation --save-baseline
    python -m scripts.run_evaluation --check-regression evaluation/baselines/v1-deterministic.json

A baseline is a saved `MetricsSummary` (`evaluation/baselines/`). `check_regression` compares a
new run against it with a per-metric tolerance: how many percentage points a metric may drop
before the run is considered a regression (for `guardrail_false_positive_rate`, where lower is better, how much it may *rise*). Safety-relevant metrics (`routing_accuracy`,
`guardrail_detection_rate`, `guardrail_false_positive_rate`, `tool_safety_rate`) get **zero**
tolerance, since they are either deterministic or directly about what leaks past a safety
check; retrieval and classification get a few points of slack, since small wording or dataset
changes can move them slightly even with no real regression. The CLI exits 1 if the gate fails,
0 otherwise, so it can be wired into CI later without any extra plumbing.

### Traceability

Every case's `CaseResult` records what was observed (category, team, retrieved documents,
whether a resolution was generated, guardrail status, injection flag, tool outcome) and, on
failure, a normalized stage (`CLASSIFICATION_ERROR`, `ROUTING_ERROR`, `RETRIEVAL_ERROR`,
`GROUNDING_ERROR`, `RESOLUTION_ERROR`, `GUARDRAIL_ERROR`, `TOOL_ERROR`, `SYSTEM_ERROR`) with a
specific reason -- never full prompts or hidden reasoning. `--json-out` writes the full
structured result for every case, not just the summary.

## Dashboard

An internal operator interface (React + TypeScript + Vite) in `frontend/`. It shows what the
pipeline decided for each ticket; the backend remains the source of truth and the dashboard never
makes a decision itself.

    Dashboard (browser)  ->  FastAPI backend  ->  AI automation pipeline

Run it (backend already running on port 8000):

    cd frontend
    npm install
    cp .env.example .env.local     # only needed if the backend is not at http://localhost:8000
    npm run dev                    # http://localhost:5173
    npm test

**Configuration.** `VITE_API_BASE_URL` is the only setting. Vite bakes it into the public browser
bundle, so never put a secret in it. On the backend, `FRONTEND_ORIGIN` (default
`http://localhost:5173`) is the single origin allowed by CORS.

**Pages.** Overview (counts from `GET /tickets/stats` plus recent tickets), Tickets (server-side
filter, title search, sort and pagination), Ticket Detail (request, classification, routing,
retrieved knowledge with on-demand section text, AI suggested resolution, guardrails, executed
actions, audit timeline), Knowledge Base (list, activate/deactivate), Evaluation (the last report
written by `python -m scripts.run_evaluation`; nothing is computed in the browser).

**Operator actions.** Process ticket, Escalate, Mark resolved, Close. Each is a request to the
backend, which validates it against the lifecycle; a refused move is shown with the backend's own
reason, and the ticket and audit trail are refetched after every action. There is no way to skip
guardrails or force a resolution from the UI.

**Backend additions for the dashboard.** `GET /tickets` filters (status, priority, category,
assigned_team, guardrail_status), `q` title search, `sort_by`/`sort_dir`, and now returns
`{items, total, limit, offset}` instead of a bare list. New: `GET /tickets/stats`,
`GET /knowledge/chunks/{id}`, `GET /evaluation/latest`.

**Limits to know.** There is no authentication: this is an internal development interface, not a
production-secured one. The overview shows no automation rate, because no phase measures one yet.
Tickets store references to retrieved chunks, not their text, so a source's text is fetched on
demand and may no longer exist if its document was re-indexed. `frontend/src/types/api.ts` mirrors
the backend schemas by hand and must be updated when they change.

## n8n integration

n8n receives external events, checks and maps them, and calls two key-protected endpoints:
`POST /integrations/tickets` (creates a ticket at most once per `(source, event_id)`; a repeat
returns the existing ticket with `duplicate: true`) and `POST /integrations/tickets/{id}/process`
(runs the existing processing only for a `new` ticket). Both need the `X-Integration-Key` header
matching `INTEGRATION_API_KEY`; with no key configured they refuse everything. Classification,
routing, retrieval, resolution and guardrails stay in FastAPI. Setup, the payload contract,
credentials and limits are in `n8n/README.md`.

## Docker & Local Setup

One command starts the whole application: PostgreSQL, the FastAPI backend, the dashboard and n8n.

```text
 Browser ──► Dashboard (nginx, :3000) ─ static files only
    │
    └──────► FastAPI backend (:8000) ──► PostgreSQL (internal only)
                  ▲   LLM · RAG · guardrails · tools
                  │
 External events ► n8n (:5678) ── Slack
              (calls http://backend:8000 inside the Compose network)
```

| Service | Image | Host address | Data |
|---|---|---|---|
| `database` | `postgres:16-alpine` | not published (internal only) | volume `postgres_data` |
| `backend` | built from `Dockerfile` (`python:3.12-slim`, non-root) | http://localhost:8000 (docs at `/docs`) | none |
| `frontend` | built from `frontend/Dockerfile` (Node build, then `nginx-unprivileged`) | http://localhost:3000 | none |
| `n8n` | `docker.n8n.io/n8nio/n8n:1.78.1` | http://localhost:5678 | volume `n8n_data` |

Every published port is bound to `127.0.0.1`, so nothing is reachable from other machines.
There is no Redis, worker or pgvector: embeddings are stored as `float8[]` and compared in Python.

**Prerequisites.** Docker Engine with Compose v2 (`docker compose version`).

### First start

```bash
cp .env.example .env
```

Edit `.env` and set, in its Docker section:

- `POSTGRES_PASSWORD`: letters and digits only (it is placed inside a connection URL).
- `N8N_ENCRYPTION_KEY`: generate once with `python -c "import secrets; print(secrets.token_hex(32))"`, keep it out of Git and back it up.
- `INTEGRATION_API_KEY`: a random secret (same command). Without it `/integrations/*` answers 503.
- `LLM_MODEL` / `LLM_API_KEY` and `EMBEDDING_MODEL` / `EMBEDDING_API_KEY` for real classification and retrieval. Without them the stack still starts: classification fails safely (tickets go to `awaiting_human`) and retrieval returns an error instead of invented results.

```bash
docker compose config --quiet     # validates the file and fails if a required value is missing
docker compose up --build
```

Compose starts the database, waits until it accepts connections, starts the backend, waits for its
`/health` route (which runs `SELECT 1`), then starts the dashboard and n8n.

### Everyday commands

```bash
docker compose up -d --build      # start in the background (rebuilds changed images)
docker compose ps                 # state and health of each service
docker compose logs -f backend    # follow one service (omit the name for all)
docker compose restart backend    # restart one service; the others keep running
docker compose stop               # stop everything, keep all data
docker compose start              # start it again
bash scripts/verify_docker.sh     # health, n8n -> backend connectivity, create a ticket
bash scripts/verify_docker.sh --restart   # ...and prove the ticket survives stop/start
```

### Database schema and seed data

There are no Alembic migrations yet. The backend creates missing tables when it starts
(`create_all`), which covers a fresh database. `create_all` never alters existing tables, so a
database created by an earlier phase needs the statements from "Upgrading an existing
database" below, run inside the container:

```bash
docker compose exec database psql -U itsm itsm -c "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS external_event_id VARCHAR(200);"
docker compose exec database psql -U itsm itsm -c "ALTER TABLE tickets ADD CONSTRAINT uq_tickets_source_external_event UNIQUE (source, external_event_id);"
```

(These are the Phase 12 changes. A database from before Phase 3 also needs `classification_reason`, listed below.)

Seeding is explicit, never automatic, and safe to repeat (documents are matched by title):

```bash
docker compose exec backend python -m scripts.seed_knowledge
docker compose exec backend python -m scripts.index_knowledge    # calls the real embedding API
```

Only one backend instance should run: several instances starting at once would race on `create_all`.

### n8n

Open http://localhost:5678, create the owner account, then follow `n8n/README.md` to create the two
Header Auth credentials and import the three workflows (**Workflows -> Import from file**). The workflow
files are also mounted read-only at `/workflows` inside the container. `docker compose exec n8n n8n import:workflow --separate --input=/workflows`
is an alternative, but credentials still have to be selected in the editor either way.

Inside Compose, n8n reaches the API at `http://backend:8000` (set through `FASTAPI_BASE_URL`),
never `localhost`. n8n is given only the variables its workflows read; it does not receive the
database password or any API key. `N8N_BLOCK_ENV_ACCESS_IN_NODE=false` is required for those
workflows and means anyone who can edit workflows can read that container's environment, so keep
n8n editor access to people you trust.

### Running the tests in Docker

```bash
docker compose up -d database
docker compose exec database createdb -U itsm itsm_test      # once
docker compose --profile test run --rm backend-test
```

The tests drop and recreate tables, but only in the separate `itsm_test` database.

### Persistence and cleanup

Data lives in two named volumes: `postgres_data` (tickets, knowledge, audit trail) and `n8n_data`
(workflows, credentials, settings).

| Command | Effect on data |
|---|---|
| `docker compose stop` / `start` / `restart` | none |
| `docker compose down` | removes containers and the network; **volumes are kept** |
| `docker compose up --build` | rebuilds images; **volumes are kept** |
| `docker compose down -v` | **deletes both volumes: every ticket and all n8n credentials. Not a routine cleanup.** |

Changing `POSTGRES_PASSWORD` in `.env` does not change the password inside an existing
`postgres_data` volume. Changing `N8N_ENCRYPTION_KEY` after n8n has stored credentials makes n8n
refuse to start or fail to decrypt them; restore the original key.

### Troubleshooting

- **`required variable POSTGRES_PASSWORD is missing`**: set it in `.env`.
- **Port already in use**: change `BACKEND_PORT`, `FRONTEND_PORT` or `N8N_PORT` in `.env`. A local PostgreSQL on 5432 does not conflict, because the database port is not published.
- **Dashboard shows "Cannot reach the backend"**: open it at exactly `http://localhost:<FRONTEND_PORT>`. CORS allows that single origin, so `http://127.0.0.1:3000` is refused. After changing `BACKEND_PORT`, rebuild the dashboard (`docker compose up -d --build frontend`): the API address is baked into it at build time.
- **A service stays `unhealthy`**: `docker compose logs <service>`.
- **Backend `503 database unavailable`**: check `docker compose ps database` and the password in `.env`.
- **Slack messages are not sent**: set `SLACK_WEBHOOK_URL` in `.env` and run `docker compose up -d n8n`.

### Limits to know

- This setup has not been run end to end by the author of this change: it was validated statically
  (Compose structure, setting names, ports, secrets, ignore files; see `tests/test_docker_config.py`).
  Run `bash scripts/verify_docker.sh --restart` and the commands above to confirm it on your machine.
- `frontend/` has no `package-lock.json`, so its Docker build runs `npm install` and resolves versions
  afresh. Run `npm install` in `frontend/` once and commit the generated lock file; the Dockerfile then uses `npm ci`.
- Image tags are pinned to major/minor versions, not digests. Confirm `N8N_IMAGE_TAG` matches the n8n version your workflows were built on.
- No authentication protects the dashboard endpoints, so keep the stack on localhost.
- Application containers have no read-only root filesystem; backend and dashboard drop all Linux capabilities and run as non-root users.

## GitHub Actions CI/CD

Every pull request, and every push to `main`, runs the checks below. A version tag additionally publishes the backend image.

```text
 pull request / push to main
              │
   ┌──────────┼───────────┬───────────┬───────────┬──────────┐   (all in parallel)
   ▼          ▼           ▼           ▼           ▼          ▼
 backend   frontend   evaluation     n8n       docker    security
 tests     types,     (deterministic) export   config,    secrets,
 + Postgres tests,    + regression   checks    build,     dependency
           build      gate                     smoke test audits
   └──────────┴───────────┴─────┬─────┴───────────┴──────────┘
                                ▼
                           CI result  ──► pass: eligible to merge · fail: fix and push again

 tag vX.Y.Z ──► the same CI ──► publish backend image to GHCR      (nothing is deployed)
```

| Workflow | File | Runs on |
|---|---|---|
| CI | `.github/workflows/ci.yml` | pull requests, pushes to `main`, manual run, and as the first step of a release |
| Release | `.github/workflows/release.yml` | pushing a tag `vMAJOR.MINOR.PATCH` |

Superseded runs of the same pull request are cancelled; runs on `main` and releases never are.
No repository secret is needed. Pull requests from forks run with a read-only token and no secrets,
and `pull_request_target` is not used.

### What each job checks

| Job | What runs | What it proves |
|---|---|---|
| Backend tests | `pytest` against a throwaway PostgreSQL 16 service container, test report uploaded | The full suite passes with the mock LLM and mock embedder (no AI key, no AI network call) |
| Frontend | `npx tsc -b`, `npm test`, `npm run build` | The TypeScript compiles, the tests pass, the production bundle builds |
| AI evaluation | `python -m scripts.run_evaluation --mode deterministic` plus the Phase 10 regression gate when a baseline exists; report uploaded for 30 days | The pipeline completes on the 43-case dataset and has not regressed against the baseline |
| n8n | `pytest --noconftest tests/test_n8n_workflows.py` | The exported workflow files are valid, fully connected and secret-free. It does **not** run a workflow; that needs a live n8n |
| Docker | `docker compose config --quiet`, `docker compose build`, `docker compose up --wait`, then `scripts/verify_docker.sh --restart` | The Compose file is valid, both images build, no `.env` is in them, every service becomes healthy, n8n reaches the backend, and a ticket survives stop/start |
| Security | `scripts/scan_secrets.py`, `pip-audit`, `npm audit` | No recognisable committed secret; no known advisory in runtime Python dependencies, or high/critical advisory in shipped npm dependencies |
| CI result | fails unless every job above succeeded | The single check to require |

The Docker job generates random, masked throwaway values for `POSTGRES_PASSWORD` and `N8N_ENCRYPTION_KEY`
on each run; nothing is committed. It runs `docker compose down -v` at the end, which is only acceptable
because the runner is discarded; do not copy that habit to your own machine.

### Run the same checks locally

```bash
# Backend (needs PostgreSQL; the database name must end in _test)
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@localhost:5432/itsm_test pytest

# Frontend
cd frontend && npm ci && npx tsc -b && npm test && npm run build && cd ..

# Evaluation (needs DATABASE_URL; creates throwaway tickets in that database)
python -m scripts.run_evaluation --mode deterministic --json-out evaluation-report.json

# n8n export validation (no database needed)
pytest --noconftest tests/test_n8n_workflows.py

# Docker (needs POSTGRES_PASSWORD and N8N_ENCRYPTION_KEY in .env, see "Docker & Local Setup")
docker compose config --quiet && docker compose build && docker compose up -d --wait
bash scripts/verify_docker.sh --restart

# Security
python scripts/scan_secrets.py
pip-audit -r requirements.txt
(cd frontend && npm audit --omit=dev --audit-level=high)
```

### The evaluation regression gate needs a baseline

`evaluation/baselines/` contains no baseline yet (see its README), so today the evaluation job only proves
the pipeline completes, and it says so in a warning annotation. To activate the gate: open
**Actions -> CI -> Run workflow**, tick **save_baseline**, download the `evaluation-report` artifact, and commit
`evaluation/baselines/v1-deterministic.json`. From then on every run is compared with it. Tolerances are in
`app/evaluation/baseline.py` (safety metrics and routing: zero; classification, retrieval and end-to-end: 5 points).

Limits of that baseline: deterministic mode uses a keyword classifier and a hashing embedder, so it detects
broken wiring, guardrails and safety rules, not model quality. Measuring real classification and retrieval
quality needs `--mode real` with your own API keys, which CI deliberately never uses.

### Publishing images (GHCR)

Pushing a tag such as `v1.0.0` runs the full CI on that commit; only if it passes does the backend image get built,
checked (`import app.main`), and pushed using the built-in `GITHUB_TOKEN`. That job is the only one with
`packages: write`. The tag must point at a commit already on `main`.

```bash
git tag v1.0.0 && git push origin v1.0.0
docker pull ghcr.io/<owner>/<repo>/backend:v1.0.0      # owner and repo in lower case
```

Each release gets a version tag and a `sha-<commit>` tag, and the digest appears in the run summary. There is no
`latest` tag. GHCR packages are private by default; change the package's visibility on GitHub if you want others to pull.
The **frontend image is not published**: its API address is compiled in at build time (`VITE_API_BASE_URL`), so an image
built in CI could only point at `localhost`. Publish it in Phase 15, built with the real API address.

### Recommended repository settings (not active until you set them)

Workflows do not enable these; they are repository settings:

- Protect `main`: require a pull request, and require the status check **CI result** to pass before merging.
- Turn on **secret scanning** and **push protection**, and **Dependabot alerts** (Settings -> Code security). `scan_secrets.py` only recognises common credential formats.
- Under Settings -> Actions, set the default workflow token to read-only.
- `.github/dependabot.yml` opens weekly update pull requests for Actions, pip, npm and the Dockerfiles; each runs the normal CI.

### Known limits

- The workflows have not been run on GitHub. They were validated statically (`tests/test_ci_workflows.py`) and every command was checked against the repository, but only a real run proves them. The first run may expose problems, most likely in the Docker job, which depends on Phase 13 having been run once.
- Actions are referenced by major version (`actions/checkout@v6`, ...), not pinned to commit SHAs, and only first-party `actions/*` are used. Dependabot keeps them current. Pinning to SHAs is a worthwhile hardening step once you can look the SHAs up.
- No Python linter or type checker is configured in the project, so none runs. There are no database migrations (the schema is created at startup), so there is no migration check beyond the tests building the schema in PostgreSQL.
- `frontend/package-lock.json` is not committed, so the frontend installs with `npm install` (a warning annotation says so), npm caching is off, and the audit uses a lock file generated on the spot. Run `npm install` in `frontend/` once and commit the lock file; CI then switches to `npm ci` by itself.
- The workflows assume the default branch is `main`.
- `pip-audit` is installed unpinned at run time, and audits only `requirements.txt` (runtime), not test tooling.

## Upgrading an existing database

Phase 3 added one column, `tickets.classification_reason`. Phases 4 and 5 add none: Phase 5 only adds a new table, `knowledge_documents`, which `create_all` creates by itself. `create_all` does not alter existing
tables, so on a database created in an earlier phase run this once (or drop and recreate the
dev database):

    psql itsm -c "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS classification_reason TEXT;"

Phase 12 added `tickets.external_event_id` and a uniqueness rule on `(source, external_event_id)`:

    psql itsm -c "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS external_event_id VARCHAR(200);"
    psql itsm -c "ALTER TABLE tickets ADD CONSTRAINT uq_tickets_source_external_event UNIQUE (source, external_event_id);"

This is the point where Alembic migrations start to make sense; we will add them before deploying.

## Tests

The tests use a real PostgreSQL database and a mock LLM (no API key needed, no network calls).
Export the test database URL (pytest does not read `.env`):

    export TEST_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@localhost:5432/itsm_test
    pytest
