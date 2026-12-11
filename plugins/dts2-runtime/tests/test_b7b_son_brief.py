"""B1 (son): son mode has its own brief of about 4 KB, built from a template by scripts/briefs.py."""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Final
from unittest.mock import patch

from helpers import PLUGIN_ROOT

sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
import briefs  # noqa: E402
import guard  # noqa: E402
from son_launch import SON_LEASE_EPOCH, SON_MARKER, SON_RUNS_DIR, write_scope  # noqa: E402

TEMPLATE: Final[Path] = PLUGIN_ROOT / "templates" / "son-brief.md"
BRIEFS: Final[Path] = PLUGIN_ROOT / "scripts" / "briefs.py"
LANES: Final[Path] = PLUGIN_ROOT / "scripts" / "lanes.py"
MANIFEST: Final[dict[str, Any]] = {
    "stamp": "20261105-1", "base": "abc1234", "scope": "single",
    "lanes": [{"id": "a", "item": "S1", "files": ["src/b.py", "src/a.py"], "ids": {}, "depends_on": ["z"], "tier": "standard"}],
}


class SonBriefTests(unittest.TestCase):
    def test_template_is_about_four_kilobytes(self) -> None:
        size: int = len(TEMPLATE.read_bytes())
        self.assertTrue(3000 <= size <= 4600, size)

    def test_brief_carries_the_lane_fields(self) -> None:
        text: str = briefs.son_brief(MANIFEST, "a", 3)
        self.assertNotIn("{{", text)
        for needle in ("20261105-1", "lane-a", "dts2/20261105-1/lane-a", "epoch: 3", "src/a.py", "src/b.py", "MAX_BUNDLE: 5",
                       "S1", "abc1234", "pr-open", "questions/", "report.md"):
            self.assertIn(needle, text)
        self.assertLessEqual(text.index("src/a.py"), text.index("src/b.py"))

    def test_brief_has_absolute_paths_and_no_shell_variables(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dts2-brief-") as tmp:
            head = Path(tmp).resolve() / "head"
            runs = head / ".harness" / "runs"
            text: str = briefs.son_brief(MANIFEST, "a", 3, runs_dir=runs, cwd=head)
            for banned in ("$DTS2_SON_RUNS_DIR", "$DTS2_BUILDERS_DIR", "${CLAUDE_PLUGIN_ROOT}", "$"):
                self.assertNotIn(banned, text)
            self.assertIn(f"{runs.as_posix()}/20261105-1/a/", text)
            self.assertIn(f"{(Path(tmp).resolve() / 'head-dts2-a-builders').as_posix()}/<n>", text)

    def test_brief_stays_near_four_kilobytes(self) -> None:
        self.assertLessEqual(len(briefs.son_brief(MANIFEST, "a", 3).encode()), 4800)

    def test_unknown_lane_is_an_error(self) -> None:
        with self.assertRaises(briefs.BriefError):
            briefs.son_brief(MANIFEST, "zz", 1)

    def test_cli_writes_brief_md(self) -> None:
        root: Path = Path(tempfile.mkdtemp(prefix="dts2-brief-"))
        manifest: Path = root / "lanes.json"
        manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
        out: Path = root / "brief.md"
        done = subprocess.run([sys.executable, "-I", str(BRIEFS), "son-brief", str(manifest), "--lane", "a", "--epoch", "2",
                               "--out", str(out)], capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["bytes"], len(out.read_bytes()))
        self.assertIn("epoch: 2", out.read_text(encoding="utf-8"))

    def test_generated_heartbeat_from_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dts2-brief-") as tmp:
            root = Path(tmp)
            head, son = root / "head checkout", root / "son checkout"
            head.mkdir()
            git = ["git", "-C", str(head)]
            for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                    "commit", "--allow-empty", "-m", "initial"],
                         ["worktree", "add", "--detach", str(son), "HEAD"]):
                subprocess.run([*git, *args], capture_output=True, text=True, check=True)
            manifest = head / "lanes.json"
            manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
            stamp = str(MANIFEST["stamp"])
            folder = head / ".harness" / "runs" / stamp / "a"
            folder.mkdir(parents=True)
            (folder / "lease.json").write_text('{"epoch": 3}', encoding="utf-8")
            out = folder / "brief.md"
            subprocess.run([sys.executable, "-I", str(BRIEFS), "son-brief", str(manifest), "--lane", "a", "--epoch",
                            "3", "--out", str(out)], cwd=head, capture_output=True, text=True, check=True)
            line = next(line for line in out.read_text(encoding="utf-8").splitlines() if "lanes.py" in line and " heartbeat " in line)
            args = shlex.split(line.split("`")[1])[3:]
            run = subprocess.run([sys.executable, "-I", str(LANES), *args, "--turn", "5"],
                                 cwd=son, capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(run.stdout)["ok"])
            record = folder / "status.json"
            self.assertTrue(record.exists(), "generated heartbeat missed the head run")
            original = record.read_bytes()
            self.assertEqual(json.loads(original)["epoch"], 3)
            self.assertFalse((son / ".harness" / "runs").exists())
            stale_args = [*args[:args.index("--epoch") + 1], "2"]
            stale = subprocess.run([sys.executable, "-I", str(LANES), *stale_args, "--turn", "6"],
                                   cwd=son, capture_output=True, text=True, check=False)
            self.assertTrue(json.loads(stale.stdout)["stale"])
            self.assertEqual(record.read_bytes(), original)
            env = {**os.environ, SON_MARKER: "1", SON_RUNS_DIR: folder.parent.parent.as_posix(), SON_LEASE_EPOCH: "2"}
            lease = (folder / "lease.json").read_bytes()
            legacy = subprocess.run([sys.executable, "-I", str(LANES), "heartbeat", stamp, "--lane", "a", "--turn", "7"],
                                    cwd=son, env=env, capture_output=True, text=True, check=False)
            self.assertTrue(json.loads(legacy.stdout)["stale"])
            self.assertEqual(record.read_bytes(), original)
            self.assertEqual((folder / "lease.json").read_bytes(), lease)
            fallback = subprocess.run([sys.executable, "-I", str(LANES), "heartbeat", stamp, "--lane", "a", "--epoch", "3",
                                       "--turn", "7"], cwd=son, env=env, capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(fallback.stdout)["ok"])
            self.assertEqual(json.loads(record.read_bytes())["turn"], 7)
            self.assertFalse((son / ".harness" / "runs").exists())
            for explicit in ([], ["--runs-dir", ""]):
                invalid = subprocess.run([sys.executable, "-I", str(LANES), *explicit, "heartbeat", stamp, "--lane", "a"],
                                         cwd=son, env={**env, SON_RUNS_DIR: ""}, capture_output=True, text=True, check=False)
                self.assertEqual(invalid.returncode, 1)
                self.assertIn("run root must not be empty", json.loads(invalid.stdout)["error"])
            missing_env = {name: value for name, value in env.items() if name not in (SON_RUNS_DIR, SON_LEASE_EPOCH)}
            for explicit, error in (([], "absolute head run root"), (["--cwd", str(son)], "absolute head run root"),
                                    (["--runs-dir", env[SON_RUNS_DIR]], "lease epoch")):
                invalid = subprocess.run([sys.executable, "-I", str(LANES), *explicit, "heartbeat", stamp, "--lane", "a"],
                                         cwd=son, env=missing_env, capture_output=True, text=True, check=False)
                self.assertEqual(invalid.returncode, 1)
                self.assertIn(error, json.loads(invalid.stdout)["error"])
            self.assertFalse((son / stamp).exists())

    @unittest.skipIf(sys.platform == "win32", "son Bash path checks use POSIX shell syntax")
    def test_son_guard_allows_only_its_launched_root_as_heartbeat_routing_data(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dts2-brief-") as tmp:
            head = Path(tmp).resolve() / ".claude" / "worktrees" / "head checkout"
            runs = (head / ".harness" / "runs").as_posix()
            brief = briefs.son_brief(MANIFEST, "a", 1, runs_dir=Path(runs))
            line = next(line for line in brief.splitlines() if "lanes.py" in line and " heartbeat " in line)
            rendered = line.split("`")[1]
            command = shlex.split(rendered)
            with patch.dict(os.environ, {SON_RUNS_DIR: runs, "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT)}):
                payload = {"tool_name": "Bash", "tool_input": {"command": rendered}}
                self.assertIsNone(guard.son_denial(payload, "lane-a"))
                other = [*command[:4], str(head.parent / "other"), *command[5:]]
                payload["tool_input"]["command"] = shlex.join(other)
                self.assertIsNotNone(guard.son_denial(payload, "lane-a"))
                payload["tool_input"]["command"] = shlex.join([*command, "--reason", str(head / "settings.json")])
                self.assertIsNotNone(guard.son_denial(payload, "lane-a"))

    def test_custom_run_root_cannot_overlap_a_shared_write_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dts2-brief-") as tmp:
            head, son = Path(tmp) / "head", Path(tmp) / "son"
            head.mkdir()
            son.mkdir()
            for runs in (head / ".harness" / "cache" / "runs", son / "runs"):
                with self.subTest(runs=runs), self.assertRaisesRegex(ValueError, "overlaps a sandbox write path"):
                    write_scope(MANIFEST, "a", head, son, runs_dir=runs)

    def test_shared_run_commands_do_not_inherit_the_son_heartbeat_root(self) -> None:
        spec = importlib.util.spec_from_file_location("marketplace_lanes_cli", LANES)
        assert spec is not None and spec.loader is not None
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        with tempfile.TemporaryDirectory(prefix="dts2-brief-") as tmp:
            son, head_runs = Path(tmp) / "son", Path(tmp) / "head" / "runs"
            with patch.dict(os.environ, {SON_MARKER: "1", SON_RUNS_DIR: str(head_runs), SON_LEASE_EPOCH: "1"}):
                for command, options in (
                    ("builder", ["--lane", "a", "--section", "1", "--branch", "builder", "--status", sorted(cli.BUILDER_STATUSES)[0]]),
                    ("call", ["--label", "panel"]),
                ):
                    args = cli.build_parser().parse_args(["--cwd", str(son), command, "s1", *options])
                    with self.subTest(command=command), patch.object(cli, "dispatch_run", return_value={"ok": True}) as dispatch:
                        self.assertTrue(cli.dispatch(args)["ok"])
                        dispatch.assert_called_once_with(args, son / ".harness" / "runs", son)

    @unittest.skipIf(sys.platform == "win32", "son Bash path checks use POSIX shell syntax")
    def test_son_can_write_its_own_handoff_under_a_protected_worktree(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dts2-brief-") as tmp:
            runs = Path(tmp).resolve() / ".claude" / "worktrees" / "head" / ".harness" / "runs"
            lane = runs / "s1" / "a"
            with patch.dict(os.environ, {SON_RUNS_DIR: str(runs)}):
                for path, allowed in ((lane / "report.md", True), (lane / "questions" / "1.md", True),
                                      (lane / "merge-go.md", False), (runs / "s1" / "b" / "report.md", False)):
                    payload = {"tool_name": "Write", "tool_input": {"file_path": str(path)}}
                    with self.subTest(path=path):
                        self.assertEqual(guard.son_denial(payload, "dts2/s1/lane-a") is None, allowed)
                for raw in (f"{lane}/./report.md", f"{lane}//report.md"):
                    payload = {"tool_name": "Write", "tool_input": {"file_path": raw}}
                    self.assertIsNotNone(guard.son_denial(payload, "dts2/s1/lane-a"))


if __name__ == "__main__":
    unittest.main()
