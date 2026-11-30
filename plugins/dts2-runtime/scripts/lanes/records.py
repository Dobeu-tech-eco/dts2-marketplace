"""Low-level state reads and writes the other lanes modules share: one JSON object under its lock (through the state port),
the run's model-call ledger and the lock itself. Nothing here knows a lane's lifecycle."""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Final, Iterator
from uuid import uuid4

from son_launch import SON_MARKER
from state_io import FileStore, LockBusy, State, StateError, atomic_write

from .common import HEARTBEAT_PHASES, MODEL_LEDGER_NAME, STATUS_NAME, LaneError

HEAD_LEDGER_PENDING: Final[str] = ".head-ledger-pending"
HEAD_TRANSITIONS: Final[str] = "head_transition_ids"
SON_TRANSITIONS: Final[str] = "son_transitions"
TRANSITION_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")


def state_for(path: Path) -> State:
    """The state port rooted at the file's folder, so the file is addressed by its name alone."""
    return State(FileStore(path.parent))


@contextlib.contextmanager
def lane_lock(path: Path) -> Iterator[bool]:
    """Exclusive lock around a read-compare-write of `path` (taken by the port: `<path>.lock`, reclaimed when stale).
    Yields False, rather than raising, when it cannot be taken."""
    with contextlib.ExitStack() as stack:
        held: bool = True
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            stack.enter_context(FileStore(path.parent).lock(path.name))
        except LockBusy:
            held = False
        yield held


def read_json_object(path: Path) -> dict[str, Any]:
    return state_for(path).read_record(path.name) or {}


def merge_json(path: Path, changes: dict[str, Any]) -> dict[str, Any]:
    """Read-merge-write one JSON object under its lock; the merged object. Raises LaneError when the lock is busy."""
    try:
        return state_for(path).update_record(path.name, changes)
    except LockBusy as exc:
        raise LaneError(f"lock busy for {path}") from exc
    except StateError as exc:
        raise LaneError(str(exc)) from exc


def append_ledger(runs_dir: Path, stamp: str, record: dict[str, Any]) -> None:
    """Add one line to the run's model-call ledger (retries, fallbacks, parks, version checks)."""
    path: Path = runs_dir / stamp / MODEL_LEDGER_NAME
    line: str = json.dumps({"t": int(time.time()), **record}, sort_keys=True) + "\n"
    with lane_lock(path) as held:
        if not held:
            raise LaneError(f"lock busy for {path}")
        try:
            with path.open("rb") as ledger:
                if os.fstat(ledger.fileno()).st_size:
                    ledger.seek(-1, os.SEEK_END)
                    if ledger.read(1) != b"\n":
                        # Keep a partial prior append separate from the next complete JSON record.
                        line = "\n" + line
        except FileNotFoundError:
            pass
        state_for(path).store.append_text(path.name, line)


def read_ledger_rows(runs_dir: Path, stamp: str, *, strict: bool = False) -> list[dict[str, Any]]:
    path: Path = runs_dir / stamp / MODEL_LEDGER_NAME
    try:
        lines: list[str] = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            row: Any = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def pending_transitions(data: dict[str, Any]) -> list[dict[str, Any]]:
    moves: Any = data.get(SON_TRANSITIONS)
    return [move for move in moves if isinstance(move, dict)] if isinstance(moves, list) else []


def valid_son_transition(move: dict[str, Any]) -> bool:
    identifier, before, after, at, reason = (move.get(key) for key in ("transition_id", "from", "to", "t", "reason"))
    return (isinstance(identifier, str) and TRANSITION_ID.fullmatch(identifier) is not None and after in HEARTBEAT_PHASES
            and (before is None or isinstance(before, str)) and type(at) is int and (reason is None or isinstance(reason, str)))


def son_transition_ids(data: dict[str, Any]) -> list[str]:
    return [move["transition_id"] for move in pending_transitions(data) if valid_son_transition(move)]


def stage_head_event(runs_dir: Path, stamp: str, lane_id: str, event: dict[str, Any], *,
                     after_son_events: list[str] | None = None, needs_phase: bool = False,
                     needs_son_status: bool = False) -> str:
    """Persist an audit event before ledger delivery, and before the status write for a phase change."""
    identifier = uuid4().hex
    entry = {"lane": lane_id, "t": int(time.time()), **event, "head_event_id": identifier}
    folder = runs_dir / stamp / HEAD_LEDGER_PENDING
    contents = {"event": entry, "after_son_events": after_son_events or [], "needs_phase": needs_phase,
                "needs_son_status": needs_son_status}
    # Staging can hold a status lock, so it uses a separate lock from the flusher.
    with lane_lock(folder / ".sequence") as held:
        if not held:
            raise LaneError(f"could not sequence head ledger event for {lane_id}")
        last = max((int(prefix) for path in folder.glob("*.json")
                    if (prefix := path.name.partition("-")[0]).isascii() and prefix.isdecimal()), default=0)
        sequence = max(time.time_ns(), last + 1)
        atomic_write(folder / f"{sequence:019d}-{identifier}.json", json.dumps(contents) + "\n")
    return identifier


def record_head_event(runs_dir: Path, stamp: str, lane_id: str, event: dict[str, Any], *,
                      needs_son_status: bool = False) -> None:
    stage_head_event(runs_dir, stamp, lane_id, event, needs_son_status=needs_son_status)
    flush_head_events(runs_dir, stamp)


def flush_head_events(runs_dir: Path, stamp: str) -> None:
    """Retry deferred audit rows from a directory writable only by the head."""
    folder = runs_dir / stamp / HEAD_LEDGER_PENDING
    if non_head_role() or not folder.is_dir():
        return
    try:
        with lane_lock(folder) as held:
            if not held:
                raise LaneError(f"lock busy for {folder}")
            paths = sorted(folder.glob("*.json"))
            if not paths:
                return
            rows = read_ledger_rows(runs_dir, stamp, strict=True)
            seen = {row["head_event_id"] for row in rows if isinstance(row.get("head_event_id"), str)}
            son_seen = {(row.get("lane"), row["transition_id"]) for row in rows if row.get("actor") == "son"
                        and isinstance(row.get("lane"), str) and isinstance(row.get("transition_id"), str)}
            waiting: set[str] = set()
            for path in paths:
                pending = read_json_object(path)
                entry = pending.get("event")
                if not isinstance(entry, dict):
                    print(f"warning: invalid pending head ledger event: {path}", file=sys.stderr)
                    continue
                identifier = entry.get("head_event_id")
                lane = entry.get("lane")
                if not isinstance(identifier, str) or not isinstance(lane, str) or Path(lane).name != lane or lane in ("", ".", ".."):
                    print(f"warning: invalid pending head ledger event: {path}", file=sys.stderr)
                    continue
                if lane in waiting:
                    continue
                dependencies = pending.get("after_son_events")
                needs_phase = pending.get("needs_phase")
                needs_son_status = pending.get("needs_son_status", False)
                if not isinstance(needs_phase, bool) or not isinstance(needs_son_status, bool) or not isinstance(dependencies, list) or any(
                    not isinstance(item, str) for item in dependencies
                ):
                    print(f"warning: invalid pending head ledger dependencies: {path}", file=sys.stderr)
                    waiting.add(lane)
                    continue
                if (needs_phase or needs_son_status) and identifier not in seen:
                    phase = runs_dir / stamp / lane / STATUS_NAME
                    with lane_lock(phase) as phase_held:
                        if not phase_held:
                            waiting.add(lane)
                            continue
                        try:
                            committed = json.loads(phase.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            waiting.add(lane)
                            continue
                        if not isinstance(committed, dict):
                            waiting.add(lane)
                            continue
                        if needs_phase and identifier not in transition_ids(committed):
                            path.unlink()  # The head died before committing this phase.
                            continue
                        if needs_son_status:
                            dependencies = [*dependencies, *son_transition_ids(committed)]
                if identifier not in seen and any((lane, son_id) not in son_seen for son_id in dependencies):
                    waiting.add(lane)
                    continue
                if identifier not in seen:
                    append_ledger(runs_dir, stamp, entry)
                    seen.add(identifier)
                path.unlink()
    except (OSError, LaneError, StateError) as exc:
        print(f"warning: head ledger events are still pending: {exc}", file=sys.stderr)


def transition_ids(data: dict[str, Any]) -> list[str]:
    ids = data.get(HEAD_TRANSITIONS)
    return [value for value in ids if isinstance(value, str)] if isinstance(ids, list) else []


def ledger_emitter(runs_dir: Path, stamp: str, lane_id: str, *, defer_on_failure: bool = False) -> Any:
    if defer_on_failure:
        return lambda event: record_head_event(runs_dir, stamp, lane_id, event)
    return lambda event: append_ledger(runs_dir, stamp, {"lane": lane_id, **event})


ROLE_ENV: Final[str] = "DTS2_ROLE"
NON_HEAD_ROLES: Final[frozenset[str]] = frozenset({"son", "vote", "voter", "council"})  # roles that never publish or merge


def inside_son() -> bool:
    """True in a son's process: the marker its env carries, its lane branch prefix, or the role `son`."""
    return bool(os.environ.get(SON_MARKER) or os.environ.get("DTS2_SON_BRANCH_PREFIX") or os.environ.get(ROLE_ENV, "").lower() == "son")


def non_head_role() -> bool:
    """True for a son, a voter or a council seat: none of them publishes a lane, whatever markers the env carries."""
    return inside_son() or os.environ.get(ROLE_ENV, "").lower() in NON_HEAD_ROLES


def son_refusal(what: str) -> dict[str, Any]:
    return {"ok": False, "detail": f"{what} is the head's alone; a son never grants its own merge or changes the merge state"}
