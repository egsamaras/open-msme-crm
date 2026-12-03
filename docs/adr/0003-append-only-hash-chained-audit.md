# 0003. An append-only, hash-chained audit trail

- Status: Accepted
- SPEC: [3 Data model, AuditEvent](../../SPEC.md#3-data-model)

## Context

A reviewer, an auditor or a regulator needs to trust that the record of who proposed, approved
and applied what has not been changed afterwards, including by someone with database access.

## Decision

`AuditEvent` rows are only ever inserted. A Postgres trigger, created in the first migration,
blocks `UPDATE`, `DELETE` and `TRUNCATE`. Each event stores `prev_hash` and
`hash = sha256(prev_hash + canonical JSON of the event)`. `audit.record`
(`backend/app/services/audit.py`) takes an advisory lock, so two writers never fork the chain.
`GET /api/audit/verify` recomputes every hash.

## Consequences

- Tampering shows: changing or removing one event breaks every hash after it.
- Audit writes are serialised by the lock. That is fine at this scale.
- A mistake in an event can't be corrected in place; a later event has to correct it.
- Payloads must never hold secrets or content that should be forgotten, since they can't be
  removed.
- The chain shows tampering; it does not prevent someone who owns the database from rebuilding
  it. Anchoring the head hash outside the database would be the next step.
