# 0004. Models narrate, code computes

- Status: Accepted
- SPEC: [4.1 Guardrails, rule 3](../../SPEC.md#41-guardrails-all-agents)

## Context

Credit work depends on numbers: DSCR, leverage, utilisation, covenant tests, collateral coverage.
Language models make arithmetic mistakes and sometimes invent figures that look right.

## Decision

Every ratio, share and threshold comes from pure, tested functions in
`backend/app/services/financial_math.py`, using `Decimal`. Snapshots store raw inputs only. The
model is given the computed values and writes about them. CI keeps `financial_math.py` at 100%
test coverage. The `number_grounding` guard (`backend/app/agents/guards.py`) checks every figure
in narrative text against the facts the model was given, and a miss is a warning the reviewer
must acknowledge.

## Consequences

- Numbers are the same with any model, or with the mock.
- Each new metric means code and tests before any prompt can use it.
- The grounding guard has to understand formatting (K, M, percent against fraction, rounding),
  and a miss is a warning, not a block: the reviewer still decides.
