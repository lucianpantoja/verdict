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
uv sync                       # Python dependencies
uv run pytest
```

| Service | Address | Purpose |
|---|---|---|
| PostgreSQL 17 | `localhost:5432` | Task queue, cache, ledger, results |
| Redis 8 | `localhost:6379` | Shared rate-limit state |
| Grafana | http://localhost:3000 | Traces, metrics and logs (OpenTelemetry) |
| OTLP endpoint | `localhost:4317` (gRPC), `localhost:4318` (HTTP) | Where the app sends telemetry |

`docker compose down` stops everything; add `-v` to also delete the database volume.

## Documentation
- [Design document](docs/DESIGN.md) — thesis, scope, non-goals, proofs, risks
- [Architecture decisions](docs/adr/)

## Stack
Python 3.12 · uv · FastAPI · Pydantic v2 · asyncio/httpx · psycopg 3 · PostgreSQL · Redis · pytest + hypothesis · OpenTelemetry · GitHub Actions
