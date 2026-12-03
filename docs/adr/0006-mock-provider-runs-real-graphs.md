# 0006. The mock provider runs the real graphs

- Status: Accepted
- SPEC: [4.1 Guardrails, rule 8](../../SPEC.md#41-guardrails-all-agents), [8 Configuration](../../SPEC.md#8-configuration); [Running with a real model](../real-models.md)

## Context

Tests, CI and the demo must not need an API key, must not send data anywhere and must give the
same result every time. A separate fake code path would let the real one break unseen.

## Decision

`LLM_PROVIDER=mock` is the default. The mock answers each task from fixed rules over the facts it
is given, through the same interface as the real providers. Everything else is real: graphs,
checkpointer, citations, guards, approvals and audit. Answers from a real provider can be
recorded and played back (`replay`) with no model call. The eval harness scores a real model
before anyone relies on it.

## Consequences

- Every test and the demo exercise the real system end to end, with no key and no network.
- Mock results show the system works. They are not evidence of how a real model behaves, and the
  docs and the UI say so ("AI: mock mode").
- Each new LLM task needs a mock handler, written to stay inside the guards.
