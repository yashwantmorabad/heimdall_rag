# AGENTS.md

Instructions for AI coding agents working on **Heimdall** (multi-tenant RAG-as-a-Service).

Heimdall lets a tenant upload documents and ask questions; the answer is grounded in
that tenant's documents, cited, and traced. Everything runs locally: PostgreSQL +
pgvector, Redis, Ollama, arq, FastAPI, Next.js.

## 1. Read these before you change anything

| File | What it tells you |
|---|---|
| `docs/PRD.md` | What we are building and why |
| `docs/ARCHITECTURE.md` | How the system works (source of truth) |
| `docs/RULES.md` | How to write code here |
| `docs/SECURITY.md` | Security requirements |
| `docs/TASKS.md` | The ordered task list (work one task at a time) |
| `docs/DECISIONS.md` | Why each architecture choice was made (ADRs) |
| `docs/MEMORY.md` | Current state, what was verified, what is next |

If a doc conflicts with `docs/ARCHITECTURE.md`, follow the architecture and record the
change in `docs/DECISIONS.md`.

## 2. Fixed decisions — do not re-litigate

- **Python 3.11, FastAPI, SQLAlchemy (async), Alembic, PostgreSQL 16 + pgvector.**
- **Background jobs use arq with Redis.** Never Celery, never RQ.
- **Programmatic API auth uses the `X-API-Key` header.** Dashboard users use a session
  cookie. The two are never interchangeable.
- **API keys are SHA-256 hashed, shown once, and never logged.**
- **Scopes are exactly `query`, `documents`, `admin`.** Anything else is a 422.
- **Local LLM through Ollama.** No paid APIs, no credit card, ever (Rs 0 budget).
- **Embedding:** `nomic-embed-text` (768 dims). Reranker: local cross-encoder.
- **Redis outage policy (ADR-013):**
  - `POST /v1/query` and all `/v1/documents` routes **fail closed** (HTTP 503).
  - `/v1/keys` routes and `GET /v1/usage` are **best effort** — they stay reachable so
    an operator can still revoke a leaked key during an outage.
  - Both modes still return 429 with `Retry-After` when Redis is up and the limit is hit.

## 3. Layout

```
backend/app/
  core/       settings, security, logging, queue
  api/        deps.py (auth + tenant + rate limiting), v1/ (thin endpoints)
  schemas/    Pydantic request/response models
  db/         models/, session.py
  services/   business logic (keys, usage, quotas, rate limiting)
  rag/        ingestion/, retrieval/, reranking/, generation/, pipeline.py
  tracing/    tracer and spans          (Phase 3)
  workers/    arq jobs
backend/tests/  unit/  integration/  isolation/
backend/migrations/versions/  Alembic migrations
evals/        datasets/, run_eval.py, reports/
frontend/     Next.js Watchtower dashboard (Phase 4)
docs/         PRD, ARCHITECTURE, RULES, SECURITY, TASKS, DECISIONS, MEMORY
```

## 4. Non-negotiables

1. **Tenant isolation.** Every tenant-owned table has `tenant_id NOT NULL` and an index
   on it. Every query filters by `tenant_id` **inside the SQL**. `tenant_id` comes only
   from the authenticated key/session — never from the body, query string, or a header.
   Another tenant's resource returns **404**, never 403.
2. **Endpoints stay thin.** `api/v1/` receives, validates, calls a service, returns a
   schema. Business logic lives in `services/`; RAG logic in `rag/`.
3. **Secrets.** Never commit `.env`. Never log API keys, passwords, or full prompts
   containing user documents. Never return a key secret after its creation response.
4. **Migrations only through Alembic.** Never edit an applied migration.
5. **Errors are structured:** `{"detail": {"code": ..., "message": ...}}`.
6. **No new dependency** without a reason recorded in `docs/DECISIONS.md`.
7. **Tracing must never raise into the request path** (Phase 3).
8. **Retrieval changes need `make eval` before and after**, with both results reported.
9. **Every new tenant-scoped endpoint or query path gets a cross-tenant isolation test.**

## 5. Commands

`make` is not installed on this machine. Run the underlying command directly, and always
with `python -m` (Windows Application Control blocks `.exe` launchers).

```powershell
# from E:\heimdall_rag
docker compose up -d              # PostgreSQL + Redis
docker compose ps                 # NOT "up ps"

# from E:\heimdall_rag\backend
python -m uvicorn app.main:app --reload          # API  -> http://localhost:8000/docs
python -m arq app.workers.settings.WorkerSettings # background worker
python -m alembic upgrade head                    # migrations (dev DB)
python -m pytest -q                               # full suite (~31 min here)
python -m pytest tests/unit/api/test_query.py -q   # one file
python -m app.cli ingest <file> --tenant-id <id>
python -m app.cli create-key "Name" --scopes admin,documents,query
python -m evals.run_eval --retrieval-only
```

To point Alembic at the test database (dev first, then override, then clear):

```powershell
$env:DATABASE_URL = (python -c "from app.core.config import get_settings; print(get_settings().test_database_url)")
python -m alembic upgrade head
Remove-Item Env:DATABASE_URL
```

## 6. Testing rules (learned the hard way — please keep them)

- **The suite only touches `heimdall_test`.** `backend/tests/conftest.py` refuses to run
  against any other database name, and it takes an **OS file lock** so only **one pytest
  session** may use the database at a time. A second session exits with
  *"Another pytest session is already using heimdall_test"*. Never run two suites at once.
- **Do not restart Docker or Ollama during a suite run.** It causes `ConnectionRefusedError`.
- **Never use sleeps in tests.** Inject a fake clock (see `services/usage.py`).
- **Never hit a real LLM in a test.** Use `FakeLLM`; the embedder test needs Ollama and is
  skipped in CI.
- **The rate limiter is tested against `FakeRedis`** in `conftest.py`. The real-Redis path
  is verified manually.
- Live progress: `python -u -m pytest … | Tee-Object`. Without `-u`, pytest output is
  block-buffered and looks frozen.
- The test database is slow (~2 s per statement on this machine). The full suite takes
  about 30 minutes. That is normal, not a hang.

## 7. Workflow for every task

1. **READ** the relevant docs and the code you will touch.
2. **UNDERSTAND** the current behaviour. Grep for every caller before changing a function.
3. **PLAN.** If the change touches more than two files, write a short plan and wait for
   approval.
4. **IMPLEMENT** only the intended task. No unrelated edits.
5. **TEST.** Run the affected tests, then the full suite before closing a phase.
6. **REVIEW** the diff for secrets, debug prints, and dead code.
7. **FIX.**
8. **COMMIT** small commits with `feat:` / `fix:` / `docs:` / `test:` / `refactor:` / `chore:`.
   `git add` explicit paths — never `git add .`, never `.env`.
9. **UPDATE DOCS** — `docs/TASKS.md` (tick the task only when verified),
   `docs/MEMORY.md` (record only verified results), `docs/DECISIONS.md` (architecture
   changes).

## 8. Definition of done

1. Tests pass, including isolation tests for new tenant-scoped paths.
2. `make eval` run before and after retrieval-related changes, with both results reported.
3. The diff has been reviewed for secrets, unrelated edits, and unsafe logging.
4. `docs/TASKS.md` and `docs/MEMORY.md` updated; `docs/DECISIONS.md` updated if an
   architecture decision changed.
5. Committed with explicit paths and pushed.

## 9. How to report

1. Files changed.
2. What was implemented.
3. Tests and checks run, **with the actual final output line** (never "tests pass"
   without the pasted counts).
4. Evaluation numbers, if retrieval or prompts changed.
5. Remaining issues, skipped work, and risks the user must know about.
