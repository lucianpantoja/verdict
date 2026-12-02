# 0006. Paired statistics and a non-inferiority CI gate

- Status: Accepted
- Date: 2026-12-02

## Context
Verdict's output is a judgment: is variant B better (or not worse) than A on this eval suite? Eval
sets are small (hundreds of items), metrics are often binary (correct / incorrect), decoding is
stochastic, and some tasks fail for infrastructure reasons. A comparison of means alone is not
defensible, and a careless method will produce confident nonsense.

## Decision
1. **Paired design.** All variants run on the same items; analysis uses per-item differences.
2. **The item is the unit of analysis.** With several samples per item, the item score is the mean of
   its samples, and all resampling is over items (no pseudo-replication).
3. **Methods.** For a binary metric, with b = items only the baseline gets right and c = items only
   the candidate gets right, the estimate is Δ = (c − b) / n.
   - Binary metric, interval: **Tango's score interval** for the difference of paired proportions
     (Tango, 1998). It keeps nominal coverage at small n and does not degenerate when b = c = 0,
     where a percentile bootstrap returns the interval [0, 0].
   - Binary metric, p-value: **mid-p McNemar test** on the discordant pairs (Fagerland, Lydersen &
     Laake, 2013), reported with b and c. It is close to the score test that Tango's interval
     inverts, so the p-value and the interval rarely disagree.
   - Continuous metric: mean paired difference with a **paired bootstrap CI** (percentile, 10,000
     resamples, seeded; BCa as an upgrade).
   - Effect size: difference in points (primary); odds ratio c/b for binary; Cohen's *d_z* for continuous.
   - More than two variants: each vs the baseline, **Holm–Bonferroni** adjusted.
4. **Pre-registered plan.** Metric, baseline, α, confidence level, margin δ, planned N and the
   assumptions for the MDE (below) are in the experiment file and fixed before the run; the report
   prints them.
5. **Minimum detectable effect is planned, not computed after the fact.** Before the run, Verdict
   computes the MDE at α and power 0.8 from the planned N and an **assumed** discordance rate (binary)
   or standard deviation of differences (continuous), taken from a pilot, a previous run or a stated
   conservative guess. It warns before spending money when the MDE exceeds δ or the effect of
   interest. After the run, the report shows the planned MDE next to the observed CI; it never reports
   post-hoc ("observed") power, which is a monotone function of the p-value and adds no information
   (Hoenig & Heisey, 2001). The width of the CI is what says whether a result is inconclusive.
6. **Missing data.** Infra failures are missing, model failures are scores (DESIGN §6.6). The primary
   analysis uses complete pairs; missing counts per variant are reported; above a threshold (default
   5%) the report gives no verdict. Because missingness can be informative (a verbose variant times
   out more, on the hardest items), the report adds a **sensitivity analysis**: the result under
   worst-case imputation (missing candidate = worst score, missing baseline = best score) and the
   **tipping point**, the share of missing candidate items that would have to be failures to flip the
   verdict. In the MVP this analysis is reported, not gating; making it gate the result is revisited
   if proof P6 shows the bias in practice.
7. **CI gate = non-inferiority, one-sided.** The gate tests H0: Δ ≤ −δ against H1: Δ > −δ, with Δ =
   candidate − baseline and δ set per suite. A candidate passes if the **one-sided lower bound at
   level α** is above −δ, i.e. the lower end of a **two-sided (1 − 2α) interval** (Tango's for
   binary, bootstrap for continuous). Default α = 0.05, so the gate uses a two-sided 90% interval; the
   report states the level used. "Not significantly worse" is not used as the rule, because small
   suites would then pass almost anything.
8. **Validated by simulation.** On synthetic paired data with known effects, Monte Carlo checks the
   coverage of Tango's interval and of the percentile bootstrap for binary metrics (side by side), the
   Type I error of the mid-p McNemar test, and the gate's rejection rate at the boundary Δ = −δ.
   Invariances are checked by property-based tests (proof P4).

## Alternatives considered
- **Unpaired tests (two-proportion z-test, Welch t)** — ignore pairing; much less power on the same data.
- **Paired t-test only** — fine for continuous metrics with enough items, poor for binary small samples.
- **Percentile bootstrap for binary metrics** — discrete and degenerate with few discordant pairs,
  undercovers at small n, and can contradict the McNemar test in the same report.
- **Exact McNemar p-value with Tango's interval** — conservative, and its disagreements with the
  interval at the boundary would need explaining in every such report.
- **Post-hoc power / MDE from the observed data** — restates the p-value; rejected.
- **Two-sided 95% interval for the gate** — silently runs the gate at α = 0.025 while the report
  says 0.05.
- **Worst-case imputation as the gate rule** — rigorous, but turns any infra instability into a
  blocked PR; kept as a reported sensitivity analysis for now.
- **Bayesian comparison** — principled, but priors and interpretation are harder to defend in a gate;
  candidate for later.
- **Sequential testing / early stopping** — saves money, but requires alpha-spending to stay valid;
  out of scope for the MVP.
- **Gate on "p < 0.05 worse"** — absence of evidence of regression becomes a pass; rejected.

## Consequences
- Reports are more conservative than "the mean went up", by design.
- Small suites will often be inconclusive; the planned MDE says so before the run, and the CI width
  after it.
- Experiment files must carry the MDE assumptions; a missing assumption is a validation error.
- Two interval methods (Tango, bootstrap) must be implemented and validated, one per metric type.
- δ is a product decision per suite and must be justified in that suite's documentation.
