"""`lanes.py spawn` honors the project roster: lanes of one batch rotate over the eligible providers, a cooled-down or missing
agent is skipped, a lane may pin its agent, and a non-Claude lane is launched from `roster.resolve_command`, scope-checked and
committed by the head. Every agent is a fake binary; nothing real runs."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final
from unittest import mock

from helpers import PLUGIN_ROOT

SCRIPTS: Final[Path] = PLUGIN_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import roster  # noqa: E402
from lanes import supervisor  # noqa: E402
from lanes.common import STATUS_NAME  # noqa: E402
from lanes import worker  # noqa: E402
import delegate  # noqa: E402
from lanes.provider import HEAD_AGENTS_NAME, pick_agent, record_pick  # noqa: E402
from lanes.runrecord import update_run  # noqa: E402

STAMP: Final[str] = "20261201-7"
VERSION: Final[str] = "2.1.250"
GIT_ENV: Final[dict[str, str]] = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                                  "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
STATUS_OK: Final[str] = "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n"
FAKE_CLAUDE: Final[str] = f'#!/usr/bin/env python3\nimport sys\nif "--version" in sys.argv:\n    print("{VERSION} (Claude Code)")\n'
# A builder CLI that reads `mode` beside itself: ok writes an owned file, scope writes a foreign one, quiet changes nothing,
# limit prints a usage-limit error, sneak commits a foreign file first (sneak-clean leaves nothing dirty), costed builds and prints a JSON cost. It logs argv, stdin and the env keys it saw.
FAKE_BUILDER: Final[str] = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
here = Path(__file__).resolve().parent
if "login" in sys.argv or "--version" in sys.argv or "status" in sys.argv or "version" in sys.argv:
    sys.exit(0)
mode = (here / "mode").read_text().strip() if (here / "mode").exists() else "ok"
stdin = sys.stdin.read()
with open(here / "calls.jsonl", "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "stdin": stdin, "env": dict(os.environ)}) + "\n")
if mode == "limit":
    sys.stderr.write("API error 429\nYou have hit your usage limit. Try again later.\n")
    sys.exit(1)
if mode in ("ok", "costed"):
    Path("a.py").write_text("print('built')\n")
if mode in ("sneak", "sneak-clean"):
    import subprocess
    Path("elsewhere.py").write_text("print('outside')\n")
    subprocess.run(["git", "add", "elsewhere.py"], check=True)
    subprocess.run(["git", "-c", "user.name=b", "-c", "user.email=b@example.invalid", "commit", "-q", "-m", "x"], check=True)
    if mode == "sneak":
        Path("a.py").write_text("print('built')\n")
if mode == "costed":
    print('{"total_cost_usd": 0.25}')
    sys.exit(0)
if mode == "scope":
    Path("a.py").write_text("print('built')\n")
    Path("elsewhere.py").write_text("print('outside')\n")
print("summary: changed a.py")
'''


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV})
    return done.stdout.strip()


class Rig(unittest.TestCase):
    """A temp repo with a roster, fake agent binaries on the probe path and an isolated cooldown store."""

    ROSTER: str = "roster:\n  - name: claude\n  - name: codex\n  - name: grok\n"

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="dts2-lane-rot-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.repo = self.root / "repo"
        (self.repo / ".harness").mkdir(parents=True)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("claude", "codex", "grok"):
            self.install(name)
        (self.bin / "claude").write_text(FAKE_CLAUDE, encoding="utf-8")
        self.cooldowns = self.root / "agent-status.json"
        self.runs = self.repo / ".harness" / "runs"
        patcher = mock.patch.dict(os.environ, {
            "DTS2_PROBE_PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}", "DTS2_AGENT_STATUS": str(self.cooldowns),
            "DTS2_USER_AGENTS_DIR": str(self.root / "no-user-agents"), "DTS2_CLAUDE_BIN": str(self.bin / "claude"),
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}", "ANTHROPIC_API_KEY": "sk-ant-should-never-reach-a-worker",
            "DTS2_HOME": str(self.root / "home"), **GIT_ENV})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config(self.ROSTER)

    def install(self, name: str, body: str = FAKE_BUILDER) -> None:
        path = self.bin / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    def config(self, text: str) -> None:
        (self.repo / ".harness" / "config.yaml").write_text(text, encoding="utf-8")

    def manifest(self, *ids: str, **pins: str) -> dict[str, Any]:
        lanes = [{"id": i, "item": f"S-{i}", "files": ["a.py"], "ids": {}, "depends_on": [], "tier": "standard",
                  **({"agent": pins[i]} if i in pins else {})} for i in ids]
        return {"stamp": STAMP, "base": "abc", "scope": "single", "lanes": lanes}

    def cool(self, name: str) -> None:
        reset = (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.cooldowns.write_text(json.dumps({"version": 1, "agents": {name: {"reset_at": reset, "reason": "usage limit"}}}))

    def pick(self, manifest: dict[str, Any], lane: str, resume: bool = False) -> dict[str, Any]:
        return pick_agent(manifest, lane, self.repo, self.runs, resume)


class PickTests(Rig):
    def test_lanes_rotate_over_the_eligible_agents_in_roster_order(self) -> None:
        manifest = self.manifest("a", "b", "c", "d")
        picks = [self.pick(manifest, lane) for lane in "abcd"]
        self.assertEqual([p["agent"] for p in picks], ["claude", "codex", "grok", "claude"])
        self.assertEqual({p["source"] for p in picks}, {"rotation"})
        self.assertEqual(picks[0]["eligible"], ["claude", "codex", "grok"])

    def test_two_eligible_agents_alternate(self) -> None:
        (self.bin / "grok").unlink()
        manifest = self.manifest("a", "b", "c")
        self.assertEqual([self.pick(manifest, lane)["agent"] for lane in "abc"], ["claude", "codex", "claude"])

    def test_cooled_down_agent_is_skipped(self) -> None:
        self.cool("codex")
        manifest = self.manifest("a", "b", "c")
        picks = [self.pick(manifest, lane) for lane in "abc"]
        self.assertEqual([p["agent"] for p in picks], ["claude", "grok", "claude"])
        self.assertEqual(picks[0]["eligible"], ["claude", "grok"])
        self.assertIn("codex", [s["name"] for s in picks[0]["skipped"]])

    def test_agent_that_is_not_installed_is_skipped_with_its_reason(self) -> None:
        (self.bin / "grok").unlink()
        picked = self.pick(self.manifest("a"), "a")
        self.assertEqual(picked["eligible"], ["claude", "codex"])
        self.assertEqual([s for s in picked["skipped"] if s["name"] == "grok"], [{"name": "grok", "reason": "not installed"}])

    def test_agent_the_probe_finds_unusable_is_skipped(self) -> None:
        fake = {"usable": ["claude", "grok"], "dropped": [{"name": "codex", "reason": "not logged in"}],
                "agents": {n: {"budget": "unknown"} for n in ("claude", "codex", "grok")}}
        with mock.patch.object(roster, "probe", return_value=fake):
            picked = self.pick(self.manifest("a", "b"), "b")
        self.assertEqual((picked["agent"], picked["eligible"]), ("grok", ["claude", "grok"]))
        self.assertIn({"name": "codex", "reason": "not logged in"}, picked["skipped"])

    def test_handoff_and_key_agents_are_never_eligible(self) -> None:
        self.config("roster:\n  - name: claude\n  - name: antigravity\n  - name: claude-api\n")
        picked = self.pick(self.manifest("a", "b"), "b")
        self.assertEqual((picked["agent"], picked["eligible"]), ("claude", ["claude"]))
        reasons = {s["name"]: s["reason"] for s in picked["skipped"]}
        self.assertIn("handoff", reasons["antigravity"])
        self.assertIn("claude-api", reasons)  # an API-key agent is refused by its own rules or by the key rule

    def test_no_roster_means_claude(self) -> None:
        (self.repo / ".harness" / "config.yaml").unlink()
        picked = self.pick(self.manifest("a", "b"), "b")
        self.assertEqual((picked["agent"], picked["source"], picked["skipped"]), ("claude", "fallback", []))

    def test_a_claude_only_roster_is_the_fallback_without_probing(self) -> None:
        self.config("roster:\n  - name: claude\n")
        with mock.patch.object(roster, "probe", side_effect=AssertionError("must not probe")):
            self.assertEqual(self.pick(self.manifest("a"), "a")["source"], "fallback")

    def test_a_failing_probe_never_crashes_the_pick(self) -> None:
        with mock.patch.object(roster, "probe", side_effect=OSError("disk gone")):
            picked = self.pick(self.manifest("a", "b"), "b")
        self.assertEqual((picked["agent"], picked["source"]), ("claude", "fallback"))
        self.assertIn("disk gone", picked["skipped"][0]["reason"])

    def test_nothing_eligible_falls_back_to_claude_even_outside_the_roster(self) -> None:
        self.config("roster:\n  - name: codex\n")
        (self.bin / "codex").unlink()
        picked = self.pick(self.manifest("a"), "a")
        self.assertEqual((picked["agent"], picked["source"]), ("claude", "fallback"))

    def test_pinned_agent_is_honored_when_eligible(self) -> None:
        picked = self.pick(self.manifest("a", "b", b="grok"), "b")
        self.assertEqual((picked["agent"], picked["source"]), ("grok", "pinned"))

    def test_pinned_agent_that_is_ineligible_is_skipped_and_rotation_continues(self) -> None:
        self.cool("grok")
        picked = self.pick(self.manifest("a", "b", b="grok"), "b")
        self.assertEqual((picked["agent"], picked["source"]), ("codex", "rotation"))
        self.assertTrue(any(s["name"] == "grok" and "pinned" in s["reason"] for s in picked["skipped"]), picked["skipped"])

    def test_rotate_providers_false_keeps_every_lane_on_claude(self) -> None:
        self.config(self.ROSTER + "dpp:\n  rotate_providers: false\n")
        manifest = self.manifest("a", "b", "c")
        self.assertEqual([self.pick(manifest, lane)["agent"] for lane in "abc"], ["claude"] * 3)

    def write_status(self, lane: str, **fields: Any) -> None:
        """A lane's status.json (a son can write it), with the head's own record of the agent unless `head` is False."""
        path = self.runs / STAMP / lane / STATUS_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"lane": lane, **fields}), encoding="utf-8")
        if fields.get("agent") and fields.pop("head", True):
            self.write_head(lane, fields["agent"])

    def write_head(self, lane: str, agent: str) -> None:
        head = self.runs / STAMP / HEAD_AGENTS_NAME
        known = json.loads(head.read_text(encoding="utf-8")) if head.is_file() else {}
        head.write_text(json.dumps({**known, lane: agent}), encoding="utf-8")

    def test_a_son_rewriting_status_agent_does_not_change_the_resumed_agent(self) -> None:
        self.write_status("a", agent="claude")  # the head picked Claude; the son then edits status.json to name a builder
        self.write_status("a", agent="grok", head=False)
        picked = self.pick(self.manifest("a", "b"), "a", resume=True)
        self.assertNotEqual((picked["agent"], picked["source"]), ("grok", "resumed"))
        self.assertTrue(any(s["name"] == "grok" and "resume-agent-untrusted" in s["reason"] for s in picked["skipped"]), picked["skipped"])

    def test_resume_without_the_head_record_ignores_status_agent(self) -> None:
        self.write_status("a", agent="grok", head=False)
        picked = self.pick(self.manifest("a", "b"), "a", resume=True)
        self.assertNotEqual(picked["source"], "resumed")
        self.assertTrue(any("resume-agent-untrusted" in s["reason"] for s in picked["skipped"]))

    def test_record_pick_writes_the_head_record(self) -> None:
        record_pick(self.runs, STAMP, "a", self.pick(self.manifest("a", "b"), "a"))
        record_pick(self.runs, STAMP, "b", self.pick(self.manifest("a", "b"), "b"))
        head = json.loads((self.runs / STAMP / HEAD_AGENTS_NAME).read_text(encoding="utf-8"))
        self.assertEqual((head["a"], head["b"]), ("claude", "codex"))

    def test_resume_reuses_the_recorded_agent(self) -> None:
        self.write_status("a", agent="grok")
        picked = self.pick(self.manifest("a", "b"), "a", resume=True)
        self.assertEqual((picked["agent"], picked["source"]), ("grok", "resumed"))
        self.assertEqual(self.pick(self.manifest("a", "b"), "a")["agent"], "claude", "a fresh spawn rotates")

    def test_resume_rotates_when_the_recorded_agent_is_cooling(self) -> None:
        self.write_status("a", agent="codex")
        self.cool("codex")
        picked = self.pick(self.manifest("a"), "a", resume=True)
        self.assertEqual((picked["agent"], picked["source"]), ("claude", "rotation"))
        self.assertTrue(any(s["name"] == "codex" and "recorded" in s["reason"] for s in picked["skipped"]))


    CAPPED: str = "roster:\n  - name: claude\n  - name: codex\n    rules:\n      max_tier: economy\n  - name: grok\n"

    def test_agent_capped_below_the_lane_tier_is_skipped_with_the_reason(self) -> None:
        self.config(self.CAPPED)
        manifest = self.manifest("a", "b", "c")
        picks = [self.pick(manifest, lane) for lane in "abc"]
        self.assertNotIn("codex", [p["agent"] for p in picks])
        self.assertEqual(picks[0]["eligible"], ["claude", "grok"])
        (why,) = [s["reason"] for s in picks[0]["skipped"] if s["name"] == "codex"]
        self.assertIn("max_tier 'economy'", why)

    def test_a_capped_pin_and_a_capped_recorded_agent_are_reassigned(self) -> None:
        self.config(self.CAPPED)
        pinned = self.pick(self.manifest("a", a="codex"), "a")
        self.assertNotEqual(pinned["agent"], "codex")
        self.assertTrue(any(s["name"] == "codex" and "pinned" in s["reason"] and "max_tier" in s["reason"] for s in pinned["skipped"]))
        self.write_status("a", agent="codex")
        resumed = self.pick(self.manifest("a"), "a", resume=True)
        self.assertNotEqual(resumed["agent"], "codex")
        self.assertTrue(any(s["name"] == "codex" and "recorded" in s["reason"] for s in resumed["skipped"]))

    def test_a_quiet_fallback_overwrites_a_stale_non_claude_agent(self) -> None:
        self.config("roster:\n  - name: claude\n")
        self.write_status("a", agent="codex", agent_source="rotation")
        picked = self.pick(self.manifest("a"), "a")
        self.assertEqual(picked["agent"], "claude")
        record_pick(self.runs, STAMP, "a", picked)
        status = json.loads((self.runs / STAMP / "a" / STATUS_NAME).read_text(encoding="utf-8"))
        self.assertEqual((status["agent"], status["agent_source"]), ("claude", "fallback"))
        self.assertFalse((self.runs / STAMP / "model-ledger.jsonl").exists(), "a quiet pick writes no ledger event")

    def test_a_quiet_fallback_creates_no_status_when_none_exists(self) -> None:
        self.config("roster:\n  - name: claude\n")
        record_pick(self.runs, STAMP, "a", self.pick(self.manifest("a"), "a"))
        self.assertFalse((self.runs / STAMP / "a" / STATUS_NAME).exists())


class SpawnRig(Rig):
    """Adds a real git repo, a lane worktree and a pinned preflight, so `supervisor.spawn` runs end to end in-process."""

    def setUp(self) -> None:
        super().setUp()
        self.config("roster:\n  - name: codex\n  - name: claude\n  - name: grok\nsupervisor:\n  retry_max: 1\n  backoff_base_s: 0.01\n  backoff_cap_s: 0.01\n")
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.py").write_text("print('start')\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text(".harness/\n", encoding="utf-8")
        git(self.repo, "add", "a.py", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "init")
        self.worktree = self.root / "wt-a"
        git(self.repo, "worktree", "add", "-q", "-b", f"dts2/{STAMP}/lane-a", str(self.worktree))
        update_run(self.runs, STAMP, {"claude_version": VERSION, "preflight_ok": True, "sandbox_fallback": "test"})
        self.lane_dir = self.runs / STAMP / "a"
        self.lane_dir.mkdir(parents=True, exist_ok=True)
        (self.lane_dir / "brief.md").write_text("# brief\n", encoding="utf-8")
        self.manifest_data = self.manifest("a", "b")

    def set_mode(self, mode: str) -> None:
        (self.bin / "mode").write_text(mode, encoding="utf-8")

    def spawn(self, resume: bool = False) -> dict[str, Any]:
        return supervisor.spawn(self.manifest_data, "a", self.worktree, self.runs, self.repo, resume)

    def calls(self) -> list[dict[str, Any]]:
        path = self.bin / "calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []

    def status(self) -> dict[str, Any]:
        return json.loads((self.lane_dir / STATUS_NAME).read_text(encoding="utf-8"))

    def ledger(self) -> list[dict[str, Any]]:
        path = self.runs / STAMP / "model-ledger.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line] if path.is_file() else []


class ClaudePathTests(SpawnRig):
    def test_a_claude_lane_launches_exactly_the_son_command(self) -> None:
        self.manifest_data = self.manifest("b", "a")  # lane a is the second lane: rotation gives claude
        self.config("roster:\n  - name: codex\n  - name: claude\n")
        seen: list[tuple[list[str], dict[str, str]]] = []
        out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s1", "total_cost_usd": 0.1})

        def fake_invoke(argv: list[str], *_a: Any, **kw: Any) -> dict[str, Any]:
            seen.append((argv, kw["env"]))
            return {"code": 0, "stdout": out, "stderr": "", "timed_out": False, "retries": 0, "attempts": 1, "halted_overload": False,
                    "results": [{"code": 0, "stdout": out, "stderr": ""}]}

        with mock.patch.object(supervisor, "invoke", side_effect=fake_invoke):
            self.spawn()
        (argv, env), = seen
        self.assertEqual(argv[0], str(self.bin / "claude"))
        prompt = argv[argv.index("-p") + 1]
        self.assertTrue(prompt.startswith("/dt:autopilot --son "), prompt)
        self.assertIn("--plugin-dir", argv)
        self.assertEqual(env["DTS2_SON"], "1")
        self.assertEqual(self.status()["agent"], "claude")
        picks = [e for e in self.ledger() if e["event"] == "agent-pick"]
        self.assertEqual([(e["agent"], e["source"]) for e in picks], [("claude", "rotation")])


class WorkerPathTests(SpawnRig):
    def test_success_builds_with_resolve_command_and_commits_at_pr_open(self) -> None:
        result = self.spawn()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["agent"], "codex")
        (call,) = self.calls()
        self.assertEqual(call["argv"][0], "exec")
        self.assertIn("workspace-write", call["argv"], "the provider's own sandbox flag comes from its profile")
        self.assertIn("worker-prompt.md", call["argv"][-1])
        self.assertEqual(call["cwd"], str(self.worktree))
        self.assertEqual(call["stdin"], "", "the profile's stdin file is /dev/null")
        env = call["env"]
        self.assertEqual(env["DTS2_AGENT"], "codex")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["DTS2_SON_RUNS_DIR"], self.runs.resolve().as_posix())
        self.assertIn("PORT", env)
        prompt = (self.lane_dir / "worker-prompt.md").read_text(encoding="utf-8")
        self.assertNotIn("/dt:autopilot --son", prompt)
        self.assertIn(f"Read your brief at {(self.lane_dir / 'brief.md').resolve().as_posix()}", prompt)
        self.assertIn("Do not commit, push or open pull requests", prompt)
        status = self.status()
        self.assertEqual((status["status"], status["agent"], status["agent_source"]), ("pr-open", "codex", "rotation"))
        self.assertIn("no son gates ran", status["detail"])
        subject = git(self.worktree, "log", "-1", "--format=%s")
        self.assertEqual(subject, "dts2(a): lane build")
        self.assertNotIn("codex", subject, "a lane commit never names the agent")
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")
        events = {e["event"] for e in self.ledger()}
        self.assertTrue({"agent-pick", "son-exit"} <= events, events)
        budget = json.loads((self.runs / STAMP / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual(budget["unreported_calls"], 1)
        self.assertEqual(budget["unknown_calls"], 0)

    def test_a_foreign_file_the_builder_committed_still_blocks_the_lane(self) -> None:
        start = git(self.worktree, "rev-parse", "HEAD")
        for mode in ("sneak", "sneak-clean"):
            with self.subTest(mode=mode):
                git(self.worktree, "reset", "-q", "--hard", start)
                git(self.worktree, "clean", "-qfd")
                self.set_mode(mode)
                result = self.spawn(resume=mode != "sneak")
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["reason"], "scope", result)
                self.assertIn("elsewhere.py", result["detail"])
                self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), start, "the builder's commit is taken off the lane branch")

    def test_a_reported_worker_cost_is_charged_to_the_run_budget(self) -> None:
        self.set_mode("costed")
        result = self.spawn()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["charged_usd"], 0.25)
        budget = json.loads((self.runs / STAMP / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual(budget["spent_usd"], 0.25, "a known cost counts against max_usd")
        self.assertEqual(budget.get("unreported_calls", 0), 0, "a call that reported its cost is not unreported")
        self.assertEqual(budget["unknown_calls"], 0)
        self.assertEqual(budget["lanes"]["a"]["rounds"], 1)

    def test_a_retried_worker_attempt_keeps_its_reported_cost(self) -> None:
        (self.worktree / "a.py").write_text("print('built')\n", encoding="utf-8")
        first, last = '{"total_cost_usd": 2.0}', '{"total_cost_usd": 0.25}'
        fake = {"code": 0, "stdout": last, "stderr": "", "timed_out": False, "retries": 1, "attempts": 2, "halted_overload": False,
                "results": [{"code": 1, "stdout": first, "stderr": "overloaded"}, {"code": 0, "stdout": last, "stderr": ""}]}
        with mock.patch.object(supervisor, "invoke", return_value=fake):
            result = self.spawn()
        self.assertEqual(result["charged_usd"], 2.25, result)
        budget = json.loads((self.runs / STAMP / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual(budget["spent_usd"], 2.25, "the failed attempt's spend still counts against max_usd")
        self.assertEqual(budget["lanes"]["a"]["rounds"], 1, "one worker call is one round")

    def test_two_reported_worker_calls_on_one_lane_both_count(self) -> None:
        self.set_mode("costed")
        self.spawn()
        self.spawn(resume=True)
        budget = json.loads((self.runs / STAMP / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual(budget["spent_usd"], 0.5, "each worker call is its own session, never a cumulative one")

    def test_a_change_outside_the_owned_files_blocks_the_lane_uncommitted(self) -> None:
        self.set_mode("scope")
        result = self.spawn()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "scope")
        status = self.status()
        self.assertEqual((status["status"], status["reason"]), ("blocked", "scope"))
        self.assertIn("elsewhere.py", status["detail"])
        self.assertEqual(git(self.worktree, "log", "-1", "--format=%s"), "init")

    def test_an_amend_during_the_build_refuses_the_obsolete_result(self) -> None:
        from lanes import leases
        from lanes.amend import amend_lane
        manifest_path = self.root / "manifest.json"
        self.manifest_data["lanes"][1]["files"] = ["c.py"]
        manifest_path.write_text(json.dumps(self.manifest_data), encoding="utf-8")
        self.assertEqual(leases.lease(self.manifest_data, "a", self.runs, self.repo, False)["epoch"], 1)
        real_invoke = supervisor.invoke

        def amend_then_build(*args: Any, **kwargs: Any) -> dict[str, Any]:
            out = amend_lane(manifest_path, "a", self.runs, self.repo, False, {"set_files": ["b.py"]})
            self.assertEqual((out["ok"], out["epoch"]), (True, 2), out)
            return real_invoke(*args, **kwargs)  # the old builder still edits a.py

        with mock.patch.object(supervisor, "invoke", side_effect=amend_then_build):
            result = self.spawn()
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["reason"], "stale-epoch")
        status = self.status()
        self.assertEqual((status["status"], status["reason"]), ("blocked", "stale-epoch"))
        self.assertEqual(git(self.worktree, "log", "-1", "--format=%s"), "init", "the obsolete build is not committed")
        self.assertIn("a.py", git(self.worktree, "status", "--porcelain"), "its changes stay uncommitted for the head")
        self.assertNotEqual(status["status"], "pr-open")

    def test_a_clean_exit_with_no_change_parks_the_lane(self) -> None:
        self.set_mode("quiet")
        result = self.spawn()
        self.assertEqual(result["reason"], "no-final-status")
        self.assertEqual(self.status()["status"], "incomplete")

    def test_a_usage_limit_parks_provider_unavailable_and_records_a_cooldown(self) -> None:
        self.set_mode("limit")
        result = self.spawn()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "provider-unavailable")
        status = self.status()
        self.assertEqual((status["status"], status["reason"]), ("incomplete", "provider-unavailable"))
        self.assertIn("codex", status["detail"])
        self.assertIn("codex", json.loads(self.cooldowns.read_text(encoding="utf-8"))["agents"])
        again = pick_agent(self.manifest_data, "a", self.repo, self.runs)
        self.assertEqual((again["agent"], again["source"]), ("claude", "rotation"), "the respawn rotates past the cooled agent")
        self.assertTrue(any(s["name"] == "codex" for s in again["skipped"]))

    def test_rules_come_from_the_head_config_when_the_worktree_has_none(self) -> None:
        self.config("roster:\n  - name: codex\n    rules:\n      no_secrets: true\n      max_tier: frontier\n  - name: claude\n")
        self.assertFalse((self.worktree / ".harness" / "config.yaml").exists())
        profile = roster.agent_profile("codex", self.repo / ".harness" / "config.yaml")
        prompt = self.lane_dir / "p.md"
        prompt.write_text("x", encoding="utf-8")
        bare = roster.resolve_command(profile, "builder", "standard", prompt, self.worktree, redact=False)
        self.assertNotIn("rules", bare, "the worktree alone has no rules to read")
        head = roster.resolve_command(profile, "builder", "standard", prompt, self.worktree, redact=False, rules_from=self.repo)
        self.assertIs(head["rules"].get("no_secrets"), True)
        self.assertIn(str(prompt), head["argv"][-1], "the prompt token still resolves")
        with mock.patch.object(roster, "resolve_command", wraps=roster.resolve_command) as spy:
            worker.launch_plan(self.manifest_data, "a", "codex", "", self.worktree, self.repo, self.runs.resolve(), None)
        self.assertEqual(spy.call_args.kwargs["rules_from"], self.repo)
        self.assertEqual(spy.call_args.args[4], self.worktree)

    def test_launch_plan_refuses_an_agent_capped_below_the_lane_tier(self) -> None:
        self.config("roster:\n  - name: codex\n    rules:\n      max_tier: economy\n  - name: claude\n")
        self.assertIn("max_tier", worker.tier_denial(self.manifest_data, "a", "codex", "", self.repo) or "")
        with self.assertRaises(delegate.DelegationError):
            worker.launch_plan(self.manifest_data, "a", "codex", "", self.worktree, self.repo, self.runs.resolve(), None)

    def test_a_son_tampering_with_status_agent_does_not_route_a_claude_lane_to_a_builder(self) -> None:
        self.manifest_data = self.manifest("b", "a")  # lane a is second: rotation gives claude
        self.config("roster:\n  - name: codex\n  - name: claude\n")
        out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s1", "total_cost_usd": 0.1})
        fake = {"code": 0, "stdout": out, "stderr": "", "timed_out": False, "retries": 0, "attempts": 1, "halted_overload": False,
                "results": [{"code": 0, "stdout": out, "stderr": ""}]}
        with mock.patch.object(supervisor, "invoke", return_value=fake):
            self.spawn()
        head = json.loads((self.runs / STAMP / HEAD_AGENTS_NAME).read_text(encoding="utf-8"))
        self.assertEqual(head["a"], "claude")
        status = {**self.status(), "agent": "codex"}  # what a sandboxed son can do: its lane dir is writable
        (self.lane_dir / STATUS_NAME).write_text(json.dumps(status), encoding="utf-8")
        with mock.patch.object(supervisor, "start_worker") as worker_start, mock.patch.object(supervisor, "invoke", return_value=fake):
            self.spawn(resume=True)
        worker_start.assert_not_called()
        self.assertEqual(self.status()["agent"], "claude")
        self.assertEqual(json.loads((self.runs / STAMP / HEAD_AGENTS_NAME).read_text(encoding="utf-8"))["a"], "claude")

    def test_resume_relaunches_the_recorded_agent_with_the_send_back(self) -> None:
        self.set_mode("quiet")
        self.spawn()
        (self.lane_dir / "send-back-1.md").write_text("fix the formatting\n", encoding="utf-8")
        self.set_mode("ok")
        result = self.spawn(resume=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(self.calls()), 2)
        prompt = (self.lane_dir / "worker-prompt.md").read_text(encoding="utf-8")
        self.assertIn((self.lane_dir / "send-back-1.md").resolve().as_posix(), prompt)
        self.assertEqual(self.status()["agent_source"], "resumed")


class UncontainedAgentTests(Rig):
    """Every eligible configured builder may take a lane: a non-Claude agent runs its own builder command with its own flags and
    no harness OS sandbox, and no owner approval is needed."""

    ROSTER: str = "roster:\n  - name: claude\n  - name: codex\n  - name: muse\n"

    def setUp(self) -> None:
        super().setUp()
        self.install("muse")

    def test_a_builder_without_its_own_sandbox_is_eligible_and_launch_plan_accepts_it(self) -> None:
        manifest = self.manifest("a", a="muse")
        picked = self.pick(manifest, "a")
        self.assertIn("muse", picked["eligible"])
        self.assertNotIn("muse", {s["name"] for s in picked["skipped"]})
        worktree = self.root / "wt"
        worktree.mkdir()
        (self.runs / STAMP / "a").mkdir(parents=True)
        plan = worker.launch_plan(manifest, "a", "muse", "", worktree, self.repo, self.runs.resolve(), None)
        self.assertTrue(plan["argv"])


class ProposalOnlyBuilderTests(Rig):
    """A builder whose profile returns a proposal as text (builderOutput: proposal) cannot finish a lane, so it never rotates in."""

    ROSTER: str = "roster:\n  - name: claude\n  - name: gemini\n"

    def setUp(self) -> None:
        super().setUp()
        self.install("agy")

    def test_a_proposal_only_builder_is_skipped_even_when_pinned(self) -> None:
        picked = self.pick(self.manifest("a", "b", b="gemini"), "b")
        self.assertEqual((picked["agent"], picked["eligible"]), ("claude", ["claude"]))
        reasons = {s["name"]: s["reason"] for s in picked["skipped"]}
        self.assertIn("proposal-only", reasons["gemini"])


if __name__ == "__main__":
    unittest.main()
