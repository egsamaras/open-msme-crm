"""Evaluation harness for the agents' LLM tasks (docs/real-models.md).

Each case (`app.evals.cases`) is fixed synthetic facts for one LLM task. The harness builds the
graph's own call for it (`app.evals.tasks`) and runs it through `AgentContext.generate` with an
in-memory tracer and no database (`app.evals.harness`), then scores it: ran or failed and why,
schema, citations, guards, expectations, repairs, latency and tokens (`app.evals.scorecard`).

Run it with `uv run python -m app.evals` (`app.evals.cli`). With the mock provider the results are
deterministic and say nothing about a real model; they show the pieces fit together.
"""
