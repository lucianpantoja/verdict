# Verdict

> 🚧 **Work in progress** — design phase. See the [design document](docs/DESIGN.md).

**Reliable, fault-tolerant execution of expensive LLM experiments, with statistically defensible comparisons.**

Run thousands of paid, rate-limited LLM calls to completion under crashes and `429` storms, within a
budget, without buying the same answer twice — and then say honestly whether variant B beats variant A,
with confidence intervals and a test, not just a higher average.

## Planned highlights
- **Durable execution** — PostgreSQL task queue with `SKIP LOCKED`, renewable leases and fencing tokens ([ADR 0002](docs/adr/0002-postgresql-as-the-task-queue.md))
- **Never pay twice when avoidable** — response cache with single-flight and provider idempotency keys, with precisely stated guarantees ([ADR 0003](docs/adr/0003-at-least-once-calls-with-response-cache.md))
- **Rate limits and adaptive concurrency** — shared token buckets in Redis, `Retry-After`, AIMD ([ADR 0004](docs/adr/0004-redis-rate-limits-and-aimd-concurrency.md))
- **Budgets and a cost ledger** — cost reserved before every call, reconciled after
- **Statistics** — paired bootstrap CIs, McNemar's test, effect sizes, minimum detectable effect, non-inferiority CI gate ([ADR 0006](docs/adr/0006-paired-statistics-and-ci-gate.md))
- **Proofs, not claims** — chaos runs against a fault-injecting mock provider; every number in this README will come from a reproducible script

## Local development
Requirements: [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env          # local settings; .env is git-ignored
docker compose up -d          # PostgreSQL, Redis, Grafana LGTM
docker compose ps             # all services should be "healthy" or "running"
docker compose run --rm dbmate up   # apply database migrations
uv sync                       # Python dependencies
uv run pytest
```

| Service | Address | Purpose |
|---|---|---|
| PostgreSQL 17 | `localhost:5432` | Task queue, cache, ledger, results |
| Redis 8 | `localhost:6379` | Shared rate-limit state |
| Grafana | http://localhost:3000 | Traces, metrics and logs (OpenTelemetry) |
| OTLP endpoint | `localhost:4317` (gRPC), `localhost:4318` (HTTP) | Where the app sends telemetry |

### Mock provider
An OpenAI-compatible fake LLM provider, used by the tests and the proofs instead of paid APIs:

```bash
uv run uvicorn verdict.mock_provider.app:app --port 8001   # API docs at http://localhost:8001/docs
```

It can misbehave on purpose, reproducibly (seeded): log-normal latency, `500`/`503`, `429` with
`Retry-After`, and hangs that answer late. Configure it with `MOCK_FAULTS` (JSON, fields in
`src/verdict/mock_provider/faults.py`), or force a fault on one request with headers:

```bash
MOCK_FAULTS='{"seed": 1, "latency_median_ms": 800, "latency_sigma": 0.5, "server_error_rate": 0.05}' \
  uv run uvicorn verdict.mock_provider.app:app --port 8001

curl -s localhost:8001/v1/chat/completions -H 'content-type: application/json' \
  -H 'X-Mock-Fault: 429' -d '{"model":"mock-1","messages":[{"role":"user","content":"hi"}]}'
```

### Database migrations
Schema changes are plain SQL files in `db/migrations/`, applied by
[dbmate](https://github.com/amacneil/dbmate) (see [ADR 0005](docs/adr/0005-explicit-sql-psycopg-and-dbmate.md)).
dbmate runs as a Compose service, so no local install is needed:

```bash
docker compose run --rm dbmate new add_tasks   # create a new migration file
docker compose run --rm dbmate up              # apply pending migrations, refresh db/schema.sql
docker compose run --rm dbmate status          # applied vs pending
docker compose run --rm dbmate rollback        # revert the latest migration (local only)
```

Applied migrations are never edited; fix forward with a new one. `db/schema.sql` is generated —
commit it together with the migration. CI applies all migrations to a fresh database on every push.

`docker compose down` stops everything; add `-v` to also delete the database volume.

## Documentation
- [Design document](docs/DESIGN.md) — thesis, scope, non-goals, proofs, risks
- [Specification](docs/SPEC.md) — states, transitions, invariants and contracts
- [Architecture decisions](docs/adr/)

## Stack
Python 3.12 · uv · FastAPI · Pydantic v2 · asyncio/httpx · psycopg 3 · PostgreSQL · Redis · pytest + hypothesis · OpenTelemetry · GitHub Actions
