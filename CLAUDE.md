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
- **The owner writes all code in this repository** — core and support alike (scaffolding, configs,
  CI, Docker, tests, migrations). Claude does **not** create or edit project code/config files, open
  branches or PRs on its own. There is one repository only: no separate lab/clone to study later.
- **Claude's role**: say *what* to write next, step by step (which file, what it must do, the
  concepts involved, pitfalls), answer questions, and review what the owner wrote like a senior
  engineer. Show a snippet only to illustrate an idiom, or a full reference only when explicitly asked.
- Git: commits and PRs happen together, when the owner asks. Claude may run the git/gh commands then.
- Docs (`docs/DESIGN.md`, ADRs, SPEC, ROADMAP, BACKLOG) may be drafted by Claude for the owner to
  review and edit; code may not.
- Study material lives in `study/` (git-ignored): lessons and exercises written by Claude, written
  just before the project needs each topic.
- The owner's Python is rusty (strong in C++/Node/TS, some Go; used FastAPI and PyTorch before):
  explain idioms (typing, async/await, context managers, Pydantic) with Node/TS and Go analogies.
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
