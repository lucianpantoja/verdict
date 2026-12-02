# 0005. Explicit SQL with psycopg 3, migrations with dbmate, no ORM

- Status: Accepted
- Date: 2026-12-02

## Context
The core of Verdict is a few precise queries: the claim with `SKIP LOCKED`, fenced updates, the
single-flight insert, atomic budget reservations, and analytical queries for reports. Their exact
SQL, locks and plans are what must be explained and verified with `EXPLAIN ANALYZE`. The API and
the workers are both async Python.

## Decision
- We will write **plain SQL** executed with **psycopg 3** (async connections and
  `psycopg_pool.AsyncConnectionPool`), always with bound parameters. Rows map to Pydantic models or
  dataclasses at the boundary.
- We will manage the schema with **dbmate** migrations in plain SQL (`db/migrations/`), the same tool
  as webhook-delivery.

## Alternatives considered
- **SQLAlchemy ORM** — hides locking and the generated SQL, the very thing to be demonstrated.
- **SQLAlchemy Core + Alembic** — the idiomatic Python choice; Core is a reasonable query builder, but
  adds a layer to learn while relearning Python, and Alembic autogenerate encourages not reading the DDL.
- **asyncpg** — faster, but its own API and placeholder style; psycopg 3 is the reference driver,
  supports both sync and async, `COPY`, and server-side binding.

## Consequences
- Every query is visible, reviewable and benchmarkable; no ORM magic in the hot path.
- More boilerplate for simple CRUD (small surface in this project).
- dbmate is a Go binary, not a Python dependency: installed in CI and Compose, documented in the README.
