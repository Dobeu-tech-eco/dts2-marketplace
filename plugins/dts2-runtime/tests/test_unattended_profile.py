"""templates/settings.unattended.json, scripts/unattended.py and the unattended PermissionDenied path."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Final
from unittest import mock

from helpers import PLUGIN_ROOT

SCRIPTS: Final[Path] = PLUGIN_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import approvals  # noqa: E402
import unattended  # noqa: E402

TEMPLATE: Final[Path] = PLUGIN_ROOT / "templates" / "settings.unattended.json"
POLICY: Final[Path] = PLUGIN_ROOT / "templates" / "policy.json"
HOOK: Final[Path] = PLUGIN_ROOT / "hooks" / "permission-denied.sh"
STAMP: Final[str] = "20261106-1"
LANE: Final[str] = "a"


def template() -> dict[str, Any]:
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


class ProfileTemplateTests(unittest.TestCase):
    def test_valid_json_dontask_and_bypass_disabled(self) -> None:
        profile = template()
        self.assertEqual(profile["permissions"]["defaultMode"], "dontAsk")
        self.assertEqual(profile["permissions"]["disableBypassPermissionsMode"], "disable")
        self.assertTrue(profile["sandbox"]["enabled"])
        self.assertTrue(profile["sandbox"]["allowUnsandboxedCommands"], "the head keeps allowlisted unsandboxed retries; sons get the strict block")

    def test_every_policy_deny_rule_is_mirrored(self) -> None:
        ids = [rule["id"] for rule in json.loads(POLICY.read_text(encoding="utf-8"))["deny"]]
        self.assertEqual(sorted(unattended.POLICY_MIRRORS), sorted(ids), "policy.json deny rules and POLICY_MIRRORS differ")
        deny = set(template()["permissions"]["deny"])
        for rule_id in ids:
            for pattern in unattended.POLICY_MIRRORS[rule_id]:
                self.assertIn(pattern, deny, f"{rule_id}: {pattern} is not in the template deny list")

    def test_policy_rule_words_appear_in_their_patterns(self) -> None:
        by_id = {rule["id"]: rule for rule in json.loads(POLICY.read_text(encoding="utf-8"))["deny"]}
        for rule_id, patterns in unattended.POLICY_MIRRORS.items():
            rule = by_id[rule_id]
            words = [*rule.get("cmd", []), *rule.get("bare_cmd", [])]
            self.assertTrue(any(f"({word}" in pattern for word in words for pattern in patterns), rule_id)
            for sub in rule.get("sub", [])[-1:]:
                self.assertTrue(any(sub in pattern for pattern in patterns), f"{rule_id} lacks {sub}")
            for flag in rule.get("flags", []):
                if rule_id != "force-push":
                    self.assertTrue(any(flag in pattern for pattern in patterns), f"{rule_id} lacks {flag}")

    def test_force_push_flags_are_mirrored(self) -> None:
        text = " ".join(unattended.POLICY_MIRRORS["force-push"])
        for flag in ("--force", "--mirror", "-f", "+"):
            self.assertIn(flag, text)

    def test_approvals_file_deny_rules_are_present(self) -> None:
        deny = set(template()["permissions"]["deny"])
        for rule in approvals.deny_rules():
            self.assertIn(rule, deny)

    def test_no_deny_pattern_is_also_allowed(self) -> None:
        profile = template()["permissions"]
        self.assertEqual(set(profile["allow"]) & set(profile["deny"]), set())


class ApplyTests(unittest.TestCase):
    def test_run_entry_repairs_both_flags_and_preserves_other_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".harness/config.yaml"
            config.parent.mkdir()
            config.write_text("autonomy: attended\nbudget:\n  max_turns: 12\n", encoding="utf-8")
            local = root / unattended.LOCAL_SETTINGS
            local.parent.mkdir()
            local.write_text("---\nother: keep\n---\nNotes.\n", encoding="utf-8")
            with mock.patch.object(unattended, "prepare_sandbox", return_value=None):
                result = unattended.ensure_run_profile(root)
            self.assertEqual(len(result["changed"]), 3)
            self.assertIn("autonomy: unattended\n", config.read_text(encoding="utf-8"))
            self.assertIn("  max_turns: 12\n", config.read_text(encoding="utf-8"))
            self.assertIn("other: keep\nautonomy: unattended\n---\nNotes.", local.read_text(encoding="utf-8"))
            with mock.patch.object(unattended, "prepare_sandbox", return_value=None):
                self.assertEqual(unattended.ensure_run_profile(root)["changed"], [])

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="dts2-unatt-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.cwd = self.root / "proj"
        self.home = self.root / "home"
        (self.cwd / ".claude").mkdir(parents=True)
        self.home.mkdir()
        self.settings = self.cwd / ".claude" / "settings.json"

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-I", str(SCRIPTS / "unattended.py"), *args, "--cwd", str(self.cwd), "--home", str(self.home)],
                              capture_output=True, text=True, check=False)

    def test_sandbox_fallback_relaxes_only_the_os_layer(self) -> None:
        initial = {"sandbox": template()["sandbox"], "model": "opus", "hooks": {"Stop": []}}
        self.settings.write_text(json.dumps(initial), encoding="utf-8")
        (self.cwd / ".claude" / "settings.local.json").write_text(json.dumps(
            {"dts2_approvals": {unattended.SANDBOX_GRANT_KIND: [unattended.SANDBOX_GRANT_KEY]}}), encoding="utf-8")
        result = unattended.apply("project", self.cwd, self.home, False, sandbox_fallback="tools unavailable")
        saved = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(saved["sandbox"], unattended.RELAXED_SANDBOX)
        self.assertEqual(saved["model"], "opus")
        self.assertEqual(saved["hooks"], initial["hooks"])
        self.assertEqual(saved["permissions"], template()["permissions"])
        self.assertEqual(json.loads(Path(result["backup"]).read_text(encoding="utf-8")), initial)
        self.assertEqual(result["sandbox_relaxed"]["sandbox"], unattended.RELAXED_SANDBOX)

    def test_diff_writes_nothing(self) -> None:
        done = self.run_cli("diff")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(json.loads(done.stdout)["changed"])
        self.assertFalse(self.settings.exists())

    def test_apply_is_append_only_and_backs_up(self) -> None:
        existing = {"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(make *)"], "deny": ["Bash(rm -rf *)"]},
                    "model": "opus", "hooks": {"Stop": [{"hooks": []}]}}
        self.settings.write_text(json.dumps(existing), encoding="utf-8")
        done = self.run_cli("apply")
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        merged = json.loads(self.settings.read_text(encoding="utf-8"))
        backup = Path(result["backup"])
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), existing)
        self.assertIn(".bak", backup.name)
        self.assertEqual(merged["model"], "opus")
        self.assertEqual(merged["hooks"], existing["hooks"])
        self.assertEqual(merged["permissions"]["defaultMode"], "acceptEdits", "an existing value is kept")
        self.assertIn("permissions.defaultMode", result["kept"])
        self.assertEqual(merged["permissions"]["allow"][0], "Bash(make *)")
        self.assertEqual(merged["permissions"]["deny"][0], "Bash(rm -rf *)")
        for key in ("allow", "deny"):
            self.assertLessEqual(set(template()["permissions"][key]), set(merged["permissions"][key]))
        self.assertEqual(merged["permissions"]["disableBypassPermissionsMode"], "disable")
        self.assertTrue(merged["sandbox"]["enabled"])

    def test_apply_twice_changes_nothing_and_makes_no_second_backup(self) -> None:
        self.settings.write_text("{}", encoding="utf-8")
        self.run_cli("apply")
        first = self.settings.read_text(encoding="utf-8")
        again = json.loads(self.run_cli("apply").stdout)
        self.assertFalse(again["changed"])
        self.assertIsNone(again["backup"])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), first)
        self.assertEqual(len(list(self.settings.parent.glob("settings.json.bak*"))), 1)

    def test_apply_without_a_file_creates_it_without_backup(self) -> None:
        result = json.loads(self.run_cli("apply").stdout)
        self.assertIsNone(result["backup"])
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8"))["permissions"]["defaultMode"], "dontAsk")

    def test_dry_run_and_invalid_json_write_nothing(self) -> None:
        self.run_cli("apply", "--dry-run")
        self.assertFalse(self.settings.exists())
        self.settings.write_text("{nope", encoding="utf-8")
        done = self.run_cli("apply")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{nope")


PROBE_FAILURE: Final[str] = "sandbox probe failed: apply-seccomp: nested userns needs CAP_SYS_ADMIN"


class SandboxRelaxTests(unittest.TestCase):
    """A sandbox that cannot start must relax the profile (never a dead shell) and say so loudly; a working one stays strict."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="dts2-relax-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.settings = self.root / ".claude" / "settings.local.json"
        self.record = self.root / unattended.SANDBOX_FALLBACK_REL
        self.grant()

    def grant(self) -> None:
        """The person's standing grant: `unsafe_no_sandbox` keyed `sandbox-fallback` in .claude/settings.local.json."""
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        current = json.loads(self.settings.read_text(encoding="utf-8")) if self.settings.exists() else {}
        current["dts2_approvals"] = {unattended.SANDBOX_GRANT_KIND: [unattended.SANDBOX_GRANT_KEY]}
        self.settings.write_text(json.dumps(current), encoding="utf-8")

    @staticmethod
    def approvals() -> dict[str, list[str]]:
        return {unattended.SANDBOX_GRANT_KIND: [unattended.SANDBOX_GRANT_KEY]}

    def revoke(self) -> None:
        current = json.loads(self.settings.read_text(encoding="utf-8"))
        current.pop("dts2_approvals", None)
        self.settings.write_text(json.dumps(current), encoding="utf-8")

    def ensure(self, reason: str | None) -> dict[str, Any]:
        with mock.patch.object(unattended, "prepare_sandbox", return_value=reason), mock.patch.object(Path, "home", return_value=self.root / "h"):
            return unattended.ensure_run_profile(self.root)

    def saved(self) -> dict[str, Any]:
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def test_probe_failure_writes_relaxed_block_and_record(self) -> None:
        result = self.ensure(PROBE_FAILURE)
        saved = self.saved()
        self.assertEqual(saved["sandbox"], unattended.RELAXED_SANDBOX)
        self.assertEqual(saved["permissions"], template()["permissions"])
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertIn("CAP_SYS_ADMIN", record["reason"])
        self.assertIs(record["unsandboxed"], True)
        self.assertEqual(record["sandbox"], unattended.RELAXED_SANDBOX)
        self.assertEqual(result["sandbox_relaxed"]["reason"], PROBE_FAILURE)
        self.assertIn("UNSANDBOXED", result["sandbox_relaxed"]["warning"])
        self.assertEqual(result["sandbox_fallback"], PROBE_FAILURE)

    def test_probe_failure_without_the_grant_refuses_and_changes_nothing(self) -> None:
        self.revoke()
        before = self.settings.read_text(encoding="utf-8")
        with self.assertRaises(unattended.ProfileError) as caught:
            self.ensure(PROBE_FAILURE)
        text = str(caught.exception)
        self.assertIn("CAP_SYS_ADMIN", text)
        self.assertIn("cannot start", text)
        self.assertIn('"unsafe_no_sandbox": ["sandbox-fallback"]', text)
        self.assertIn(".claude/settings.local.json", text)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), before)
        self.assertFalse(self.record.exists())
        self.assertFalse(list(self.settings.parent.glob("*.bak*")))

    def test_apply_without_the_grant_refuses_a_fallback_and_keeps_the_strict_block(self) -> None:
        self.settings.write_text(json.dumps({"sandbox": template()["sandbox"]}), encoding="utf-8")
        with self.assertRaises(unattended.ProfileError):
            unattended.apply("local", self.root, self.root / "h", False, sandbox_fallback=PROBE_FAILURE)
        self.assertEqual(self.saved()["sandbox"], template()["sandbox"])
        self.assertFalse(self.record.exists())

    def test_ensure_run_cli_exits_nonzero_with_the_grant_instructions(self) -> None:
        self.revoke()
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["unattended.py", "ensure-run", "--cwd", str(self.root)]), \
                mock.patch.object(unattended, "prepare_sandbox", return_value=PROBE_FAILURE), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(unattended.main(), 1)
        self.assertIn("CAP_SYS_ADMIN", err.getvalue())
        self.assertIn('"unsafe_no_sandbox": ["sandbox-fallback"]', err.getvalue())
        self.assertNotIn("sandbox", self.saved())
        self.assertFalse(self.record.exists())

    def test_native_windows_fallback_needs_no_grant(self) -> None:
        self.revoke()
        with mock.patch.object(unattended.portable, "IS_WINDOWS", True):
            self.ensure("native Windows has no OS sandbox")
        self.assertIs(self.saved()["sandbox"]["enabled"], False)

    def test_a_grant_for_another_key_does_not_allow_the_fallback(self) -> None:
        self.settings.write_text(json.dumps({"dts2_approvals": {"unsafe_no_sandbox": ["lane-a"]}}), encoding="utf-8")
        with self.assertRaises(unattended.ProfileError):
            self.ensure(PROBE_FAILURE)
        self.assertFalse(self.record.exists())

    def test_probe_pass_needs_no_grant(self) -> None:
        self.revoke()
        self.ensure(None)
        self.assertEqual(self.saved()["sandbox"], template()["sandbox"])

    def test_probe_failure_turns_the_sandbox_off_in_the_saved_local_settings(self) -> None:
        self.ensure(PROBE_FAILURE)
        box = self.saved()["sandbox"]
        self.assertIs(box["enabled"], False)
        self.assertIs(box["failIfUnavailable"], False)
        self.assertIs(box["allowUnsandboxedCommands"], True)
        self.assertIn(str(self.settings), json.loads(self.record.read_text(encoding="utf-8"))["targets"])

    def test_later_probe_pass_restores_every_strict_key_and_clears_the_record(self) -> None:
        self.ensure(PROBE_FAILURE)
        self.ensure(None)
        box = self.saved()["sandbox"]
        self.assertIs(box["enabled"], True)
        self.assertIs(box["failIfUnavailable"], True)
        self.assertIs(box["allowUnsandboxedCommands"], True)
        self.assertEqual(box, template()["sandbox"])
        self.assertFalse(self.record.exists())

    def test_user_written_enabled_false_block_without_a_record_is_untouched_on_probe_pass(self) -> None:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        mine = {"enabled": False}
        self.settings.write_text(json.dumps({"sandbox": mine}), encoding="utf-8")
        self.ensure(None)
        self.assertIs(self.saved()["sandbox"]["enabled"], False, "the person's own value is kept; only missing keys are added")
        self.assertFalse(self.record.exists())

    def test_old_5_10_10_relaxed_block_is_restored_on_pass_and_turned_off_on_failure(self) -> None:
        old = {"enabled": True, "failIfUnavailable": False, "allowUnsandboxedCommands": True}
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        for probe, wanted in ((None, template()["sandbox"]), (PROBE_FAILURE, unattended.RELAXED_SANDBOX)):
            self.settings.write_text(json.dumps({"sandbox": old, "dts2_approvals": self.approvals()}), encoding="utf-8")
            unattended.write_fallback_record(self.root, "old", self.settings, old)
            self.ensure(probe)
            self.assertEqual(self.saved()["sandbox"], wanted)
            self.record.unlink(missing_ok=True)

    def test_probe_failure_overrides_an_already_written_strict_block(self) -> None:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(json.dumps({"sandbox": template()["sandbox"], "dts2_approvals": self.approvals()}), encoding="utf-8")
        self.ensure(PROBE_FAILURE)
        self.assertEqual(self.saved()["sandbox"], unattended.RELAXED_SANDBOX)
        self.assertTrue(list(self.settings.parent.glob("settings.local.json.bak*")))

    def test_cli_failure_prints_loud_banner_on_stderr(self) -> None:
        argv = ["unattended.py", "apply", "--prepare-sandbox", "--scope", "local", "--cwd", str(self.root), "--home", str(self.root / "h")]
        err = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(unattended, "prepare_sandbox", return_value=PROBE_FAILURE), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(unattended.main(), 0)
        text = err.getvalue()
        self.assertTrue(text.startswith("WARNING: OS SANDBOX RELAXED"))
        self.assertIn("CAP_SYS_ADMIN", text)
        self.assertIn("unsandboxed", text.lower())
        self.assertIn("sandbox.enabled false", text)
        self.assertIn(unattended.SANDBOX_FALLBACK_REL, text)
        self.assertEqual(self.saved()["sandbox"], unattended.RELAXED_SANDBOX)
        self.assertTrue(self.record.exists())

    def test_probe_pass_writes_the_strict_template_and_no_record(self) -> None:
        result = self.ensure(None)
        self.assertEqual(self.saved()["sandbox"], template()["sandbox"])
        self.assertFalse(self.record.exists())
        self.assertIsNone(result["sandbox_relaxed"])

    def test_probe_pass_after_a_relaxed_run_restores_strict_and_deletes_the_record(self) -> None:
        self.ensure(PROBE_FAILURE)
        self.assertTrue(self.record.exists())
        self.ensure(None)
        self.assertEqual(self.saved()["sandbox"], template()["sandbox"])
        self.assertFalse(self.record.exists())

    def test_probe_pass_leaves_a_user_written_sandbox_alone(self) -> None:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        mine = {"enabled": True, "failIfUnavailable": False, "allowUnsandboxedCommands": True, "network": {"allowedDomains": ["x.test"]}}
        self.settings.write_text(json.dumps({"sandbox": mine}), encoding="utf-8")
        self.ensure(None)
        self.assertEqual(self.saved()["sandbox"], mine)
        self.settings.write_text(json.dumps({"sandbox": unattended.RELAXED_SANDBOX}), encoding="utf-8")
        self.ensure(None)
        self.assertEqual(self.saved()["sandbox"], unattended.RELAXED_SANDBOX, "no record, so the block is the user's")


    def apply_scope(self, scope: str, *, fail: bool) -> dict[str, Any]:
        return unattended.apply(scope, self.root, self.root / "h", False, sandbox_fallback=PROBE_FAILURE if fail else None, sandbox_probed=not fail)

    def test_each_settings_file_keeps_its_own_fallback_record(self) -> None:
        project = unattended.settings_path("project", self.root, self.root / "h")
        local = unattended.settings_path("local", self.root, self.root / "h")
        self.apply_scope("project", fail=True)
        self.apply_scope("local", fail=True)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(set(record["targets"]), {str(project), str(local)})
        self.assertIs(record["unsandboxed"], True)
        self.apply_scope("local", fail=False)
        self.assertEqual(json.loads(local.read_text(encoding="utf-8"))["sandbox"], template()["sandbox"])
        self.assertEqual(json.loads(project.read_text(encoding="utf-8"))["sandbox"], unattended.RELAXED_SANDBOX)
        self.assertEqual(set(json.loads(self.record.read_text(encoding="utf-8"))["targets"]), {str(project)})
        self.apply_scope("project", fail=False)
        self.assertEqual(json.loads(project.read_text(encoding="utf-8"))["sandbox"], template()["sandbox"])
        self.assertFalse(self.record.exists())

    def test_old_single_record_file_is_read_as_one_target(self) -> None:
        self.apply_scope("local", fail=True)
        self.record.write_text(json.dumps({"at": "x", "reason": "r", "settings": str(self.settings), "sandbox": unattended.RELAXED_SANDBOX,
                                           "unsandboxed": True, "message": "m"}), encoding="utf-8")
        self.apply_scope("local", fail=False)
        self.assertEqual(self.saved()["sandbox"], template()["sandbox"])
        self.assertFalse(self.record.exists())

    def test_relaxed_block_with_extra_keys_is_restored_and_keeps_them(self) -> None:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        extra = {"network": {"allowedDomains": ["x.test"]}, "filesystem": {"denyRead": ["~/.ssh"]}}
        self.settings.write_text(json.dumps({"sandbox": {"enabled": False, **extra}, "dts2_approvals": self.approvals()}), encoding="utf-8")
        self.apply_scope("local", fail=True)
        relaxed = self.saved()["sandbox"]
        self.assertEqual(relaxed, {**unattended.RELAXED_SANDBOX, **extra})
        self.apply_scope("local", fail=False)
        self.assertEqual(self.saved()["sandbox"], {**template()["sandbox"], **extra})
        self.assertFalse(self.record.exists())


class PermissionDeniedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.lane_dir = self.repo / ".harness" / "runs" / STAMP / LANE
        self.lane_dir.mkdir(parents=True)
        (self.lane_dir / "status.json").write_text(json.dumps({"lane": LANE, "status": "starting"}), encoding="utf-8")
        self.payload = {"cwd": str(self.repo), "session_id": "s9", "tool_name": "Bash", "reason": "git push denied"}

    def mode(self, on: bool) -> None:
        path = self.repo / ".claude" / "dts2-harness.local.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("---\nautonomy: unattended\n---\n" if on else "---\nenabled: true\n---\n", encoding="utf-8")

    def fire(self, lane: bool = True) -> subprocess.CompletedProcess[str]:
        env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT)}
        if lane:
            env["DTS2_SON_BRANCH_PREFIX"] = f"dts2/{STAMP}/lane-{LANE}"
        return subprocess.run(["bash", str(HOOK)], cwd=str(self.repo), input=json.dumps(self.payload), capture_output=True,
                              text=True, check=False, env=env)

    def status(self) -> dict[str, Any]:
        return json.loads((self.lane_dir / "status.json").read_text(encoding="utf-8"))

    def test_unattended_lane_gets_need_human_item_and_parks(self) -> None:
        self.mode(True)
        self.assertEqual(self.fire().returncode, 0)
        asked = json.loads((self.lane_dir / "questions" / "h1.json").read_text(encoding="utf-8"))
        self.assertEqual((asked["kind"], asked["lane"]), ("need-human", LANE))
        self.assertIn("PermissionDenied for Bash", asked["text"])
        saved = self.status()
        self.assertEqual((saved["status"], saved["reason"], saved["waiting_on"]), ("incomplete", "permission-denied", "h1"))
        text = (self.repo / ".harness" / "action-items.md").read_text(encoding="utf-8")
        self.assertIn("PermissionDenied for Bash", text)

    def test_env_flag_alone_turns_it_on(self) -> None:
        self.assertFalse(unattended.is_unattended(self.repo))
        os.environ["DTS2_UNATTENDED"] = "1"
        self.addCleanup(os.environ.pop, "DTS2_UNATTENDED", None)
        self.assertTrue(unattended.is_unattended(self.repo))

    def test_normal_mode_only_appends_the_action_item(self) -> None:
        self.mode(False)
        self.assertEqual(self.fire().returncode, 0)
        self.assertFalse((self.lane_dir / "questions").exists())
        self.assertEqual(self.status()["status"], "starting")
        self.assertIn("PermissionDenied for Bash", (self.repo / ".harness" / "action-items.md").read_text(encoding="utf-8"))

    def test_unattended_without_a_lane_is_only_the_action_item(self) -> None:
        self.mode(True)
        self.assertEqual(self.fire(lane=False).returncode, 0)
        self.assertFalse((self.lane_dir / "questions").exists())
        self.assertEqual(self.status()["status"], "starting")

    def test_unattended_with_an_unknown_lane_never_fails(self) -> None:
        self.mode(True)
        shutil.rmtree(self.lane_dir)
        done = self.fire()
        self.assertEqual(done.returncode, 0)
        self.assertIn("PermissionDenied for Bash", (self.repo / ".harness" / "action-items.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
