"""G-13: `transition` is the only writer of a lane's phase; one LEGAL table; heartbeat; graceful shutdown."""
from __future__ import annotations

import itertools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Final
from unittest.mock import patch

from helpers import PLUGIN_ROOT

SCRIPTS: Final[Path] = PLUGIN_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from lanes.common import LaneError, MODEL_LEDGER_NAME  # noqa: E402
from lanes.phases import ACTOR_HEAD, ACTOR_SON, ALL_PHASES, LEGAL, flush_son_transitions, transition  # noqa: E402
from lanes.records import HEAD_LEDGER_PENDING, append_ledger, flush_head_events, ledger_emitter, read_ledger_rows, record_head_event  # noqa: E402
from lanes.runstate import status  # noqa: E402
from lanes.shutdown import shutdown  # noqa: E402
from lanes.supervisor import finish_son, park, start_record  # noqa: E402

# lanes exports a function named shutdown, which hides the module when Python 3.10 resolves a patch target by name.
SHUTDOWN_MODULE: Final[Any] = sys.modules["lanes.shutdown"]
CLI: Final[Path] = SCRIPTS / "lanes.py"
STAMP: Final[str] = "20261105-7"
SLEEP_IGNORING_TERM: Final[str] = ("import signal, sys, time, pathlib; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                                   "pathlib.Path(sys.argv[1]).write_text('up'); time.sleep(60)")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="dts2-g13-"))
        self.runs = self.repo / ".harness" / "runs"
        self.addCleanup(os.environ.pop, "DTS2_SON_BRANCH_PREFIX", None)

    def status_file(self, lane: str = "a") -> Path:
        return self.runs / STAMP / lane / "status.json"

    def seed(self, phase: str | None, lane: str = "a", **more: Any) -> None:
        path = self.status_file(lane)
        path.parent.mkdir(parents=True, exist_ok=True)
        if phase is not None:
            path.write_text(json.dumps({"lane": lane, "status": phase, **more}), encoding="utf-8")

    def saved(self, lane: str = "a") -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.status_file(lane).read_text(encoding="utf-8"))
        return data

    def ledger(self) -> list[dict[str, Any]]:
        path = self.runs / STAMP / MODEL_LEDGER_NAME
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def cli(self, *args: str) -> tuple[int, dict[str, Any]]:
        done = subprocess.run([sys.executable, "-I", str(CLI), "--cwd", str(self.repo), *args],
                              capture_output=True, text=True, check=False)
        return done.returncode, json.loads(done.stdout)


class LegalTableTests(Base):
    def test_every_move_follows_the_table(self) -> None:
        sources: list[str | None] = [None, *ALL_PHASES]
        for source, target in itertools.product(sources, ALL_PHASES):
            with self.subTest(source=source, target=target):
                self.status_file().unlink(missing_ok=True)
                self.seed(source)
                result = transition(self.runs, STAMP, "a", target, actor=ACTOR_HEAD)
                allowed = source == target or target in LEGAL[source]
                self.assertEqual(result["ok"], allowed, result)
                if not allowed:
                    self.assertIn("illegal move", result["detail"])
                    if source is None:
                        self.assertFalse(self.status_file().exists())
                    else:
                        self.assertEqual(self.saved()["status"], source)

    def test_done_is_final(self) -> None:
        self.assertEqual(LEGAL["done"], frozenset())
        self.seed("done")
        refused = transition(self.runs, STAMP, "a", "pr-open")
        self.assertFalse(refused["ok"])
        self.assertIn("final", refused["detail"])

    def test_a_phase_written_before_the_table_existed_can_move_on(self) -> None:
        self.seed("running")
        self.assertTrue(transition(self.runs, STAMP, "a", "pr-open")["ok"])

    def test_unknown_target_is_an_error(self) -> None:
        with self.assertRaises(LaneError):
            transition(self.runs, STAMP, "a", "building")

    def test_ids_must_be_single_path_segments(self) -> None:
        for stamp, lane in (("None", "a"), ("../x", "a"), (STAMP, "../a"), (STAMP, "null")):
            with self.subTest(stamp=stamp, lane=lane), self.assertRaises(LaneError):
                transition(self.runs, stamp, lane, "done")


class TransitionWriteTests(Base):
    def test_deferred_events_keep_their_order_when_the_wall_clock_moves_back(self) -> None:
        clock = [1_796_001_000_000_000_002, 1_796_001_000_000_000_001]
        with (patch("lanes.records.time.time_ns", side_effect=clock),
              patch("lanes.records.append_ledger", side_effect=LaneError("ledger lock busy"))):
            record_head_event(self.runs, STAMP, "a", {"event": "park"})
            record_head_event(self.runs, STAMP, "a", {"event": "son-exit"})
        flush_head_events(self.runs, STAMP)
        self.assertEqual([row["event"] for row in self.ledger()], ["park", "son-exit"])

    def test_head_phase_survives_interruption_before_ledger_delivery(self) -> None:
        self.seed("starting")
        with patch("lanes.phases.flush_head_events", side_effect=InterruptedError("after phase commit")):
            with self.assertRaises(InterruptedError):
                transition(self.runs, STAMP, "a", "incomplete", reason="paused")
        self.assertEqual(self.saved()["status"], "incomplete")
        self.assertEqual(self.ledger(), [])
        read_text = Path.read_text

        def temporarily_unreadable(path: Path, *args: Any, **kwargs: Any) -> str:
            if path == self.status_file():
                raise PermissionError("status temporarily unreadable")
            return read_text(path, *args, **kwargs)

        with patch("pathlib.Path.read_text", temporarily_unreadable):
            flush_head_events(self.runs, STAMP)
            with self.assertRaisesRegex(LaneError, "cannot read status"):
                transition(self.runs, STAMP, "a", "blocked")
            start_record(self.status_file(), self.status_file().parent, 123)
        self.assertEqual(self.saved()["status"], "incomplete")
        self.assertEqual(json.loads((self.status_file().parent / "son.json").read_bytes())["pid"], 123)
        self.assertEqual(self.ledger(), [])
        self.assertTrue(transition(self.runs, STAMP, "a", "incomplete")["ok"])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertEqual([(row["from"], row["to"]) for row in self.ledger()], [("starting", "incomplete")])

    def test_bad_pending_record_does_not_block_another_lane(self) -> None:
        folder = self.runs / STAMP / HEAD_LEDGER_PENDING
        folder.mkdir(parents=True)
        broken = folder / "0-bad.json"
        broken.write_text('{"event": ', encoding="utf-8")
        record_head_event(self.runs, STAMP, "b", {"event": "son-exit", "code": 0})
        self.assertTrue(broken.exists())
        self.assertEqual([(row["lane"], row["event"]) for row in self.ledger()], [("b", "son-exit")])

    def test_head_transition_waits_for_the_son_event_that_precedes_it(self) -> None:
        self.seed("starting")
        self.assertTrue(transition(self.runs, STAMP, "a", "pr-open", actor=ACTOR_SON)["ok"])
        with patch("lanes.phases.append_ledger", side_effect=LaneError("ledger lock busy during son append")):
            self.assertTrue(transition(self.runs, STAMP, "a", "incomplete")["ok"])
        self.assertEqual(self.saved()["status"], "incomplete")
        self.assertEqual(self.ledger(), [])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertEqual([(row["actor"], row["to"]) for row in self.ledger()], [(ACTOR_SON, "pr-open"), (ACTOR_HEAD, "incomplete")])

    def test_move_stamps_heartbeat_reason_and_a_ledger_line(self) -> None:
        self.seed("starting")
        result = transition(self.runs, STAMP, "a", "blocked", reason="awaiting-items", blocked_by=["S1"], turn=3, now=1000)
        self.assertEqual((result["ok"], result["from"], result["to"]), (True, "starting", "blocked"))
        saved = self.saved()
        self.assertEqual((saved["status"], saved["heartbeat"], saved["reason"], saved["blocked_by"], saved["turn"]),
                         ("blocked", 1000, "awaiting-items", ["S1"], 3))
        events = [e for e in self.ledger() if e["event"] == "transition"]
        self.assertEqual([(e["from"], e["to"], e["actor"]) for e in events], [("starting", "blocked", "head")])

    def test_first_report_creates_the_file(self) -> None:
        self.assertTrue(transition(self.runs, STAMP, "a", "pr-open")["ok"])
        self.assertEqual(self.saved()["status"], "pr-open")

    def test_moving_to_starting_clears_what_the_last_attempt_recorded(self) -> None:
        self.seed("incomplete", reason="timeout", detail="exit 143", parked_at=5, stalled_at=6, worktree="/w")
        transition(self.runs, STAMP, "a", "starting")
        saved = self.saved()
        self.assertEqual((saved["status"], saved["reason"], saved["detail"], saved["parked_at"], saved["stalled_at"]),
                         ("starting", None, None, None, None))
        self.assertEqual(saved["worktree"], "/w")

    def test_staying_in_a_phase_is_a_heartbeat_and_writes_no_ledger_line(self) -> None:
        self.seed("pr-open")
        transition(self.runs, STAMP, "a", "pr-open", now=50)
        self.assertEqual(self.saved()["heartbeat"], 50)
        self.assertEqual([e for e in self.ledger() if e["event"] == "transition"], [])

    def test_a_heartbeat_renews_the_lease(self) -> None:
        self.seed("starting")
        lease = self.runs / STAMP / "a" / "lease.json"
        lease.write_text(json.dumps({"status": "active", "epoch": 1, "expires_at": 10, "ttl_s": 600}), encoding="utf-8")
        transition(self.runs, STAMP, "a", "pr-open", now=1000)
        self.assertEqual(json.loads(lease.read_text(encoding="utf-8"))["expires_at"], 1600)


class SonTests(Base):
    def test_a_son_reports_its_phases_but_never_the_heads(self) -> None:
        os.environ["DTS2_SON_BRANCH_PREFIX"] = "dts2/x/lane-a"
        self.seed("incomplete")
        refused = transition(self.runs, STAMP, "a", "starting")
        self.assertFalse(refused["ok"])
        self.assertIn("head's move", refused["detail"])
        self.assertFalse(transition(self.runs, STAMP, "a", "orphaned")["ok"])
        self.assertTrue(transition(self.runs, STAMP, "a", "blocked", reason="x")["ok"])
        flush_son_transitions(self.runs, STAMP, "a")
        self.assertEqual(self.ledger(), [])
        del os.environ["DTS2_SON_BRANCH_PREFIX"]
        flush_son_transitions(self.runs, STAMP, "a")
        self.assertEqual(self.ledger()[-1]["actor"], ACTOR_SON)

    def test_heartbeat_status_goes_through_the_table(self) -> None:
        self.seed("done")
        code, out = self.cli("heartbeat", STAMP, "--lane", "a", "--status", "pr-open")
        self.assertEqual(code, 2)
        self.assertIn("illegal move", out["detail"])
        self.assertEqual(self.saved()["status"], "done")

    def test_son_transition_succeeds_when_shared_ledger_is_unwritable(self) -> None:
        self.seed("starting")
        self.seed("starting", lane="b")
        with patch("lanes.phases.append_ledger", side_effect=PermissionError("shared ledger is read-only")):
            result = transition(self.runs, STAMP, "a", "incomplete", actor=ACTOR_SON, reason="paused")
            self.assertTrue(result["ok"])
            self.assertTrue(transition(self.runs, STAMP, "a", "incomplete", actor=ACTOR_SON)["ok"])
        self.assertEqual(self.saved()["status"], "incomplete")
        self.assertEqual(self.saved("b")["status"], "starting")
        self.assertEqual(self.ledger(), [])
        def interrupted_append(runs: Path, stamp: str, event: dict[str, Any]) -> None:
            append_ledger(runs, stamp, event)
            raise OSError("interrupted after append")

        before = self.status_file().stat().st_mtime_ns
        with patch("lanes.phases.append_ledger", side_effect=interrupted_append):
            flush_son_transitions(self.runs, STAMP, "a")
        flush_son_transitions(self.runs, STAMP, "a")
        self.assertEqual(self.status_file().stat().st_mtime_ns, before)
        self.assertEqual([(row["lane"], row["from"], row["to"], row["actor"], row["reason"]) for row in self.ledger()],
                         [("a", "starting", "incomplete", ACTOR_SON, "paused")])

    def test_transition_command(self) -> None:
        self.seed("starting")
        code, out = self.cli("transition", STAMP, "--lane", "a", "--to", "pr-open")
        self.assertEqual((code, out["to"]), (0, "pr-open"))
        code, out = self.cli("transition", STAMP, "--lane", "a", "--to", "starting")
        self.assertEqual((code, out["to"]), (0, "starting"))
        code, out = self.cli("transition", STAMP, "--lane", "a", "--to", "done")
        self.assertEqual(code, 0)
        code, out = self.cli("transition", STAMP, "--lane", "a", "--to", "blocked")
        self.assertEqual(code, 2)

    def test_son_transition_retries_after_a_short_ledger_append(self) -> None:
        self.seed("starting")
        self.assertTrue(transition(self.runs, STAMP, "a", "incomplete", actor=ACTOR_SON)["ok"])
        original_write = os.write

        def short_append(descriptor: int, payload: bytes) -> int:
            if payload.startswith(b'{"actor": "son"'):
                return original_write(descriptor, payload[:20])
            return original_write(descriptor, payload)

        with patch("state_io.os.write", side_effect=short_append):
            flush_son_transitions(self.runs, STAMP, "a")
        self.assertEqual(read_ledger_rows(self.runs, STAMP), [])
        flush_son_transitions(self.runs, STAMP, "a")
        flush_son_transitions(self.runs, STAMP, "a")
        rows = read_ledger_rows(self.runs, STAMP)
        self.assertEqual([(row["lane"], row["from"], row["to"]) for row in rows], [("a", "starting", "incomplete")])

    def test_head_parks_and_records_exit_while_the_ledger_lock_is_busy(self) -> None:
        self.seed("starting")
        self.assertTrue(transition(self.runs, STAMP, "a", "pr-open", actor=ACTOR_SON)["ok"])
        emit = ledger_emitter(self.runs, STAMP, "a", defer_on_failure=True)
        call = {"code": 1, "timed_out": False, "retries": 0, "stdout": ""}
        with (patch("lanes.records.append_ledger", side_effect=LaneError("ledger lock busy")),
              patch("lanes.phases.append_ledger", side_effect=LaneError("ledger lock busy"))):
            emit({"event": "retry", "attempt": 1})
            self.assertFalse(finish_son(self.runs, STAMP, "a", self.repo, call, None)["ok"])
        self.assertEqual(self.saved()["status"], "incomplete")
        self.assertTrue((self.status_file().parent / "exit.json").exists())
        self.assertEqual(self.ledger(), [])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        rows = self.ledger()
        self.assertEqual([row["event"] for row in rows], ["transition", "retry", "transition", "park", "son-exit"])
        self.assertEqual([row["actor"] for row in rows if row["event"] == "transition"], [ACTOR_SON, ACTOR_HEAD])

    def test_successful_exit_waits_for_its_final_son_transition(self) -> None:
        self.seed("starting")
        self.assertTrue(transition(self.runs, STAMP, "a", "pr-open", actor=ACTOR_SON)["ok"])
        call = {"code": 0, "timed_out": False, "retries": 0, "stdout": ""}
        with patch("lanes.phases.append_ledger", side_effect=LaneError("temporary son append failure")):
            self.assertTrue(finish_son(self.runs, STAMP, "a", self.repo, call, None)["ok"])
        self.assertTrue((self.status_file().parent / "exit.json").exists())
        self.assertEqual(self.ledger(), [])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertEqual([row["event"] for row in self.ledger()], ["transition", "son-exit"])

    def test_park_waits_for_a_sons_incomplete_transition(self) -> None:
        self.seed("starting")
        self.assertTrue(transition(self.runs, STAMP, "a", "incomplete", actor=ACTOR_SON)["ok"])
        call = {"code": 1, "timed_out": False, "retries": 0, "stdout": ""}
        with patch("lanes.phases.append_ledger", side_effect=LaneError("temporary son append failure")):
            self.assertFalse(finish_son(self.runs, STAMP, "a", self.repo, call, None)["ok"])
        self.assertEqual(self.ledger(), [])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertEqual([row["event"] for row in self.ledger()], ["transition", "park", "son-exit"])

    def test_fallback_waits_for_a_sons_pr_open_transition(self) -> None:
        self.seed("starting")
        self.assertTrue(transition(self.runs, STAMP, "a", "pr-open", actor=ACTOR_SON)["ok"])
        call = {"code": 0, "timed_out": False, "retries": 0, "stdout": ""}
        parsed = {"fallback": "claude-sonnet-test"}
        with patch("lanes.phases.append_ledger", side_effect=LaneError("temporary son append failure")):
            self.assertTrue(finish_son(self.runs, STAMP, "a", self.repo, call, parsed)["ok"])
        self.assertEqual(self.ledger(), [])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertEqual([row["event"] for row in self.ledger()], ["transition", "fallback", "son-exit"])

    def test_successful_exit_waits_for_a_readable_status_after_writing_its_receipt(self) -> None:
        self.seed("starting")
        self.assertTrue(transition(self.runs, STAMP, "a", "pr-open", actor=ACTOR_SON)["ok"])
        call = {"code": 0, "timed_out": False, "retries": 0, "stdout": ""}
        receipt = self.status_file().parent / "exit.json"
        read_text = Path.read_text

        def unreadable_after_exit(path: Path, *args: Any, **kwargs: Any) -> str:
            if path == self.status_file() and receipt.exists():
                raise PermissionError("status temporarily unreadable")
            return read_text(path, *args, **kwargs)

        with patch("pathlib.Path.read_text", unreadable_after_exit):
            self.assertTrue(finish_son(self.runs, STAMP, "a", self.repo, call, None)["ok"])
        self.assertTrue(receipt.exists())
        self.assertEqual(self.ledger(), [])
        self.assertTrue(status(self.runs, STAMP, self.repo)["ok"])
        self.assertEqual([row["event"] for row in self.ledger()], ["transition", "son-exit"])


class SoleWriterTests(Base):
    def test_only_phases_py_writes_a_lane_phase(self) -> None:
        offenders: list[str] = []
        for path in sorted((SCRIPTS / "lanes").glob("*.py")):
            if path.name == "phases.py":
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            if any(re.search(r'"status":\s*PHASE_', line) and not line.lstrip().startswith("return") for line in lines):
                offenders.append(path.name)
        self.assertEqual(offenders, [])

    def test_park_goes_through_transition(self) -> None:
        self.seed("starting", worktree="/w")
        park(self.runs, STAMP, "a", "timeout", "exit 143")
        saved = self.saved()
        self.assertEqual((saved["status"], saved["reason"], saved["detail"]), ("incomplete", "timeout", "exit 143"))
        self.assertEqual([(e["from"], e["to"]) for e in self.ledger() if e["event"] == "transition"], [("starting", "incomplete")])

    def test_park_leaves_a_finished_lane_alone(self) -> None:
        self.seed("done")
        park(self.runs, STAMP, "a", "timeout", "late")
        self.assertEqual(self.saved()["status"], "done")


class ShutdownTests(Base):
    def start(self, code: str) -> subprocess.Popen[bytes]:
        ready = self.repo / "ready"
        proc = subprocess.Popen([sys.executable, "-c", code, str(ready)], start_new_session=True)
        for _ in range(100):  # wait until the child has installed its signal handler
            if ready.exists() or "ignoring" not in code and "SIG_IGN" not in code:
                break
            time.sleep(0.05)
        threading.Thread(target=proc.wait, daemon=True).start()  # reap it, so a stopped child does not linger as a zombie
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def test_running_lane_is_parked_stopped_and_released(self) -> None:
        proc = self.start("import time; time.sleep(60)")
        self.seed("starting", son_pid=proc.pid, spawn_pid=None)
        lease = self.runs / STAMP / "a" / "lease.json"
        lease.write_text(json.dumps({"status": "active", "epoch": 2}), encoding="utf-8")
        self.seed("done", lane="b")
        result = shutdown(self.runs, STAMP, self.repo, grace_s=5.0)
        self.assertTrue(result["ok"])
        rows = {row["lane"]: row for row in result["lanes"]}
        self.assertEqual((rows["a"]["parked"], rows["a"]["stopped"], rows["a"]["killed"], rows["a"]["lease_closed"]),
                         (True, [proc.pid], [], True))
        self.assertIsNotNone(proc.wait(timeout=5))
        saved = self.saved()
        self.assertEqual((saved["status"], saved["reason"], saved["son_pid"]), ("incomplete", "shutdown", None))
        self.assertEqual(json.loads(lease.read_text(encoding="utf-8"))["status"], "closed")
        self.assertEqual(self.saved("b")["status"], "done")
        self.assertFalse(rows["b"]["parked"])

    def test_shutdown_preserves_unreadable_status_and_cleans_up_every_lane(self) -> None:
        self.seed("starting")
        bad = self.status_file()
        bad.write_text("{", encoding="utf-8")
        self.seed("starting", lane="b", son_pid=1234)
        for lane in ("a", "b"):
            lease = self.status_file(lane).with_name("lease.json")
            lease.write_text(json.dumps({"status": "active", "epoch": 2}), encoding="utf-8")
        budget = bad.parent.parent / "budget.json"
        budget.write_text(json.dumps({"reserved_usd": {"a": 2, "b": 3}}), encoding="utf-8")
        signals: list[tuple[int, int]] = []

        with (patch.object(SHUTDOWN_MODULE, "pid_alive", side_effect=lambda pid: pid == 1234 and not signals),
              patch.object(SHUTDOWN_MODULE, "gc_restore", return_value={"restored": True}) as restore):
            result = shutdown(self.runs, STAMP, self.repo, signaller=lambda pid, sig: signals.append((pid, sig)))

        self.assertFalse(result["ok"])
        self.assertTrue(result["gc_restored"])
        restore.assert_called_once_with(self.runs, STAMP, self.repo)
        bad_row, good_row = result["lanes"]
        self.assertIn("status_error", bad_row)
        self.assertFalse(bad_row["parked"])
        self.assertTrue(good_row["parked"])
        self.assertEqual(signals, [(1234, signal.SIGTERM)])
        self.assertEqual(bad.read_text(encoding="utf-8"), "{")
        self.assertIsNone(self.saved("b")["son_pid"])
        for lane in ("a", "b"):
            lease = self.status_file(lane).with_name("lease.json")
            self.assertEqual(json.loads(lease.read_text(encoding="utf-8"))["status"], "closed")
        self.assertEqual(json.loads(budget.read_text(encoding="utf-8"))["reserved_usd"], {})

    def test_head_process_records_cannot_match_lane_file_scans(self) -> None:
        lanes = ("exit", "lease", "status")
        with (patch("portable.process_start_id", return_value="test-process"),
              patch("portable.group_of", side_effect=lambda pid: pid)):
            for index, lane in enumerate(lanes):
                self.seed("starting", lane=lane)
                path = self.status_file(lane)
                start_record(path, path.parent, 5000 + index)
        run_dir = self.runs / STAMP
        self.assertEqual(sorted(path.parent.name for path in run_dir.glob("*/status.json")), list(lanes))
        self.assertEqual(list(run_dir.glob("*/exit.json")), [])
        self.assertEqual(list(run_dir.glob("*/lease.json")), [])

    def test_shutdown_recovers_the_son_from_a_head_process_record_when_status_is_corrupt(self) -> None:
        self.seed("starting")
        bad = self.status_file()
        with (patch("portable.process_start_id", return_value="original-process"), patch("portable.group_of", return_value=1234)):
            start_record(bad, bad.parent, 1234)
        bad.write_text("{", encoding="utf-8")
        signals: list[tuple[int, int]] = []
        with (patch("portable.process_start_id", return_value="original-process"), patch("portable.group_of", return_value=1234),
              patch("portable.own_group", return_value=4321),
              patch.object(SHUTDOWN_MODULE, "pid_alive", side_effect=lambda pid: pid == 1234 and not signals)):
            result = shutdown(self.runs, STAMP, self.repo, signaller=lambda pid, sig: signals.append((pid, sig)))
        self.assertEqual(result["lanes"][0]["stopped"], [1234])
        self.assertEqual(signals, [(1234, signal.SIGTERM)])
        self.assertEqual(bad.read_text(encoding="utf-8"), "{")

    def test_shutdown_refuses_a_recycled_son_pid_and_a_lane_supplied_pid(self) -> None:
        self.seed("starting")
        bad = self.status_file()
        with (patch("portable.process_start_id", return_value="original-process"), patch("portable.group_of", return_value=1234)):
            start_record(bad, bad.parent, 1234)
        bad.write_text("{", encoding="utf-8")
        self.seed("starting", lane="b")
        self.status_file("b").with_name("son.json").write_text('{"pid": 3456, "pgid": 3456}', encoding="utf-8")
        with (patch("portable.process_start_id", return_value="recycled-process"),
              patch.object(SHUTDOWN_MODULE, "pid_alive", side_effect=lambda pid: pid in (1234, 3456)),
              patch.object(SHUTDOWN_MODULE, "signal_group") as signaller):
            result = shutdown(self.runs, STAMP, self.repo, signaller=signaller, grace_s=0)
        self.assertEqual([row["stopped"] for row in result["lanes"]], [[], []])
        signaller.assert_not_called()

    def test_a_son_that_ignores_sigterm_is_killed_after_the_grace_period(self) -> None:
        proc = self.start(SLEEP_IGNORING_TERM)
        self.seed("pr-open", son_pid=proc.pid)
        result = shutdown(self.runs, STAMP, self.repo, grace_s=0.6)
        self.assertEqual(result["lanes"][0]["killed"], [proc.pid])
        self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL)

    def test_the_kill_is_not_recorded_as_a_timeout(self) -> None:
        self.seed("starting")
        shutdown(self.runs, STAMP, self.repo)
        park(self.runs, STAMP, "a", "timeout", "exit 143")  # what the spawn that lost its son would write
        self.assertEqual(self.saved()["reason"], "shutdown")

    def test_shutdown_twice_is_safe_and_a_son_is_refused(self) -> None:
        self.seed("starting")
        self.assertTrue(shutdown(self.runs, STAMP, self.repo)["ok"])
        self.assertTrue(shutdown(self.runs, STAMP, self.repo)["ok"])
        os.environ["DTS2_SON_BRANCH_PREFIX"] = "dts2/x/lane-a"
        self.assertFalse(shutdown(self.runs, STAMP, self.repo)["ok"])

    def test_shutdown_command_records_one_metrics_row(self) -> None:
        self.seed("starting")
        code, out = self.cli("shutdown", STAMP, "--grace-s", "0.5")
        self.assertEqual((code, out["ok"]), (0, True))
        rows = (self.repo / ".harness" / "metrics.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(r)["verdict"] for r in rows], ["shutdown"])


if __name__ == "__main__":
    unittest.main()
