# Verdict — Design Document

> Status: **Draft** · Last updated: 2026-11-29
>
> This document states *why* Verdict exists, *what* the MVP must prove and *what it deliberately
> does not do*. Once the open questions (§11) are settled as ADRs, the detailed contract
> (data model, API, state machines) moves to `docs/SPEC.md`, following the webhook-delivery model:
> DESIGN = thesis and scope, SPEC = source of truth for behavior, ADRs = why.

## 1. Thesis

> **Reliable, fault-tolerant execution of expensive LLM experiments, with statistically defensible comparisons.**

Comparing two prompts or two models looks trivial: run both over a dataset, compare the averages.
In practice, three things go wrong:

1. **Execution is fragile and expensive.** Thousands of slow, rate-limited, paid API calls. A crash
   at call 7,000 of 10,000, a storm of `429`s, or a retry loop that re-buys answers already paid for
   turns an experiment into wasted money and a partial, biased result.
2. **The comparison is not defensible.** "Candidate scored 71.3% vs 69.8%" says nothing without
   knowing whether a 1.5-point gap on 300 items could be noise. Most tooling shows means, not
   uncertainty; infra failures are silently dropped and bias the result.
3. **Cost is invisible until the invoice.** No budget enforced *before* the call, no per-variant
   ledger of tokens, dollars and latency.

Verdict is an execution engine plus a statistics module that treats an experiment the way a
payments system treats a transaction: **every call is accounted for exactly once in the ledger,
no answer is bought twice when it can be avoided, and every conclusion comes with a confidence
interval and a test.**

### Positioning
Verdict is **not** an observability or prompt-management platform (LangSmith, Braintrust,
promptfoo, Langfuse) and **not** an LLM gateway (LiteLLM, Portkey). It is the narrow piece those
tools treat as an afterthought: *running a large experiment to completion under failures, within
a budget, and saying honestly whether B beats A.* The interview story is backend reliability +
applied statistics, applied to the workload AI teams actually run.

## 2. Users and use cases

| Who | Use case |
|---|---|
| AI engineer iterating on a prompt | "Is prompt v2 better than v1 on our eval set, or is it noise?" |
| Team choosing a model | "Can we switch to the cheaper model without a significant quality loss?" (non-inferiority) |
| CI pipeline | "Block this PR if the candidate is significantly worse than `main` on the eval suite." |
| Anyone with a budget | "Run this, but never spend more than US$5; resume after a crash without paying again." |

## 3. Core concepts

| Concept | Meaning |
|---|---|
| **Dataset** | Versioned, immutable list of items (`input`, `expected`, metadata). Identified by content hash. |
| **Variant** | One configuration under test: provider + model + params + prompt template. |
| **Experiment** | Dataset + ≥ 2 variants + scorer + analysis plan + budget. Declared in a YAML file. |
| **Run** | One execution of an experiment. Resumable; holds status, spend and the final report. |
| **Task** | One unit of work: `(run, variant, item, sample_index)` → one model response → one score. This is the queue row. |
| **Attempt** | One try of one task against a provider (success, retryable error, permanent error). |
| **Response cache** | Model responses keyed by a canonical hash of everything that determines the request. Shared across runs. |
| **Ledger** | Append-only record of every billable call: tokens in/out, cost, latency, cache hit or miss. |
| **Scorer** | Pure function `(item, response) → score` (binary or continuous), e.g. "LP objective matches". |
| **Report** | Per-variant metrics, paired comparisons with CIs and tests, cost/latency summary, missing-data summary. |

Example experiment file (shape, not final contract):

```yaml
name: nl4opt-formulate-v2-vs-v1
dataset: datasets/nl4opt-test.jsonl
samples_per_item: 3            # repeated samples for stochastic decoding
variants:
  baseline:
    provider: ollama
    model: qwen2.5:7b-instruct
    params: { temperature: 0.7, max_tokens: 1024 }
    prompt: prompts/formulate_v1.j2
  candidate:
    provider: ollama
    model: qwen2.5:7b-instruct
    params: { temperature: 0.7, max_tokens: 1024 }
    prompt: prompts/formulate_v2.j2
scorer: { name: lp_objective_match, rel_tol: 1.0e-6 }
analysis:
  primary_metric: correct      # binary → McNemar + paired bootstrap CI
  baseline: baseline
  alpha: 0.05
  confidence: 0.95
  bootstrap_resamples: 10000
budget: { max_usd: 5.00, max_calls: 20000 }
```

## 4. MVP scope

### Functional
- **F1** Submit an experiment (CLI → HTTP API); it expands into one task per `(variant, item, sample)` in one transaction.
- **F2** Workers execute tasks against provider adapters: **mock**, **OpenAI-compatible** (covers Ollama
  and most free tiers) and one native SDK-less adapter (e.g. Anthropic) if time allows.
- **F3** Every response is stored in the **response cache** before it is scored; a rerun, a resumed run
  or another experiment with an identical request reuses it at zero cost.
- **F4** **Per-provider rate limiting** shared across workers (requests/min and tokens/min), honoring
  `429` + `Retry-After`.
- **F5** **Adaptive concurrency** (AIMD) per provider/model: grow while healthy, back off multiplicatively on explicit
  overload (`429`/`503`/`529`); timeouts are retried but do not reduce concurrency (ADR 0004).
- **F6** Retries with exponential backoff + full jitter for transient errors; permanent errors fail the task
  without retry; every attempt is recorded.
- **F7** **Budgets**: cost is *reserved* before each call (worst case from prompt size and `max_tokens`) and
  reconciled after; no call starts if it could exceed the run budget.
- **F8** **Statistics**: paired comparison of every variant against the baseline — Tango score interval and
  mid-p McNemar test for binary metrics, paired bootstrap CI for continuous ones, effect size, Holm correction
  for > 2 variants, and a minimum detectable effect planned before the run (ADR 0006).
- **F9** **Report** as JSON + Markdown (renders in a PR comment), including cost, latency percentiles and
  missing-data accounting.
- **F10** **CI gate** (GitHub Action): run an experiment `main` vs PR and fail unless the candidate is
  non-inferior to the baseline within margin δ (one-sided at α, ADR 0006).
- **F11** **Fault-injecting mock provider**: configurable latency distribution, `429` with `Retry-After`,
  `5xx`, timeouts, TPM enforcement, and its own billing ledger (the oracle for the proofs).
- **F12** First eval suite: a subset of a public text-to-optimization benchmark (NL4Opt candidate) with a
  solver-backed scorer — the bridge to OptiLoop.

### Non-functional
- **N1 No lost work:** killing any worker with `kill -9` at any moment never leaves a task un-finished
  forever; it is recovered by lease expiry.
- **N2 No answer bought twice when avoidable:** a response that reached the database is never requested again
  (cache + single-flight). The only unavoidable duplicates are calls in flight at crash time — see §6.3.
- **N3 Horizontal scaling:** N worker processes never execute the same task concurrently with both results
  accepted (fenced completion).
- **N4 Bounded budget overshoot:** spend ≤ budget, by construction of the reservation scheme (overshoot only
  from provider-side pricing surprises, measured).
- **N5 Statistically valid outputs:** CI coverage and test Type I error validated by simulation (§7.4).
- **N6 Observability:** structured logs with `run_id`/`task_id`; OpenTelemetry traces per task; metrics for
  throughput, concurrency limit, 429 rate, cache hit rate, spend.
- **N7 Cost of development ≈ US$0:** everything testable against the mock; real runs on local models
  (Ollama/MLX on an M1 Pro 16 GB) and free API tiers.

## 5. Out of scope (MVP)

Not doing, on purpose:
- Tracing/observability UI, prompt playground, dataset editor, annotation/human review queues.
- An LLM gateway or proxy (Verdict calls providers; it does not sit in front of other apps).
- LLM-as-judge scorers (possible later; they make the scorer itself stochastic and paid — a second design problem).
- Streaming responses, tool-calling agents, multi-turn conversations (single request → single response).
- Provider batch APIs (cheaper, but hours of latency; a natural v2 executor).
- Sequential testing / early stopping ("peeking"). The MVP uses a fixed sample size decided up front.
- Multi-tenant auth, user accounts, web dashboard (CLI + Markdown report are the UI).
- Exactly-once billing against providers that do not support idempotency keys (impossible; §6.3).

## 6. Architecture

```
  verdict CLI ──HTTP──▶ API (FastAPI) ──one tx: run + tasks──▶ PostgreSQL ◀──claim (SKIP LOCKED + lease)── Workers (asyncio)
  GitHub Action ──┘           │                                  ▲  cache · ledger · attempts · scores           │
                              └── GET report ◀── stats module ───┘                                                 │
                                                                     Redis ◀── shared rate-limit state ────────────┤
                                                                                                                   ▼
                                                                     Providers: mock (fault injection) · Ollama · OpenAI-compatible
```

| Component | Tech | Responsibility |
|---|---|---|
| `verdict` CLI | Python, Typer (TBD) | Submit experiments, follow progress, fetch reports |
| API | FastAPI, Pydantic v2, psycopg 3 | Validate experiment, expand into tasks, expose status/report |
| Worker | asyncio, httpx, psycopg 3 | Claim tasks, rate-limit, call providers, cache, score, complete |
| Stats module | numpy/scipy | Paired bootstrap, McNemar, effect sizes, MDE — pure functions |
| PostgreSQL | `FOR UPDATE SKIP LOCKED` | Queue, cache, ledger, results — single source of truth |
| Redis | Lua scripts | Distributed token buckets (RPM/TPM) and `Retry-After` pauses per provider |
| Mock provider | FastAPI | Fault injection + independent billing ledger (proof oracle) |

### 6.1 Task lifecycle (sketch; precise version goes to SPEC)

```
            claim (lease, fencing token)        response cached + scored
 pending ─────────────────────────────▶ in_flight ─────────────────────────▶ succeeded
    ▲                                      │  │
    │  429 / 5xx / timeout (retryable)     │  │ 4xx permanent / attempts exhausted
    └──────── backoff + jitter ────────────┘  └──────────▶ failed
 budget exhausted / run cancelled ─────────────────────────▶ cancelled
 in_flight with expired lease (worker died) ──▶ claimable again
```

What carries over from webhook-delivery (and is reused deliberately): Postgres as the queue, leases,
the `claim_count` fencing token, backoff with full jitter, transactional fan-out.

What is **new** and is the actual engineering content of Verdict:
- **Lease renewal (heartbeat).** LLM latency is heavy-tailed (a long completion can take minutes), so a fixed
  lease longer than any request is wasteful; workers extend the lease while the call is alive.
- **Rate limits as a shared, discovered resource.** Limits are per provider account, shared by all workers,
  partly unknown, and expressed in *tokens*, which are only known after the call (estimate → reconcile).
- **Adaptive concurrency.** The right concurrency depends on latency and the provider's current limit;
  AIMD finds it instead of a hand-tuned constant.
- **Money in the loop.** Reservations, a ledger, and a cache whose whole purpose is to never pay twice.
- **A result must be statistically interpretable**, which constrains execution (complete pairs, no silent drops).

### 6.2 Response cache and single-flight
- `cache_key = sha256(canonical_json({provider, model, model_revision?, params, rendered_messages, sample_index}))`.
  `sample_index` keeps N stochastic samples distinct *and* individually reproducible.
- Before calling, a task claims the key (`INSERT … ON CONFLICT DO NOTHING`). Winner calls the provider;
  others see `in_progress` and are deferred, or `completed` and reuse the stored response (ledger: cache hit, $0).
- The response is committed to the cache **immediately** after it arrives, before scoring, so the
  "paid but not recorded" window is a single small write.

### 6.3 What "never paid twice" can and cannot mean

The kickoff target "0 paid twice under `kill -9`" is **not achievable as stated** against a real provider,
and claiming it would be the first thing a sharp interviewer attacks. If a worker is killed while a request
is in flight, the provider has already done (and billed) the work; the worker cannot know the outcome, so
the task must be retried — the same at-least-once trap as webhook-delivery (ADR 0003 there).

The defensible claims, which the proofs measure:
1. **0 lost tasks.**
2. **0 duplicate purchases of a response that was recorded** (cache + single-flight + fencing).
3. **Duplicate spend ≤ number of calls in flight at crash time**, counted exactly by the mock's billing ledger.
4. **0 duplicate spend when the provider cooperates:** the mock honors an `Idempotency-Key` (= cache key),
   demonstrating that exactly-once billing requires provider-side deduplication — the same lesson as
   `webhook-id` on the receiver side.

### 6.4 Rate limiting and adaptive concurrency
- **Hard limits** (RPM/TPM per provider account): token buckets in Redis, updated atomically by a Lua script.
  TPM is charged with an estimate (prompt tokens + `max_tokens`) and corrected with actual usage after the response.
- **`Retry-After`**: a `429` sets a provider-wide pause in Redis that every worker respects; it does not count
  against the task's attempt budget (it is backpressure, not failure).
- **AIMD concurrency** per worker and provider/model: `limit += 1/limit` per success, `limit *= β` (β ≈ 0.5–0.7)
  on explicit overload (`429`/`503`/`529`, at most once per window; timeouts are retried but do not decrease),
  clamped to `[1, max]`. Redis owns the clock. Details in ADR 0004.
- **Redis down**: degrade to a conservative local limit, never to unlimited.

### 6.5 Budgets
- Before a call: reserve `worst_case_cost = prompt_tokens × price_in + max_tokens × price_out` against the run
  (atomic update on the run row). If `spent + reserved + worst_case > budget`, the task is not started.
- After the call: reconcile reservation → actual cost, append to the ledger.
- Crashed reservations are released by lease expiry. Prices come from a versioned price table (local models = $0
  but still tracked in tokens and latency).

### 6.6 Errors are data, not noise
Infra failures and model failures are different things and must never be confused in the statistics:
- **Infra failure** (timeout, 5xx after all retries, budget cancel) → task `failed`/`cancelled`, **missing** in the analysis.
- **Model failure** (refusal, unparsable output, wrong answer, context too long for that model) → task `succeeded`
  with score 0 (or a dedicated category). It is a legitimate outcome of that variant.

Dropping infra failures silently biases a paired comparison (e.g. the variant with longer outputs times out
more). The report always shows completed pairs, missing per variant, and refuses a verdict above a missing-rate threshold.

## 7. Statistics

The owner's mathematical background is the edge here; this section fixes the method, ADRs fix details.

### 7.1 Design
**Paired**: every variant runs on the same items, so per-item differences remove item difficulty from the variance.
The unit of analysis is the **item**, not the sample: with `samples_per_item > 1`, each item's score is the mean
over its samples, and resampling is done over items (otherwise CIs are falsely narrow — pseudo-replication).

### 7.2 Methods
| Question | Method |
|---|---|
| Binary metric, A vs B | Mid-p McNemar test on discordant pairs (b, c), report b and c; **Tango score interval** for the paired difference |
| Continuous metric, A vs B | Mean paired difference + **paired bootstrap CI** (percentile; BCa if time allows), resampling items |
| Effect size | Accuracy difference in points (primary); odds ratio (binary); Cohen's *d_z* (continuous) |
| > 2 variants | Each vs baseline, Holm–Bonferroni adjusted |
| "Can this dataset even detect it?" | **Planned** MDE at α, power 0.8, from planned N and an assumed discordance/SD, computed before the run; no post-hoc power |
| CI gate | Non-inferiority, one-sided at α (default 0.05): pass if the lower end of the two-sided (1 − 2α) interval of (candidate − baseline) > −δ (δ set per suite) |
| Missing data | Complete pairs; no verdict above 5% missing; worst-case and tipping-point sensitivity reported (not gating in the MVP) |

### 7.3 Pre-registration
The analysis plan (metric, baseline, α, δ, N, MDE assumptions) is part of the experiment file and fixed **before** the run starts;
the report prints it. No metric shopping after the fact.

### 7.4 Validating the statistics module
- Property-based tests (hypothesis): invariances (permuting items doesn't change results; swapping A/B flips
  the sign; constant difference → degenerate CI at that value).
- Monte Carlo: on synthetic paired data with known effect, the intervals (Tango and bootstrap, side by side for binary
  metrics) cover the true effect at their nominal level (report the observed coverage and its own binomial
  uncertainty); under the null, mid-p McNemar rejects at ≈ α; at Δ = −δ the gate passes at ≈ α.

## 8. Proofs to measure (the README's evidence)

Each proof is a reproducible script with a written result; numbers are only published once measured.

| # | Claim | Setup | Pass criterion |
|---|---|---|---|
| P1 | Durability under chaos | 50K tasks vs mock with injected `429`/`5xx`/timeouts; workers killed with `kill -9` at random intervals | 0 lost; 0 duplicate purchases of recorded responses; duplicate spend ≤ in-flight-at-crash (exact count from mock ledger); 0 with `Idempotency-Key` |
| P2 | Rate-limit efficiency | Mock with a known TPM limit; fixed concurrency (low / high) vs AIMD | AIMD sustains a high share of TPM (target ≥ 85%) with a low `429` rate; fixed-low underuses, fixed-high storms |
| P3 | Cache economics | Rerun an unchanged experiment; resume a crashed run; change one variant | Unchanged rerun = $0 / 0 provider calls; resume pays only for missing tasks; changed variant pays only for itself |
| P4 | Statistics are calibrated | Monte Carlo (§7.4) | CI coverage within the Monte Carlo error of 95%; Type I error ≤ α |
| P5 | Budget is enforced | Budget smaller than the experiment's cost | Spend ≤ budget; remaining tasks `cancelled`; report flags the incomplete run |
| P6 | Real-world case | NL4Opt subset, two prompts or models on local/free models | Report shows a mean improvement whose CI includes 0 ("not significant") — or, if the effect is real, that it is significant. Either is published honestly |

## 9. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Time: competes with webhook MVP until 2026-12-31 | Verdict slips | December = design, ADRs, setup, study only; core starts January |
| Rusty Python / new to asyncio | Slow start, subtle async bugs | Study before each milestone; core modules small and test-first |
| Overclaiming ("0 paid twice") | Credibility loss in interviews | Claims defined as in §6.3; every number from a script |
| Looks like a clone of an eval platform | Weak portfolio signal | Strict out-of-scope list; README leads with reliability + statistics, not features |
| Feels like "webhook-delivery again" (same queue pattern) | Repetition | Reuse is explicit and small; the new problems (§6.1) are the story |
| P6 may be uninteresting (huge or zero effect) | Weaker demo | Pick variants with a plausible small effect; publish whatever comes out |
| Local models are slow on M1 Pro 16 GB | Real runs take hours | Small models (3–7B), dataset subset, cache makes reruns free; proofs P1–P5 use the mock |
| NL4Opt: licensing, label noise, parsing failures dominating the score | Invalid or unusable suite | Verify license and size before ADR; inspect a sample by hand; report parse failures as their own category |
| Provider nondeterminism even at temperature 0 | "Reproducible" is misunderstood | Define reproducibility as *replay from cache*; document it |
| Redis as a single point of failure for limits | Workers stall or overload | Conservative local fallback (§6.4) |
| AWS cost | Real money | Deploy last; smallest footprint; tear down after the demo; verify current free tier before choosing |

## 10. Milestones (dates in `docs/ROADMAP.md`)

| Milestone | Content |
|---|---|
| M0 — Foundations | This doc, ADRs, repo, `uv`/ruff/pytest/CI, Compose (Postgres, Redis, Grafana LGTM), mock provider skeleton |
| M1 — Durable execution | Schema, task expansion, claim/lease/heartbeat/fencing, retries, attempts |
| M2 — Cache & cost | Cache key, single-flight, ledger, budget reservations |
| M3 — Rate limits | Redis token buckets, `Retry-After` (AIMD deferred, see `docs/ROADMAP.md`) |
| M4 — Statistics | Tango interval, mid-p McNemar, bootstrap, effect sizes, planned MDE, Holm, Monte Carlo validation |
| M5 — Eval suite | NL4Opt subset, solver-backed scorer, OpenAI-compatible adapter (Ollama, free tiers) |
| M6 — Proofs, gate & observability | Proof scripts and write-ups, GitHub Action gate, OpenTelemetry |
| M7 — Ship | AWS deploy with Terraform, README, technical write-up |

## 11. Open questions → ADR candidates

1. Postgres as the queue again (expected yes; ADR should cite the webhook-delivery experience and what changes).
2. Delivery semantics for calls: at-least-once + cache + single-flight; provider `Idempotency-Key` where supported (§6.3).
3. Lease: fixed vs heartbeat renewal; renewal interval vs lease length.
4. Redis for rate limiting vs Postgres-only; AIMD limit global or per worker.
5. SQL access: explicit SQL with psycopg 3 (consistent with webhook-delivery) vs SQLAlchemy Core; migrations
   with dbmate vs Alembic.
6. Statistical methods and the CI gate rule (non-inferiority margin δ, missing-rate threshold).
7. Cache key canonicalization (what is in the key; model revisions; template rendering).
8. First eval suite: NL4Opt vs alternatives; license; subset size vs minimum detectable effect; scorer tolerance.
9. Deployment on AWS: which services, cost ceiling.
10. CLI framework and report format.
