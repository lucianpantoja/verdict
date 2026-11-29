# 0001. Record architecture decisions

- Status: Accepted
- Date: 2026-11-29

## Context
Verdict's value is in a handful of decisions — how work survives crashes, what "never pay twice"
means, how limits are shared, how results are judged. They need to be explainable later, to
reviewers and in interviews, after the code has moved on.

## Decision
We will record every significant decision as a short ADR in `docs/adr/`, using the template in
`0000-template.md`. ADRs are written in English and merged through pull requests like code. An ADR
starts as `Proposed` and becomes `Accepted` when the code implementing it is merged.

## Consequences
- The "why" survives after the code changes.
- Writing an ADR forces alternatives to be considered explicitly.
- Small overhead per decision; trivial choices do not need an ADR.
