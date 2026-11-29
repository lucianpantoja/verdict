# Architecture Decision Records

Short documents that capture one decision each: the context, the choice, and its consequences.
Format: [Michael Nygard's template](0000-template.md). Numbers are never reused; a changed decision
gets a new ADR that supersedes the old one.

| # | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-postgresql-as-the-task-queue.md) | PostgreSQL as the task queue (SKIP LOCKED + renewable lease + fencing) | Proposed |
| [0003](0003-at-least-once-calls-with-response-cache.md) | At-least-once calls, response cache with single-flight, provider idempotency when available | Proposed |
| [0004](0004-redis-rate-limits-and-aimd-concurrency.md) | Shared rate limits in Redis, AIMD concurrency per worker | Proposed |
| [0005](0005-explicit-sql-psycopg-and-dbmate.md) | Explicit SQL with psycopg 3, migrations with dbmate, no ORM | Proposed |
| [0006](0006-paired-statistics-and-ci-gate.md) | Paired statistics and a non-inferiority CI gate | Proposed |

Still open (see `docs/DESIGN.md` §11): lease/heartbeat parameters, first eval suite and its license,
AWS deployment, CLI framework and report format.
