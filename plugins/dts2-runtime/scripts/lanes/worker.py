"""A lane built by a non-Claude roster agent: the prompt, the launch plan, the scope check and the commit. The supervisor
starts the process (`supervisor.start_worker`); nothing here starts a model."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Final

import delegate
import agent_rules
import ownership_audit
import roster
from son_launch import SON_LEASE_EPOCH, SON_RUNS_DIR, lane_env
import state_io
from unattended import ENV_VAR, is_unattended

from .common import DEFAULT_TIER, LEASE_NAME, TIMEOUT_S, binary, find_lane, lane_files
from .leases import lease_epoch, read_lease
from .planner import son_prompt

PROMPT_NAME: Final[str] = "worker-prompt.md"
MERGE_STATUS: Final[str] = "MERGE"  # any status but DONE: an empty diff is not an ownership violation
NO_HOOKS: Final[str] = "core.hooksPath=/dev/null"  # a lane's own hooks never run in the head's commit
WORKER_CONTRACT: Final[str] = (
    "\nYou are a builder for this lane, not a lane supervisor.\n"
    "- Read the brief at the absolute path above and implement only the brief's tasks, inside the brief's owned files.\n"
    "- Do not commit, push or open pull requests: the head commits your changes.\n"
    "- Do not install packages or run package lifecycle scripts.\n"
    "- Do not touch .git, .harness, .claude, .codex, .grok or .cursor.\n"
    "- End with a short summary of what changed.\n")
COMPLEXITY_BY_TIER: Final[dict[str, str]] = {"economy": "mechanical"}


def worker_prompt(manifest: dict[str, Any], lane_id: str, run_root: Path, cwd: Path, send_back: Path | None) -> str:
    """The son prompt without its `/dt:autopilot --son` skill line, plus the builder contract."""
    body: str = son_prompt(manifest, lane_id, run_root, cwd, send_back).split("\n", 1)[1]
    return body.rstrip("\n") + "\n" + WORKER_CONTRACT


def write_prompt(lane_dir: Path, text: str) -> Path:
    path: Path = lane_dir / PROMPT_NAME
    path.write_text(text, encoding="utf-8")
    return path


def complexity_of(lane: dict[str, Any]) -> str:
    """The delegate complexity of a lane: its own `complexity`, else `mechanical` for an economy tier, else normal."""
    declared: Any = lane.get("complexity")
    if declared in delegate.COMPLEXITY_ORDER:
        return str(declared)
    return COMPLEXITY_BY_TIER.get(str(lane.get("tier") or DEFAULT_TIER), delegate.DEFAULT_COMPLEXITY)


def tier_denial(manifest: dict[str, Any], lane_id: str, agent: str, budget: str, cwd: Path) -> str | None:
    """Why the agent's rules (its `max_tier`) refuse the tier this lane's build would run at; None when allowed or unknown."""
    profile: dict[str, Any] | None = roster.agent_profile(agent, cwd / state_io.CONFIG_REL)
    if profile is None:
        return None
    tier: str = delegate.builder_recommendation(complexity_of(find_lane(manifest, lane_id)), profile,
                                                budget if budget in ("low", "exhausted") else "ok")[0]
    allowed, reason = agent_rules.permits(roster.launch_rules(profile, cwd)[0], "build", tier)
    return None if allowed else reason


def launch_plan(manifest: dict[str, Any], lane_id: str, agent: str, budget: str, worktree: Path, cwd: Path,
                run_root: Path, send_back: Path | None) -> dict[str, Any]:
    """{argv, env, stdin_text, tier, effort, prompt_file} for one non-Claude builder. The command, its provider flags and its
    scrubbed env come from `roster.resolve_command`; the lane's ports, run root and lease epoch are added, no credential is.
    Raises RosterError or DelegationError when the agent cannot take the seat."""
    lane: dict[str, Any] = find_lane(manifest, lane_id)
    config: Path = cwd / state_io.CONFIG_REL
    profile: dict[str, Any] | None = roster.agent_profile(agent, config)
    if profile is None:
        raise roster.RosterError(f"unknown agent '{agent}'")
    denied: str | None = tier_denial(manifest, lane_id, agent, budget, cwd)
    if denied is not None:
        raise delegate.DelegationError(f"agent '{agent}': {denied}")
    tier, effort = delegate.builder_recommendation(complexity_of(lane), profile, budget if budget in ("low", "exhausted") else "ok")
    lane_dir: Path = run_root / str(manifest["stamp"]) / lane_id
    prompt_file: Path = write_prompt(lane_dir, worker_prompt(manifest, lane_id, run_root, cwd, send_back))
    plan: dict[str, Any] = roster.resolve_command(profile, "builder", tier, prompt_file, worktree, effort, redact=False,
                                                rules_from=cwd)
    if not plan.get("binary"):
        raise roster.RosterError(f"agent '{agent}': '{plan['argv'][0]}' was not found on PATH")
    stdin: Any = plan.get("stdin")
    env: dict[str, str] = {**plan["clean_env"], **lane_env(manifest, lane_id, cwd), SON_RUNS_DIR: run_root.as_posix(),
                           SON_LEASE_EPOCH: str(lease_epoch(read_lease(lane_dir / LEASE_NAME)))}
    if is_unattended(cwd):
        env[ENV_VAR] = "1"
    return {"argv": [plan["binary"], *plan["argv"][1:]], "env": env, "stdin_text": stdin_text(stdin), "tier": tier,
            "epoch": int(env[SON_LEASE_EPOCH]),
            "effort": plan.get("effort"), "model": plan.get("model"), "prompt_file": prompt_file}


def stdin_text(stdin: Any) -> str | None:
    """What the plan's stdin file holds (the profile feeds a CLI `/dev/null` so it does not wait for input); None with no stdin."""
    if not stdin:
        return None
    try:
        return Path(str(stdin)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def git(args: list[str], worktree: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*binary("DTS2_GIT_BIN", "git"), *args], cwd=str(worktree), capture_output=True, text=True,
                          timeout=TIMEOUT_S, check=False)


def head_commit(worktree: Path) -> str | None:
    """The worktree's HEAD commit before a builder runs; None when git failed."""
    try:
        done = git(["rev-parse", "HEAD"], worktree)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def changed_paths(worktree: Path, since: str | None = None) -> list[str] | None:
    """Every path the worktree changed (tracked, staged and untracked, renames as both paths), plus every path a commit the
    builder made after `since` touched, so committing first cannot hide a file from the ownership check; None when git failed."""
    try:
        done = git(["status", "--porcelain", "-z", "--untracked-files=all"], worktree)
        if done.returncode != 0:
            return None
        paths: list[str] = ownership_audit.parse_status_z(done.stdout)
        if since is None:
            return paths
        committed = git(["diff", "--name-only", "-z", "--no-renames", since, "HEAD"], worktree)
    except (OSError, subprocess.SubprocessError):
        return None
    if committed.returncode != 0:
        return None
    return sorted({*paths, *(name for name in committed.stdout.split("\0") if name)})


def scope_problem(lane: dict[str, Any], changed: list[str]) -> str | None:
    """None when every changed path is a file the lane owns, else what the ownership audit says."""
    result: dict[str, Any] = ownership_audit.audit(changed, sorted(lane_files(lane)), None, status=MERGE_STATUS)  # type: ignore[assignment]
    return None if result["ok"] else "; ".join(str(v["detail"]) for v in result["violations"])


def uncommit(worktree: Path, start_head: str | None) -> None:
    """Move the lane branch back to where the builder started, keeping its changes in the worktree, so a refused build
    leaves no commit on the lane branch."""
    if start_head is None:
        return
    try:
        git(["reset", "-q", "--soft", start_head], worktree)
    except (OSError, subprocess.SubprocessError):
        return


def commit_lane(worktree: Path, lane_id: str) -> str | None:
    """Commit the worktree on the lane branch; None on success, else why git failed."""
    try:
        added = git(["add", "-A"], worktree)
        if added.returncode != 0:
            return f"git add -A exited {added.returncode}: {added.stderr.strip()[-300:]}"
        if git(["diff", "--cached", "--quiet"], worktree).returncode == 0:
            return None  # the builder committed its own work and left nothing staged
        done = git(["-c", NO_HOOKS, "commit", "--no-verify", "-m", f"dts2({lane_id}): lane build"], worktree)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git could not run: {exc}"
    return None if done.returncode == 0 else f"git commit exited {done.returncode}: {(done.stderr or done.stdout).strip()[-300:]}"

