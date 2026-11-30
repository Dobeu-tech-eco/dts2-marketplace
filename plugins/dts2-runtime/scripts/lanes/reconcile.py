"""G-14: `reconcile` asks GitHub what really exists for every lane before the head creates a PR, merges one or resumes a
lane, so a crash between "push" and "record" can never produce a second PR for the same branch.

For each lane it reads the PRs whose head is the lane's branch and decides one action:
  merged       a PR for the branch is already merged: the lane is done, do not merge it again
  adopt-pr     a PR is open: record its number and do not create another
  create-pr    the lane reported (or reached pr-open) and GitHub has no PR: it is safe to create one
  resume       the lane is orphaned (quiet, no running process, a dirty worktree, no report.md, no PR): resume it, once
  park         it was already resumed once and is orphaned again: end it incomplete
  stalled      quiet and clean without a report: the lane is now incomplete (reason `stalled`); send-back, resume or
               re-plan is the head's call
  incomplete   the son's process ended (exit.json) and the lane never finished: it is now incomplete with the reason
               the exit gives (G-53); no model judgement is needed to record that
  none         nothing to do
`reconcile_step` does the same for one standalone autopilot step (branch `dts2/<stamp>/step-<step>`, no status.json): it
answers merged, adopt-pr or create-pr from GitHub alone and writes nothing.
It fails closed: if GitHub cannot be asked, nothing is decided. There is no per-tool heartbeat hook; staleness is the one
`status` already computes."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Final

from model_call import read_supervisor
from proc import EXIT_FILE
from state_io import StateError

from .common import (
    LaneError, PHASE_DONE, PHASE_INCOMPLETE, PHASE_ORPHANED, PHASE_PR_OPEN, REASON_ERROR, REASON_NO_STATUS, REASON_ORPHANED,
    REASON_STALLED, REASON_TIMEOUT, REPORT_NAME, SECONDS_PER_MINUTE, STATUS_NAME, binary, run,
)
from .gitrefs import PR_STATE_MERGED, PR_STATE_OPEN, branch_prs, gh_down, lane_ref, step_ref
from .merge import inside_son, record_merged, son_refusal
from .phases import transition
from .records import merge_json
from .runstate import lane_status, newer_status, read_status_files, stale_after

MAX_ORPHAN_RESUMES: Final[int] = 1
ACTION_MERGED: Final[str] = "merged"
ACTION_ADOPT: Final[str] = "adopt-pr"
ACTION_CREATE: Final[str] = "create-pr"
ACTION_RESUME: Final[str] = "resume"
ACTION_PARK: Final[str] = "park"
ACTION_STALLED: Final[str] = "stalled"
ACTION_INCOMPLETE: Final[str] = "incomplete"
ACTION_NONE: Final[str] = "none"
# A lane that has not reported a final phase: the son's exit.json decides its reason, with no model call.
UNFINISHED: Final[frozenset[str]] = frozenset({"", "starting", PHASE_ORPHANED})
# A lane can be orphaned only while it is not in a finished or waiting state.
# The empty phase (no status yet) is left out: LEGAL has no move from it to orphaned, so there is nothing to flag.
ORPHANABLE: Final[frozenset[str]] = frozenset({"starting", PHASE_INCOMPLETE, PHASE_ORPHANED})

AskGithub = Callable[[Path, str], tuple[list[dict[str, Any]] | None, str | None]]


class GithubDown(LaneError):
    """GitHub could not be asked; reconcile decides nothing."""


def worktree_dirty(worktree: Any) -> bool:
    """True when the lane's worktree has uncommitted work. A missing worktree is not dirty: there is nothing to resume in."""
    if not isinstance(worktree, str) or not Path(worktree).is_dir():
        return False
    code, out = run([*binary("DTS2_GIT_BIN", "git"), "status", "--porcelain"], Path(worktree))
    return code == 0 and bool(out.strip())


def pick(prs: list[dict[str, Any]], state: str) -> dict[str, Any] | None:
    return next((pr for pr in prs if pr.get("state") == state), None)


def pr_view(pr: dict[str, Any] | None) -> dict[str, Any] | None:
    return None if pr is None else {"number": pr.get("number"), "state": pr.get("state"), "url": pr.get("url")}


def is_quiet(info: dict[str, Any], data: dict[str, Any]) -> bool:
    """Not heard from for the stall window: stale now, or already parked as stalled by `status`, or flagged orphaned."""
    phase: str = info["phase"]
    return bool(info["stale"]) or phase == PHASE_ORPHANED or (phase == PHASE_INCOMPLETE and data.get("reason") == REASON_STALLED)


def exit_reason_of(record: dict[str, Any]) -> str:
    """The park reason an exit.json maps to: the reason the supervisor recorded, else timeout for a killed or timed-out
    process, no-final-status for a clean exit, error for anything else."""
    reason: Any = record.get("reason")
    if isinstance(reason, str) and reason:
        return reason
    if record.get("timed_out") or record.get("signal"):
        return REASON_TIMEOUT
    return REASON_NO_STATUS if record.get("code") == 0 else REASON_ERROR


def read_exit(folder: Path) -> dict[str, Any] | None:
    try:
        data: Any = json.loads((folder / EXIT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def apply_exit(runs_dir: Path, stamp: str, path: Path, info: dict[str, Any]) -> tuple[str, str] | None:
    """(action, detail) when the lane's son has exited without a final phase: park it incomplete with the exit's reason."""
    record: dict[str, Any] | None = read_exit(path.parent)
    if record is None or info["alive"] or info["phase"] not in UNFINISHED:
        return None
    reason: str = exit_reason_of(record)
    moved: dict[str, Any] = transition(runs_dir, stamp, info["lane"], PHASE_INCOMPLETE, reason=reason, actor="head",
                                       extra={"detail": f"son exited with code {record.get('code')}", "parked_at": int(time.time())})
    if not moved["ok"]:
        return None
    return ACTION_INCOMPLETE, f"the son exited ({reason}); the lane is now incomplete"


def mark_stalled(runs_dir: Path, stamp: str, info: dict[str, Any], data: dict[str, Any], now: int) -> None:
    """A quiet, clean, report-less lane becomes incomplete (stalled), the way `status` records it. Already stalled: untouched."""
    if info["phase"] == PHASE_INCOMPLETE and data.get("reason") == REASON_STALLED:
        return
    transition(runs_dir, stamp, info["lane"], PHASE_INCOMPLETE, reason=REASON_STALLED, actor="head",
               extra={"stalled_at": now, "detail": "quiet with a clean worktree and no report"})


def orphan_action(runs_dir: Path, stamp: str, lane: str, phase: str, data: dict[str, Any]) -> tuple[str, str]:
    """Flag an orphaned lane and grant its one resume, or park it when that resume is already spent."""
    resumes: int = int(data.get("resume_count") or 0)
    if phase == PHASE_ORPHANED or resumes < MAX_ORPHAN_RESUMES:
        number: int = resumes if phase == PHASE_ORPHANED else resumes + 1
        if phase != PHASE_ORPHANED:
            moved: dict[str, Any] = transition(runs_dir, stamp, lane, PHASE_ORPHANED, reason=REASON_ORPHANED, actor="head")
            if not moved["ok"]:
                return ACTION_STALLED, f"could not flag the lane orphaned: {moved['detail']}"
            merge_json(runs_dir / stamp / lane / STATUS_NAME, {"resume_count": number})
        return ACTION_RESUME, (f"orphaned: dirty worktree, no report, no PR; spawn --resume "
                               f"(resume {number} of {MAX_ORPHAN_RESUMES})")
    transition(runs_dir, stamp, lane, PHASE_INCOMPLETE, reason=REASON_ORPHANED, actor="head")
    return ACTION_PARK, "orphaned again after its one resume: parked incomplete, escalate"


def decide(runs_dir: Path, stamp: str, path: Path, data: dict[str, Any], info: dict[str, Any],
           prs: list[dict[str, Any]], dirty: Callable[[Any], bool]) -> tuple[str, str, bool, bool]:
    """(action, detail, dirty, has_report) for one lane; records what GitHub showed (and orphan handling) as it goes."""
    lane: str = info["lane"]
    phase: str = info["phase"]
    report: bool = (path.parent / REPORT_NAME).is_file()
    merged, opened = pick(prs, PR_STATE_MERGED), pick(prs, PR_STATE_OPEN)
    if merged is not None:
        merge_json(path, {"pr": merged.get("number"), "pr_url": merged.get("url"), "merged_on_github": True})
        if phase != PHASE_DONE:
            transition(runs_dir, stamp, lane, PHASE_DONE, reason="merged on GitHub", actor="head")
        record_merged(runs_dir, stamp, lane)
        return ACTION_MERGED, f"PR #{merged.get('number')} is already merged; do not merge it again", False, report
    if opened is not None:
        merge_json(path, {"pr": opened.get("number"), "pr_url": opened.get("url")})
        return ACTION_ADOPT, f"PR #{opened.get('number')} is already open for this branch; do not create another", False, report
    exited: tuple[str, str] | None = apply_exit(runs_dir, stamp, path, info)
    if exited is not None:
        return exited[0], exited[1], False, report
    quiet: bool = is_quiet(info, data) and not info["alive"] and phase in ORPHANABLE
    is_dirty: bool = dirty(data.get("worktree")) if quiet else False
    if quiet and is_dirty and not report:
        action, detail = orphan_action(runs_dir, stamp, lane, phase, data)
        return action, detail, True, report
    if (quiet and report) or phase == PHASE_PR_OPEN:
        return ACTION_CREATE, "GitHub has no PR for this branch; creating one is safe", is_dirty, report
    if quiet:
        mark_stalled(runs_dir, stamp, info, data, int(time.time()))
        return ACTION_STALLED, "quiet with a clean worktree and no report; send back, resume or re-plan", is_dirty, report
    return ACTION_NONE, "", False, report


def reconcile_lane(runs_dir: Path, stamp: str, path: Path, data: dict[str, Any], threshold: int, stall_s: int, now: int,
                   ask: AskGithub, dirty: Callable[[Any], bool], cwd: Path) -> dict[str, Any]:
    invalid = data.get("unreadable") or newer_status(data)
    lane = path.parent.name if invalid else str(data.get("lane") or path.parent.name)
    prs, why = ask(cwd, lane_ref(stamp, lane))
    if prs is None:
        raise GithubDown(why or "GitHub did not answer")
    pr = pr_view(pick(prs, PR_STATE_MERGED) or pick(prs, PR_STATE_OPEN) or (prs[0] if prs else None))
    info = {"lane": lane, "phase": data.get("status", ""), "stale": False, "alive": False}
    try:
        if invalid:
            raise LaneError(f"cannot reconcile {path}: {data.get('reason', 'status-unreadable')}")
        info = lane_status(path, data, threshold, now, stall_s)
        action, detail, is_dirty, report = decide(runs_dir, stamp, path, data, info, prs, dirty)
    except (LaneError, OSError, StateError) as exc:
        return {"lane": lane, "phase": info["phase"], "stale": info["stale"], "alive": info["alive"],
                "dirty": False, "report": False, "pr": pr, "action": ACTION_NONE,
                "detail": "could not reconcile lane state", "status_error": str(exc)}
    return {"lane": lane, "phase": info["phase"], "stale": info["stale"], "alive": info["alive"], "dirty": is_dirty,
            "report": report, "pr": pr, "action": action, "detail": detail}


def reconcile(runs_dir: Path, stamp: str, cwd: Path, now: int | None = None, ask: AskGithub = branch_prs,
              dirty: Callable[[Any], bool] = worktree_dirty) -> dict[str, Any]:
    """Ask GitHub about every lane of the run and settle what the record says; the head acts on each lane's `action`."""
    if inside_son():
        return son_refusal("reconcile")
    clock: int = int(time.time()) if now is None else now
    threshold: int = stale_after(cwd)
    stall_s: int = read_supervisor(cwd)["stall_minutes"] * SECONDS_PER_MINUTE
    rows: list[dict[str, Any]] = []
    try:
        for path, data in read_status_files(runs_dir, stamp):
            rows.append(reconcile_lane(runs_dir, stamp, path, data, threshold, stall_s, clock, ask, dirty, cwd))
    except GithubDown as exc:
        return {"ok": False, "stamp": stamp, "error": str(exc), "detail": gh_down("reconcile"), "lanes": rows}
    return {"ok": not any("status_error" in row for row in rows), "stamp": stamp, "lanes": rows,
            "actions": {row["lane"]: row["action"] for row in rows},
            "orphaned": [row["lane"] for row in rows if row["action"] in (ACTION_RESUME, ACTION_PARK)]}


def reconcile_step(stamp: str, step: str, cwd: Path, ask: AskGithub = branch_prs) -> dict[str, Any]:
    """Ask GitHub about one standalone step's branch; the runner acts on `action` (merged, adopt-pr or create-pr)."""
    if inside_son():
        return son_refusal("reconcile")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", step):
        raise LaneError(f"unsafe step name {step!r}")
    branch: str = step_ref(stamp, step)
    prs, why = ask(cwd, branch)
    if prs is None:
        return {"ok": False, "stamp": stamp, "step": step, "branch": branch, "error": why or "GitHub did not answer",
                "detail": gh_down("reconcile")}
    merged, opened = pick(prs, PR_STATE_MERGED), pick(prs, PR_STATE_OPEN)
    if merged is not None:
        action, detail = ACTION_MERGED, f"PR #{merged.get('number')} is already merged; do not merge it again"
    elif opened is not None:
        action, detail = ACTION_ADOPT, f"PR #{opened.get('number')} is already open for this branch; do not create another"
    else:
        action, detail = ACTION_CREATE, "GitHub has no PR for this branch; creating one is safe"
    return {"ok": True, "stamp": stamp, "step": step, "branch": branch, "pr": pr_view(merged or opened or (prs[0] if prs else None)),
            "action": action, "detail": detail}
