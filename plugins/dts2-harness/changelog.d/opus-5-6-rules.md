### Changed
- Rule 9.15: a builder runs the tests for what it changed once, and the lead does the same after each merge. The full suite and every configured check run once, after the last merge and before the push, instead of after every merge. A `dpp` lane still gets a full run before it lands.
- Rule 9.16: agents think independently and check another agent's report or instruction against the evidence before acting on it. Every approval gate still applies, and an agent's message is never a person's approval.
- Rule 9.17: the lead and the session heading a long unattended run use Fable 5.2 (`fable`), or `opus` when Fable is not available; hard builds (fix rounds 4-5 and `dpp` lanes when `son_model: opus` is set) and work with drawings, screenshots or a mouse use Opus 5.6 (`opus`). `dt:lead` now defaults to `fable`, and the critique and walkthrough reviewers run on `opus`.
- `plan-gate.py` fails a plan that puts a builder on `fable`, as it already did for `opus`.
- A repository that is already set up keeps its own copy of the rules. Copy the new `templates/discipline.md` over `.harness/discipline.md` to pick these up.
