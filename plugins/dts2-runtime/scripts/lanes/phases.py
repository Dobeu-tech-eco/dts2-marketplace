"""G-13: the one writer of a lane's phase. `transition` is the only code that changes `status` in status.json; it checks the
move against the LEGAL table, stamps the heartbeat, renews the lane's lease and records a ledger event. The head's own
changes (starting a son, parking one, marking one stalled or orphaned) and a son's report (pr-open, done, blocked,
incomplete) all go through it; a son may only use the phases it reports, never the head's."""
from __future__ import annotations

import re
import sys
import time
from uuid import uuid4
from pathlib import Path
from typing import Any, Final

from state_ids import REJECTED_WORDS
from state_io import StateError

from .common import (
    HEARTBEAT_PHASES, LEASE_NAME, LaneError, PHASE_ALIASES, PHASE_BLOCKED, PHASE_DONE, PHASE_INCOMPLETE, PHASE_ORPHANED,
    PHASE_PR_OPEN, PHASE_STARTING, STATUS_NAME, STATUS_VERSION,
)
from .leases import lease_epoch, read_lease, renew_lease, stale_epoch
from .merge import inside_son
from .records import (
    HEAD_TRANSITIONS, SON_TRANSITIONS as SON_TRANSITIONS, append_ledger, flush_head_events, lane_lock, non_head_role,
    pending_transitions, read_json_object, read_ledger_rows, son_transition_ids, stage_head_event, state_for,
    transition_ids, valid_son_transition,
)

ACTOR_HEAD: Final[str] = "head"
ACTOR_SON: Final[str] = "son"
ALL_PHASES: Final[tuple[str, ...]] = (PHASE_STARTING, PHASE_PR_OPEN, PHASE_DONE, PHASE_BLOCKED, PHASE_INCOMPLETE, PHASE_ORPHANED)
# The head's moves a son must never make: it starts a son, and a stalled lane is the head's to call orphaned.
HEAD_ONLY: Final[frozenset[str]] = frozenset({PHASE_STARTING, PHASE_ORPHANED})
# from-phase -> phases it may move to (staying put is always allowed: that is a heartbeat). None is "no status.json yet".
LEGAL: Final[dict[str | None, frozenset[str]]] = {
    None: frozenset({PHASE_STARTING, PHASE_PR_OPEN, PHASE_DONE, PHASE_BLOCKED, PHASE_INCOMPLETE}),
    PHASE_STARTING: frozenset({PHASE_PR_OPEN, PHASE_DONE, PHASE_BLOCKED, PHASE_INCOMPLETE, PHASE_ORPHANED}),
    PHASE_PR_OPEN: frozenset({PHASE_STARTING, PHASE_DONE, PHASE_BLOCKED, PHASE_INCOMPLETE}),
    PHASE_BLOCKED: frozenset({PHASE_STARTING, PHASE_DONE, PHASE_INCOMPLETE}),
    PHASE_INCOMPLETE: frozenset({PHASE_STARTING, PHASE_DONE, PHASE_BLOCKED, PHASE_ORPHANED}),
    PHASE_ORPHANED: frozenset({PHASE_STARTING, PHASE_DONE, PHASE_INCOMPLETE}),
    PHASE_DONE: frozenset(),
}
SEGMENT: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# A move to `starting` is a fresh attempt: what the last one recorded about why it stopped is cleared.
FRESH_START: Final[tuple[str, ...]] = ("reason", "detail", "parked_at", "stalled_at")


def lane_path(runs_dir: Path, stamp: str, lane_id: str) -> Path:
    """The lane's status.json. Stamp and lane id must each be one plain path segment (no `..`, no `None` from a missing
    value), so nothing resolves outside the run."""
    for kind, value in (("stamp", stamp), ("lane id", lane_id)):
        if SEGMENT.fullmatch(str(value)) is None or str(value).lower() in REJECTED_WORDS:
            raise LaneError(f"not a valid {kind}: {value!r}")
    return runs_dir / stamp / lane_id / STATUS_NAME


def fenced(path: Path, lane_id: str, epoch: int | None) -> dict[str, Any] | None:
    """G-43: a write that carries a lane epoch older than the lease's is ignored (a refusal marked `stale`), never applied.
    No epoch given means the writer holds whatever is stored."""
    stored: int = lease_epoch(read_lease(path.parent / LEASE_NAME))
    if epoch is None or not stale_epoch(epoch, stored):
        return None
    return {"ok": False, "stale": True, "lane": lane_id,
            "detail": f"stale epoch {epoch} is older than the lane's epoch {stored}; the write was ignored"}


def stamped_fields(path: Path, epoch: int | None) -> dict[str, Any]:
    """The schema version and the lane epoch every status.json write carries."""
    stored: int = lease_epoch(read_lease(path.parent / LEASE_NAME))
    return {"v": STATUS_VERSION, "epoch": stored if epoch is None else epoch}


def refusal(lane_id: str, current: str | None, to: str, detail: str) -> dict[str, Any]:
    return {"ok": False, "lane": lane_id, "from": current, "to": to, "detail": detail}


def blocked_move(lane_id: str, current: str | None, to: str, actor: str) -> dict[str, Any] | None:
    """Why this move is not allowed, as a refusal, or None when it is."""
    if actor == ACTOR_SON and to in HEAD_ONLY:
        return refusal(lane_id, current, to, f"{to} is the head's move; a son reports {', '.join(HEARTBEAT_PHASES)}")
    if current == to or (current is not None and current not in LEGAL):
        return None  # a heartbeat, or a phase written before the table existed: let the lane move on
    if to in LEGAL[current]:
        return None
    legal: str = ", ".join(sorted(LEGAL[current])) or "nothing (it is final)"
    return refusal(lane_id, current, to, f"illegal move {current} -> {to}; from {current} a lane may go to {legal}")


def status_for_write(path: Path) -> dict[str, Any]:
    """An unreadable status cannot be treated as a new lane during a write."""
    try:
        return state_for(path).read_record(path.name, strict=True) or {}
    except StateError as exc:
        raise LaneError(f"cannot read status for {path.parent.name}: {exc}") from exc


def flush_transitions_locked(runs_dir: Path, stamp: str, path: Path, data: dict[str, Any]) -> None:
    """Copy lane-scoped son reports into the head ledger under the lane status lock."""
    moves = pending_transitions(data)
    if not moves:
        return
    lane_id: str = path.parent.name
    seen: set[str] = {row["transition_id"] for row in read_ledger_rows(runs_dir, stamp, strict=True)
                      if row.get("lane") == lane_id and row.get("event") == "transition"
                      and row.get("actor") == ACTOR_SON and isinstance(row.get("transition_id"), str)}
    for move in moves:
        if not valid_son_transition(move) or move["transition_id"] in seen:
            continue
        fields = {key: move.get(key) for key in ("transition_id", "from", "to", "t", "reason")}
        append_ledger(runs_dir, stamp, {"lane": lane_id, "event": "transition", "actor": ACTOR_SON, **fields})
        seen.add(move["transition_id"])
    # Leave status.json untouched. The supervisor uses its mtime to detect stalled sons.


def flush_son_transitions(runs_dir: Path, stamp: str, lane_id: str) -> None:
    """The head drains committed reports without granting sons access to the shared ledger."""
    if non_head_role():
        return
    path: Path = lane_path(runs_dir, stamp, lane_id)
    try:
        if not pending_transitions(read_json_object(path)):
            return
        with lane_lock(path) as held:
            if not held:
                raise LaneError(f"lock busy for {path}")
            flush_transitions_locked(runs_dir, stamp, path, read_json_object(path))
    except (OSError, LaneError, StateError) as exc:
        print(f"warning: lane {lane_id} still has unrecorded transitions: {exc}", file=sys.stderr)


def transition(runs_dir: Path, stamp: str, lane_id: str, to: str, *, reason: str | None = None,
               blocked_by: list[str] | None = None, turn: int | None = None, extra: dict[str, Any] | None = None,
               actor: str | None = None, now: int | None = None, epoch: int | None = None) -> dict[str, Any]:
    """Move the lane to phase `to` if the LEGAL table allows it, stamping the heartbeat in the same write. The refusal
    (ok false) names the legal moves. `extra` carries the fields that go with the move (a park's detail, a stall's snapshot)."""
    if to not in ALL_PHASES:
        raise LaneError(f"--to must be one of {', '.join(ALL_PHASES)}")
    path: Path = lane_path(runs_dir, stamp, lane_id)
    who: str = actor or (ACTOR_SON if inside_son() else ACTOR_HEAD)
    stamped_at: int = int(time.time()) if now is None else now
    with lane_lock(path) as held:
        if not held:
            raise LaneError(f"lock busy for {path}")
        stale: dict[str, Any] | None = fenced(path, lane_id, epoch)
        if stale is not None:
            return stale
        data: dict[str, Any] = status_for_write(path)
        current: Any = data.get("status") or None
        current = PHASE_ALIASES.get(current, current)  # a lane left `parked` or `stopped` by an older version is `incomplete`
        no: dict[str, Any] | None = blocked_move(lane_id, current, to, who)
        if no is not None:
            return no
        changes: dict[str, Any] = {"lane": lane_id, "status": to, "heartbeat": stamped_at, **stamped_fields(path, epoch)}
        if to == PHASE_STARTING:
            changes.update(dict.fromkeys(FRESH_START))
        changes.update({k: v for k, v in (("turn", turn), ("reason", reason)) if v is not None})
        if blocked_by:
            changes["blocked_by"] = blocked_by
        changes.update(extra or {})
        event: dict[str, Any] = {"from": current, "to": to, "reason": reason, "t": stamped_at}
        if who == ACTOR_SON and current != to:
            changes[SON_TRANSITIONS] = [*pending_transitions(data), {**event, "transition_id": uuid4().hex}]
        elif current != to:
            identifier = stage_head_event(runs_dir, stamp, lane_id, {"event": "transition", "actor": who, **event},
                                          after_son_events=son_transition_ids(data), needs_phase=True)
            changes[HEAD_TRANSITIONS] = [*transition_ids(data), identifier]
        updated = {**data, **changes}
        state_for(path).write_record(path.name, updated)
        renew_lease(path.parent / LEASE_NAME, stamped_at)
        if who == ACTOR_HEAD and not non_head_role() and pending_transitions(data):
            try:
                flush_transitions_locked(runs_dir, stamp, path, data)
                state_for(path).write_record(path.name, {**updated, SON_TRANSITIONS: []})
            except (OSError, LaneError, StateError) as exc:
                print(f"warning: lane {lane_id} still has unrecorded transitions: {exc}", file=sys.stderr)
    if who != ACTOR_SON:
        flush_head_events(runs_dir, stamp)
    return {"ok": True, "lane": lane_id, "from": current, "to": to, "status": to, "heartbeat": stamped_at}


def heartbeat(runs_dir: Path, stamp: str, lane_id: str, turn: int | None, phase: str | None = None,
              reason: str | None = None, blocked_by: list[str] | None = None, epoch: int | None = None) -> dict[str, Any]:
    """Stamp the lane's status.json at a turn boundary; creates it when the son has not written one yet. A son sets its
    phase (pr-open, done, blocked, incomplete) and an optional reason through here or `transition`, never by writing the file."""
    if phase is not None:
        if phase not in HEARTBEAT_PHASES:
            raise LaneError(f"--status must be one of {', '.join(HEARTBEAT_PHASES)}")
        moved: dict[str, Any] = transition(runs_dir, stamp, lane_id, phase, reason=reason, blocked_by=blocked_by, turn=turn,
                           epoch=epoch)
        return moved if not moved["ok"] else {"ok": True, "lane": lane_id, "heartbeat": moved["heartbeat"], "status": phase}
    return beat(runs_dir, stamp, lane_id, turn, reason, blocked_by, epoch)


def beat(runs_dir: Path, stamp: str, lane_id: str, turn: int | None, reason: str | None, blocked_by: list[str] | None,
         epoch: int | None) -> dict[str, Any]:
    """A heartbeat with no phase change. The epoch is checked under the status lock, and a stale writer renews nothing."""
    path: Path = lane_path(runs_dir, stamp, lane_id)
    now: int = int(time.time())
    with lane_lock(path) as held:
        if not held:
            raise LaneError(f"lock busy for {path}")
        stale: dict[str, Any] | None = fenced(path, lane_id, epoch)
        if stale is not None:
            return stale
        changes: dict[str, Any] = {"lane": lane_id, "heartbeat": now, **stamped_fields(path, epoch)}
        changes.update({k: v for k, v in (("turn", turn), ("reason", reason)) if v is not None})
        if blocked_by:
            changes["blocked_by"] = blocked_by
        merged: dict[str, Any] = {**status_for_write(path), **changes}
        state_for(path).write_record(path.name, merged)
        renew_lease(path.parent / LEASE_NAME, now)
    return {"ok": True, "lane": lane_id, "heartbeat": now, "status": merged.get("status")}
