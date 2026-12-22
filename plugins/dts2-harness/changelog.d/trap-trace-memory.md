### Added
- `gap_research.py trap --text T --why W` records the answer to the trap question ("which choice looks tempting but is probably a trap, and why?") as a gap. The roadmap lock waits until it is resolved or rejected, as it does for every other gap. `/dt:go` and `/dt:loop` ask the question before a lock, and the lead ends its Risks with a `Trap:` line.
- `state.md` has a `## Done` log of what is already built. `run`, `ship`, `autopilot` and `dpp` add a line per finished section or item, and leads and builders check it so finished work is not built twice. Repairs still go ahead, and a section's status in the end state wins over the log.

### Changed
- `plan-gate.py` fails a plan when a task has no `serves:`, or a `serves:` that names nothing. It takes a roadmap section, an acceptance criterion, or `task` for work the person asked for directly. A plan saved by an older version needs the field added before it passes the gate again.
- `/dt:learn` ends a lesson with `because <reason>` when the evidence shows the reason.
