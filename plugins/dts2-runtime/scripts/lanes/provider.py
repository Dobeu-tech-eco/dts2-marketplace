"""Lane agent choice: which roster provider builds a lane. `pick_agent` reads the project roster the way `/dt:run` picks
builders (`roster.resolve` for the build task class, `roster.probe` for cooldowns, exhausted budgets, missing installs and
keys) and rotates the lanes of one batch over the eligible agents in roster order. Claude is the fallback, so a project
without a roster, an unreadable roster or `rotate_providers: false` spawns exactly as before."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Final

import delegate
import failover
import roster
import state_io
from model_call import read_block

from .common import STATUS_NAME
from .records import append_ledger, merge_json, read_json_object
from .worker import tier_denial

CLAUDE: Final[str] = "claude"
BLOCK_DPP: Final[str] = "dpp"
ROTATE_KEY: Final[str] = "rotate_providers"
AGENT_KEY: Final[str] = "agent"  # status.json: the agent that built (or is building) the lane, and a lane's own pin in the manifest
SOURCE_KEY: Final[str] = "agent_source"
SOURCE_PINNED: Final[str] = "pinned"
SOURCE_RESUMED: Final[str] = "resumed"
SOURCE_ROTATION: Final[str] = "rotation"
SOURCE_FALLBACK: Final[str] = "fallback"
BUILDER: Final[str] = "builder"
BUILD_CLASS: Final[str] = "build"
PICK_EVENT: Final[str] = "agent-pick"
HEAD_AGENTS_NAME: Final[str] = "lane-agents.json"  # <stamp>/: lane id -> the head's pick; outside every son's write scope (a son may write only its own lane dir)
REASON_UNTRUSTED: Final[str] = "resume-agent-untrusted"
READ_ERRORS: Final[tuple[type[Exception], ...]] = (OSError, ValueError, KeyError, TypeError, roster.RosterError, delegate.DelegationError,
                                                   subprocess.SubprocessError)


def rotation_enabled(cwd: Path) -> bool:
    """False only when `.harness/config.yaml` says `dpp:` / `rotate_providers: false`."""
    return read_block(cwd, BLOCK_DPP).get(ROTATE_KEY, "true").strip().lower() != "false"


def result_of(agent: str, source: str, skipped: list[dict[str, str]], eligible: list[str],
              budgets: dict[str, str] | None = None) -> dict[str, Any]:
    return {"agent": agent, "source": source, "skipped": skipped, "eligible": eligible, "budgets": budgets or {}}


def lane_agents(cwd: Path) -> tuple[list[str], list[dict[str, str]], dict[str, str]]:
    """(eligible agents in roster order, skipped as {name, reason}, budget by agent). Eligible: the roster enables the agent for
    the build task class, it holds the builder role, it runs live (a handoff or IDE agent cannot be launched), it needs no API
    key (a lane never puts a key in an argv), it edits files (a proposal-only builder returns text the lane cannot apply) and the probe finds it usable (installed, logged in, not cooling, not exhausted)."""
    config: Path = cwd / state_io.CONFIG_REL
    entries: list[dict[str, Any]] = roster.read_roster(config)
    profiles: dict[str, dict[str, Any]] = roster.load_profiles(cwd)
    resolved: dict[str, Any] = roster.resolve(entries, profiles, task_class=BUILD_CLASS)
    skipped: list[dict[str, str]] = [dict(item) for item in resolved.get("skipped", [])]
    probed: dict[str, Any] = roster.probe(entries, profiles, roster.read_budget(config), cwd)
    why_dropped: dict[str, str] = {str(d["name"]): str(d["reason"]) for d in probed["dropped"]}
    eligible: list[str] = []
    for entry in entries:
        name: str = entry["name"]
        if name not in resolved["enabled"]:
            continue
        profile: dict[str, Any] = roster.profile_of(entry, profiles)
        reason: str | None = None
        if name not in resolved["assignments"].get(BUILDER, []):
            reason = "no builder role"
        elif name not in resolved["live"]:
            reason = "handoff agent: the supervisor cannot launch it"
        elif profile.get("keyRequired") is True:
            reason = "API-key agent: a lane never launches a keyed provider"
        elif profile.get("builderOutput") == "proposal":
            reason = "proposal-only builder: a lane needs a builder that edits files"
        elif name not in probed["usable"]:
            reason = why_dropped.get(name, "not usable")
        if reason is None:
            eligible.append(name)
        else:
            skipped.append({"name": name, "reason": reason})
    budgets: dict[str, str] = {n: str(a.get("budget") or "") for n, a in probed["agents"].items()}
    return eligible, skipped, budgets


def head_agent(runs_dir: Path, stamp: str, lane_id: str) -> str | None:
    """The agent the head recorded for the lane. It sits beside the lane dirs, not in one, so a son's write scope never covers it."""
    value: Any = read_json_object(runs_dir / stamp / HEAD_AGENTS_NAME).get(lane_id)
    return value if isinstance(value, str) and value else None


def lane_index(manifest: dict[str, Any], lane_id: str) -> int:
    ids: list[str] = [str(lane.get("id")) for lane in manifest.get("lanes", [])]
    return ids.index(lane_id) if lane_id in ids else 0


def reason_for(name: str, skipped: list[dict[str, str]]) -> str:
    return next((s["reason"] for s in skipped if s["name"] == name), "not in the roster or not usable")


def drop_tier_denied(manifest: dict[str, Any], lane_id: str, cwd: Path, eligible: list[str], skipped: list[dict[str, str]],
                     budgets: dict[str, str]) -> tuple[list[str], list[dict[str, str]]]:
    """Move every non-Claude agent whose rules (`max_tier`) refuse this lane's build tier from `eligible` into `skipped`."""
    kept: list[str] = []
    for name in eligible:
        reason: str | None = None if name == CLAUDE else tier_denial(manifest, lane_id, name, budgets.get(name, ""), cwd)
        if reason is None:
            kept.append(name)
        else:
            skipped = [*skipped, {"name": name, "reason": reason}]
    return kept, skipped


def pick_agent(manifest: dict[str, Any], lane_id: str, cwd: Path, runs_dir: Path, resume: bool = False) -> dict[str, Any]:
    """The agent that builds `lane_id`: {agent, source, skipped, eligible, budgets}. Order of preference: the lane's own
    `agent:` pin, on a resume the agent the head recorded (status.json is only trusted when it agrees: a son can write it), then rotation (the lane's index in the manifest modulo the
    number of eligible agents starts the order, `failover.rotation` gives the rest). Claude when nothing else is eligible."""
    if not rotation_enabled(cwd):
        return result_of(CLAUDE, SOURCE_FALLBACK, [], [])
    try:
        names: list[str] = [str(e["name"]) for e in roster.read_roster(cwd / state_io.CONFIG_REL)]
        if names == [CLAUDE]:
            return result_of(CLAUDE, SOURCE_FALLBACK, [], [CLAUDE])
        eligible, skipped, budgets = lane_agents(cwd)
        eligible, skipped = drop_tier_denied(manifest, lane_id, cwd, eligible, skipped, budgets)
    except READ_ERRORS as exc:
        return result_of(CLAUDE, SOURCE_FALLBACK, [{"name": "roster", "reason": f"{type(exc).__name__}: {exc}"}], [])
    if not eligible:
        return result_of(CLAUDE, SOURCE_FALLBACK, skipped, [], budgets)
    lane: dict[str, Any] = next((x for x in manifest.get("lanes", []) if x.get("id") == lane_id), {})
    pin: Any = lane.get(AGENT_KEY)
    if isinstance(pin, str) and pin:
        if pin in eligible:
            return result_of(pin, SOURCE_PINNED, skipped, eligible, budgets)
        skipped = [*skipped, {"name": pin, "reason": f"pinned by the lane but {reason_for(pin, skipped)}"}]
    if resume:
        stamp: str = str(manifest["stamp"])
        recorded: Any = read_json_object(runs_dir / stamp / lane_id / STATUS_NAME).get(AGENT_KEY)
        if isinstance(recorded, str) and recorded:
            if head_agent(runs_dir, stamp, lane_id) != recorded:
                skipped = [*skipped, {"name": recorded, "reason": f"{REASON_UNTRUSTED}: status.json names it but the head's record does not"}]
            elif recorded in eligible:
                return result_of(recorded, SOURCE_RESUMED, skipped, eligible, budgets)
            else:
                skipped = [*skipped, {"name": recorded, "reason": f"recorded for the resume but {reason_for(recorded, skipped)}"}]
    start: str = eligible[lane_index(manifest, lane_id) % len(eligible)]
    order: list[str] = [start, *failover.rotation(eligible, start)]
    return result_of(order[0], SOURCE_ROTATION, skipped, eligible, budgets)


def quiet(pick: dict[str, Any]) -> bool:
    """A pick that changes nothing for the person: Claude, nothing skipped, no other agent to choose from."""
    return pick["agent"] == CLAUDE and not pick["skipped"] and len(pick["eligible"]) <= 1


def record_pick(runs_dir: Path, stamp: str, lane_id: str, pick: dict[str, Any]) -> None:
    """Write the pick into the head's record (`lane-agents.json`, what a resume trusts), the lane's status.json (display only)
    and the run ledger (`agent-pick`). A quiet pick writes the status only when it replaces a different recorded agent (a
    stale non-Claude run), touches the head's record only when it holds a different agent, and never writes the ledger."""
    status_path: Path = runs_dir / stamp / lane_id / STATUS_NAME
    head_path: Path = runs_dir / stamp / HEAD_AGENTS_NAME
    if quiet(pick):
        recorded: Any = read_json_object(status_path).get(AGENT_KEY)
        if isinstance(recorded, str) and recorded and recorded != pick["agent"]:
            merge_json(status_path, {AGENT_KEY: pick["agent"], SOURCE_KEY: pick["source"]})
        if head_agent(runs_dir, stamp, lane_id) not in (None, pick["agent"]):
            merge_json(head_path, {lane_id: pick["agent"]})
        return
    merge_json(head_path, {lane_id: pick["agent"]})
    merge_json(status_path, {AGENT_KEY: pick["agent"], SOURCE_KEY: pick["source"]})
    append_ledger(runs_dir, stamp, {"lane": lane_id, "event": PICK_EVENT, "agent": pick["agent"], "source": pick["source"],
                                    "skipped": pick["skipped"]})
