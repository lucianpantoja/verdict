# Roadmap

When things happen. Scope lives in `docs/DESIGN.md`, decisions in `docs/adr/`, the next concrete
tasks in `docs/BACKLOG.md`.

## Assumptions
- Verdict and OptiLoop must both be done within ~60 days of 2026-12-02, one after the other.
  Verdict gets the first 30 days: **2026-12-02 → 2026-12-31, 4–5 h/day every day**.
- Hours below are for the core work, including the study each milestone needs; support code
  (config, CI, Compose, Terraform) is not counted.
- Dates are targets. When a milestone slips by more than 2 days, apply the cut list below instead of
  moving the finish date.

## Milestones

| Milestone | Content | Owner h | Target |
|---|---|---|---|
| M0 — Foundations | Design doc, ADRs, scaffold, CI ✅ · Compose (Postgres, Redis, Grafana LGTM), dbmate, mock provider skeleton, SPEC skeleton | 6 | 2026-12-03 |
| M1 — Durable execution | Schema, run creation and task expansion, claim/lease/heartbeat/fencing, crash-loop cap, retries, attempts, chaos test | 30 | 2026-12-10 |
| M2 — Cache & cost | Cache key, single-flight, write-ahead of responses, price table, budget reservations, ledger | 18 | 2026-12-14 |
| M3 — Rate limits | Redis token buckets (RPM/TPM), global `Retry-After` | 8 | 2026-12-16 |
| M4 — Statistics | Tango interval, mid-p McNemar, paired bootstrap, effect sizes, Holm, planned MDE, tipping point, Monte Carlo validation | 22 | 2026-12-21 |
| M5 — Eval suite | NL4Opt subset (license and label quality checked first), solver-backed scorer, OpenAI-compatible adapter | 14 | 2026-12-25 |
| M6 — Proofs, gate & observability | Proofs P1, P3, P4, P5, P6; GitHub Action gate; OpenTelemetry traces, metrics and a dashboard of the chaos test | 18 | 2026-12-29 |
| M7 — Ship | Terraform for AWS (ECS Fargate, RDS, ElastiCache), apply → recorded run → destroy; README (including "Why not inspect_ai / promptfoo?") | 8 | 2026-12-31 |

After the MVP: the next project starts; Verdict's parked items wait for spare time.

## Parked: cut from the MVP, to try later
Ordered roughly by value. Nothing here is rejected; it waits for time after the MVP (or after OptiLoop).

| Item | Why parked | Source |
|---|---|---|
| **AIMD adaptive concurrency** + proof P2 | inspect_ai already ships it; Redis buckets and global `Retry-After` stay. ADR 0004 to be amended when M3 starts | Schedule, 2026-12-02 |
| **Inspect integration**: read inspect_ai logs into the statistics module, so the gate works for Inspect users | Adoption argument, not needed for the thesis | Portfolio research, 2026-12-02 |
| **Gate as a reusable GitHub Action / plugin** for inspect_ai or promptfoo | Same as above | Portfolio research |
| **A published finding** on NL4Opt (which model differences survive a paired test; effect of label noise) as a post or arXiv note | Depends on the M5 suite and time | Portfolio research |
| **LLM-as-judge variance**: agreement with humans (kappa), run-to-run variance, effect on CI width | New scope | Portfolio research |
| **One cheap paid model** in the cost proof (P3/P5), to make "never pay twice" concrete | Small; do it if credits allow | Portfolio research |
| **BCa bootstrap** | Percentile is the ADR 0006 baseline | Schedule |
| **Worst-case imputation as a gate rule** (missing data) | Reported-only in ADR 0006; revisit if P6 shows the bias | ADR 0006 review |
| **Cache retention policy** | Cache grows without bound in the MVP | ADR 0003 |

## Cut list (in order, if the schedule slips)
1. Native provider adapter beyond OpenAI-compatible.
2. Holm correction (compare exactly two variants in the MVP).
3. AWS: ECS Fargate + RDS + ElastiCache → a single EC2 instance running the Compose stack.
4. Observability: dashboard → traces and structured logs only.

Not on the cut list: fencing and leases, budgets, the statistics method, the Monte Carlo validation
and the proofs P1, P4 and P5 — they are the thesis.
