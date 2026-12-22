# Command reference

Every slash command, script, role and hook in this plugin, with the exact way to call each one. It is for people and for AI coding assistants (Claude Code, Codex, Cursor or any other) that need to run a command correctly.

It follows the code: the `argparse` definitions in `scripts/lanes.py` and `scripts/*.py`, `skills/*/SKILL.md`, `agents/*.md` and `hooks/hooks.json`. For the reasons behind a command read `GUIDE.md`. For every command with its callers read `INVENTORY.md`. For internals read `../ARCHITECTURE.md`.

> Migrating from the old names `dts2` or `dts2-harness`: the plugin is now `dt`, so commands are `/dt:<command>`. Run `/plugin uninstall dts2@dts2` (`dts2-harness@dts2` on a version before 4.0), `/plugin marketplace update dts2`, `/plugin install dt@dts2` and `/reload-plugins`. Settings and `.harness/` state are unchanged.

Contents:

1. How to run a command
2. `lanes.py` subcommands
3. Standalone scripts
4. Skills (slash commands)
5. Agents
6. Hooks
7. Common flows
8. Changelogs

## For people

Most people need two parts of this page: section 4, the slash commands you type, and section 7, the flows you can copy. The script and `lanes.py` tables are for maintainers and for assistants running the harness.

## For agents

- Copy an invocation exactly as its row shows it. Section 1 gives the prefix every script call needs.
- Check the Role column before you run a command. A son is refused the head-only commands, and `owner` rows need the person's approval, which no model can write.
- Scripts print one JSON object. Read `ok` and the exit code. Do not parse prose.
- Ask a script for `--help` when a flag is not on this page. Do not invent one.
- This page follows the code. When you change a command's arguments, change its row here in the same change.

## 1. How to run a command

- Scripts: `python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/<name>.py" <args>`. `CLAUDE_PLUGIN_ROOT` is set inside Claude Code; from a shell, use the installed plugin path (the folder holding `scripts/`, `skills/` and `hooks/`). Every script prints one JSON object on stdout unless a row says otherwise. Exit codes: 0 ok, 1 a violation or refusal, 2 a failed result (`lanes.py`, `walkthrough_fallback.py`).
- `lanes.py` takes global flags before the subcommand: `--runs-dir DIR`, `--cwd DIR`, `--no-prs` (skip the open-PR check on purpose). Every `lanes.py` invocation below is written without the prefix `python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/lanes.py"`; add it. `<stamp>` is the run stamp, `<manifest>` the lane manifest `lanes.json` in the run folder (`.harness/runs/<stamp>/`), `a` a lane id.
- Skills are slash commands typed in Claude Code: `/dt:<name> [args]`. Quote a task that has spaces.
- Agents are dispatched with the Agent tool, `subagent_type: dt:<name>`. Hooks are run by Claude Code on events; an agent never calls a hook.
- Ask any script for its flags with `--help`; ask `lanes.py <subcommand> --help` for one subcommand.

**Roles.** The *head* is the Claude session that runs `dpp` (or a single `autopilot`): it plans lanes, grants merges, pushes and opens PRs, and is the only party that talks to the user. A *son* is a headless `autopilot --son <stamp>/<lane>` in its own worktree: it builds inside its owned files, commits a branch, heartbeats, asks the head through the mailbox, and never pushes, merges or starts another son. The Role column says who may run a command: `head`, `son`, `either`, `owner` (needs the human approval channel), `hook` (called by Claude Code, not by an agent), `user` (typed by a person), `maintainer` (release and repo upkeep).

**Role markers in the environment.** A process counts as a son when `DTS2_SON` is set (every son's environment carries it), when `DTS2_SON_BRANCH_PREFIX` is set, or when `DTS2_ROLE=son`. `DTS2_ROLE=vote`, `voter` or `council` marks a council voter. A son refuses the head-only commands (`lanes.py` returns `ok: false` and exit 2); a voter or council seat is also refused `publish`, and `override` is refused to a son, a vote and the council. Human approvals are the `dts2_approvals` key in `.claude/settings.local.json`, which no model can write; they are checked with `approvals.py`.

## 2. `lanes.py` subcommands (46)

`lanes.py` is the only writer of lane state (leases, `status.json`, the budget counter, the model-call ledger, merge order, merge journal). Never edit the run folder by hand. Every subcommand has a row in `INVENTORY.md` section 4.5.

| Command | Role | What it does | Exact invocation | Writes / side effects |
|---|---|---|---|---|
| `check` | head | Overlap check on a lane manifest plus the plan-graph checks (contracts, owners, cycles, critical path). Advisory. | `lanes.py check lanes.json` | none |
| `lease` | head | Take a lane lease. Fails closed without `gh` unless `--no-prs`; refuses a lane that `approve-lane` has not cleared when `dpp_full_ask_each_lane` is true. | `lanes.py lease lanes.json --lane a --epoch 1` | lease file in the run folder |
| `amend` | head | Change one lane of a running manifest, re-check, bump the epoch, rewrite `brief.md`. | `lanes.py amend lanes.json --lane a --add-files src/x.ts [--set-files L] [--remove-files L] [--depends-on L] [--provides L] [--consumes L] [--stubbed-on L] [--merge-after L]` | manifest, epoch, `brief.md` |
| `branch-check` | head | Branch-name collision check for `dts2/<stamp>/lane-<id>` (needs git 2.38+). | `lanes.py branch-check <stamp> --lanes a,b` | none |
| `son-command` | head | Print the son command line (uses the `son_model` setting); `--wrap` adds session id, stream-json and `son.json`. | `lanes.py son-command lanes.json --lane a --worktree ../wt-a [--wrap]` | none (prints argv) |
| `plan` | head | Admit lanes from a check-in list and a draft: spend estimates, feasibility, graph block, `--full` selection. Refused in a son. | `lanes.py plan --from-checkin checkin.json --draft draft.json [--outside "<item>: <why>"] [--full] [--max N] [--stamp S] [--autopilot] [--fullauto]` | run record, `scope.json`, `pending-items.json` |
| `status` | head | Lane status, heartbeat age, stall marks, routing records. | `lanes.py status <stamp>` | none (read-only) |
| `sendback` | head | Send a lane back for rework; counted atomically, at most two per lane. | `lanes.py sendback <stamp> --lane a --reason "<why>"` | `send-back-<n>.md`, status |
| `release` | head | Release a lane lease; a stale `--epoch` is refused. | `lanes.py release <stamp> --lane a [--epoch N]` | lease file |
| `fold` | head | Group blocked lanes into the fewest PRs; `--apply` records the originals as superseded by `--pr` (refused in a son). | `lanes.py fold <stamp> [--apply GROUP --pr N]` | run folder, merge journal (with `--apply`) |
| `preflight` | head | Pin the `claude` CLI version, test a real son launch (auth, plugin errors, head push dry-run, version skew), run `gc`. | `lanes.py preflight <stamp>` | run folder (pinned version) |
| `budget` | head | Budget report: caps, spend, reserved, loops, elapsed. | `lanes.py budget <stamp>` | none (read-only) |
| `loop` | head | Fullauto loop counter against `max_fullauto_loops`. | `lanes.py loop <stamp>` | budget counter |
| `spawn` | head | Start a son under every cap (turns, spend, model-call limit, sandbox). `--resume` continues the saved session. The lane agent rotates over the roster's eligible builders (pin with `agent:` in the manifest, off with `rotate_providers: false` under `dpp:`); a non-Claude lane runs the provider's own builder command with its own flags and no harness OS sandbox, and ends at `pr-open` with no son gates. | `lanes.py spawn lanes.json --lane a --worktree ../wt-a [--resume] [--unsafe-no-sandbox]` | `son.json`, `exit.json`, status, budget and model ledgers |
| `call` | head | Run any other model call behind the shared limit, with a scrubbed environment. The command follows `--`. | `lanes.py call <stamp> --label vote-1 [--timeout S] [--cost-source claude\|none] [--prompt-file f] [--out f] -- <command ...>` | model-call ledger, `--out` file |
| `publish` | head | Push a finished lane branch and open or adopt its PR; a diff touching protected files parks the lane. Refused for a son, voter or council seat. | `lanes.py publish <stamp> --lane a [--branch B] [--base B] [--title T] [--body T]` | git push, one PR |
| `heartbeat` | either | Record a lane heartbeat or, with `--status`, its phase (goes through `transition`); a stale `--epoch` is ignored. | `lanes.py heartbeat <stamp> --lane a [--turn N] [--status pr-open\|done\|blocked\|incomplete] [--reason R] [--blocked-by ids] [--epoch N]` | status, lease renewal |
| `merge-order` | head | Print the merge order and who is next (honors `merge_after` and provider-first order). | `lanes.py merge-order lanes.json` | `merge-order.json` |
| `wait` | head | Block until a lane's phase or `exit.json` changes, or the timeout (seconds, hard deadline). | `lanes.py wait <stamp> [--timeout 600]` | none |
| `gc` | head | Close expired leases of lanes nobody is running. | `lanes.py gc` | lease files |
| `merge-plan` | head | Merge queue or serial rebase-test-merge plan; `git merge-tree --write-tree` probe of every lane. Merges nothing. | `lanes.py merge-plan lanes.json [--base origin/dev]` | `merge-order.json`, routing record |
| `merge-go` | head | Write `merge-go.md` for a verified head and base commit; refused in a son, on a red base, while the merge mutex is held, or when the lane changed files it does not own. | `lanes.py merge-go lanes.json --lane a --head <sha> [--base <sha>]` | `merge-go.md`, `merge-go.json`, merge journal |
| `audit` | head | List files a lane branch changed outside its owned set (the check `merge-go` runs). | `lanes.py audit lanes.json a --head <sha> [--base <sha>]` | none (read-only) |
| `merge-target` | head | Record the branch the run merges into (default `dev`); the default branch needs `--yes-default-branch`. Refused in a son. | `lanes.py merge-target <stamp> [--set dev] [--yes-default-branch]` | run folder |
| `merge-go-step` | head | Merge clearance for an autopilot step; same base-health and mutex refusal as `merge-go`. Refused in a son. | `lanes.py merge-go-step <stamp> --step 3 --head <sha> [--base <sha>]` | `merge-go.md`, merge journal |
| `gc-restore` | head | Restore `gc.auto` after an aborted run. Refused in a son. | `lanes.py gc-restore <stamp>` | git config `gc.auto` |
| `merge-done` | head | Mark a lane merged; when all are merged restore `gc.auto` and record the run end. | `lanes.py merge-done lanes.json --lane a` | merge order, run record |
| `transition` | either | The one writer of a lane's phase, against a table of legal moves. A son may report only pr-open, done, blocked, incomplete; starting and orphaned are the head's. | `lanes.py transition <stamp> --lane a --to pr-open [--reason R] [--blocked-by ids] [--turn N] [--epoch N]` | status |
| `shutdown` | head | Graceful end of a run: park running lanes, SIGTERM then SIGKILL the sons after the grace period, close leases, restore `gc.auto`. Refused in a son. | `lanes.py shutdown <stamp> [--grace-s 30]` | status, leases, run record |
| `reconcile` | head | Ask GitHub what exists for each lane (or, with `--step`, for a standalone autopilot step) before creating, merging or resuming. Refused in a son. | `lanes.py reconcile <stamp> [--step 3]` | status, merge order |
| `run-record` | head | Open (`--init`) or print the run's typed record `run.json`. | `lanes.py run-record <stamp> [--init] [--kind run\|autopilot]` | `run.json` (with `--init`) |
| `builder` | either | Append one builder row to `builders.jsonl`; the sha is confirmed against the branch tip and diff. | `lanes.py builder <stamp> --lane a --section 2 --branch dts2/<stamp>/lane-a-b1 --status done [--round N] [--sha S] [--pr N] [--base B]` | `builders.jsonl` |
| `run-resume` | head | What `run resume` reads: the run record and the newest row of each builder. | `lanes.py run-resume <stamp>` | none (read-only) |
| `fold-done` | head | Record that a fold group's PR is shipped. Refused in a son. | `lanes.py fold-done <stamp> --group <key> [--pr N]` | merge journal |
| `merge-resume` | head | Settle a merge a dead head left half done, by asking GitHub. Refused in a son. | `lanes.py merge-resume lanes.json` | merge journal, merge order |
| `walkthrough-failed` | head | Record a failed post-merge walkthrough and file one revert action item. Refused in a son. | `lanes.py walkthrough-failed <stamp> --lane a --reason "<why>"` | merge journal, action item |
| `fix-attempt` | head | Count a post-merge fix; past `post_merge_fix_attempts` open one revert PR (or park with the revert action item). Refused in a son. | `lanes.py fix-attempt <stamp> --lane a --reason "<why>"` | merge journal, revert branch and PR |
| `base-health` | head | Is the fetched `origin/<base>` green? `merge-go` refuses while it is red or the base moved. Refused in a son. | `lanes.py base-health <stamp>` | `base-health.json` |
| `merge-mutex` | head | The repo-wide merge mutex, held from the rebase to the post-merge PASS. Refused in a son. | `lanes.py merge-mutex <stamp> --lane a --op acquire\|release\|status` | mutex record, merge journal |
| `fold-close` | head | Close each superseded original PR with a link to the new one; journals each close. Refused in a son. | `lanes.py fold-close <stamp>` | closes PRs on GitHub, merge journal |
| `report` | head | The run as a markdown table plus run-wide sections (refusals, overrides, merge order, spend, per-son CI result, out-of-lane requests). | `lanes.py report <stamp> [--repo-url https://github.com/<owner>/<repo>]` | none (prints markdown) |
| `stop-check` | head | Whether fullauto may stop: nothing outstanding, ignoring items tied to a ledgered blocked PR; `--base` reads the end state from `origin/<base>`. | `lanes.py stop-check <stamp> --from-checkin checkin.json [--base dev]` | none |
| `approve-lane` | head | Record the user's yes for one lane (`dpp_full_ask_each_lane`). Refused in a son. | `lanes.py approve-lane <stamp> --lane a` | approval record |
| `override` | owner | The owner's override of a lane rule, logged to `state.md`; needs the human approval channel; refused in a son, a vote or the council. | `lanes.py override a --reason "<why>"` | `state.md` line |
| `mailbox` | either | The head/son mailbox. Son ops: ask, need-human, check, wait, park, merge-go-check, rules, request. Head ops: answer, decide (refused in a son). A wait that runs out parks the lane (`mailbox_wait_min`). | `lanes.py mailbox ask <stamp> --lane a --text "<question>"  \|  mailbox answer <stamp> --lane a --id q1 --text "<answer>"  \|  mailbox park <stamp> --lane a --reason context-guard [--session-id S]  \|  mailbox rules <stamp> --lane a --point start\|vote\|ship\|merge  \|  mailbox request <stamp> --lane a --files f1,f2 --text "<why>"  \|  mailbox decide <stamp> --lane a --id r1 --outcome escalate\|granted\|denied  \|  mailbox merge-go-check <stamp> --lane a [--worktree D]` | `questions/`, `merge-go.json`, status |
| `report-check` | head | Check the final report against lane ids; with `--stamp` also cross-check the son run records. | `lanes.py report-check dpp-report.md --lanes a,b [--stamp <stamp>]` | none (read-only) |

## 3. Standalone scripts (76 with a command line)

Invocation shown without the prefix `python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/`; add it and the closing `"`. Scripts marked `hook` read the hook JSON on stdin and are called by `hooks/*.sh`.

| Command | Role | What it does | Exact invocation | Writes / side effects |
|---|---|---|---|---|
| `action-items.py` | either (`reserve`, `release`, `fold`: head) | List and update the action-item file. | `action-items.py <repo> list \| done <row> \| add <group> <text...> [--id I --holder H --task T] \| assign <row> <agent> \| reserve <group> <count> --holder H \| release --holder H \| fold <lane_file> --holder H` | action-items file |
| `agent-memory.py` | either | Give each detected agent a project memory file from one shared source. | `agent-memory.py --write <dir> [--agents a,b] [--project P]` | memory files |
| `app-type-detect.py` | either | Detect the app type and print the readiness table. | `app-type-detect.py <repo> [--type web-app\|api\|cli\|library\|static-site] [--table]` | none |
| `approvals.py` | either | Approval channel (`dts2_approvals` in `.claude/settings.local.json`); the model cannot write it directly, and `lock-roadmap <key>` is the one agent path. | `approvals.py [--repo R] check <kind> <key> [--session S] \| path \| sign-roadmap <key> [--provider P] [--note N] \| lock-roadmap [key] [--skip-review REASON \| --single-provider REASON]` (`lock-roadmap`: the owner locks the roadmap from their own terminal in any harness after typing yes; the prompt times out after 120 s (`DTS2_LOCK_TTY_TIMEOUT` overrides) with exit 2. With no terminal attached it never prompts: it locks on the recorded sign-offs (two different providers, or an override with a reason), logged as `agent:undetected`. An agent locks it by passing the current key, and only after reviewers from two different providers have each run `sign-roadmap` on that key; the lock is logged as `agent:<name>`. `--skip-review` is for when the owner says to skip the review or doesn't want to wait, and `--single-provider` is for when only one provider is available; both need a reason, which the lock log keeps. Exit 2 for a missing key or a timed-out prompt, exit 3 when fewer than two providers have signed (naming how many signed and how many are still needed), exit 4 on every route until the setup gap pass for that key is clean (every gap resolved or rejected), exit 1 on a stale key) | none |
| `ballot_dispatch.py` | head | Run one council seat through the shared call limit; writes the ballot and its `.dispatch.json`. | `ballot_dispatch.py dispatch --seat S --model M --prompt-file F --out-dir D [--provider P] [-- argv]` | ballot, `.dispatch.json` |
| `briefs.py` | head | Son and lead briefs and the cached prompt prefix; starts no process. | `briefs.py son-brief <manifest> --lane L --epoch N [--max-bundle N --out F --runs-dir D] \| prefix --stamp S \| dry-run <manifest> --lane L --worktree D [--runs-dir D] \| lead-brief --stamp S [--task-file F --roster-json J --probe-json J]` | `brief.md` / `--out` file |
| `builder-audit.py` | head | Audit one builder's result against its owned files; exit 1 on a violation. | `builder-audit.py --base <ref> --owned <files> [--repo R --claimed-sha S --status S --attempt N]` | none (read-only) |
| `bump-version.py` | maintainer | Bump or verify the version in the four places it is recorded. | `bump-version.py <version> [--root R] [--check]` | version files (not with `--check`) |
| `changelog-join.py` | maintainer | Join `changelog.d/` fragments into the README `## Unreleased` section; dry run unless `--apply`. | `changelog-join.py [--root R] [--version V] [--apply] [--date D]` | README, deletes joined fragments (with `--apply`) |
| `release-gate.py` | maintainer | CI gate: a PR to main that changes shipped files must bump the version and add a changelog entry. With `--pr-body` the PR body must also hold the loop gate block. | `release-gate.py --base REF [--head REF] [--pr-body FILE]` | none (read-only) |
| `pr_loop.py` | either | PR-end loop check: prints the `## Loop gate` block for the PR body, and checks that a body holds it. | `pr_loop.py --repo R check --base REF [--head REF] [--file-items] \| verify-body FILE` | action-item file (with `--file-items`) |
| `check-in.py` | either | Complete/outstanding checklist against the end state. | `check-in.py (--items <ids> \| --from <file>) [--json]` | none (read-only) |
| `next_step.py` | either | Read-only router for `go`: the first rung of the ladder that applies, as JSON. | `next_step.py [--repo PATH] [--open-prs N] (next \| status \| stop --reason TEXT)` | none; `.harness/STOP` on `stop` |
| `roadmap.py` | either | Scope hash of the end state's sections and acceptance criteria, its approval state, and the roadmap view. | `roadmap.py [--repo PATH] (status \| hash \| build)` | `.harness/roadmap.md` on `build` |
| `ship_links.py` | either | Ship's roadmap-link and open-PR-cap gates, read-only. | `ship_links.py [--repo PATH] (check --body FILE [--end-state FILE] \| cap --config FILE --open N)` | none |
| `ship_fold.py` | either | Plan safe stray-PR folds for ship: foldable versus listed with a reason. | `ship_fold.py plan --input FILE --author A --base B --files-file F` | none |
| `checks.py` | either | Deterministic checks (tests, types, lint, secret scan, scope) before any model vote, the run ledger, and `streak`, which escalates when one check has stayed red 3 reruns in a row. | `checks.py run --stamp S [--cwd D --base B] \| gate --stamp S [--head H] \| summary --stamp S \| streak --stamp S [--cwd D] \| env-missing --stamp S <names...> \| scout-check --stamp S <file>` | `ledger.jsonl` |
| `intake.py` | either | Prompt intake queue: records prompts typed while the harness works, scores and classifies them (fold, clarify, steer) and renders the queue. | `intake.py add [--text T] [--source hook\|cli] \| list [--status S] [--json] \| resolve <id> --as fold\|clarify\|steer\|done [--note N] \| answer <id> --text T \| status \| hook`; `--root DIR`, `--threshold N` (60), `--budget N` (2) | `.harness/intake.jsonl`, `.harness/intake.md` |
| `clarity-score.py` | either | Requirement clarity score; the weakest component bounds it. | `clarity-score.py <ratings>` | none |
| `companion-gate.py` | either | Run-count gates for two costly companion skills. | `companion-gate.py check\|record --repo R --skill NAME [--base B]` | gate record |
| `stack_review.py` | either | Decide whether the ship checkpoint runs Claude Code's `/code-review --stack` (Claude lead, `claude` 2.1.352+, run stacked on an unmerged branch). | `stack_review.py check --repo R --base REF [--default-branch B]` | none |
| `composio-setup.py` | user (via skill) | Set up the hosted-tools (Composio) integration and retire local tools it makes redundant. Never holds credentials; backs up before it disables anything. | `composio-setup.py status \| decide --account yes\|no [--always-use\|--no-always-use] [--connection plugin\|mcp\|cli] \| map [--from-json F] \| overlap [--all --profile P] \| disable --ids I [--dry-run]` | `~/.dts2/composio.json`, `~/.dts2/composio-tools.json`, settings backup |
| `cooldowns.py` | either | Shared agent cooldown registry: record a usage limit, read its reset date, skip the agent until then. Exit 3 from `check` means the agent is cooling. | `cooldowns.py set <agent> (--until D \| --in T) [--reason R --by B --provider P --source manual\|user] \| clear <agent> \| list \| check <agent> \| detect \| expire \| session-note` | `~/.dts2/agent-status.json` (`DTS2_AGENT_STATUS`) |
| `incidents.py` | either (`hook`: hook) | Agent telemetry and incident capture, lesson injection and the tier ledgers. Deterministic: no model call, no network. | `incidents.py [--repo R] list [--open] [--json] \| live \| brief [--session S] \| resolve <id> --root-cause T --how T \| lessons stats \| promote --tier harness\|knowledge <lesson-or-signature> [--text T] \| review-input \| hook <event>` | `.harness/agents.jsonl`, `.harness/injections.jsonl`, `.harness/briefs/`, ledgers |
| `knowledge.py` | user (via skill) | Personal cross-device knowledge store: preferences, terms and learnings. Never stores secrets. | `knowledge.py setup --backend git\|folder\|local\|cloudflare [--owner O --remote R --path P --url U --force] \| join --backend B [--remote R --path P --url U] \| set <key> <value> [--kind preference\|term\|learning --alias A --tag T --by B] \| get <key> \| find <text> \| list \| rm <key> \| sync \| status \| context` | the knowledge store |
| `knowledge_cloudflare.py` | user (via skill) | Client for the Cloudflare Worker backend of the knowledge store; `knowledge.py sync` calls it. The token comes from `DTS2_KNOWLEDGE_TOKEN` and is never written to disk. | `knowledge_cloudflare.py --url U ping \| list \| pull <store>` | local store directory (`pull`) |
| `hook_util.py` | hook | Small helpers the `hooks/*.sh` scripts call, so no hook carries an inline program. | `hook_util.py json-field KEY [--file P] [--or-empty] \| lessons-tail N \| open-items FILE N \| open-action-items FILE N \| stop-timeout HOOKS_JSON DEFAULT \| block-reply` | none |
| `unattended.py` | user (via skill) | Show and apply the unattended permission profile (`templates/settings.unattended.json`). `apply` is append-only and backs up first. | `unattended.py diff\|apply [--cwd D --home H --scope project\|local\|user] [--dry-run] \| status` | settings file and its `.bak-<stamp>` (`apply`) |
| `context-guard.py` | hook | PostToolUse context guard (hook JSON on stdin). | `context-guard.py --tool-calls N --mb M [--stop]` | none |
| `context-tax.py` | maintainer | Measure always-loaded skill and agent metadata; exit 1 over budget. | `context-tax.py [--root R] [--budget N] [--max-description N]` | none |
| `fleet.py` | either | Machine-wide session registry and broadcast inbox. `list`, `show`, `logs`, `status`, `checkins` are read-only; `broadcast`, `label`, `checkin`, `prune` write to the fleet home. | `fleet.py list [--all --json] \| show <ref> [--json] \| logs <ref> [-n N] \| broadcast --kind note\|handoff\|pause\|knowledge\|checkin --text T [--to all\|harness\|repo:X\|id:X\|label:X] [--expires 24h] [--from-knowledge KEY] \| status [<id>] \| label <ref> <name> \| prune [--days 14] \| checkins [--since 24h] \| checkin --session ID --status TEXT [--blocker X] [--next N] [--question Q]` | `~/.dts2/fleet/` (`DTS2_FLEET_HOME`) |
| `ask_expert.py` | head | Repo decision support for `ask-expert` and `repo-sweep`: goal clarity score, memo checker, three-seat panel tally, sweep ledger, and the guarded archive, backup and delete. Every subcommand prints JSON. | `ask_expert.py clarity --answers F [--asked N --threshold T] \| goal record --repo R --answers F \| check-report <file> \| scorecard --report F [--goal G] \| sweep add --ledger F --repo R --verdict V --confidence C --reason T --score N --salvage T [--report P] \| sweep show --ledger F \| panel-tally --plans SEAT=F... [--votes SEAT=F...] [--blind-key FILE] \| archive --repo OWNER/NAME \| backup --repo OWNER/NAME [--dest D] \| delete --repo OWNER/NAME --confirm NAME --bundle P` (`delete` takes one repo and refuses without the exact name and a verified bundle) | `.harness/ask-expert/`, `~/.dts2/repo-backups/` |
| `pr_sweep.py` | head | PR sweep support for `pr-sweep`: inventory, bucket classifier, merge order, run ledger and report. Every subcommand prints JSON. | `pr_sweep.py inventory --repo OWNER/NAME [--stale-days N] [--head-prefix P] [--author A] --out DIR \| classify --inventory F [--now ISO] \| order --inventory F [--now ISO] \| record --dir D --pr N --bucket B --action A [--sha S] [--reason R] [--ci V] [--worker M] [--verified-by W] \| report --dir D` | `.harness/pr-sweep/<stamp>/` |
| `council.py` | head | Autopilot council (with `--allow-research`, ask-expert runs may also decide `RESEARCH` with a `## Research brief`): eligibility, dossier, tally, decision check, routing, blinding, fencing, ledger, seats, swap, next round. | `council.py eligible --votes-dir D \| dossier --votes-dir D --out F \| tally <ballots...> \| check-decision <decision> --tally T --entries E [--ledger L --head H] \| route --ledger L [--head H --votes V --decision APPROVE\|FIX\|STRIKE] [--allow-research] \| blind --proposals P --out O --voters V --seed S \| wrap <file\|-> [--source S --max-chars N] \| ledger --ballots-dir D --tally T --decision X --step N --stamp S --out F \| seats --chairman-record <resolution.json> --usable U [--config C --failed F] \| swap \| identical \| next-round --votes-dir D --step N --kind plan\|build [--retry N --revote]` | council record, vote folders |
| `delegate.py` | either | Resolve model, tier and effort for a dispatch seat. | `delegate.py --agent A --seat S --complexity C [--profile-dir D --budget B --lead-provider P --effort E]` | none |
| `deploy-detect.py` | either | Detect how a repo deploys, by file presence only. | `deploy-detect.py <repo>` | none |
| `doctor.py` | either | Preflight checks for this machine: python, git, claude, sandbox, bwrap, socat, auth method, platform. | `doctor.py [--json]` | none |
| `ensure-ignored.py` | either | Append missing harness entries to `.gitignore`. | `ensure-ignored.py <repo> [--extra paths...]` | `.gitignore` |
| `env-detect.py` | either | Report OS, WSL status, live Claude home and which agent CLIs are on PATH. No flags. | `env-detect.py` | none |
| `failover.py` | either | Pick the next lead provider on a usage or token limit. | `failover.py --current P [--profile-dir D --exclude P2]` | none |
| `findings.py` | either | Merge reviewer findings (calibrate severity, dedupe) and render the final-review digest. | `findings.py merge <reports...> [--json] \| digest <reports...> [--repo R --base B]` | none |
| `review_rules.py` | head | Build the base-branch review rules block (checklist + lessons as they stand on the base ref) so a diff cannot edit the rules that judge it; flag any rule file the diff changes. | `review_rules.py show --base B [--repo R --json]` | none |
| `flags_collect.py` | head | Collect a builder report's `FLAGS:` block into `flags.md`. | `flags_collect.py --stamp S --builder B [--repo R --report-file F]` | `flags.md` |
| `guard.py` | hook | PreToolUse son deny list and merge gate (hook JSON on stdin). | `guard.py --mode son\|merge [--cwd D]` | `merge-guard.log` (denials) |
| `handoff-write.py` | either | Render `handoff/latest.md` (state, action items, deploy block, latest receipt, Rollback line). | `handoff-write.py <repo>` | handoff file |
| `harness-lock.py` | head (only a head may lock) | Lock a shared harness record for one writer. | `harness-lock.py acquire\|release\|check --file F --holder H [--role head\|son --ttl-sec N --lock-dir D]` | lock file |
| `head_publish.py` | head | The head pushes and opens one PR per lane, merges when preconditions hold, and bootstraps each lane. Refused when `DTS2_SON` is set. | `head_publish.py [--repo R] publish --lane L --branch B --base B --title T [--body X] \| merge <pr> [--verifier-ok --default-branch B --deploys-production] \| bootstrap --stamp S --lane L --worktree D` | git push, PRs, `son.env` |
| `gap_research.py` | either | Record gap-research suggestions, apply proposed ones to the end state, and run the setup gap pass that the roadmap lock waits on. | `gap_research.py <repo> add --kind section\|criterion --lane L --text T [--why W --source loop\|learn\|checkpoint --needs-service] \| list [--status S] \| apply <id> \| reject <id> --reason R \| resolve <id> --note N \| pass \| trap --text T --why W` | gaps file, gap-pass file, end state, action-item file |
| `lessons.py` | either | Maintain the lessons file: promotions, regressions, 90-day pruning. | `lessons.py <repo> promote <lesson> [--lives-at P --today D] \| regress <lesson> [--today D] \| stats \| prune [--today D --stale-days N]` | lessons file |
| `loop_guard.py` | head | Unattended fullauto outer-loop guard: kill-switch and budget check, progress ledger with stall verdict, parked items and sweep, one "dts2: needs you" issue. | `loop_guard.py [--repo R] check \| record --progress P [--signature S] \| park --id I --reason R [--blocker-pr N \| --blocker-item ID \| --blocker-file F] \| sweep [--release] \| notify [--reason R]` | `.harness/loop/` ledger, parked list, note |
| `context_scrub.py` | user (via `setup` Round 2d) | After the roster is confirmed, find duplicate plugins, skills, agents and MCP servers for every rostered agent and apply one plan (disable only, backups first, `.harness/keep.yaml` wins). Dry run unless `--yes`. | `context_scrub.py inventory\|plan\|apply [--roster A,B --home H --claude-home C --project P --cross-agent --json --yes]` | config backups, plugin/MCP flags, `<folder>-disabled` moves (`apply --yes`) |
| `claude-md-rules.py` | user (via skill) | Add the planning and PR rules to a user's `CLAUDE.md` between markers; idempotent. | `claude-md-rules.py plan\|apply\|check [--claude-home C]` | `CLAUDE.md` and its backup (`apply`) |
| `machine-prep.py` | user (via skill) | Audit a machine against a blueprint profile; `apply` disables plugins (reversible). | `machine-prep.py audit\|plan\|apply [--profile P --home H --claude-home C --tier light\|standard\|strict --days N --project P]` | settings backup, plugin settings (`apply`) |
| `marketing-select.py` | either | Ordered marketing-skills subset for the go-to-market pass. | `marketing-select.py [--facts F]` | none |
| `metrics.py` | either | Append run metrics (one row per stamp) and print a trend line. | `metrics.py <repo> append --stamp S --rounds N --duration D --verdict V [--agents A --failures F] \| trend [--last N]` | metrics file |
| `plan-gate.py` | either | PASS or FAIL for a lead plan before the checkpoint. | `plan-gate.py <plan> [--json]` | none |
| `plan_graph.py` | head | Plan graph for a lane manifest: contracts, owners, cycles, critical path, six-section lane brief. | `plan_graph.py [--cwd D] analyse <manifest> \| merge-order <manifest> --runs-dir D \| brief <manifest> --lane L` | `merge-order.json` (`merge-order`) |
| `plugin_options.py` | either | Per-user knobs from `CLAUDE_PLUGIN_OPTION_<KEY>` and the plugin data directory. | `plugin_options.py show \| get KEY [--default V] \| data-dir` | none |
| `policy_gate.py` | hook | Declarative policy gate (`templates/policy.json`); hook JSON on stdin. | `policy_gate.py [--cwd D]` | `policy-gate.log` (denials) |
| `pr_payload.py` | hook | Payload helpers for the PR-receipt hook; `decisions` prints the PR decisions section. | `pr_payload.py parse \| view --body-out F \| body --body-file F --receipt-file R \| decisions --ledger L \| payload [pairs...]` | none |
| `prod-scaffold.py` | either | Write the CI workflow and production scaffolding; never overwrites. | `prod-scaffold.py <repo> --app-type web-app\|api\|cli\|library\|static-site\|unknown [--no-ci]` | CI workflow, runbook, `ops/` notes |
| `protected.py` | head | Protected paths a son's diff must not touch. | `protected.py <repo> paths \| check [names...]` | none |
| `provider_report.py` | either | Provider-neutral brief footer and validator for the fenced JSON report. | `provider_report.py footer \| check <file\|->` | none |
| `receipts_sign.py` | head | Hash-chained journal and HMAC-signed receipts. | `receipts_sign.py append JOURNAL BODY_JSON \| verify JOURNAL \| sign FILE \| check FILE SIG` | journal, signature |
| `repo-size.py` | either | Size repos and recommend a team tier. | `repo-size.py [repos ...] [--max-builders N] [--json]` | none |
| `review_split.py` | head | Above a line threshold, split a diff into path-group slices, one reviewer each. | `review_split.py plan --base B [--repo R --threshold N --max-reviewers N]` | none |
| `rollback_ref.py` | head | Pin `refs/dts2/<stamp>/base` and print the human-run Rollback line. Rolls nothing back. | `rollback_ref.py create\|line --stamp S [--repo R] [--sha S]` | git ref (`create`) |
| `roster.py` | either | Detect installed coding agents and resolve the roster into seats; `rules <name> --show\|--set key=value\|--reset` edits an agent's per-agent rules (`GUIDE.md`, Per-agent rules); `exec` launches a seat and, for an API agent (claude-api, codex-api, grok-api), is the only place its key is set (`API-AGENTS.md`). | `roster.py detect [--project P] \| resolve [--config C] \| probe [--config C] \| model --agent A --tier T \| command --agent A --role R [--tier --effort --prompt-file --workspace --model] \| classify --agent A --role R --exit-code N [--axis --usable] \| list [--config C --json] \| add --name N --extends B [--auth --api-key-ref --scope --display-name --roles --edit-existing] \| rename OLD NEW \| suggest-name --base B \| rules NAME (--show \| --set K=V \| --reset) \| exec --agent A --role R --prompt-file F [--tier --effort --workspace --model]` | project or user agent profile JSON, `.harness/config.yaml` roster |
| `run_metrics.py` | either | Run metrics with lanes, tokens, wall-clock. | `run_metrics.py plan-check <manifest> \| record <repo> --stamp S --rounds N --duration D --verdict V --lanes N --tokens N --wall-clock-s N [--agents --failures --size-class]` | metrics file |
| `run_report.py` | either | Markdown table of one run; same view as `lanes.py report`. | `run_report.py <stamp> [--runs-dir D] [--repo-url U]` | none |
| `scope-check.py` | either | Detect workspace root, member, single repo or none; `--lessons` adds matching lessons. | `scope-check.py [path] [--lessons] [--files F]` | none |
| `seat_swap.py` | head | Council seat substitution and identical-findings ledger note. | `seat_swap.py swap --seats S --failed F [--ledger L --step N --reason R] \| identical --votes-dir D --ledger L --step N --prev P --curr C` | ledger note |
| `session_end.py` | hook | Release the lane leases this session took (hook JSON on stdin). | `session_end.py` | lease files |
| `settings_cache.py` | either | Parsed settings from `.harness/config.yaml` and the local frontmatter, cached. | `settings_cache.py [repo] [--get key]` | cache file |
| `hooks-setup.py` | either | List, recommend and add optional hooks (`command-guard`, `auto-format`, `test-on-stop`, `notify`, `merge-on-green`, `db-guard`, `migration-check`) to settings; merge only, backup first. | `hooks-setup.py list \| recommend [--cwd D --home H] \| apply --ids A,B [--scope project\|local\|user --cwd D --home H --dry-run]` | settings file, `.claude/hooks/dts2/` (`apply`) |
| `hooks_install.py` | either | Write the `hooks/hooks.json` hooks into an agent's own hook config (claude, codex, cursor, antigravity, grok, muse) with absolute script paths; merge only, `--uninstall` removes only its entries. | `hooks_install.py --agent A\|all [--repo D \| --user --home H] [--dry-run] [--uninstall]` | the agent's hook config file |
| `improve-scan.py` | either | Read-only audit of hooks, MCP servers, database tooling, plugins, commands, subagents, permissions, CI and agent docs; ranked recommendations. | `improve-scan.py [--cwd D] [--home H]` | none |
| `skill-suggest.py` | either | Ranked candidate skill names from repo facts. | `skill-suggest.py [--facts F]` | none |
| `skills-check.py` | either | Pre-run check of harness version, marketplaces, companion and keep-list skills; proposal-only updates. | `skills-check.py <repo> [--fix] [--swap OLD=REF] [--apply-update NAME=SHA] [--no-upstream] [--force-full] [--son-root P] [--home H] [--plugin-root P]` | `skill-updates.json`, installed skills (`--fix`) |
| `spawn_dry_run.py` | hook | Print the composed brief and command without starting anything (hook JSON on stdin). | `spawn_dry_run.py [--agent-dry-run]` | none |
| `state_io.py` | maintainer | Upgrade every record under the runs folder to the current version; safe to repeat. | `state_io.py migrate-all [repo]` | run records |
| `subagent_report.py` | hook | Report-section check for builder, reviewer, verifier (hook JSON on stdin). | `subagent_report.py --event stop\|handback` | none |
| `task-ledger.py` | head | Open PRs, bundled tasks and the user-input items that block them. | `task-ledger.py <stamp> [--cwd D --runs-dir D --out F --resolved]` | `task-ledger.md` |
| `team_charter.py` | either | Optional team charter. `resolve` and `review-cap` print JSON and exit 0 when `TEAM.md` is missing or a seat cannot be reached; `brief` prints the seven-field handoff. Starts no provider. | `team_charter.py resolve --repo R [--role NAME --probe-json F] \| review-cap --repo R --round N \| brief [--role R --objective T --context T --scope T --authorized T --prohibited T --inputs T --deliverable T --evidence T --deadline T --dependencies T]` | none |
| `upgrade-check.py` | either | Compare the pre-upgrade version with the installed one. | `upgrade-check.py --from-file F [--plugin-json J]` | none |
| `usage-scan.py` | either | Count Skill, Agent and MCP tool uses in recent transcripts; read-only. | `usage-scan.py --claude-home C [--days N]` | none |
| `walkthrough_fallback.py` | head | Playwright fallback for the post-merge walkthrough: sandbox, host allowlist, no `file://`. | `walkthrough_fallback.py --out F --url U [--url U2] [--cwd D]` | walkthrough output |
| `agent_events.py` | hook | Hook handlers: verifier stop gate, StopFailure and PermissionDenied action items. | `agent_events.py subagent-stop\|stop-failure\|permission-denied` | action items |

Also outside `scripts/`: `sdk/dts2-run.py <task> [--repo R] [--yes] [--api-key-env V] [--second-opinion none|codex|gemini] [--ship] [--live-only]` (headless pipeline, run by the `sdk` skill) and `evals/run.py [--fixture F] [--baseline B] [--results-dir D] [--update-baseline] [--runs N] [--arm-b-env VAR=VAL]` (smoke evals; by hand). The root `Makefile` has `make test`, `make doctor`, `make check-version` and `make package`.

Library modules, not invoked directly (22): `_load.py`, `agent_names.py`, `agent_rules.py`, `api_keys.py`, `contracts.py`, `eval_stats.py`, `harness_skew.py`, `incidents_detect.py`, `incidents_lessons.py`, `mdparse.py`, `miniyaml.py`, `model_call.py`, `ownership_audit.py`, `portable.py`, `pr_receipt.py`, `prep-tiers.py`, `proc.py`, `profiles.py`, `skill_pins.py`, `son_launch.py`, `son_stream.py`, `state_ids.py`. The modules of `scripts/lanes/` are libraries behind `lanes.py` and have no command line either.

## 4. Skills (29 slash commands)

Typed as `/dt:<name>`. `user only` means `disable-model-invocation: true` in the skill's frontmatter: the model never starts it, a person must type it (eight skills: `composio`, `dpp-full`, `fullauto`, `knowledge`, `machine-prep`, `model`, `onboard`, `sdk`). `user or model` skills, `cooldown` included, may also be started by the model when the conversation calls for them.

| Command | Role | What it does | Exact invocation | Writes / side effects |
|---|---|---|---|---|
| `/dt:onboard` | user only | Explain the harness and recommend where to start; an optional last step adds hooks you pick. | `/dt:onboard` | settings and `.claude/hooks/dts2/` (only on a pick) |
| `/dt:composio` | user only | Ask once whether you have a Composio account, connect it (plugin by default), map the full toolkit catalog and connected accounts, and offer to disable overlapping plugins, MCP servers and skills (never deletes). | `/dt:composio` | `~/.dts2/composio.json`, `~/.dts2/composio-tools.json`, settings with backup, archived skills |
| `/dt:machine-prep` | user only | Audit this computer's agent tooling and prune to the blueprint (once per machine). | `/dt:machine-prep` | plugin settings (with backup) |
| `/dt:setup` | user or model | Interview to an approved end state, then scaffold harness config in one repo, many repos or a workspace. | `/dt:setup [path ...] [--scaffold-only]` | end-state file, config, CI, gitignore |
| `/dt:run` | user or model | Plan, build, review and verify one task with a human at the two checkpoints; ends with a receipt. | `/dt:run <task> \| resume \| section <#> \| add secret NAME \| review-pr <number>` | branches, receipt, state, PR |
| `/dt:learn` | user or model | Consolidate review findings into lessons; prune stale ones only after the user approves. | `/dt:learn [promote L-NNN]` | lessons file |
| `/dt:sdk` | user only | Set up and run the pipeline headless with the Agent SDK (CI, cron, servers, WSL). | `/dt:sdk` | SDK runner config |
| `/dt:evolve` | user or model | Change the harness itself in its source repo: edit, validate, test, bump, commit; push only on an explicit yes. | `/dt:evolve [deploy]` | plugin source files, version, commit |
| `/dt:loop` | user or model; explicit frozen definition required | Bounded research on one role file, frozen past-month receipt batch, one metric, strict keep/revert and no effect approval. | `/dt:loop <experiment.json>` | `.harness/research/<series>/definition.json`, frozen batch, append-only `runs.jsonl`, artifacts and `.harness/state.md` index; proposal to `ship` |
| `/dt:action-items` | user or model | Show open Secrets, Decisions, Handoff, Deploy and Promotions items; mark done, add, assign. | `/dt:action-items [done <id> \| add <group> <text> \| assign <id> <agent>]` | action-items file |
| `/dt:gtm` | user or model | Go-to-market pass: installs marketing-skills if missing, ends with a readiness scorecard. | `/dt:gtm` | readiness file, gitignore |
| `/dt:ship` | user or model | Ship the current branch as a PR: checks, secret scan, verifier and reviewer, receipt, push, open PR; then sweep stale branches. Never merges. | `/dt:ship [base]` | receipt, push, PR, branch clean-up (after a yes) |
| `/dt:feature` | user or model | Add a feature to the roadmap: clarity score, interview, end state updated, plan PR. Plans only. | `/dt:feature <description>` | end-state file, plan PR |
| `/dt:autopilot` | user or model (a son runs it with `--son`) | Run harness steps unattended; a three-provider gate and a council replace the checkpoints. One branch and PR per step. | `/dt:autopilot <steps> \| resume \| status \| --son <stamp>/<lane>` | branches, PRs, receipts, council record |
| `/dt:dpp` | head | Run several autopilot lanes in parallel as headless sons under a head that plans, supervises and serializes merges. | `/dt:dpp [dry-run] [--full] [resume]` | run folder, lane worktrees, PRs, report |
| `/dt:dpp-full` | user only | `dpp --full`: also fills lanes from a delegation scan and keeps dispatching. | `/dt:dpp-full` | as `dpp` |
| `/dt:fullauto` | user only | `dpp-full` with autopilot forced on, looping check-in until nothing is outstanding. | `/dt:fullauto` | as `dpp` |
| `/dt:check-in` | user or model | Read-only progress against the approved end state: `N of M complete`. `all` reports check-in items from every session on the machine and, after a yes, asks them for fresh ones. | `/dt:check-in [all [--since 24h]]` | none (broadcast inbox on a yes) |
| `/dt:go` | user or model | Run the next command the repo's state calls for, then repeat until a person is needed or the project is complete. `status` prints the ladder; `stop` sets the stop file. | `/dt:go [status \| stop <reason>]` | whatever the chosen command writes; `.harness/roadmap.md` at the roadmap rung; `.harness/STOP` on `stop` |
| `/dt:model` | user only | Choose which agent provider fills the lead, advisory and sign-off seats; records `lead_provider`. The new lead gets the orchestrator's current `dt@dts2` plugin and skill list (`lead_skills.py sync`). Also adds or renames a named agent such as `grok-api`. | `/dt:model` | settings file, agent plugin cache, roster |
| `/dt:cooldown` | user or model | Pause an agent that hit a usage limit until its reset date, resume it, or list what is paused. | `/dt:cooldown set <agent> <date or duration> [reason] \| clear <agent> \| list` | agent status file |
| `/dt:fleet` | user or model | See every harness session on this computer; read status, logs and ledgers without interrupting them; broadcast a note, handoff, pause or knowledge finding to all (confirms first). | `/dt:fleet list \| show <ref> \| logs <ref> [-n N] \| broadcast --kind K --text T [--to ...] \| status [<id>] \| label <ref> <name> \| prune` | fleet home (`~/.dts2/fleet`) |
| `/dt:knowledge` | user only | Keep your own standing preferences, glossary terms and cross-project learnings in a private store that syncs across devices (private GitHub repo, Cloudflare Worker + D1, or a drive-synced folder). | `setup \| join \| set <key> <value> \| get <key> \| find <text> \| list \| rm <key> \| sync \| status` | personal knowledge store |
| `/dt:find-skills` | user or model | Rescan the repo, audit every improvement option (skills, hooks, MCP servers, plugins, commands, subagents, permissions, CI), ask, and wire in the picks on a yes. | `/dt:find-skills` | keep list, settings (on a yes) |
| `/dt:steer` | user or model | Stop running work and redirect it. Finishes the current atomic step, dispatches nothing new, checkpoints a handoff, reviews open intake items, re-plans to the new direction, confirms in one short message and resumes. | `/dt:steer <new direction>` | handoff file, intake queue, plan |
| `/dt:incidents` | user or model | See and learn from agent incidents: list, live view, end-of-run brief, a reviewed debrief that writes lessons, and promotion of repeat trends up the tier ladder. | `/dt:incidents list [--open] \| live \| brief \| review \| resolve <id> \| promote --tier harness\|knowledge <id> \| lessons stats` | resolves incidents, lessons inbox, tier ledgers (after review) |
| `/dt:ask-expert` | user or model | Decide the fate of one repo: asks your goal in plain words, reads the code, compares it with what you said and with your active repos, runs a three-provider expert panel (council and research if it stalls) and writes a one-page memo: keep, fold, template, archive or delete. Changes nothing. | `/dt:ask-expert [repo] ["what I'm unsure about"]` | `.harness/ask-expert/<repo>/` |
| `/dt:repo-sweep` | user or model | Quick ask-expert pass over every repo of an owner, oldest first, then one cleanup screen. Keep, fold and template write a to-do file; archive uses `gh repo archive`; delete is per repo after a backup bundle and a typed name. | `/dt:repo-sweep [owner]` | `.harness/ask-expert/`, archived repos, `~/.dts2/repo-backups/` |
| `/dt:pr-sweep` | user or model | Clear open and stale PRs in one pass: merge green PRs, rebase, triage red CI, close superseded or dead PRs with a comment, delete merged branches where permitted. Only decisions that touch a hard stop wait for you. `--optimise-ci` adds a separate PR that speeds up CI. | `/dt:pr-sweep [owner/repo] [--stale-days N] [--mine\|--author A\|--head-prefix P] [--optimise-ci]`; `--run <stamp>` for autopilot | `.harness/pr-sweep/<stamp>/`, merged and closed PRs |

## 5. Agents (8)

Dispatched by the skills with the Agent tool; nobody types them.

| Agent | Read-only or writer | What it does | When the head spawns it | Exact invocation |
|---|---|---|---|---|
| `dt:lead` | read-only | Slices the end state into a DAG of tasks with exclusive file ownership and picks reviewer axes. Never writes code. | At the start of `run` and `autopilot`, after the scout, to produce the plan. | `Agent(subagent_type: dt:lead)` |
| `dt:builder` | writer | Implements exactly one builder section inside its owned file set; does not review its own work. | After the plan is approved, one per section, in parallel on disjoint files. | `Agent(subagent_type: dt:builder)` |
| `dt:fixer` | writer | Fresh-context fix for round 2 on the same failure: applies the one hypothesis the lead picked. | When a fix round 1 failed on the same finding. | `Agent(subagent_type: dt:fixer)` |
| `dt:reviewer` | read-only | Reviews a diff on one or all axes and returns severity-rated findings and a verdict. | After builders finish; one per axis or per diff slice. | `Agent(subagent_type: dt:reviewer)` |
| `dt:verifier` | read-only (Bash for checks; cannot write files) | Runs configured build, type, lint and test commands, checks for stubs, walks screens when asked. Evidence only. | After review, before the Ship checkpoint. | `Agent(subagent_type: dt:verifier)` |
| `dt:scout` | read-only (Bash for configured commands) | Measures a repo, detects other harnesses and a marketing surface, recommends team tier, builder count and reviewer axes. | First, before planning. | `Agent(subagent_type: dt:scout)` |
| `dt:auditor` | read-only (Bash) | Inventories installed agent tooling against a blueprint profile and proposes keep, disable and setup. Never changes anything. | From `machine-prep`. | `Agent(subagent_type: dt:auditor)` |
| `dt:incident-reviewer` | read-only (Bash for read-only commands) | Takes the open incidents from `incidents.py review-input`, finds a root cause with a short five-whys, marks each isolated or trend, and proposes lessons, promotions and `harness:` lines. Never edits files. | From `incidents review`, only when incidents are open. | `Agent(subagent_type: dt:incident-reviewer)` |

## 6. Hooks (16 rows, 33 registrations in `hooks/hooks.json`)

Registered in `hooks/hooks.json` and run by Claude Code. Agents do not call hooks; they only meet their effect (a denial, a blocked stop, a context note). Every hook honors the `enabled` setting in `.claude/dts2-harness.local.md`.

| Event (matcher) | Script | Blocks or allows |
|---|---|---|
| SessionStart | `hooks/session-lessons.sh` | Allows. Puts recent lessons, open state and action items into context (inside the untrusted-content fence, capped at 4000 characters). |
| SessionStart | `hooks/session-cooldowns.sh` | Allows. Prints which agents are cooling down after a usage limit and which just came back (`cooldowns.py session-note`); silent when none. |
| SessionStart, UserPromptSubmit, PostToolUse, Stop, SessionEnd | `hooks/fleet-session.sh` | Allows, except one keep-going at Stop for an undelivered `handoff` or `pause` broadcast. Registers the session, tracks state and heartbeat, and delivers fleet broadcasts once per session. |
| Stop | `hooks/stop-checks.sh` | Allows by default; with `stop_checks_block: true` a red check blocks the stop once. Quick typecheck and lint on changed files; skipped in a son. |
| PostToolUse (`Bash`: `gh pr create`, `gh pr edit`, `gh api`) | `hooks/pr-receipt.sh` | Never blocks. Makes sure a PR body has a `## Change receipt`; does nothing in a son. |
| PostToolUse (`Bash\|Edit\|Write\|Agent`) and PostToolBatch | `hooks/context-guard.sh` | Advises, or with `context_guard_stop: true` ends the turn, on a context spike before the plan checkpoint; parks a son. |
| PostToolUse (`SubagentHandback`) and SubagentStop (builder, reviewer, verifier) | `hooks/subagent-report.sh` | Blocks once per agent when a report lacks the sections its contract names. |
| PreToolUse (`Bash`) | `hooks/merge-guard.sh` | Denies force-push and any merge or protected-branch push unless a lane's `merge-go.md` names the head and base commit. |
| PreToolUse (`Bash`) | `hooks/policy-gate.sh` | Denies force-push, `--admin`, deploy CLIs, `gh secret`, `vercel env`, a bare `env`, `gh repo delete`; merges and default-branch pushes need the person's approval. |
| PreToolUse (`Bash`, `lanes.py spawn ... --dry-run`; and `Agent`) | `hooks/spawn-dry-run.sh` | Denies the call and prints the brief and command so nothing starts (Agent: only with `spawn_dry_run: true`). |
| PreCompact | `hooks/pre-compact.sh` | Allows. Refreshes the handoff file. |
| SubagentStop (verifier) | `hooks/subagent-stop.sh` | Blocks once when the run ledger lacks one of the five check lines. |
| StopFailure | `hooks/stop-failure.sh` | Allows. Files a Handoff action item naming the API error. |
| PermissionDenied | `hooks/permission-denied.sh` | Allows. Files a Handoff action item naming the denied tool. |
| SessionEnd | `hooks/session-end.sh` | Allows. Releases only the lane leases this session took, then refreshes the handoff. |
| UserPromptSubmit | `hooks/prompt-intake.sh` | Never blocks. Appends each prompt typed while the harness works to the intake queue, classifies it and injects a one-line instruction for the agent. Off with `intake: false` in `.claude/dts2-harness.local.md`. |

`hooks/lib-settings.sh` is a shared helper, not a registered hook.

### Hooks under other agents (`hooks_install.py`)

The hook scripts find their own plugin folder, so they run under any agent that can call a shell command, not only Claude Code. `CLAUDE_PLUGIN_ROOT` is used when it is set; otherwise each script works out its location from its own path. `hooks_install.py` writes the hooks into the config each agent reads, with absolute paths to the scripts:

```
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/hooks_install.py" --agent cursor --repo . --dry-run
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/hooks_install.py" --agent all --repo .
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/hooks_install.py" --agent codex --user
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/hooks_install.py" --agent all --repo . --uninstall
```

`--agent` takes `claude`, `codex`, `cursor`, `antigravity` (the Google Antigravity IDE, not the Gemini CLI), `grok`, `muse` or `all`. The default scope is the project given by `--repo`. `--user` writes the user-level file under your home folder instead (`--home` overrides that folder, which tests use). The source is `hooks/hooks.json`, with Claude's event names translated to each agent's own. An event an agent has no equivalent for is skipped and listed under `skipped` in the output.

The installer merges and never overwrites. Your own entries stay where they are, a second run changes nothing, and `--uninstall` removes only the entries that run a script from this plugin's `hooks/` folder. A file that is not valid JSON is left alone and reported. `--dry-run` prints the document it would write and touches nothing.

Where each agent's file lives, and how sure the format is, sits in a small table at the top of the script (`AGENTS`). Claude (`.claude/settings.local.json` in a project), Cursor (`.cursor/hooks.json`) and the Grok event names are documented. The Codex, Antigravity and Muse files are assumptions about a Claude-shaped format, so each result carries `verified: false` and a `source` line saying what was assumed. Check those against the agent before you rely on them. Codex also needs its hooks feature switched on in `config.toml`. The paths are absolute, so keep the project files out of a shared repo.

### `/dt:fleet` in short

One command for every harness session on the computer. Hooks register each session under `~/.dts2/fleet/sessions/`; the views read that registry and the sessions' own files and never touch a running session.

- `/dt:fleet list` shows label or short id, repo@branch, state, last seen, turns and pending broadcasts. `show <ref>` adds the handoff, task ledger tail, open intake items, lanes and cooldowns; `logs <ref> -n 20` shows the last turns.
- `/dt:fleet broadcast --kind handoff --text "Plugin update coming. Finish your step, write the handoff, stop."` reaches each target session once: on its next prompt, after its next tool call, or when it is about to go idle. Kinds are `note`, `handoff`, `pause`, `knowledge` and `checkin`. The skill shows how many live sessions match and asks before sending.
- `/dt:fleet status` shows which sessions picked a broadcast up. A session idle at the prompt picks it up only when next touched.

### `/dt:fullauto` unattended loop in short

Unattended mode needs `autonomy: unattended` in `.claude/dts2-harness.local.md` (the permission hook) and in `.harness/config.yaml` (this lifts the `max_fullauto_loops` cap of 3; `loop_guard.py` ends the loop instead). Setting it in only one file leaves the other half attended.

- Start it with `/goal` ("all ready items are done or parked, or loop_guard.py returned a stall verdict or STOP") and `/loop` over `.claude/loop.md`, copied from `templates/loop.md`.
- A pass runs `loop_guard.py check`, then `sweep --release`, does the next ready item, `park`s one that needs a person, and ends with `record --progress "<open items> | <merged PRs>" --signature "<failure>"`.
- `record` answers `stall` after `loop.no_progress_limit` passes (default 3) with the same progress hash, or three identical failure signatures in a row. `notify` then opens or updates the single issue "dts2: needs you" and writes `.harness/loop/need-human.md`.
- Stop it from outside with a `.harness/STOP` file or the label `dts2:stop` on an open PR. `loop.max_passes` and `loop.max_hours` are the budget stops.

## 7. Common flows

Copy-paste sequences from `GUIDE.md` section 3. Define the shorthand once per shell: `lanes() { python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/lanes.py" "$@"; }`. Placeholders: `<stamp>` run stamp, `a` lane id, `<sha>` a commit.

1. Start a lane run (head).

```
lanes plan --from-checkin checkin.json --draft draft.json
lanes check lanes.json
lanes approve-lane <stamp> --lane a          # only when dpp_full_ask_each_lane is true
lanes preflight <stamp>
lanes lease lanes.json --lane a --epoch 1
git worktree add ../wt-a -b dts2/<stamp>/lane-a
lanes spawn lanes.json --lane a --worktree ../wt-a
lanes wait <stamp> --timeout 600
lanes status <stamp>
```

2. Son hand-over (inside a son; the son commits, never pushes).

```
lanes heartbeat <stamp> --lane a
lanes builder <stamp> --lane a --section 1 --branch dts2/<stamp>/lane-a-b1 --status done --sha <sha>
lanes mailbox ask <stamp> --lane a --text "which table owns the order ids?"
lanes mailbox wait <stamp> --lane a --id q1
lanes transition <stamp> --lane a --to pr-open
```

3. Head merge-go (head only).

```
lanes merge-order lanes.json
lanes reconcile <stamp>
lanes base-health <stamp>
lanes merge-mutex <stamp> --lane a --op acquire
lanes audit lanes.json a --head <sha>
lanes merge-go lanes.json --lane a --head <sha>
gh pr merge <pr> --merge   # or, under the standing grant: gh pr merge <pr> --merge --match-head-commit <sha>
lanes merge-mutex <stamp> --lane a --op release
lanes merge-done lanes.json --lane a
```

`gh pr merge` passes the merge guard only because `merge-go.md` now names the head and base commit; the policy gate also needs the person's approval for the merge. The policy gate admits the merge on one of two paths. Per PR: the PR number under `dts2_approvals.merge`. Standing: once, add `"merge_policy": ["auto-when-green"]` under `dts2_approvals` in `.claude/settings.local.json` (human-only), and set a ruleset or branch protection on the default branch that requires the test and lint checks; the agent then runs `gh pr merge <n> --merge --match-head-commit <sha>` after `merge-go-step`, once it has confirmed every required check is green on that head. GitHub native auto-merge is never armed (`--auto` is refused). The gate also refuses the merge when the sha is not the granted head or the live head, the PR touches `.github/workflows`, `policy.json`, settings files, `.env*` or migrations (`auto_merge_never_paths`), the base has no required checks, a required check is pending, failing or missing, or any lookup fails. After a failed post-merge walkthrough run `lanes walkthrough-failed <stamp> --lane a --reason "<why>"` and `lanes fix-attempt <stamp> --lane a --reason "<why>"`.

4. Publish a finished lane (head only; refused in a son, a voter or a council seat).

```
lanes publish <stamp> --lane a --title "dts2: lane a"
lanes fold <stamp>
lanes fold <stamp> --apply <group> --pr <n>
lanes fold-close <stamp>
```

`fold` lists the groups; `fold --apply` records the originals as superseded by the new PR; `fold-close` closes them. `publish` pushes the branch and opens or adopts one PR; a diff that touches protected files parks the lane instead.

5. Council vote (head; only after three failed gate rounds).

```
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/checks.py" run --stamp <stamp>
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/council.py" eligible --votes-dir <votes>
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/council.py" dossier --votes-dir <votes> --out <dossier.md>
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/council.py" next-round --votes-dir <votes> --step 3 --kind build
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/ballot_dispatch.py" dispatch --seat s1 --model <model> --prompt-file <prompt> --out-dir <votes>
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/council.py" tally <ballot files>
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/council.py" ledger --ballots-dir <votes> --tally <tally.json> --decision APPROVE --step 3 --stamp <stamp> --out <council.md>
```

6. Report ops (end of a run).

```
lanes report <stamp> --repo-url https://github.com/<owner>/<repo>
lanes report-check dpp-report.md --lanes a,b --stamp <stamp>
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/task-ledger.py" <stamp>
lanes shutdown <stamp>
```

7. Add instructions while a run is going.

```
/dt:steer use the Postgres schema instead    # stop and redirect: finishes the current step first
python3 -I "$CLAUDE_PLUGIN_ROOT/scripts/intake.py" list    # the queue: fold, clarify and set items
```

Plain typing needs no command. A prompt is recorded as a fold (added to the ledger, the run goes on) or a clarify (it may conflict, so the agent asks at the next safe point before acting on it).

## 8. Changelogs

- Released versions: `../CHANGELOG.md`, newest first, [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format (Added, Changed, Fixed, Security). Its version headings are exactly `## [x.y.z]`.
- Not yet released: the `## Unreleased` section of `../README.md`. Each batch of work adds one fragment `../changelog.d/batch-<n>.md` (bullets only, each starting with its gap id such as `G-30`); the release step `scripts/changelog-join.py --apply` folds the fragments into the README and then into `CHANGELOG.md`. Read `../changelog.d/README.md` for the fragment rules.
- Per-command detail for a release: `INVENTORY.md` section 9 (3.11.0) and section 7 (3.10.0); the one-page digest of both: `GUIDE.md` section 5.

To read a release section, open [3.11.0](../CHANGELOG.md#3110). Read the summary paragraph under the heading, then `### Added` (one bullet per gap id, each naming the script, command or setting it adds), then `### Fixed`. [3.10.0](../CHANGELOG.md#3100) has Added, Changed, Fixed and Security; its Added list names the 35 lane commands that existed then. To find the release that introduced a command, search `INVENTORY.md` for it. The "Since" column says `new` or `changed` for 3.10.0, and section 9 lists 3.11.0.

