# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Project
Verdict — reliable, fault-tolerant execution of expensive LLM experiments, with statistically
defensible comparisons. Read `docs/DESIGN.md` (thesis and scope), `docs/SPEC.md` (behavior, once it
exists), `docs/adr/` (why), `docs/ROADMAP.md` (when) and `docs/BACKLOG.md` (next tasks) before making changes.

- Python 3.12, `uv`, `ruff`, `pytest` + `hypothesis`
- API: FastAPI + Pydantic v2 · Workers: asyncio + httpx · DB: PostgreSQL via psycopg 3 (explicit SQL)
- Redis: shared rate-limit state · Stats: numpy/scipy · Observability: OpenTelemetry
- Mock provider with fault injection is the test oracle — no paid API calls in tests or CI
- Local infra: `docker compose up -d` (planned)

## Collaboration rules (important)
- **The owner writes the core**: task claim/lease/heartbeat/fencing, retries, response cache and
  single-flight, budget reservations and ledger, rate limiter and AIMD concurrency, the statistics
  module, schema migrations. Claude must **not** write these unprompted — guide, review, explain,
  and propose a reference only when explicitly asked.
- **Claude may write support code**: scaffolding, `pyproject.toml`/uv config, Docker/Compose, CI,
  lint, test skeletons, the mock provider's plumbing, scripts, CLI wiring. Always on a branch, via PR,
  explained line by line.
- Every line merged must be explainable by the owner. The owner's Python is rusty (strong in C++/JS,
  some Go): explain idioms (typing, async/await, context managers, Pydantic) with Node/TS and Go analogies.
- The owner has a math background (MSc): statistics can be discussed at full rigor; review the
  statistics code for correctness of the method, not only of the code.
- Review the owner's PRs like a senior engineer: correctness, concurrency (asyncio pitfalls: blocking
  calls in the loop, cancellation, unbounded gather), SQL, tests, naming.
- Conversation with the owner is in Portuguese; **everything in the repo is in English** (code,
  comments, commits, PRs, ADRs, README).

## Workflow
- issue → branch (`feat/…`, `fix/…`, `docs/…`, `chore/…`) → PR with description/checklist → green CI → merge.
- Conventional Commits (`feat(worker): …`, `fix(stats): …`).
- **No AI attribution** in commits or PRs: no `Co-Authored-By` trailer for Claude, no "Generated with" line.
- Significant decisions become ADRs (`docs/adr/NNNN-title.md`, template `0000`). Keep `docs/SPEC.md` in sync with code.
- Claims in the README are backed by a reproducible script and a measured number — never estimates.
- Never commit secrets or API keys; config only via environment variables (`.env` is git-ignored).
- `KICKOFF.md`, `docs/PLAN.md` and `study/` are personal and git-ignored — never commit them.
