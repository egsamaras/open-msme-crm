# Decision records

Short records of the choices that shape this project: what was decided, why, and what it costs.
The rules themselves live in [`SPEC.md`](../../SPEC.md); each record links to the section it
explains. The [architecture overview](../architecture.md) shows how the parts fit together.

| No. | Decision | Status |
|---|---|---|
| [0001](0001-human-approval-through-langgraph-interrupts.md) | Human approval through LangGraph interrupts | Accepted |
| [0002](0002-one-postgres-two-drivers.md) | One Postgres, two drivers | Accepted |
| [0003](0003-append-only-hash-chained-audit.md) | An append-only, hash-chained audit trail | Accepted |
| [0004](0004-models-narrate-code-computes.md) | Models narrate, code computes | Accepted |
| [0005](0005-requests-are-proposal-runs.md) | A person's request is a proposal run | Accepted |
| [0006](0006-mock-provider-runs-real-graphs.md) | The mock provider runs the real graphs | Accepted |
| [0007](0007-kill-switch-and-agent-register-as-code.md) | A kill switch and an agent register as code | Accepted |
| [0008](0008-single-process-operations.md) | One API process as the documented shape | Accepted |

## Adding a record

Copy the template below into `NNNN-short-title.md` with the next number, and add a row to the
table above. Keep it short: about 15 to 25 lines. Link to SPEC instead of repeating its rules.
A record is never rewritten once accepted. If a decision changes, write a new record and set the
old one's status to "Replaced by NNNN".

```markdown
# NNNN. Title

- Status: Proposed | Accepted | Replaced by NNNN
- SPEC: [section](../../SPEC.md#anchor)

## Context

What problem we had, and what forced a choice.

## Decision

What we chose, in a few sentences.

## Consequences

What gets easier, what gets harder, and what we accept.
```
