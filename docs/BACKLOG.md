# Backlog

The next concrete tasks, in order. Each one becomes an issue → branch → PR. Only the current
milestone is detailed; later ones are a short preview.

## M0 — Foundations (target 2026-12-03)

- [x] Design doc and ADRs 0001–0006 (PR #2)
- [x] Python scaffold: uv, ruff, pytest, CI (PR #1)
- [ ] **Local infrastructure** — `chore/compose`
  - `compose.yaml`: PostgreSQL 17, Redis 7 and `grafana/otel-lgtm` (traces, metrics, logs), healthchecks,
    named volumes, ports bound to localhost.
  - `.env.example` with `DATABASE_URL` and `REDIS_URL`; `.env` stays git-ignored.
  - Done when `docker compose up -d` brings both up healthy and `psql "$DATABASE_URL" -c 'select 1'` works.
- [ ] **Migrations with dbmate** — `chore/dbmate` (ADR 0005)
  - `db/migrations/` with a first, empty-ish migration (e.g. `create extension if not exists pgcrypto`)
    to prove the pipeline.
  - CI: a Postgres service container, `dbmate up`, then the tests.
  - README: how to install dbmate and run migrations.
- [x] **SPEC skeleton** — `docs/spec`
  - Task state machine and transitions from ADR 0002, cache row states from ADR 0003, glossary.
- [x] **Mock provider skeleton** — `feat/mock-provider`
  - Fault injection is added on top of it in M1.
  - FastAPI app with `POST /v1/chat/completions` (OpenAI-compatible request/response subset),
    returning a deterministic response derived from the request.
  - Pydantic models for request and response; invalid requests return `422`.
  - Tests with `httpx.AsyncClient` over `ASGITransport` (no network).
  - Fault injection and the billing ledger are **not** in this task; they come in M1/M2.

## M1 — Durable execution (preview, target 2026-12-10)
- [x] First real migration: `runs`, `tasks` (status, `claim_count`, `locked_by`, `locked_until`,
  `due_at`, `item_position`, attempts), partial index for claimable tasks.
- [x] Run creation: run + tasks in one transaction, items shuffled with a stored seed (`create_run`).
- [x] Experiment file (YAML) and dataset (JSONL) → validated model → `start_run`; prompts rendered
  once at run creation and sent by the provider call.
- [x] Claim query (`SKIP LOCKED`, ordered by item position), fenced completion and retry scheduling.
- [x] Worker loop with `TaskGroup`, heartbeat task, local lease deadline, cancellation on lease loss.
- [x] Crash-loop cap (`expired_leases`, `max_lease_expiries`).
- [x] Mock provider: latency distribution, `5xx`, `429`, timeouts.
- [x] Chaos test: N workers crashing (task cancellation) and losing leases at random against a faulty
  mock, assert 0 lost tasks and no double-accepted results. Real processes and `kill -9`: proof P1 (M6).

## M2 — Cache & cost
Order agreed on 2026-12-16 (the attempts table moved after the cache key).

- [x] **Cache key** (M2.2): canonical JSON + `sha256`, a pure function; property tests (hypothesis).
- [x] **Attempts table** (M2.1, carried over from M1): every try with its outcome, HTTP status and
  latency, written with the fenced transition in one statement; cancelled calls included (SPEC §3.6).
- [x] **Cache table and single-flight** (M2.3): C1–C3 in `cache.reserve`; open point in SPEC §4.3 decided
  (leave the row, takeover by liveness). Wiring `Busy` → T7 into the worker comes with M2.4.
- [x] **Write-ahead and reuse** (M2.4): store the response before completion; the mock gains a
  billing ledger and `Idempotency-Key`; the chaos test asserts 0 repeat purchases.
- [x] **Price table and budget reservations** (M2.5): reserve the worst case, reconcile, release on
  lease expiry; P5 against the mock (SPEC §6.1–6.3).
- [x] **Ledger** (M2.6): append-only (trigger), calls and cache hits, the only record of money;
  run spend derived from it; spend per variant (SPEC §6.4).

## Later
See `docs/ROADMAP.md` for M3–M7.
