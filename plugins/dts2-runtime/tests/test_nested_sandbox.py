"""A head session that already runs inside the Claude Code sandbox (T3 Code on macOS): ensure-run must not lock it out of
unsandboxed retries, a nested probe failure is named as such, and lane preflight does not ask a son env to reach the remote."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Final
from unittest import mock

from helpers import PLUGIN_ROOT

sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
import doctor  # noqa: E402
import son_launch  # noqa: E402
import unattended  # noqa: E402
from lanes import supervisor  # noqa: E402

STAMP: Final[str] = "20261218-1"
NESTED: Final[str] = ("sandbox probe failed: sandbox-exec exit 71: sandbox-exec: sandbox_apply: Operation not permitted")
MACHINE: Final[str] = "sandbox probe failed: bwrap exit 1: bwrap: setting up uid map: Permission denied"
LEGACY_HEAD_BLOCK: Final[dict[str, bool]] = {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False}
GRANT: Final[dict[str, list[str]]] = {unattended.SANDBOX_GRANT_KIND: [unattended.SANDBOX_GRANT_KEY]}
PASSED: Final[dict[str, Any]] = {"code": 0, "stdout": "", "stderr": ""}


def template_sandbox() -> dict[str, Any]:
    block: dict[str, Any] = json.loads(unattended.TEMPLATE.read_text(encoding="utf-8"))["sandbox"]
    return block


class Repo(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="dts2-nested-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.local = self.root / ".claude" / "settings.local.json"
        self.local.parent.mkdir(parents=True)
        self.record = self.root / unattended.SANDBOX_FALLBACK_REL

    def write_local(self, settings: dict[str, Any]) -> None:
        self.local.write_text(json.dumps(settings), encoding="utf-8")

    def saved(self) -> dict[str, Any]:
        settings: dict[str, Any] = json.loads(self.local.read_text(encoding="utf-8"))
        return settings

    def ensure(self, reason: str | None) -> dict[str, Any]:
        with mock.patch.object(unattended, "prepare_sandbox", return_value=reason), \
                mock.patch.object(unattended.portable, "IS_WINDOWS", False), \
                mock.patch.object(Path, "home", return_value=self.root / "h"):
            return unattended.ensure_run_profile(self.root)


class HeadKeepsUnsandboxedRetries(Repo):
    """The strict son block (allowUnsandboxedCommands false) belongs in the per-son --settings, not in a file the head reads."""

    def test_template_lets_the_head_retry_allowlisted_commands_outside_the_sandbox(self) -> None:
        box = template_sandbox()
        self.assertIs(box["enabled"], True)
        self.assertIs(box["failIfUnavailable"], True)
        self.assertIs(box["allowUnsandboxedCommands"], True)

    def test_ensure_run_writes_a_head_block_that_allows_unsandboxed_retries(self) -> None:
        self.ensure(None)
        self.assertIs(self.saved()["sandbox"]["allowUnsandboxedCommands"], True)
        self.assertEqual(self.saved()["permissions"]["defaultMode"], "dontAsk")

    def test_ensure_run_repairs_the_block_an_older_harness_wrote(self) -> None:
        self.write_local({"sandbox": dict(LEGACY_HEAD_BLOCK), "model": "opus"})
        preview = unattended.diff("local", self.root, self.root / "h")
        self.assertTrue(preview["changed"])
        self.assertIn("sandbox.allowUnsandboxedCommands", preview["repaired"])
        self.assertNotIn("sandbox.allowUnsandboxedCommands", preview["kept"])
        result = unattended.apply("local", self.root, self.root / "h", False)
        self.assertEqual(result["repaired"]["sandbox.allowUnsandboxedCommands"], {"was": False, "now": True})
        saved = self.saved()
        self.assertEqual(saved["sandbox"], template_sandbox())
        self.assertEqual(saved["model"], "opus")

    def test_a_person_written_strict_block_with_extra_keys_is_kept(self) -> None:
        mine = {**LEGACY_HEAD_BLOCK, "network": {"allowedDomains": ["x.test"]}}
        self.write_local({"sandbox": mine})
        self.ensure(None)
        self.assertEqual(self.saved()["sandbox"], mine)

    def test_sons_still_get_the_strict_block_in_their_own_settings(self) -> None:
        manifest = {"stamp": STAMP, "lanes": [{"id": "a"}]}
        with mock.patch.object(son_launch.portable, "IS_WINDOWS", False):
            box = son_launch.son_settings(self.root, manifest, "a", self.root)["sandbox"]
        self.assertIs(box["enabled"], True)
        self.assertIs(box["failIfUnavailable"], True)
        self.assertIs(box["allowUnsandboxedCommands"], False)


class NestedProbe(Repo):
    def test_the_macos_nested_signature_is_recognized(self) -> None:
        self.assertTrue(doctor.nested_sandbox(NESTED, platform="darwin"))
        self.assertFalse(doctor.nested_sandbox(MACHINE, platform="linux"))
        self.assertFalse(doctor.nested_sandbox(None, platform="darwin"))

    def test_ensure_run_names_the_nesting_and_never_offers_the_sandbox_off_grant(self) -> None:
        self.write_local({"dts2_approvals": GRANT})
        before = self.local.read_text(encoding="utf-8")
        with mock.patch.object(unattended, "nested_sandbox", return_value=True), \
                self.assertRaises(unattended.ProfileError) as caught:
            self.ensure(NESTED)
        text = str(caught.exception)
        self.assertIn("inside", text)
        self.assertIn("allowUnsandboxedCommands", text)
        self.assertNotIn("unsafe_no_sandbox", text)
        self.assertEqual(self.local.read_text(encoding="utf-8"), before, "a working sandbox is never turned off")
        self.assertFalse(self.record.exists())


class Preflight(Repo):
    def setUp(self) -> None:
        super().setUp()
        self.runs = self.root / ".harness" / "runs"
        (self.runs / STAMP).mkdir(parents=True)

    def preflight(self, fallback: str | None, nested: bool = False) -> dict[str, Any]:
        def fake_run(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            code = 128 if "ls-remote" in argv else 0  # a son env without the keychain helper cannot read the remote
            return subprocess.CompletedProcess(argv, code, "", "terminal prompts disabled")

        with mock.patch.object(supervisor.portable, "IS_WINDOWS", False), \
                mock.patch.object(supervisor, "prepare_sandbox", return_value=fallback), \
                mock.patch.object(supervisor, "nested_sandbox", return_value=nested), \
                mock.patch.object(supervisor, "invoke", return_value=PASSED), \
                mock.patch.object(supervisor, "claude_version", return_value=None), \
                mock.patch.object(supervisor, "auth_problem", return_value=None), \
                mock.patch.object(supervisor, "head_push_problem", return_value=None), \
                mock.patch.object(supervisor.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(Path, "home", return_value=self.root / "h"), \
                contextlib.redirect_stderr(io.StringIO()):
            return supervisor.preflight(self.runs, STAMP, self.root)

    def test_preflight_does_not_need_the_son_env_to_reach_the_remote(self) -> None:
        report = self.preflight(None)
        self.assertFalse([p for p in report["problems"] if "ls-remote" in p or "son env" in p], report["problems"])

    def test_nested_probe_fails_preflight_with_its_own_text_and_changes_nothing(self) -> None:
        self.write_local({"sandbox": template_sandbox(), "dts2_approvals": GRANT})
        before = self.local.read_text(encoding="utf-8")
        report = self.preflight(NESTED, nested=True)
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["problems"]), 1)
        self.assertIn("allowUnsandboxedCommands", report["problems"][0])
        self.assertNotIn("unsafe_no_sandbox", report["problems"][0])
        self.assertEqual(self.local.read_text(encoding="utf-8"), before)
        self.assertFalse(self.record.exists())


if __name__ == "__main__":
    unittest.main()
