# AGENTS.md

Entry point for AI coding agents working on **Heimdall** (multi-tenant RAG-as-a-Service).

The rules live in `docs/`. This file is only the **map** plus the few facts that are
specific to this machine and are written down nowhere else. Do not copy rules here —
point to them instead, so there is one source of truth.

## 1. Read these, in this order

| # | File | What it governs |
|---|---|---|
| 1 | `docs/RULES.md` | How to write code here: the work loop, the reporting format |
| 2 | `docs/ARCHITECTURE.md` | How the system works (source of truth for design) |
| 3 | `docs/SECURITY.md` | Security requirements |
| 4 | `docs/TASKS.md` | The ordered task list — work one task at a time |
| 5 | `docs/DECISIONS.md` | Why each architecture choice was made (ADRs) |
| 6 | `docs/MEMORY.md` | Current state, what was verified, what is next |

Also available: `.agents/skills/` (and `.opencode/skills/`) — per-area skill files.
`docs/PRD.md` explains what the product is for.

## 2. The rules that are easiest to break

Full text in `docs/SECURITY.md` and `docs/ARCHITECTURE.md`; this is only the short list.

1. **Tenant isolation** — filter by `tenant_id` inside every SQL query, never in Python.
   `tenant_id` comes only from the authenticated key/session. Another tenant's resource
   is **404**, never 403.
2. **Secrets** — never commit `.env`, never log API keys, passwords, or full prompts.
   A key secret is shown once, at creation, and never again.
3. **Endpoints stay thin** — `api/v1/` validates and delegates; logic lives in
   `services/` and `rag/`.
4. **Alembic only** for schema changes; never edit an applied migration.
5. **Errors are structured** — `{"detail": {"code": ..., "message": ...}}`.
6. **No new dependency** without a reason recorded in `docs/DECISIONS.md`.
7. **Tracing must never raise into the request path** (Phase 3).
8. **Retrieval changes need `make eval` before and after**, both results reported.
9. **Every new tenant-scoped path gets a cross-tenant isolation test.**

Fixed decisions (arq not Celery, `X-API-Key` header, local Ollama, Rs 0 budget) are in
`docs/DECISIONS.md` — ADR-004, ADR-005, ADR-011, ADR-012, ADR-013.

## 3. Commands on this machine

`make` is **not installed** here. Run the underlying command directly, and always with
`python -m` (Windows Application Control blocks `.exe` launchers).

```powershell
# from E:\heimdall_rag
docker compose up -d              # PostgreSQL + Redis
docker compose ps                 # NOT "up ps"

# from E:\heimdall_rag\backend
python -m uvicorn app.main:app --reload          # API -> http://localhost:8000/docs
python -m arq app.workers.settings.WorkerSettings # background worker
python -m alembic upgrade head                    # migrations (dev DB)
python -m pytest -q                               # full suite (~31 min here)
python -m pytest tests/unit/api/test_query.py -q   # one file
python -m app.cli ingest <file> --tenant-id <id>
python -m app.cli create-key "Name" --scopes admin,documents,query
python -m evals.run_eval --retrieval-only
```

Alembic against the **test** database (dev first, then override, then clear):

```powershell
$env:DATABASE_URL = (python -c "from app.core.config import get_settings; print(get_settings().test_database_url)")
python -m alembic upgrade head
Remove-Item Env:DATABASE_URL
```

## 4. Testing facts that are not written down elsewhere

- The suite only touches **`heimdall_test`**. `backend/tests/conftest.py` refuses any
  other database name and takes an **OS file lock**, so only **one pytest session** may
  run at a time. A second one exits with *"Another pytest session is already using
  heimdall_test"*. Never run two suites at once.
- **Do not restart Docker or Ollama during a suite run** — it causes
  `ConnectionRefusedError`.
- **Never use sleeps in tests.** Inject a fake clock (see `services/usage.py`).
- **Never hit a real LLM in a test.** Use `FakeLLM`; the embedder test needs Ollama and
  is skipped in CI.
- The rate limiter is tested against `FakeRedis` (`conftest.py`); the real-Redis path is
  verified by hand.
- Live progress: `python -u -m pytest … | Tee-Object`. Without `-u`, pytest output is
  block-buffered and looks frozen.
- The test database is slow (~2 s per statement), so the full suite takes ~30 minutes.
  That is normal, not a hang.
- `git add` explicit paths — never `git add .`, never `.env`.
