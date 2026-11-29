# 0006. Paired statistics and a non-inferiority CI gate

- Status: Proposed
- Date: 2026-11-29

## Context
Verdict's output is a judgment: is variant B better (or not worse) than A on this eval suite? Eval
sets are small (hundreds of items), metrics are often binary (correct / incorrect), decoding is
stochastic, and some tasks fail for infrastructure reasons. A comparison of means alone is not
defensible, and a careless method will produce confident nonsense.

## Decision
1. **Paired design.** All variants run on the same items; analysis uses per-item differences.
2. **The item is the unit of analysis.** With several samples per item, the item score is the mean of
   its samples, and all resampling is over items (no pseudo-replication).
3. **Methods.**
   - Binary metric: **McNemar's exact test** on discordant pairs (b, c), reported with b and c.
   - Any metric: mean paired difference with a **paired bootstrap CI** (percentile, 10,000 resamples,
     seeded; BCa as an upgrade).
   - Effect size: difference in points (primary); odds ratio b/c for binary; Cohen's *d_z* for continuous.
   - More than two variants: each vs the baseline, **Holm–Bonferroni** adjusted.
   - A **minimum detectable effect** (α, power 0.8) is reported so a "not significant" result can be
     read as "too small to detect with N items", not "no difference".
4. **Pre-registered plan.** Metric, baseline, α, confidence and margin are in the experiment file and
   fixed before the run; the report prints them.
5. **Missing data.** Infra failures are missing, model failures are scores (DESIGN §6.6). Only complete
   pairs are analyzed; missing counts per variant are reported; above a threshold (default 5%) the
   report gives no verdict.
6. **CI gate = non-inferiority.** A candidate passes if the lower bound of the CI of
   `(candidate − baseline)` is above `−δ`, with δ set per suite. "Not significantly worse" is not
   used as the rule, because small suites would then pass almost anything.
7. **Validated by simulation.** CI coverage and McNemar's Type I error are checked by Monte Carlo on
   synthetic data with known effects, and invariances by property-based tests (proof P4).

## Alternatives considered
- **Unpaired tests (two-proportion z-test, Welch t)** — ignore pairing; much less power on the same data.
- **Paired t-test only** — fine for continuous metrics with enough items, poor for binary small samples.
- **Bayesian comparison** — principled, but priors and interpretation are harder to defend in a gate;
  candidate for later.
- **Sequential testing / early stopping** — saves money, but requires alpha-spending to stay valid;
  out of scope for the MVP.
- **Gate on "p < 0.05 worse"** — absence of evidence of regression becomes a pass; rejected.

## Consequences
- Reports are more conservative than "the mean went up", by design.
- Small suites will often be inconclusive; the MDE makes that explicit and argues for larger suites.
- δ is a product decision per suite and must be justified in that suite's documentation.
