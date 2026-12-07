"""Green merge: any agent (local, Claude cloud, Codex cloud, Copilot agent, Cursor agent) may merge its own PR into a protected
base without a merge-go.md when the PR is named by number, the command pins the live head, every required check is green and
nothing is auto-armed or deleted. The path keys on CI state, never on which agent runs. No network: gh is a fake script
behind DTS2_GH_BIN."""
from __future__ import annotations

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

PLUGIN_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
import guard  # noqa: E402

SHA: Final[str] = "a" * 40
OTHER_SHA: Final[str] = "b" * 40
FAKE_GH: Final[str] = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
cfg = json.load(open(os.environ["FAKE_GH_CONFIG"]))
if args[:2] == ["pr", "view"]:
    out = None
elif args[:1] == ["api"] and args[1].startswith("repos/o/r/pulls/") and "/files" in args[1]:
    out = cfg.get("files")
elif args[:1] == ["api"] and args[1].startswith("repos/o/r/pulls/"):
    out = cfg.get("pull")
elif args[:1] == ["api"] and "/check-runs" in args[1]:
    out = cfg.get("check_runs")
elif args[:1] == ["api"] and args[1].endswith("/status"):
    out = cfg.get("status")
elif args[:1] == ["api"] and "/rules/branches/" in args[1]:
    out = cfg.get("rules")
else:
    out = None
if out is None:
    sys.exit(1)
print(json.dumps(out))
'''
RULES: Final[list[dict[str, Any]]] = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
    {"context": "test (3.12)"}, {"context": "lint"}]}}]
GREEN: Final[dict[str, Any]] = {"check_runs": [{"name": "test (3.12)", "conclusion": "success"}, {"name": "lint", "conclusion": "success"}]}
NO_STATUS: Final[dict[str, Any]] = {"statuses": []}
REST_MERGE: Final[str] = "gh api -X PUT repos/o/r/pulls/7/merge -f merge_method=merge -f sha="


class GreenMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo: Path = Path(tempfile.mkdtemp(prefix="dts2-greenmerge-")).resolve()
        self.addCleanup(shutil.rmtree, self.repo, True)
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/o/r.git"], check=True)
        self.gh: Path = self.repo / "fake_gh.py"
        self.gh.write_text(FAKE_GH, encoding="utf-8")
        self.config: Path = self.repo / "fake_gh.json"
        self.set_gh()

    def set_gh(self, **config: Any) -> None:
        base: dict[str, Any] = {"pull": {"base": {"ref": "main"}, "head": {"sha": SHA}}, "rules": RULES,
                                "check_runs": GREEN, "status": NO_STATUS, "files": [{"filename": "src/app.py"}]}
        self.config.write_text(json.dumps({**base, **config}), encoding="utf-8")

    def decide(self, command: str, env: dict[str, str] | None = None) -> str | None:
        merged = {"DTS2_GH_BIN": str(self.gh), "FAKE_GH_CONFIG": str(self.config), "CLAUDE_CODE_REMOTE": "", "DTS2_GREEN_MERGE": "",
                  **(env or {})}
        with mock.patch.dict(os.environ, merged):
            return guard.decide({"tool_name": "Bash", "tool_input": {"command": command}}, "merge", self.repo)

    def test_rest_merge_pinned_and_green_is_allowed(self) -> None:
        self.assertIsNone(self.decide(REST_MERGE + SHA))
        self.assertIsNone(self.decide(f"gh api -X PUT repos/o/r/pulls/7/merge --raw-field sha={SHA}"))

    def test_gh_pr_merge_pinned_and_green_is_allowed(self) -> None:
        self.assertIsNone(self.decide(f"gh pr merge 7 --squash --match-head-commit {SHA}"))
        self.assertIsNone(self.decide(f"gh pr merge 7 --merge --match-head-commit={SHA}"))
        self.assertIsNone(self.decide(f"gh pr merge https://github.com/o/r/pull/7 --merge --match-head-commit {SHA}"))
        self.assertIsNone(self.decide(f"gh -R o/r pr merge 7 --merge --match-head-commit {SHA}"))

    def test_no_agent_env_is_needed(self) -> None:
        for command in (REST_MERGE + SHA, f"gh pr merge 7 --squash --match-head-commit {SHA}"):
            for env in ({}, {"CLAUDE_CODE_REMOTE": "true"}, {"CLAUDE_CODE_REMOTE": "false"}, {"CODEX_CLOUD": "1", "CURSOR_AGENT": "1"}):
                with self.subTest(command=command, env=env):
                    self.assertIsNone(self.decide(command, env))

    def test_green_merge_can_be_switched_off(self) -> None:
        for off in ("0", "false", "off", "OFF", "False"):
            for env in ({}, {"CLAUDE_CODE_REMOTE": "true"}):
                with self.subTest(off=off, env=env):
                    self.assertIn("no merge-go.md", str(self.decide(REST_MERGE + SHA, {**env, "DTS2_GREEN_MERGE": off})))
        self.assertIsNone(self.decide(REST_MERGE + SHA, {"DTS2_GREEN_MERGE": "1"}))

    def test_missing_or_wrong_pin_is_denied(self) -> None:
        self.assertIn("pin the PR head", str(self.decide("gh api -X PUT repos/o/r/pulls/7/merge -f merge_method=merge")))
        self.assertIn("pin the PR head", str(self.decide("gh pr merge 7 --squash")))
        self.assertIn("pin the PR head", str(self.decide("gh pr merge 7 --match-head-commit abc1234")))
        self.assertIn("not the PR head", str(self.decide(REST_MERGE + OTHER_SHA)))
        self.assertIn("not the PR head", str(self.decide(f"gh pr merge 7 --match-head-commit {OTHER_SHA}")))

    def test_required_checks_must_all_be_green(self) -> None:
        cases: dict[str, dict[str, Any]] = {
            "failing": {"check_runs": {"check_runs": [{"name": "test (3.12)", "conclusion": "failure"}, {"name": "lint", "conclusion": "success"}]}},
            "pending": {"check_runs": {"check_runs": [{"name": "test (3.12)", "conclusion": "success"}, {"name": "lint", "conclusion": None}]}},
            "missing": {"check_runs": {"check_runs": [{"name": "test (3.12)", "conclusion": "success"}]}},
        }
        for label, config in cases.items():
            self.set_gh(**config)
            with self.subTest(label):
                self.assertIn("not green", str(self.decide(REST_MERGE + SHA)))
                self.assertIn("not green", str(self.decide(f"gh pr merge 7 --match-head-commit {SHA}")))

    def test_no_required_checks_is_denied(self) -> None:
        self.set_gh(rules=[])
        self.assertIn("no required status checks", str(self.decide(REST_MERGE + SHA)))

    def test_auto_admin_and_delete_branch_are_denied(self) -> None:
        pin = f"--match-head-commit {SHA}"
        for flag, word in (("--auto", "auto-merge"), ("--auto=true", "auto-merge"), ("--admin", "--admin"),
                           ("--delete-branch", "--delete-branch"), ("-d", "--delete-branch"), ("-sd", "--delete-branch")):
            with self.subTest(flag):
                self.assertIn(word, str(self.decide(f"gh pr merge 7 {flag} {pin}")))

    def test_branch_selector_is_denied(self) -> None:
        self.assertIsNotNone(self.decide(f"gh pr merge feat --match-head-commit {SHA}"))
        self.assertIsNotNone(self.decide(f"gh pr merge --match-head-commit {SHA}"))
        self.assertIn("by number or URL", str(guard.green_merge_refusal("feat", "", self.repo, "main", SHA, SHA, [], False)))

    def test_ref_deletion_is_always_denied(self) -> None:
        for env in ({}, {"CLAUDE_CODE_REMOTE": "true"}, {"DTS2_GREEN_MERGE": "0"}):
            with self.subTest(env=env):
                self.assertIn("never deletes a ref", str(self.decide("gh api -X DELETE repos/o/r/git/refs/heads/feat", env)))
                self.assertIn("never deletes a ref", str(self.decide("gh api --method DELETE repos/o/r/git/refs/tags/v1", env)))
        self.assertIsNotNone(self.decide("git push origin :feat"))
        self.assertIsNotNone(self.decide("git push --delete origin feat"))

    def test_force_push_and_direct_protected_push_stay_refused(self) -> None:
        self.assertIn("force-push", str(self.decide("git push --force origin feat")))
        self.assertIsNotNone(self.decide("git push origin HEAD:main"))

    def test_unprotected_base_is_allowed_as_before(self) -> None:
        self.set_gh(pull={"base": {"ref": "feat-x"}, "head": {"sha": SHA}}, rules=[])
        self.assertIsNone(self.decide("gh api -X PUT repos/o/r/pulls/7/merge -f merge_method=merge"))
        self.assertIsNone(self.decide("gh pr merge 7 --squash"))

    def test_rest_facts_fail_closed(self) -> None:
        self.set_gh(pull=None)
        self.assertIn("cannot tell which branch", str(self.decide(REST_MERGE + SHA)))
        self.set_gh(pull={"base": {}, "head": {}})
        self.assertIn("cannot tell which branch", str(self.decide(REST_MERGE + SHA)))
        self.assertIn("cannot tell which branch", str(self.decide("gh pr merge feat --squash")))

    def test_slug_of_url_styles(self) -> None:
        for url in ("https://github.com/o/r", "https://github.com/o/r.git", "git@github.com:o/r.git", "git@github.com:o/r",
                    "http://local-proxy:8080/git/o/r", "http://local-proxy:8080/git/o/r.git", "ssh://git@github.com/o/r.git"):
            with self.subTest(url):
                self.assertEqual(guard.slug_of_url(url), "o/r")
        for bad in ("", "https://github.com/", "https://github.com/o/r r", "o"):
            with self.subTest(bad):
                self.assertIsNone(guard.slug_of_url(bad))

    def test_pr_facts_reads_rest_with_each_repo_source(self) -> None:
        env = {"DTS2_GH_BIN": str(self.gh), "FAKE_GH_CONFIG": str(self.config)}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(guard.pr_facts("7", self.repo), ("main", SHA))
            self.assertEqual(guard.pr_facts("7", self.repo, "o/r"), ("main", SHA))
            self.assertEqual(guard.pr_facts("https://github.com/o/r/pull/7", self.repo), ("main", SHA))
            self.assertEqual(guard.pr_facts("7", self.repo, "o/r;rm"), (None, None))
            self.assertEqual(guard.pr_facts("feat", self.repo), (None, None))
        subprocess.run(["git", "-C", str(self.repo), "remote", "set-url", "origin", "http://127.0.0.1:1/git/o/r"], check=True)
        with mock.patch.dict(os.environ, env):
            self.assertEqual(guard.pr_facts("7", self.repo), ("main", SHA))

    def test_sensitive_paths_are_denied_on_both_routes(self) -> None:
        commands = (REST_MERGE + SHA, f"gh pr merge 7 --squash --match-head-commit {SHA}")
        for path in (".github/workflows/test.yml", "plugins/x/templates/policy.json", ".env.production", "db/migrations/001.sql"):
            self.set_gh(files=[{"filename": "src/app.py"}, {"filename": path}])
            for command in commands:
                with self.subTest(path=path, command=command):
                    self.assertIn("sensitive path", str(self.decide(command)))
        self.set_gh(files=[{"filename": "src/app.py", "previous_filename": ".github/workflows/old.yml"}])
        self.assertIn("sensitive path", str(self.decide(REST_MERGE + SHA)))

    def test_ordinary_files_are_allowed(self) -> None:
        self.set_gh(files=[{"filename": "src/app.py"}, {"filename": "docs/README.md"}])
        for command in (REST_MERGE + SHA, f"gh pr merge 7 --squash --match-head-commit {SHA}"):
            self.assertIsNone(self.decide(command))

    def test_unreadable_or_possibly_truncated_file_list_is_denied(self) -> None:
        self.set_gh(files=None)
        self.assertIn("cannot read the files", str(self.decide(REST_MERGE + SHA)))
        self.set_gh(files={"message": "nope"})
        self.assertIn("cannot read the files", str(self.decide(f"gh pr merge 7 --match-head-commit {SHA}")))
        self.set_gh(files=[{"filename": f"src/f{i}.py"} for i in range(100)])
        self.assertIn("cut short", str(self.decide(REST_MERGE + SHA)))

    def test_repo_slug_follows_gh_default_repo(self) -> None:
        git = ["git", "-C", str(self.repo)]
        subprocess.run([*git, "remote", "set-url", "origin", "https://github.com/fork/r.git"], check=True)
        subprocess.run([*git, "remote", "add", "upstream", "https://github.com/base/r.git"], check=True)
        self.assertEqual(guard.repo_slug("7", "", self.repo), "fork/r")
        subprocess.run([*git, "config", "remote.upstream.gh-resolved", "base"], check=True)
        self.assertEqual(guard.repo_slug("7", "", self.repo), "base/r")
        subprocess.run([*git, "config", "remote.upstream.gh-resolved", "other/thing"], check=True)
        self.assertEqual(guard.repo_slug("7", "", self.repo), "other/thing")
        self.assertEqual(guard.repo_slug("7", "x/y", self.repo), "x/y")

    def test_hook_denies_ref_delete_and_ignores_unrelated(self) -> None:
        def hook(command: str) -> subprocess.CompletedProcess[str]:
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
            return subprocess.run(["bash", str(PLUGIN_ROOT / "hooks" / "merge-guard.sh")], cwd=str(self.repo), input=payload,
                                  capture_output=True, text=True, check=False,
                                  env={**os.environ, "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT)})
        denied = hook("gh api -X DELETE repos/o/r/git/refs/heads/feat")
        self.assertIn('"permissionDecision": "deny"', denied.stdout)
        self.assertIn("never deletes a ref", denied.stdout)
        self.assertEqual(hook("ls").stdout, "")


if __name__ == "__main__":
    unittest.main()
