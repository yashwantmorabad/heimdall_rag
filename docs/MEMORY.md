# Project Memory
 
> Records the actual current state of Heimdall. Update this file after every task. Permanent architecture decisions belong in `DECISIONS.md`.
 
## Current Status

**Terminal RAG plan: Stage 1 (Ingestion) COMPLETE. Stage 2 (`ask`) COMPLETE. Stage 3 (Evaluation) COMPLETE.**

Stage 1 is a five-step assembly line in `backend/app/rag/ingestion/`:

`FILE -> parse -> clean -> chunk -> embed -> store (PostgreSQL)`

| Step | File | What it does |
|---|---|---|
| Parse | `parsers.py` | Reads PDF (PyMuPDF), TXT, Markdown and returns pages with page numbers |
| Clean | `cleaner.py` | Strips control characters, collapses whitespace, trims ends |
| Chunk | `chunker.py` | Structure-aware: headings (Markdown), pages (PDF), sliding window (TXT) |
| Embed | `embedder.py` | `nomic-embed-text` (768 dimensions); adds the embedding and the model name to each chunk |
| Store | `pipeline.py` (TXN 2) | Deletes old chunks, inserts new ones in one transaction, scoped by `tenant_id` |
| Orchestrate | `pipeline.py` | Runs the steps in order with 3 transactions: create doc → replace chunks → update status |

Command: `python -m app.cli ingest <file> --tenant-id <id>`

Stage 2 (`ask`) is a four-step pipeline:

`QUESTION -> embed (search_query:) -> vector search (tenant_id filter) -> prompt + LLM -> answer + citations`

| Step | File | What it does |
|---|---|---|
| Embed | `embedder.py` | `embed_queries()` with `search_query:` prefix via Ollama `nomic-embed-text` |
| Search | `vector_search.py` | Cosine distance `<=>` with `WHERE tenant_id = ...` in SQL |
| Prompt | `prompt.py` | Numbered `[Source N]` blocks, 4-chunk cap, citation extraction |
| LLM | `llm.py` | `OllamaLLM` (qwen3:4b, 120s timeout, think=false) or `FakeLLM` for tests |

Command: `python -m app.cli ask "<question>" --tenant-id <id>`

Stage 3 (Evaluation) runner: `evals/run_eval.py`

Commands:
- `python -m evals.run_eval --retrieval-only` — fast, no LLM
- `python -m evals.run_eval --full-run` — with LLM (qwen3:4b)
- `python -m evals.run_eval --retrieval-only --fake` — no DB/Ollama needed

Metrics: Recall@K (K=1,3,5), Strict Recall@K, Doc/Page Recall@K, distance stats (min/median/max per group), answer correctness (key_facts check), manual review flagging.

Reports saved to `evals/reports/eval_YYYYMMDD_HHMMSS.json`.

Tests: 213 tests pass in about 31 minutes on this machine (re-run `python -m pytest -q` from `backend` to confirm). SQLAlchemy pinned to 2.0.55 (Windows Application Control blocks `_cache_key_cy.pyd`).

Environment is set up: Docker (PostgreSQL + pgvector, Redis, ports bound to localhost only), Alembic migrations 0001 to 1c7b70d692aa applied (unique constraint on documents.tenant_id + filename), Ollama running `qwen3:4b` (about 3.2 GB, 100% GPU, thinking off, context 4096), embedding and reranker models cached on `E:\ai\hf-cache`. Sample documents are in `samples/` and 30 sample questions (21 answerable, 9 not) are in `evals/datasets/sample_questions.jsonl`.

Working mode: opencode is used as a read-only tutor. It shows code in the chat and I type it myself. One stage at a time.

## Completed

- Setup: Docker, Ollama with `qwen3:4b`, embedding and reranker models, Alembic, migrations 0001 to 0003 (tenants, users, api_keys, documents, chunks)
- Stage 1 ingestion pipeline (parse, clean, chunk, embed, store) and the CLI `ingest` command, with unit and integration tests
- Sample documents and a 30-question sample set (21 answerable, 9 unanswerable) with key_facts
- Stage 2 Piece 1: LLM service interface (OllamaLLM + FakeLLM) in backend/app/rag/generation/llm.py
- Stage 2 Piece 2: Tenant-scoped vector retrieval in backend/app/rag/retrieval/vector_search.py
- Stage 2 Piece 3: Prompt builder (build_prompt, generate_answer) in backend/app/rag/generation/prompt.py with numbered source blocks, citation extraction, 4-chunk token budget
- Stage 2 Piece 4: CLI `ask` command in backend/app/cli.py with two subcommands (ingest, ask), per-step timings
- Stage 2 Piece 5: Tests — tenant isolation (tests/isolation), prompt builder unit tests (tests/unit/rag/test_prompt.py), full ask flow integration (tests/integration/test_ask_flow.py)
- Stage 2 Piece 6: Manual try-out — 6 questions from sample_questions.jsonl (4 answered, 2 correctly abstained)
- Stage 3: Evaluation runner `evals/run_eval.py` with retrieval-only and full-run modes, fake mode for testing, report generation in `evals/reports/`, key_facts-based answer correctness checking, manual review flagging, per_question_details sorted by distance
- TASK-029 (30 evaluation questions) and TASK-030 (evaluation runner) COMPLETE
- API key foundation (TASK-021): key service (generate/hash/verify), CLI `create-key` command for dev tenant, FastAPI dependency `get_api_key` + `require_scope` + `get_tenant_id` in `app/api/deps.py`, 401/403 behavior, scope check, `last_used_at` update
- POST /v1/documents (TASK-023): file validation (type by content+ext, size, safe names), storage at STORAGE_PATH/<tenant_id>/<document_id>.<ext>, document row status=queued, arq job enqueued, 202 response, cleanup on error, 409 duplicate, 503 Redis down
- arq worker (TASK-024): `app/workers/ingestion.py` job `ingest_document`, `app/workers/settings.py` WorkerSettings, reuses existing `ingest_file` with `document_id` + `original_filename`, status transitions queued→processing→ready/failed, idempotent retries via unique constraint, safe error messages, no auto-reload
- Document CRUD (TASK-025): GET /v1/documents (paginated), GET /v1/documents/{id}, DELETE /v1/documents/{id} (cascades chunks + file), all tenant-scoped, 404 for foreign tenants
- POST /v1/query (TASK-026): shared pipeline in `app/rag/pipeline.py`, schemas in `app/schemas/query.py`, endpoint in `app/api/v1/query.py` with 401/403/422/503, guardrail at distance > 0.42, async via `asyncio.to_thread` (embedder) and `httpx.AsyncClient` (LLM), tests in `tests/unit/api/test_query.py` and `tests/isolation/test_query_isolation.py`, manual verified: 9:30 PM answer with source, unanswerable returns abstention, 401 without key
- Phase 2 Pieces 1-2 (TASK-040, TASK-041): per-IP rate-limit settings (`RATE_LIMIT_PER_IP_PER_MINUTE`, `RATE_LIMIT_REDIS_TIMEOUT_SECONDS`) in config + .env.example; admin key endpoints in `app/api/v1/keys.py` (GET/POST /v1/keys, DELETE /v1/keys/{id}, POST /v1/keys/{id}/rotate) with scope validation (query/documents/admin only, else 422), active-key limit 5 → 409 `key_limit_reached`, revoke, rotate (one transaction, same scopes/expiry, new secret shown once), expired+revoked keys share one 401 body; service functions in `app/services/keys.py` (`validate_scopes`, `KeyLimitError`, list/get/revoke/rotate; expired+revoked keys excluded from the active count); CLI `create-key` gets scope validation via the service; 11 service + 13 API tests in `tests/unit`; full suite 185 passed in 25 min.
- Test stability fixes (three separate causes of "tenant not present" FK errors): `backend/pytest.ini` uses function-scoped asyncio loops (a session loop deferred async fixture teardown, so one test's table wipe deleted the next test's tenant); tenant fixtures insert with `INSERT ... ON CONFLICT DO NOTHING` (a plain SELECT can see a row another transaction is deleting); `backend/tests/conftest.py` takes a session lock on the test database so only one pytest session can run at a time (two sessions delete each other's rows).
- Phase 2 Piece 3 (TASK-043 recording half): `usage_events` table (`app/db/models/usage_event.py`, migration 0005) with tenant FK + index and a kind CHECK; usage service `app/services/usage.py` (`record_usage`, `get_month_usage`, `month_bounds`, injected clock, half-open UTC calendar month); POST /v1/query records one `query` event after the pipeline (guardrail refusals count against quota); POST /v1/documents records one `upload` event with the stored file size; rejected requests (401/403/422/429/503) record nothing; 7 service + 5 endpoint tests; full suite 197 passed in 28 min.
- Phase 2 Piece 4a (TASK-043 quota half): `QuotaExceededError` + `check_query_quota` in `app/services/usage.py` (counts the tenant's `query` events in the current UTC calendar month, injected clock); POST /v1/query checks the quota **before** the pipeline and returns 429 `quota_exceeded` (the pipeline never runs, and the rejected request records no usage event); quota is per tenant, `MONTHLY_QUERY_QUOTA=1000`; 3 service + 2 endpoint tests.
- Phase 2 Piece 4b (TASK-044): `GET /v1/usage` in `app/api/v1/usage.py` (router registered in `app/main.py`) works for any valid tenant key (no extra scope) and returns the current UTC month window (`period_start`, `period_end`, `quota_resets_at`), `queries_used`, `query_quota`, `queries_remaining`, `uploads` and `bytes_uploaded`; the count reuses the tenant-scoped `get_month_usage` SQL; 3 endpoint tests including tenant-isolation and 401-without-key.
- Phase 2 Piece 5 (TASK-042): `app/services/rate_limit.py` (fixed-window counters in Redis, the window bucket is part of the key so counters reset themselves, 0.5 s Redis timeout, fail closed); `rate_limit_ip` runs before the key is verified, `rate_limit_key` after; both wired to every `/v1` router in `app/main.py` via `include_router(dependencies=...)` (include-level dependencies run before a route's own `require_scope`); over the limit -> 429 `rate_limited` with a `Retry-After` header; Redis down or not started -> 503 `service_unavailable`; `X-Forwarded-For` is ignored (the real peer address is used); the arq pool is reused as the Redis client (`app.state.redis`); tests use a `FakeRedis` in `conftest.py`; 6 limiter tests. The login/signup part of TASK-042 moved to Phase 4 as TASK-020 (those endpoints do not exist yet).
- Phase 2 close-out fix — Redis outage policy (ADR-013): the blanket "fail closed" wiring wrongly took `/v1/keys` and `/v1/usage` down with Redis, which left no way to revoke a leaked key during an outage. `app/api/deps.py` now has `rate_limit_ip_best_effort` / `rate_limit_key_best_effort` (same checks, `fail_closed=False`) and `app/main.py` registers `RATE_LIMIT_DEPS_BEST_EFFORT` for the keys and usage routers; query and documents keep the strict 503. Both modes still return 429 with `Retry-After` when Redis is reachable. The flag lives on the private helper `_enforce_rate_limit`, never on a dependency, because FastAPI would otherwise expose it as a query parameter. ADR-013, `SECURITY.md`, `PROJECT_CONTEXT.md` and the TASK-042 note were updated to match.
- Flaky-test fix: the limiter buckets counters by the current minute, so a test making two requests could straddle a minute boundary and get a fresh counter (no 429). The rate-limit tests now freeze the limiter's clock (`patch("app.services.rate_limit.time")`), following the injected-clock rule.
- Agent instructions live in the per-area skills under `.agents/skills/` (Antigravity) and `.opencode/skills/` (opencode) - 9 skills each: backend-development, database, frontend-development, heimdall-development, observability, rag-engineering, redis-workers, security, testing. A root `AGENTS.md` was written and then removed by the owner as redundant with `docs/`; the skills are the agent entry point.
- `.env.example` was missing `TEST_DATABASE_URL`; added, because the suite refuses to start without it. `.env` itself is git-ignored and was not committed.
- The dev database had 5 unrevoked leftover test keys from manual try-outs; all revoked (0 active keys remain).
- Phase 2 manual verification (tests A-F, against real Redis and PostgreSQL, 2026-12-18): **A** per-key limit - five calls to `GET /v1/usage` returned `200 200 200 429 429` with `Retry-After: 27`, and 200 again once the minute bucket rolled over; **B** counter TTL - `redis-cli TTL` on the `rl:key:*` and `rl:ip:*` keys returned 95 and 97 (never -1), and older buckets expired on their own; **C** monthly quota with `MONTHLY_QUERY_QUOTA=2` - two guardrail refusals returned 200 with `llm_ms: 0` (the LLM was never called) and the third returned 429 `quota_exceeded`, then `GET /v1/usage` showed `queries_used: 2`; **D** Redis down - `POST /v1/query` 503, `GET /v1/keys` 200, `GET /v1/usage` 200, a bad key still 401, and the first query after `docker compose start redis` returned 200 **without restarting the API** (the arq pool reconnected itself); **E** revoke - `POST /v1/keys` 201 with the secret shown once, `DELETE /v1/keys/{id}` 204, the revoked key then 401; **F** upload - 409 on a duplicate filename, 202 after deleting the old copy, the arq worker stored 2 embedded chunks and the document reached `ready`, and `GET /v1/usage` recorded `uploads: 1`, `bytes_uploaded: 2280`.
- Typo fix: the quota error message said "quries" instead of "queries" (`app/services/usage.py`).
- Test suite: 213 passed in 31 min (6 rate-limit + 5 quota + 3 usage-endpoint tests added in Pieces 4-5; 2 more added with the ADR-013 outage-policy fix). Slowest 10 tests: 21.1 s `test_ingest_replaces_chunks_on_reingest`, 18.7 s `test_delete_cross_tenant_isolation`, 16.6 s `test_delete_document_cascades_chunks`, 13.1 s `test_ask_flow_multiple_questions`, 12.9 s `test_ingest_txt_file`, 12.7 s `test_ingest_without_precreating_document`, 12.4 s `test_tenant_b_query_never_returns_tenant_a_chunks` (setup), 12.4 s `test_tenant_b_cannot_get_tenant_a_document` (setup), 12.4 s `test_create_authenticate_revoke_cycle`, 12.4 s `test_wrong_scope_fails` (setup). The DB is the bottleneck (~2 s per statement), not the code.
- Phase 3a Piece 1 (TASK-007b recording half): structured JSON request logging in `app/core/logging.py` with a JSON formatter, `request_id`/`trace_id`/`tenant_id` ContextVars, and an HTTP logging middleware in `app/main.py`; logs contain only safe metadata (method, path, status, duration, IDs), never headers, bodies, query strings, API keys, prompts, or questions; trace privacy settings `TRACE_QUESTION_PREVIEW_LENGTH=200` and `TRACE_STORE_QUESTION_PREVIEW=true` were added to `app/core/config.py` and `.env.example`; targeted tests `tests/unit/core/test_logging.py` passed (`2 passed`) and existing `tests/unit/api/test_query.py` passed (`14 passed`).
- Phase 3a close-out (gaps 1-6, 2027-01-01): **gap 1** - `record_trace` now opens its own session (engine derived from the request session via `(await session.connection()).engine`, so tests keep hitting the test DB), rolls back + returns `None` on any failure, and guards `close()` too; endpoint tests prove a failing trace write leaves a 200, the same body, and one usage_events row. **gap 2** - spans are now `embed`/`search`/`guardrail`/`llm`/`result`; `result_type` values answered / refused_guardrail / refused_no_documents / model_abstained / error; migration 0007 added `traces.refusal_reason`; empty-search now refuses (`refused=true`, `refusal_reason="no_documents"`, no LLM call); `Timings` gained `embed_ms`; model-abstention (exact abstention phrase) is marked on the trace only (`status="abstained"`), the response body is unchanged, and abstained queries still record usage. **gap 3** - trace-list filters `refused`, `from`/`to`, `min_latency_ms`, `has-negative-feedback` (EXISTS on a down-rated feedback row), page cap from `TRACE_MAX_PAGE_SIZE` (default 100), inverted range -> 422. **gap 4** - traces list/detail require the `admin` scope (question previews), feedback requires `query`; 403 tests added. **gap 5** - ADR-014: traces + feedback best effort under a Redis outage (already wired that way, now recorded + tested in `tests/unit/api/test_redis_outage.py`). **gap 6** - `migrations/env.py` pre-creates/widens `alembic_version.version_num` to varchar(64) inside the migration transaction, so a brand-new empty database migrates cleanly to head (proven: scratch DB -> `upgrade head` PASS -> `alembic check` PASS -> dropped); also fixed pre-existing model drift the check exposed (`Trace.api_key_id` ondelete CASCADE->SET NULL, `latency_ms`/`duration_ms` nullable->NOT NULL).
- Phase 3a Pieces 2-6 (TASK-060, 061, 062 search+llm, 063, 064, 065, 067, 068 - tracing): migration 0006 (`traces`/`spans`/`feedback`, cascade FKs, tenant+time indexes; `alembic_version.version_num` widened to varchar(64) for long revision ids); `record_trace`/`list_traces`/`get_trace_detail`/`purge_old_traces` in `app/services/tracing.py` and `create_feedback` in `app/services/feedback.py`; `POST /v1/query` now finalizes a trace in a `finally` block (trace_id = the middleware request id, returned as the `X-Trace-Id` header; 429 quota responses deliberately record no trace; pipeline failures store an `error` trace); spans hold chunk/document IDs, counts, distances, model and token counts - never filenames, prompts, or text; `GET /v1/traces` (status filter, limit 1-100/offset, total), `GET /v1/traces/{id}` (spans + feedback, 404 for foreign tenants), `POST /v1/feedback` (409 duplicate, 404 foreign/missing); retention runs daily at 03:00 UTC via arq cron (only while the worker runs) and the `python -m app.cli purge-traces` command (same service function, smoke-tested). Tests: 4 service tracing + 6 service feedback + 4 retention + 4 query-tracing + 10 traces-API + 9 feedback-API, all passing; the reranker span is deferred to TASK-066.

## Current Task

Phase 3a (tracing, TASK-060 to 065/067/068) code is COMPLETE: traces, spans, feedback, X-Trace-Id, trace list/detail endpoints, feedback endpoint, retention. Full-suite verification was running at the time of this update; per-area test files all passed (see Completed).

**Remaining for Phase 3:** TASK-066 (hybrid retrieval with RRF + local cross-encoder reranker, which adds the reranker span) plus TASK-069 (evaluation acceptance criteria). Retrieval changes need `make eval` before and after.

**Next:** TASK-066 hybrid retrieval + reranker (with TASK-062's reranker span), then TASK-069; then Phase 4 dashboard (TASK-080 to 089).

## Known Issues and Blockers

- CI (TASK-011) runs only `tests/unit`; the `tests/integration` and `tests/isolation` suites are not in CI yet, even though `SECURITY.md` requires isolation tests in CI.
- Node.js is not installed or checked (needed in Phase 4).
- Windows Application Control blocks `.exe` launchers: always use `python -m ...` (pip, pytest, uvicorn, alembic, arq).
- `make` is not available on Windows; run the commands directly.
- Harmless: httpx deprecation warning in tests, Hugging Face symlink warning, LF/CRLF Git warnings.
- First Ollama response takes 25 to 35 seconds while the model loads.
- Only one pytest session may use `heimdall_test` at a time; a second one exits immediately with "Another pytest session is already using heimdall_test".
- **Environment variables beat `.env`.** Every project setting is also present as a *process* environment variable in this shell, and pydantic-settings gives the environment priority over the `.env` file. So editing `.env` and restarting the API changes nothing on its own - the environment variable must be changed too (or removed). This silently broke the first run of test A. Check with `$env:RATE_LIMIT_PER_MINUTE` before trusting a `.env` edit.
## Open Questions
 
- Which free hosting option, if any, will be used for the public demo? Verify its current free-tier limits before choosing.
## Next Step

1. ~~Phase 3a tracing (TASK-060 to 065, 067, 068)~~ COMPLETE.
2. TASK-066 hybrid retrieval + reranker and TASK-062's reranker span, then TASK-069. Every retrieval change needs `make eval` before and after.
3. Phase 4: the dashboard (TASK-080 to 089), including the signup/login endpoints and session cookies that moved here as TASK-020.
## Memory Update Rules
 
- Update the current status, current task, completed work, known issues, and next step after every task.
- Record only work that has actually been completed and verified.
- Remove resolved issues and pending items rather than leaving stale information.
- Check architecture-related statements against `ARCHITECTURE.md` and permanent decisions against `DECISIONS.md`.
- Do not duplicate the full task list or permanent architecture decisions here.
- Update the last-updated date whenever this file changes.
**Last updated:** 2027-01-01
