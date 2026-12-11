"""Supervisor preflight on a machine whose OS sandbox cannot start: the sandbox block is turned off and recorded, never deleted."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Final
from unittest import mock

from helpers import PLUGIN_ROOT

sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
import unattended  # noqa: E402
from lanes import supervisor  # noqa: E402

STAMP: Final[str] = "20261120-2"
FAILURE: Final[str] = "sandbox probe failed: uid_map Operation not permitted"
GRANT: Final[dict[str, list[str]]] = {unattended.SANDBOX_GRANT_KIND: [unattended.SANDBOX_GRANT_KEY]}
PASSED: Final[dict[str, Any]] = {"code": 0, "stdout": "", "stderr": ""}


def strict() -> dict[str, Any]:
    block: dict[str, Any] = json.loads(unattended.TEMPLATE.read_text(encoding="utf-8"))["sandbox"]
    return block


class PreflightSandboxRelax(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="dts2-prerelax-"))
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.runs = self.repo / ".harness" / "runs"
        (self.runs / STAMP).mkdir(parents=True)
        self.local = self.repo / ".claude" / "settings.local.json"
        self.local.parent.mkdir(parents=True)
        self.local.write_text(json.dumps({"sandbox": strict(), "model": "opus", "dts2_approvals": GRANT}), encoding="utf-8")
        self.record = self.repo / unattended.SANDBOX_FALLBACK_REL

    def preflight(self, fallback: str | None) -> tuple[dict[str, Any], str]:
        err = io.StringIO()
        with mock.patch.object(supervisor.portable, "IS_WINDOWS", False), \
                mock.patch.object(supervisor, "prepare_sandbox", return_value=fallback), \
                mock.patch.object(supervisor, "invoke", return_value=PASSED), \
                mock.patch.object(supervisor, "claude_version", return_value=None), \
                mock.patch.object(supervisor, "auth_problem", return_value=None), \
                mock.patch.object(supervisor, "push_access_problem", return_value=None), \
                mock.patch.object(supervisor, "head_push_problem", return_value=None), \
                mock.patch.object(Path, "home", return_value=self.repo / "h"), contextlib.redirect_stderr(err):
            return supervisor.preflight(self.runs, STAMP, self.repo), err.getvalue()

    def saved(self) -> dict[str, Any]:
        block: dict[str, Any] = json.loads(self.local.read_text(encoding="utf-8"))
        return block

    def test_failed_probe_relaxes_and_records_instead_of_deleting(self) -> None:
        report, stderr = self.preflight(FAILURE)
        self.assertEqual(report["sandbox_fallback"], FAILURE)
        self.assertEqual(self.saved()["sandbox"], unattended.RELAXED_SANDBOX)
        self.assertEqual(self.saved()["model"], "opus")
        self.assertIn(str(self.local), json.loads(self.record.read_text(encoding="utf-8"))["targets"])
        self.assertIn("relaxed (sandbox off)", stderr)
        ledger = (self.runs / STAMP / "model-ledger.jsonl").read_text(encoding="utf-8")
        self.assertIn("sandbox-fallback", ledger)

    def test_failed_probe_without_the_grant_fails_preflight_and_changes_nothing(self) -> None:
        self.local.write_text(json.dumps({"sandbox": strict(), "model": "opus"}), encoding="utf-8")
        before = self.local.read_text(encoding="utf-8")
        report, stderr = self.preflight(FAILURE)
        self.assertFalse(report["ok"])
        self.assertEqual(self.local.read_text(encoding="utf-8"), before)
        self.assertFalse(self.record.exists())
        self.assertEqual(len(report["problems"]), 1)
        self.assertIn("uid_map", report["problems"][0])
        self.assertIn('"unsafe_no_sandbox": ["sandbox-fallback"]', report["problems"][0])
        self.assertNotIn("relaxed (sandbox off)", stderr)

    def test_users_own_block_is_left_alone(self) -> None:
        mine = {"enabled": True, "network": {"allowedDomains": ["x.test"]}}
        self.local.write_text(json.dumps({"sandbox": mine, "dts2_approvals": GRANT}), encoding="utf-8")
        self.preflight(FAILURE)
        self.assertEqual(self.saved()["sandbox"], mine)
        self.assertFalse(self.record.exists())

    def test_later_passing_preflight_restores_the_strict_block(self) -> None:
        self.preflight(FAILURE)
        with mock.patch.object(supervisor, "sandbox_config", return_value={"enabled": False, "domains": []}):
            self.preflight(None)  # the recorded relaxed block is probed again even when the config says off
        self.assertEqual(self.saved()["sandbox"], strict())
        self.assertFalse(self.record.exists())

    def test_passing_preflight_leaves_a_users_enabled_false_block(self) -> None:
        self.local.write_text(json.dumps({"sandbox": {"enabled": False}}), encoding="utf-8")
        self.preflight(None)
        self.assertEqual(self.saved()["sandbox"], {"enabled": False})


if __name__ == "__main__":
    unittest.main()
