# Harness handoff

Written by `scripts/handoff-write.py` at every run end and by the Stop hook. Any agent reads this first. Never edit by hand; it is rewritten. It holds names only, never secret values.

Latest run: ship-20261110

## State

- Last decision: none
- Last failure: none
- Review verdict: unknown
- Rollback: none recorded
- deploy: unset, unset, status unset

## Open items

none

## Next action

No open items. Start a new task with `/dt:run <task>`.

## Resume

`/dt:run resume` reads this file first, then continues from the next action above.

## Recommended agent

lead: claude (frontier)
builder: claude (standard), effort medium, by the last plan's top complexity (normal)
