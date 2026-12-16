"""Supervisor: preflight, spawn, the son lifecycle, model calls behind the shared limit and the loop cap."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Final

import approvals
import delegate
import harness_skew
import portable
import roster
import state_io
from agent_rules import agent_of, record_spend
from model_call import (
    fallback_used, invoke, is_terminated, parse_result, read_budget,
)
from proc import RESUME_ENV, SON_FILE, cli_version, clear_exit, option_index, read_record, reap_old_group, record_son_start, set_option, son_process_path, son_session, version_problem, wrap_son, write_exit
from son_stream import SonWatcher
from doctor import prepare_sandbox
from unattended import recorded_relaxed_targets, relax_unattended_sandbox, restore_unattended_sandbox, sandbox_off_allowed, sandbox_off_refusal
from son_launch import auth_problem, cli_too_old, init_plugin_errors, launch_flags, prepare_lane, provider_env, sandbox_config, son_env, write_scope
from state_io import atomic_write

from .common import BUDGET_NAME, COST_CLAUDE, COST_NONE, DEFAULT_PERMISSION_MODE, LaneError, PERMISSION_FIELD, PHASE_BLOCKED, PHASE_INCOMPLETE, PHASE_PR_OPEN, PHASE_STARTING, PID_KEYS, PLUGIN_ROOT, PREFLIGHT_TIMEOUT_S, REASON_BUDGET, REASON_ERROR, REASON_LOOPS, REASON_MAX_TURNS, REASON_NO_STATUS, REASON_OVERLOAD, REASON_PREFLIGHT, REASON_PROVIDER, REASON_RUNNING, REASON_SANDBOX, REASON_SCOPE, REASON_SHUTDOWN, REASON_STALE, REASON_SKEW, REASON_SLOT, REASON_STALLED, REASON_TIMEOUT, RUN_NAME, SECONDS_PER_MINUTE, SETTLED_PHASES, SON_MODEL, STATUS_NAME, SUBTYPE_MAX_BUDGET, SUBTYPE_MAX_TURNS, TERMINAL_PHASES, TIMEOUT_S, LEASE_NAME, binary, find_lane, run, son_model
from .leases import gc_leases, lease_epoch, read_lease
from .merge import inside_son, son_refusal
from .phases import flush_son_transitions, status_for_write, transition
from .planner import latest_send_back, read_setting, send_back_number, son_command
from .provider import AGENT_KEY, CLAUDE, pick_agent, record_pick
from .records import append_ledger, flush_head_events, lane_lock, ledger_emitter, merge_json, read_json_object, record_head_event
from .runrecord import read_run, update_run
from .worker import changed_paths, commit_lane, head_commit, uncommit, launch_plan, scope_problem
from .runstate import attempt_usages, budget_refusal, lane_alive, pid_alive, read_status_files, record_attempts, record_unreported, release_share, reserve_share, spend_state, start_clock


PROBE_REF: Final[str] = "dts2-preflight-probe"
START_MODEL_KEY: Final[str] = "start_model"  # status.json: the model a lane's son started on, reused on resume


def claude_version(cwd: Path) -> str | None:
    code, out = run([*binary("DTS2_CLAUDE_BIN", "claude"), "--version"], cwd)
    return cli_version(out) if code == 0 else None


def push_access_problem(cwd: Path, env: dict[str, str]) -> str | None:
    """Why the son env cannot reach the remote (it has no GH_TOKEN or SSH_AUTH_SOCK unless the owner passes them), or None."""
    try:
        done = subprocess.run([*binary("DTS2_GIT_BIN", "git"), "ls-remote", "--exit-code", "origin", "HEAD"], cwd=str(cwd), env=env,
                              capture_output=True, text=True, timeout=TIMEOUT_S, stdin=subprocess.DEVNULL, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"`git ls-remote origin` could not run under the son env: {exc}"
    if done.returncode == 0:
        return None
    return ("`git ls-remote origin` fails under the son env, so a son cannot push or open PRs; pass the credential it needs "
            "(for example GH_TOKEN, or SSH_AUTH_SOCK for ssh remotes) with DTS2_SON_ENV_PASS")


SON_ENV_CHANGE: Final[re.Pattern[str]] = re.compile(  # `DTS2_SON=0`, `env -u DTS2_SON`, `env -iuDTS2_SON`, `--unset=DTS2_SON`, `unset DTS2_SON`
    r"DTS2_SON\w*=|--unset(?:=|\s+)DTS2_SON|(?:^|\s)-[A-Za-z]*u\s*DTS2_SON|\bunset\s+DTS2_SON")
NO_HOOKS: Final[str] = "core.hooksPath=/dev/null"  # the probe must not run the repo's pre-push hook (contributor-controlled)


def head_push_problem(cwd: Path) -> str | None:
    """Why the head (the one that publishes, ruling Q1) cannot push: `git push --dry-run` to origin under the head's own env."""
    try:
        done = subprocess.run([*binary("DTS2_GIT_BIN", "git"), "-c", NO_HOOKS, "push", "--dry-run", "--no-verify", "origin",
                               f"HEAD:refs/heads/{PROBE_REF}"], cwd=str(cwd),
                              capture_output=True, text=True, timeout=TIMEOUT_S, stdin=subprocess.DEVNULL, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"`git push --dry-run origin` could not run under the head env: {exc}"
    if done.returncode == 0:
        return None
    return "`git push --dry-run origin` fails under the head env, so the head cannot publish a lane; fix the head's push access"


def sandbox_tool_text() -> str:
    """What the preflight failure names as the sandbox, by platform: none on native Windows, sandbox-exec on macOS, bwrap on Linux."""
    if portable.IS_WINDOWS:
        return "native Windows has no OS sandbox; preflight records the fallback"
    if sys.platform == "darwin":
        return "sandbox-exec"
    return "bwrap"


def refuse_sandbox_off(runs_dir: Path, stamp: str, pinned: Any, reason: str) -> dict[str, Any]:
    """A failed sandbox probe without the `unsafe_no_sandbox` / `sandbox-fallback` grant: fail preflight with the refusal text, leave
    the settings alone and write no fallback record. Spawn then refuses, because preflight did not pass."""
    problems: list[str] = [sandbox_off_refusal(reason)]
    update_run(runs_dir, stamp, {"claude_version": pinned if isinstance(pinned, str) else None, "preflight_ok": False,
                                 "checked": int(time.time()), "problems": problems, "sandbox_fallback": None})
    append_ledger(runs_dir, stamp, {"lane": "-", "event": "preflight", "ok": False, "version": None, "problems": problems})
    return {"ok": False, "stamp": stamp, "claude_version": pinned if isinstance(pinned, str) else None, "problems": problems,
            "sandbox_fallback": None}


def preflight(runs_dir: Path, stamp: str, cwd: Path) -> dict[str, Any]:
    """Pin `claude --version` in the run's run.json and prove the real son launch answers within 30 s: `claude -p ok` with
    the son's flags, settings and env, so auth, the sandbox (bwrap with failIfUnavailable) and the flags fail once here and
    not in every son. Also proves the son env can reach the remote. A second preflight that finds another version refuses.
    Fails closed: spawn refuses without a passing preflight."""
    pinned: Any = read_run(runs_dir, stamp).claude_version
    fallback = "native Windows has no OS sandbox" if portable.IS_WINDOWS else None
    if not portable.IS_WINDOWS and (sandbox_config(cwd)["enabled"] or recorded_relaxed_targets(cwd)):  # a relaxed block is probed again
        fallback = prepare_sandbox()
    if fallback and not portable.IS_WINDOWS and not sandbox_off_allowed(cwd):
        return refuse_sandbox_off(runs_dir, stamp, pinned, fallback)  # turning the sandbox off needs the person's grant: nothing is written
    if fallback:
        relax_unattended_sandbox(cwd, fallback)
        append_ledger(runs_dir, stamp, {"lane": "-", "event": "sandbox-fallback", "warning": fallback})
        print(f"warning: OS sandbox relaxed (sandbox off): {fallback}", file=sys.stderr)
    elif not portable.IS_WINDOWS:
        restore_unattended_sandbox(cwd)
    version: str | None = claude_version(cwd)
    emit = ledger_emitter(runs_dir, stamp, "-")
    probe: dict[str, Any] = {"stamp": stamp, "lanes": [{"id": "preflight"}]}
    mode: str = read_setting(cwd, PERMISSION_FIELD, DEFAULT_PERMISSION_MODE)
    env: dict[str, str] = son_env(probe, "preflight", cwd)
    argv: list[str] = [*binary("DTS2_CLAUDE_BIN", "claude"), "-p", "ok", *launch_flags(cwd, mode, probe, "preflight", cwd, sandbox_fallback=bool(fallback)),
                       "--plugin-dir", str(PLUGIN_ROOT), "--output-format", "stream-json", "--verbose"]
    call: dict[str, Any] = invoke(argv, cwd, PREFLIGHT_TIMEOUT_S, "preflight", emit, env=env)
    parsed: dict[str, Any] | None = parse_result(call["stdout"])
    problems: list[str] = []
    version_issue: str | None = (cli_too_old(version) if version is not None else None) or version_problem(pinned, version)
    if version_issue is not None:
        problems.append(version_issue)
    if call["code"] != 0 or parsed is None or parsed["is_error"]:
        problems.append(f"`claude -p ok` with the son launch flags failed (exit {call['code']}); check auth, the sandbox "
                        f"({sandbox_tool_text()}) and the flags")
        login: str | None = auth_problem(cwd, env)  # a probe that answered proves the login; only a failed one asks why
        problems += [login] if login is not None else []
    plugin_errors: list[str] = init_plugin_errors(call["stdout"])
    if plugin_errors:
        problems.append(f"a plugin failed to load in the son launch ({'; '.join(plugin_errors)[:300]}), so the guard hooks may not run")
    problems += [p for p in (push_access_problem(cwd, env), head_push_problem(cwd)) if p is not None]
    ok: bool = not problems
    record: dict[str, Any] = {"claude_version": pinned if isinstance(pinned, str) else version, "preflight_ok": ok,
                              "checked": int(time.time()), "problems": problems, "sandbox_fallback": fallback}
    update_run(runs_dir, stamp, record)
    gc_leases(runs_dir, int(time.time()))  # the start of a run: close leases a crashed run left behind
    append_ledger(runs_dir, stamp, {"lane": "-", "event": "preflight", "ok": ok, "version": version,
                                    "problems": problems})
    return {"ok": ok, "stamp": stamp, "claude_version": record["claude_version"], "problems": problems, "sandbox_fallback": fallback}


SON_ROOT_ENV: Final[str] = "DTS2_SON_PLUGIN_ROOT"  # the plugin dir a son loads, when it is not the head's own (G-76)


def spawn_refusal(runs_dir: Path, stamp: str, cwd: Path, lane_id: str, son_root: Path | None = None) -> tuple[str, str] | None:
    """(reason, detail) when a son must not start: no passing preflight, a son harness of another version than the head's,
    a different CLI version, or a spent cap."""
    pinned = read_run(runs_dir, stamp)
    if pinned.preflight_ok is not True or pinned.claude_version is None:
        return REASON_PREFLIGHT, "run `lanes.py preflight` first; no passing preflight is recorded for this run"
    given: str = os.environ.get(SON_ROOT_ENV, "")
    skew: str | None = harness_skew.skew_problem(PLUGIN_ROOT, son_root or (Path(given) if given else PLUGIN_ROOT))
    if skew is not None:
        return REASON_SKEW, skew
    current: str | None = claude_version(cwd)
    if cli_too_old(current) is not None:
        return REASON_SKEW, str(cli_too_old(current))
    if current != pinned.claude_version:
        return REASON_SKEW, f"claude is {current}, the run is pinned to {pinned.claude_version}"
    why: str | None = budget_refusal(spend_state(runs_dir, stamp, cwd), lane_id, int(time.time()))
    return (REASON_BUDGET, why) if why else None


def park(runs_dir: Path, stamp: str, lane_id: str, reason: str, detail: str, session: str | None = None) -> None:
    """End a lane as incomplete with the reason on record. A lane that already finished (done or blocked) is left alone."""
    path: Path = runs_dir / stamp / lane_id / STATUS_NAME
    held: dict[str, Any] = read_json_object(path)
    if held.get("status") in SETTLED_PHASES or held.get("reason") == REASON_SHUTDOWN:
        return  # finished lanes stay as they are, and a shutdown's reason is not overwritten by the kill it caused
    changes: dict[str, Any] = {"detail": detail, "parked_at": int(time.time())}
    sessions: dict[str, Any] = (((read_json_object(runs_dir / stamp / BUDGET_NAME).get("lanes") or {})
                                 .get(lane_id) or {}).get("sessions") or {})
    if session and session in sessions:
        changes["cost_at_park"] = sessions[session]
    transition(runs_dir, stamp, lane_id, PHASE_INCOMPLETE, reason=reason, extra=changes)
    record_head_event(runs_dir, stamp, lane_id, {"event": "park", "reason": reason, "detail": detail},
                      needs_son_status=True)


BUDGET_TEXT: Final[re.Pattern[str]] = re.compile(r"budget limit reached|exceeded .{0,20}budget|max[- ]budget", re.I)
TURNS_TEXT: Final[re.Pattern[str]] = re.compile(r"reached max(?:imum)? turns|max[- ]turns", re.I)


def exit_reason(call: dict[str, Any], parsed: dict[str, Any] | None) -> str | None:
    """Why a finished son call ends the lane incomplete (None when it ended cleanly). Exit 143 is the wall-clock kill. A
    son stopped for going round in circles is `stalled`; a max-turns or "Budget limit reached" result is `incomplete`
    (G-56) whatever the exit code."""
    if call.get("stuck"):
        return REASON_STALLED
    if call["code"] == 75:
        return REASON_SLOT
    if call.get("halted_overload"):
        return REASON_OVERLOAD
    if call["timed_out"] or is_terminated(call["code"]):
        return REASON_TIMEOUT
    subtype: str | None = (parsed or {}).get("subtype")
    if subtype == SUBTYPE_MAX_TURNS:
        return REASON_MAX_TURNS
    if subtype == SUBTYPE_MAX_BUDGET:
        return REASON_BUDGET
    text: str = str((parsed or {}).get("result_text") or "")
    if (parsed or {}).get("is_error") and BUDGET_TEXT.search(text):
        return REASON_BUDGET
    if (parsed or {}).get("is_error") and TURNS_TEXT.search(text):
        return REASON_MAX_TURNS
    if call["code"] != 0 or (parsed or {}).get("is_error"):
        return REASON_ERROR
    return None


def claim_lane(status_path: Path) -> int | None:
    """Under the status lock: the pid of a running spawn or son on this lane, else record this process as the spawner
    and return None. One lane never has two sons."""
    with lane_lock(status_path) as held:
        if not held:
            raise LaneError(f"lock busy for {status_path}")
        current: dict[str, Any] = status_for_write(status_path)
        for key in PID_KEYS:
            if pid_alive(current.get(key)) and current.get(key) != os.getpid():
                return int(current[key])
        atomic_write(status_path, json.dumps({**current, "spawn_pid": os.getpid()}, indent=2) + "\n")
    return None


def spawn(manifest: dict[str, Any], lane_id: str, worktree: Path, runs_dir: Path, cwd: Path, resume: bool,
          unsafe: bool = False) -> dict[str, Any]:
    """Start (or with resume, continue) one son under every cap, wait for it, then record session id, spend, fallback and
    exit reason. The only place a son process is started. A lane whose son or spawn is still running is refused
    (`running`) and left untouched."""
    stamp: str = str(manifest["stamp"])
    find_lane(manifest, lane_id)
    status_path: Path = runs_dir / stamp / lane_id / STATUS_NAME
    holder: int | None = claim_lane(status_path)
    if holder is not None:
        return {"ok": False, "lane": lane_id, "reason": REASON_RUNNING, "detail": f"process {holder} is still running this lane"}
    try:
        return start_son(manifest, lane_id, worktree, runs_dir, cwd, resume, unsafe)
    finally:
        write_son_metadata(status_path, dict.fromkeys(PID_KEYS))


WINDOWS_REFUSAL: Final[str] = ("native Windows has no OS sandbox: grant the unsafe_no_sandbox approval, pass "
                               "--unsafe-no-sandbox, or run under WSL2 for the full sandbox")


def windows_refusal(runs_dir: Path, stamp: str, cwd: Path, lane_id: str, unsafe: bool) -> tuple[str, str] | None:
    """On native Windows every son runs without an OS sandbox, so each needs --unsafe-no-sandbox or the person's
    `unsafe_no_sandbox` approval (keyed by the lane id or the run stamp). An allowed son is logged and warned about."""
    if not unsafe and not any(approvals.is_human_approved("unsafe_no_sandbox", key, cwd) for key in (lane_id, stamp)):
        return REASON_SANDBOX, WINDOWS_REFUSAL
    warning: str = f"lane {lane_id} starts without an OS sandbox on native Windows"
    append_ledger(runs_dir, stamp, {"lane": lane_id, "event": "unsafe-no-sandbox", "warning": warning, "platform": "windows"})
    print(f"warning: {warning}", file=sys.stderr)
    return None


def sandbox_refusal(runs_dir: Path, stamp: str, cwd: Path, lane_id: str, unsafe: bool) -> tuple[str, str] | None:
    """Native Windows: every son needs the flag or the approval. Elsewhere a second unattended son needs the sandbox on,
    or an explicit --unsafe-no-sandbox (which is logged)."""
    if portable.IS_WINDOWS:
        return windows_refusal(runs_dir, stamp, cwd, lane_id, unsafe)
    if sandbox_config(cwd)["enabled"]:
        return None
    others: list[str] = [str(d.get("lane")) for _p, d in read_status_files(runs_dir, stamp)
                         if d.get("lane") != lane_id and lane_alive(d)]
    if not others:
        return None
    if unsafe:
        append_ledger(runs_dir, stamp, {"lane": lane_id, "event": "unsafe-no-sandbox",
                                        "warning": f"son started without the sandbox beside {', '.join(others)}"})
        print(f"warning: lane {lane_id} starts without the sandbox beside running lanes ({', '.join(others)})",
              file=sys.stderr)
        return None
    return REASON_SANDBOX, "a second unattended son needs sandbox.enabled in .harness/config.yaml or --unsafe-no-sandbox"


def gc_pause(runs_dir: Path, stamp: str, cwd: Path) -> None:
    """`git config gc.auto 0` for the run; the previous local value is kept in run.json for gc_restore."""
    if "gc_auto_prior" in read_json_object(runs_dir / stamp / RUN_NAME):
        return
    code, out = run([*binary("DTS2_GIT_BIN", "git"), "config", "--local", "--get", "gc.auto"], cwd)
    update_run(runs_dir, stamp, {"gc_auto_prior": out.strip() if code == 0 else None, "gc_auto_paused": True})
    run([*binary("DTS2_GIT_BIN", "git"), "config", "--local", "gc.auto", "0"], cwd)


def gc_restore(runs_dir: Path, stamp: str, cwd: Path) -> dict[str, Any]:
    """Put gc.auto back to what it was before gc_pause (unset when it was unset). Safe to call twice. A son is refused."""
    if inside_son():
        return son_refusal("gc-restore")
    data = read_run(runs_dir, stamp)
    if not data.gc_auto_paused:
        return {"ok": True, "stamp": stamp, "restored": False}
    prior: Any = data.gc_auto_prior
    git: list[str] = binary("DTS2_GIT_BIN", "git")
    run([*git, "config", "--local", "gc.auto", str(prior)] if isinstance(prior, str) else
        [*git, "config", "--local", "--unset", "gc.auto"], cwd)
    update_run(runs_dir, stamp, {"gc_auto_paused": False})
    return {"ok": True, "stamp": stamp, "restored": True, "gc_auto": prior}


def start_son(manifest: dict[str, Any], lane_id: str, worktree: Path, runs_dir: Path, cwd: Path, resume: bool,
              unsafe: bool = False) -> dict[str, Any]:
    stamp: str = str(manifest["stamp"])
    fallback = read_run(runs_dir, stamp).sandbox_fallback
    if not portable.IS_WINDOWS and sandbox_config(cwd)["enabled"] and not fallback:
        try:
            write_scope(manifest, lane_id, cwd, worktree, runs_dir=runs_dir)
        except ValueError as exc:
            return {"ok": False, "lane": lane_id, "reason": REASON_SANDBOX, "detail": str(exc)}
    refusal: tuple[str, str] | None = (spawn_refusal(runs_dir, stamp, cwd, lane_id)
                                       or (None if fallback else sandbox_refusal(runs_dir, stamp, cwd, lane_id, unsafe)))
    if refusal is not None:
        park(runs_dir, stamp, lane_id, refusal[0], refusal[1])
        return {"ok": False, "lane": lane_id, "reason": refusal[0], "detail": refusal[1]}
    status_path: Path = runs_dir / stamp / lane_id / STATUS_NAME
    pick: dict[str, Any] = pick_agent(manifest, lane_id, cwd, runs_dir, resume)
    # A Claude session id cannot be resumed by another CLI, nor by Claude after another agent built part of the lane.
    handed_over: Any = read_json_object(status_path).get(AGENT_KEY) if resume else None
    resume_session: bool = resume and pick["agent"] == CLAUDE and handed_over in (None, "", CLAUDE)
    session: Any = read_json_object(status_path).get("session_id") if resume_session else None
    if resume_session and not (isinstance(session, str) and session):
        park(runs_dir, stamp, lane_id, REASON_ERROR, "no session_id in status.json to resume")
        return {"ok": False, "lane": lane_id, "reason": REASON_ERROR, "detail": "no session_id to resume"}
    send_back, send_back_error = latest_send_back(runs_dir.resolve() / stamp / lane_id) if resume else (None, None)
    if send_back_error is not None:
        return refuse_resume(runs_dir, stamp, lane_id, send_back_error)
    start_clock(runs_dir, stamp)
    gc_pause(runs_dir, stamp, cwd)
    prepare_lane(cwd, stamp, lane_id, runs_dir=runs_dir)
    bootstrap_for_son(cwd, worktree, stamp, lane_id, runs_dir)
    if resume:
        gc_leases(runs_dir, int(time.time()))  # a crashed run's expired lease must not block the resumed one
    share, no_share = reserve_share(runs_dir, stamp, cwd, manifest, lane_id)
    if no_share is not None:
        park(runs_dir, stamp, lane_id, REASON_BUDGET, no_share)
        return {"ok": False, "lane": lane_id, "reason": REASON_BUDGET, "detail": no_share}
    state: dict[str, Any] = spend_state(runs_dir, stamp, cwd)
    left_s: float = (state["caps"]["max_wall_minutes"] * SECONDS_PER_MINUTE
                     - (time.time() - float(state["budget"].get("started", time.time()))))
    emit = ledger_emitter(runs_dir, stamp, lane_id, defer_on_failure=True)
    lane_dir: Path = status_path.parent
    try:
        try:
            record_pick(runs_dir, stamp, lane_id, pick)
        except (OSError, LaneError) as exc:
            print(f"warning: lane {lane_id} agent pick was not recorded: {exc}", file=sys.stderr)
        if pick["agent"] != CLAUDE:
            return start_worker(manifest, lane_id, worktree, runs_dir, cwd, pick, resume, send_back, max(left_s, 1.0), emit)
        command: dict[str, Any] = son_command(manifest, lane_id, worktree, cwd, share, session, runs_dir=runs_dir,
                                              send_back=send_back)
        if send_back is not None:
            undelivered: str | None = record_send_back(command, send_back, runs_dir, stamp, lane_id, status_path)
            if undelivered is not None:
                return refuse_resume(runs_dir, stamp, lane_id, undelivered)
        merge_json(status_path, {"lane": lane_id, "worktree": str(worktree), "heartbeat": int(time.time())})
        phase: Any = read_json_object(status_path).get("status")
        # A resumed blocked lane (e.g. after a needs-install stop) restarts, so its son can report pr-open or done.
        if phase not in SETTLED_PHASES or (resume and phase == PHASE_BLOCKED):
            transition(runs_dir, stamp, lane_id, PHASE_STARTING)
        argv, env, watcher = prepare_son(command, lane_dir, status_path, cwd, resume_session, emit)
        agent: str | None = agent_of(env, argv)
        call: dict[str, Any] = invoke(argv, worktree, max(left_s, 1.0), f"son:{lane_id}", emit, root=cwd,
                                      halt_on_session=True, env=env, on_line=watcher.feed,
                                      on_start=lambda pid: start_record(status_path, lane_dir, pid))
        if watcher.stuck:
            call = {**call, "stuck": watcher.stuck}
            emit({"event": "stuck", "detail": watcher.stuck})
        parsed: dict[str, Any] | None = parse_result(call["stdout"])
        return finish_son(runs_dir, stamp, lane_id, worktree, call, parsed, cwd, agent)
    finally:
        release_share(runs_dir, stamp, lane_id)


HEARTBEAT_EVERY_S: Final[int] = 30
PR_OPEN_DETAIL: Final[str] = "built by {agent}; no son gates ran: the head's verifier must sign off before merge-go"


def block(runs_dir: Path, stamp: str, lane_id: str, reason: str, detail: str) -> None:
    """End a lane as blocked (its changes stay uncommitted in the worktree for the head to read) with the reason on record."""
    transition(runs_dir, stamp, lane_id, PHASE_BLOCKED, reason=reason, extra={"detail": detail, "parked_at": int(time.time())})
    record_head_event(runs_dir, stamp, lane_id, {"event": "park", "reason": reason, "detail": detail}, needs_son_status=True)


def worker_outcome(runs_dir: Path, stamp: str, lane_id: str, worktree: Path, agent: str, cwd: Path, call: dict[str, Any],
                   eligible: list[str], manifest: dict[str, Any], epoch: int,
                   start_head: str | None = None) -> tuple[str | None, str, bool]:
    """(reason, detail, blocked) a finished non-Claude builder leaves the lane in. Reason None with blocked False is committed and
    at pr-open; blocked True is a scope refusal already written. A usage limit drops the agent for the run (the cooldown is
    recorded by `roster.classify_dispatch`) and the respawn rotates past it. `epoch` is the lease epoch the builder launched under:
    when an amend has replaced the lease since, the build is obsolete and nothing is committed (the lane blocks `stale-epoch`)."""
    profile: dict[str, Any] | None = roster.agent_profile(agent, cwd / state_io.CONFIG_REL)
    verdict: dict[str, Any] = roster.classify_dispatch(agent, "builder", f"{call['stdout']}\n{call['stderr']}", int(call["code"]),
                                                       profile, eligible)
    detail: str = f"{agent}: exit {call['code']}, {call['retries']} retries"
    if verdict["dropForRun"]:
        reset: Any = verdict.get("resetAt")
        return REASON_PROVIDER, f"{agent} is unavailable ({verdict['reason']}" + (f", resets {reset}" if reset else "") + ")", False
    reason: str | None = exit_reason(call, None)
    if reason is not None:
        return reason, detail, False
    changed: list[str] | None = changed_paths(worktree, start_head)  # commits the builder made count too
    if changed is None:
        return REASON_ERROR, f"{agent} finished but `git status` failed in {worktree}", False
    if not changed:
        return REASON_NO_STATUS, f"{agent} exited cleanly but changed no files", False
    current: int = lease_epoch(read_lease(runs_dir / stamp / lane_id / LEASE_NAME))
    if current != epoch:
        uncommit(worktree, start_head)
        text = f"{agent} built under lease epoch {epoch} but the lane is now at epoch {current}; nothing was committed"
        block(runs_dir, stamp, lane_id, REASON_STALE, text)
        return REASON_STALE, text, True
    problem: str | None = scope_problem(find_lane(manifest, lane_id), changed)
    if problem is not None:
        uncommit(worktree, start_head)
        text: str = f"{agent} changed files the lane does not own ({problem}); nothing was committed"
        block(runs_dir, stamp, lane_id, REASON_SCOPE, text)
        return REASON_SCOPE, text, True
    failed: str | None = commit_lane(worktree, lane_id)
    if failed is not None:
        return REASON_ERROR, failed, False
    moved: dict[str, Any] = transition(runs_dir, stamp, lane_id, PHASE_PR_OPEN, extra={"detail": PR_OPEN_DETAIL.format(agent=agent)},
                                       epoch=epoch)
    if moved.get("stale"):  # an amend landed between the check and the commit: the lane keeps the new epoch, not this build
        text = f"{agent}'s build was superseded by an amend at commit time: {moved['detail']}"
        block(runs_dir, stamp, lane_id, REASON_STALE, text)
        return REASON_STALE, text, True
    return None, PR_OPEN_DETAIL.format(agent=agent), False


def start_worker(manifest: dict[str, Any], lane_id: str, worktree: Path, runs_dir: Path, cwd: Path, pick: dict[str, Any],
                 resume: bool, send_back: Path | None, left_s: float, emit: Any) -> dict[str, Any]:
    """Build one lane with a non-Claude roster agent (the `/dt:run` builder seat): the launch comes from
    `roster.resolve_command` (the provider's own sandbox flags, a scrubbed env), the process from `invoke`. The head commits the
    work itself after the ownership check; no son gates ran, so the lane ends at pr-open and the head's verifier signs off."""
    stamp: str = str(manifest["stamp"])
    agent: str = str(pick["agent"])
    status_path: Path = runs_dir / stamp / lane_id / STATUS_NAME
    lane_dir: Path = status_path.parent
    merge_json(status_path, {"lane": lane_id, "worktree": str(worktree), "heartbeat": int(time.time())})
    phase: Any = read_json_object(status_path).get("status")
    if phase not in SETTLED_PHASES or (resume and phase == PHASE_BLOCKED):
        transition(runs_dir, stamp, lane_id, PHASE_STARTING)
    try:
        plan: dict[str, Any] = launch_plan(manifest, lane_id, agent, str(pick["budgets"].get(agent, "")), worktree, cwd,
                                           runs_dir.resolve(), send_back)
    except (roster.RosterError, delegate.DelegationError, OSError) as exc:
        return refuse_worker(runs_dir, stamp, lane_id, f"{agent} cannot take the builder seat: {exc}")
    if reap_old_group(lane_dir):
        emit({"event": "reaped", "detail": "stopped a process group left by the previous builder"})
    clear_exit(lane_dir)
    start_head: str | None = head_commit(worktree)
    if start_head is None:
        return refuse_worker(runs_dir, stamp, lane_id, f"could not read the lane's HEAD in {worktree} before {agent} ran")
    merge_json(status_path, {"worker_tier": plan["tier"], "worker_effort": plan["effort"], "worker_model": plan["model"]})
    beat_at: list[float] = [0.0]

    def beat(_line: str) -> bool:
        if time.time() - beat_at[0] >= HEARTBEAT_EVERY_S:
            beat_at[0] = time.time()
            write_son_metadata(status_path, {"heartbeat": int(time.time())})
        return False

    call: dict[str, Any] = invoke(plan["argv"], worktree, left_s, f"son:{lane_id}", emit, root=cwd, env=plan["env"],
                                  stdin_text=plan["stdin_text"], on_line=beat,
                                  on_start=lambda pid: start_record(status_path, lane_dir, pid))
    cost: float | None = worker_cost(runs_dir, stamp, lane_id, agent, call)
    if cost is not None:
        note_spend(cwd, agent, cost, f"{stamp}/{lane_id}")
    write_son_metadata(status_path, {"lane": lane_id, "worktree": str(worktree), "heartbeat": int(time.time()), **dict.fromkeys(PID_KEYS)})
    reason, detail, blocked = worker_outcome(runs_dir, stamp, lane_id, worktree, agent, cwd, call, list(pick["eligible"]), manifest, int(plan["epoch"]),
                                           start_head)
    write_exit(lane_dir, call, None, reason)
    try:
        son_process_path(lane_dir).unlink(missing_ok=True)
    except OSError as exc:
        print(f"warning: could not remove the builder's process record: {exc}", file=sys.stderr)
    if reason is not None and not blocked:
        park(runs_dir, stamp, lane_id, reason, detail)
    record_head_event(runs_dir, stamp, lane_id, {"event": "son-exit", "agent": agent, "code": call["code"], "reason": reason,
                                               "cost_usd": cost, "charged_usd": cost, "cost_known": cost is not None,
                                               "retries": call["retries"]}, needs_son_status=True)
    flush_head_events(runs_dir, stamp)
    return {"ok": reason is None, "lane": lane_id, "reason": reason, "exit": call["code"], "agent": agent, "session_id": None,
            "cost_usd": cost, "charged_usd": cost, "cost_known": cost is not None, "fallback_model": None,
            "retries": call["retries"], "detail": detail}


def worker_cost(runs_dir: Path, stamp: str, lane_id: str, agent: str, call: dict[str, Any]) -> float | None:
    """Charge every cost a non-Claude builder printed, across all its attempts (a retried overload keeps the earlier
    attempt's spend), to the run budget; each attempt is its own session, never a cumulative one. With no printed cost the
    call is one unreported round. Returns the total charged, or None when nothing printed a cost."""
    entries: list[dict[str, Any]] = call.get("results") or [{"stdout": call.get("stdout", "")}]
    costs: list[float] = [c for c in (roster.cost_of(str(e.get("stdout", ""))) for e in entries) if c is not None]
    if not costs:
        record_unreported(runs_dir, stamp, lane_id)
        return None
    tag: int = time.time_ns()
    charged, _known = record_attempts(runs_dir, stamp, lane_id,
                                      [{"cost_usd": c, "session_id": f"worker:{agent}:{tag}:{n}"} for n, c in enumerate(costs)])
    return charged


def refuse_worker(runs_dir: Path, stamp: str, lane_id: str, detail: str) -> dict[str, Any]:
    """A non-Claude builder that cannot be launched parks the lane; the respawn picks another agent."""
    park(runs_dir, stamp, lane_id, REASON_ERROR, detail)
    return {"ok": False, "lane": lane_id, "reason": REASON_ERROR, "detail": detail}


def refuse_resume(runs_dir: Path, stamp: str, lane_id: str, detail: str) -> dict[str, Any]:
    """A resume that cannot deliver the head's send-back parks the lane instead of launching a son that repeats its failure."""
    park(runs_dir, stamp, lane_id, REASON_ERROR, detail)
    return {"ok": False, "lane": lane_id, "reason": REASON_ERROR, "detail": detail}


def record_send_back(command: dict[str, Any], send_back: Path, runs_dir: Path, stamp: str, lane_id: str,
                     status_path: Path) -> str | None:
    """None once the send-back path is in the son's `-p` prompt (recorded in status.json and the ledger); else the failure."""
    argv: list[str] = command["argv"]
    index: int | None = option_index(argv, "-p")
    prompt: Any = argv[index + 1] if index is not None and index + 1 < len(argv) else None
    if not (isinstance(prompt, str) and send_back.as_posix() in prompt):
        return f"send-back {send_back.as_posix()} is not in the resumed son's prompt"
    number: int = send_back_number(send_back)
    merge_json(status_path, {"send_back_delivered": number})
    append_ledger(runs_dir, stamp, {"lane": lane_id, "event": "send-back-delivered", "n": number, "path": str(send_back)})
    return None


def bootstrap_for_son(cwd: Path, worktree: Path, stamp: str, lane_id: str, runs_dir: Path) -> None:
    """The head installs the lane's dependencies (idempotent per lockfile state) before the son starts, so its checks do
    not fail on a missing `node_modules`. A failed install never stops the lane: it is ledgered and warned about."""
    from head_publish import bootstrap_lane  # lazy: head_publish is a head-only script that imports much of the runtime
    try:
        result: dict[str, Any] = bootstrap_lane(cwd, worktree, stamp, lane_id, runs_dir=runs_dir)
    except (OSError, ValueError) as exc:
        result = {"ok": False, "reason": f"bootstrap raised {type(exc).__name__}: {exc}"}
    if not result.get("ok"):
        reason: str = str(result.get("reason") or "bootstrap failed")
        append_ledger(runs_dir, stamp, {"lane": lane_id, "event": "bootstrap-failed", "reason": reason})
        print(f"warning: lane {lane_id} bootstrap failed, starting the son anyway: {reason}", file=sys.stderr)


def write_son_metadata(status_path: Path, changes: dict[str, Any]) -> None:
    """A failed metadata refresh must preserve the phase and let the supervisor finish."""
    try:
        merge_json(status_path, changes)
    except (OSError, LaneError) as exc:
        print(f"warning: son status metadata was not recorded: {exc}", file=sys.stderr)


def start_record(status_path: Path, lane_dir: Path, pid: int) -> None:
    try:
        start_id = portable.process_start_id(pid)
        atomic_write(son_process_path(lane_dir), json.dumps({"pid": pid, "start_id": start_id}) + "\n")
    except OSError as exc:
        print(f"warning: could not record the son's process identity: {exc}", file=sys.stderr)
    write_son_metadata(status_path, {"son_pid": pid, "spawn_pid": os.getpid()})
    record_son_start(lane_dir, pid)


def recorded_argv_model(lane_dir: Path) -> str | None:
    """The `--model` in the lane's son.json argv: what a lane made before `start_model` existed actually ran on."""
    argv: Any = read_record(lane_dir / SON_FILE).get("argv")
    if not isinstance(argv, list):
        return None
    index: int | None = option_index(argv, "--model")
    value: Any = argv[index + 1] if index is not None and index + 1 < len(argv) else None
    return value if isinstance(value, str) and value else None


def session_model(status_path: Path, cwd: Path, resume: bool) -> str:
    """S4: one model per session. A resume reuses the model the lane started on (`start_model` in status.json, else the
    `--model` of its son.json argv, for a lane made before `start_model` existed); a fresh start reads the `son_model`
    setting and records it."""
    recorded: Any = read_json_object(status_path).get(START_MODEL_KEY)
    if resume and isinstance(recorded, str) and recorded:
        return recorded
    model: str = (recorded_argv_model(status_path.parent) if resume else None) or son_model(cwd)
    merge_json(status_path, {START_MODEL_KEY: model})
    return model


def prepare_son(command: dict[str, Any], lane_dir: Path, status_path: Path, cwd: Path, resume: bool,
                emit: Any) -> tuple[list[str], dict[str, str], SonWatcher]:
    """G-52 / G-56: stop what is left of the lane's previous son, forget its exit.json, then build the launch: the son's
    model from the `son_model` setting, a pre-assigned session id (saved at once, so a crash can still be resumed),
    stream-json output, and the env that lets the CLI finish an interrupted turn on resume."""
    if reap_old_group(lane_dir):
        emit({"event": "reaped", "detail": "stopped a process group left by the previous son"})
    clear_exit(lane_dir)
    model: str = session_model(status_path, cwd, resume)
    argv: list[str] = wrap_son(set_option(command["argv"], "--model", model), lane_dir)
    session: str | None = son_session(lane_dir)
    if not resume and isinstance(session, str):
        merge_json(status_path, {"session_id": session})
    beat = lambda: write_son_metadata(status_path, {"heartbeat": int(time.time())})  # noqa: E731 - one short closure, used once
    return argv, {**command["env"], RESUME_ENV: "1"}, SonWatcher(beat)


def note_spend(cwd: Path | None, agent: str | None, usd: float | None, run_id: str) -> None:
    """Add the run's cost to the spend ledger when it ran as a named agent (`DTS2_AGENT`); roster probe then marks the agent
    exhausted once it reaches its daily cap."""
    if agent and cwd is not None:
        record_spend(agent, usd, run_id, cwd)


def finish_son(runs_dir: Path, stamp: str, lane_id: str, worktree: Path, call: dict[str, Any], parsed: dict[str, Any] | None,
               cwd: Path | None = None, agent: str | None = None) -> dict[str, Any]:
    status_path: Path = runs_dir / stamp / lane_id / STATUS_NAME
    recorded: Any = read_json_object(status_path).get(START_MODEL_KEY)
    primary: str = recorded if isinstance(recorded, str) and recorded else (son_model(cwd) if cwd is not None else SON_MODEL)
    session: str | None = (parsed or {}).get("session_id")
    charged, all_known = record_attempts(runs_dir, stamp, lane_id, attempt_usages(call), release=lane_id)
    note_spend(cwd, agent, charged, f"{stamp}/{lane_id}")
    fallback: str | None = fallback_used(parsed, primary)
    changes: dict[str, Any] = {"lane": lane_id, "worktree": str(worktree), "heartbeat": int(time.time()),
                               **dict.fromkeys(PID_KEYS)}
    if session:
        changes["session_id"] = session
    if fallback:
        changes["fallback_model"] = fallback
    write_son_metadata(status_path, changes)
    reason: str | None = exit_reason(call, parsed)
    phase: str = str(read_json_object(status_path).get("status", ""))
    if reason is None and phase not in TERMINAL_PHASES | {PHASE_PR_OPEN}:
        reason = REASON_NO_STATUS
    detail: str = f"exit {call['code']}, {call['retries']} retries" + (f", stuck: {call['stuck']}" if call.get("stuck") else "")
    write_exit(status_path.parent, call, parsed, reason)
    try:
        son_process_path(status_path.parent).unlink(missing_ok=True)
    except OSError as exc:
        print(f"warning: could not remove the son's process record: {exc}", file=sys.stderr)
    flush_son_transitions(runs_dir, stamp, lane_id)
    if reason is not None:
        park(runs_dir, stamp, lane_id, reason, detail, session)
    if fallback:
        record_head_event(runs_dir, stamp, lane_id, {"event": "fallback", "model": fallback, "primary": primary},
                          needs_son_status=True)
    record_head_event(runs_dir, stamp, lane_id, {"event": "son-exit", "code": call["code"], "reason": reason,
                                               "cost_usd": (parsed or {}).get("cost_usd"), "charged_usd": charged,
                                               "cost_known": all_known, "retries": call["retries"]},
                      needs_son_status=True)
    flush_head_events(runs_dir, stamp)
    return {"ok": reason is None, "lane": lane_id, "reason": reason, "exit": call["code"],
            "session_id": session, "cost_usd": (parsed or {}).get("cost_usd"), "charged_usd": charged,
            "cost_known": all_known, "fallback_model": fallback, "retries": call["retries"]}


def read_prompt(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LaneError(f"unreadable prompt file {path}: {exc}") from exc


def default_cost_source(argv: list[str]) -> str:
    """`claude` when the command is the Claude CLI (a binary named claude, or DTS2_CLAUDE_BIN), else `none`."""
    claude: list[str] = binary("DTS2_CLAUDE_BIN", "claude")
    named: bool = bool(argv) and os.path.basename(argv[0]) == "claude"
    return COST_CLAUDE if named or (bool(argv) and argv[:len(claude)] == claude) else COST_NONE


def model_call(runs_dir: Path, stamp: str, cwd: Path, label: str, argv: list[str], timeout_s: int,
               out: Path | None, prompt_file: Path | None = None, cost_source: str | None = None) -> dict[str, Any]:
    """Any non-son model call (a panel voter, a council seat) behind the same slot limit, backoff and ledger. With
    cost-source `none` (a CLI that never prints a cost) the call is counted as unreported, not as unknown spend."""
    if not argv:
        raise LaneError("call needs a command after --")
    if SON_ENV_CHANGE.search(" ".join(argv)):
        return {"ok": False, "label": label, "detail": "call may not set or unset DTS2_SON*: a wrapped command keeps the caller's role"}
    why: str | None = budget_refusal(spend_state(runs_dir, stamp, cwd), None, int(time.time()))
    if why:
        append_ledger(runs_dir, stamp, {"lane": label, "event": "refused", "reason": why})
        return {"ok": False, "label": label, "reason": REASON_BUDGET, "detail": why}
    prompt: str | None = read_prompt(prompt_file)
    source: str = cost_source or default_cost_source(argv)
    env: dict[str, str] = provider_env(dict(os.environ), claude=source == COST_CLAUDE)  # no GH_TOKEN, cloud keys or Anthropic key for a third-party CLI
    call: dict[str, Any] = invoke(argv, cwd, timeout_s, label, ledger_emitter(runs_dir, stamp, label), stdin_text=prompt, env=env)
    parsed: dict[str, Any] | None = parse_result(call["stdout"])
    if source == COST_NONE:
        record_unreported(runs_dir, stamp, f"call:{label}")
        charged, all_known = None, False
    else:
        charged, all_known = record_attempts(runs_dir, stamp, f"call:{label}", attempt_usages(call))
        note_spend(cwd, agent_of(env, argv), charged, f"{stamp}/{label}")
    if out is not None:
        atomic_write(out, call["stdout"])
    return {"ok": call["code"] == 0 and not (parsed or {}).get("is_error"), "label": label, "code": call["code"],
            "timed_out": call["timed_out"], "retries": call["retries"], "charged_usd": charged,
            "cost_known": all_known, "stdout": None if out is not None else call["stdout"],
            "out": str(out) if out is not None else None, "stderr": call["stderr"][-2000:]}


def loop(runs_dir: Path, stamp: str, cwd: Path) -> dict[str, Any]:
    """Count one more fullauto round. Past max_fullauto_loops the run parks as incomplete with the ledger written."""
    start_clock(runs_dir, stamp)
    path: Path = runs_dir / stamp / BUDGET_NAME
    cap: int = read_budget(cwd)["max_fullauto_loops"]
    merged: dict[str, Any] = merge_json(path, {"loops": int(read_json_object(path).get("loops", 0)) + 1})
    count: int = int(merged["loops"])
    if count > cap:
        append_ledger(runs_dir, stamp, {"lane": "-", "event": "park", "reason": REASON_LOOPS,
                                        "detail": f"max_fullauto_loops {cap} reached"})
        return {"ok": False, "stamp": stamp, "loops": count, "max": cap, "stop": True, "status": PHASE_INCOMPLETE,
                "reason": REASON_LOOPS}
    return {"ok": True, "stamp": stamp, "loops": count, "max": cap, "stop": False}
