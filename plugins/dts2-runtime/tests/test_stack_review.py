"""stack_review.py: the ship-checkpoint gate for Claude Code's `/code-review --stack`, Claude leads only."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Final
from unittest import mock

from helpers import PLUGIN_ROOT
from skill_text import read_rel

sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
import stack_review  # noqa: E402

SCRIPT: Final[Path] = PLUGIN_ROOT / "scripts" / "stack_review.py"
BASE_REF: Final[str] = "refs/dts2/20261222-120000/base"
GIT_ENV: Final[dict[str, str]] = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True,
                          env={**os.environ, **GIT_ENV})
    return done.stdout.strip()


def commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name + "\n", encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


class StackReviewGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp: Path = Path(tempfile.mkdtemp())
        self.repo: Path = self.tmp / "repo"
        self.home: Path = self.tmp / "home"
        self.repo.mkdir()
        self.home.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, "a.txt")
        self.fake_claude: Path = self.tmp / "fake_claude.py"
        self.set_claude_version("2.1.352 (Claude Code)")
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "DTS2_CLAUDE_BIN": str(self.fake_claude)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_claude_version(self, text: str, code: int = 0) -> None:
        self.fake_claude.write_text(f"import sys\nprint({text!r})\nsys.exit({code})\n", encoding="utf-8")

    def set_lead(self, provider: str) -> None:
        local: Path = self.repo / ".claude" / "dts2-harness.local.md"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(f"---\nlead_provider: {provider}\n---\n", encoding="utf-8")

    def stack_run(self) -> None:
        """feature-a is open and unmerged; the run branches from it and pins its base there."""
        git(self.repo, "switch", "-q", "-c", "feature-a")
        commit(self.repo, "b.txt")
        git(self.repo, "update-ref", BASE_REF, "HEAD")
        git(self.repo, "switch", "-q", "-c", "dts2/20261222-120000/main")
        commit(self.repo, "c.txt")

    def flat_run(self) -> None:
        """The run branches straight from main."""
        git(self.repo, "update-ref", BASE_REF, "HEAD")
        git(self.repo, "switch", "-q", "-c", "dts2/20261222-120000/main")
        commit(self.repo, "c.txt")

    def check(self) -> dict[str, Any]:
        return stack_review.check(self.repo, BASE_REF)

    def test_runs_on_a_stack_with_a_claude_lead(self) -> None:
        self.stack_run()
        result: dict[str, Any] = self.check()
        self.assertTrue(result["run"], result)
        self.assertEqual(result["reason"], "stacked")
        self.assertEqual(result["command"], "/code-review --stack")
        self.assertEqual(result["lead"], "claude")
        self.assertEqual(result["default_branch"], "main")

    def test_default_lead_is_claude(self) -> None:
        self.stack_run()
        self.assertEqual(self.check()["lead"], "claude")

    def test_explicit_claude_lead_runs(self) -> None:
        self.set_lead("claude")
        self.stack_run()
        self.assertTrue(self.check()["run"])

    def test_other_leads_skip(self) -> None:
        self.stack_run()
        for provider in ("codex", "gemini", "grok"):
            with self.subTest(provider=provider):
                self.set_lead(provider)
                result: dict[str, Any] = self.check()
                self.assertFalse(result["run"])
                self.assertEqual(result["reason"], "lead-not-claude")

    def test_flat_run_skips(self) -> None:
        self.flat_run()
        result: dict[str, Any] = self.check()
        self.assertFalse(result["run"])
        self.assertEqual(result["reason"], "not-stacked")
        self.assertFalse(result["stacked"])

    def test_merged_parent_is_no_longer_a_stack(self) -> None:
        self.stack_run()
        git(self.repo, "switch", "-q", "main")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "merge feature-a", "feature-a")
        self.assertEqual(self.check()["reason"], "not-stacked")

    def test_remote_default_wins_over_stale_local_main(self) -> None:
        """A parent merged on origin counts as merged even when local main is behind."""
        self.stack_run()
        git(self.repo, "update-ref", "refs/remotes/origin/main", "feature-a")
        self.assertEqual(self.check()["reason"], "not-stacked")

    def test_old_claude_skips(self) -> None:
        self.stack_run()
        self.set_claude_version("2.1.351 (Claude Code)")
        result: dict[str, Any] = self.check()
        self.assertFalse(result["run"])
        self.assertEqual(result["reason"], "claude-too-old")
        self.assertEqual(result["min_version"], "2.1.352")

    def test_newer_claude_runs(self) -> None:
        self.stack_run()
        self.set_claude_version("2.2.0 (Claude Code)")
        self.assertTrue(self.check()["run"])

    def test_unknown_claude_version_skips(self) -> None:
        self.stack_run()
        for text, code in (("no version here", 0), ("2.1.400", 1)):
            with self.subTest(text=text, code=code):
                self.set_claude_version(text, code)
                self.assertEqual(self.check()["reason"], "claude-version-unknown")

    def test_missing_claude_binary_skips(self) -> None:
        self.stack_run()
        with mock.patch.dict(os.environ, {"DTS2_CLAUDE_BIN": str(self.tmp / "no-such-claude")}):
            self.assertEqual(self.check()["reason"], "claude-version-unknown")

    def add_skill(self, base: Path, name: str) -> Path:
        skill: Path = base / ".claude" / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
        return skill

    def test_companion_code_review_falls_back_to_the_review_alias(self) -> None:
        """First contact installs a code-review companion skill; the bundled skill is then reached as /review."""
        self.stack_run()
        for base in (self.repo, self.home):
            with self.subTest(base=base.name):
                skill: Path = self.add_skill(base, "code-review")
                result: dict[str, Any] = self.check()
                self.assertTrue(result["run"], result)
                self.assertEqual(result["command"], "/review --stack")
                skill.unlink()
                skill.parent.rmdir()

    def test_legacy_and_nested_commands_shadow_the_bundled_skill(self) -> None:
        """A `.claude/commands/**/<name>.md` file, or a skill in a nested `.claude`, also answers `/<name>`."""
        self.stack_run()
        cases: tuple[Path, ...] = (
            self.repo / ".claude" / "commands" / "code-review.md",
            self.home / ".claude" / "commands" / "code-review.md",
            self.repo / ".claude" / "commands" / "team" / "code-review.md",
            self.repo / "packages" / "web" / ".claude" / "commands" / "code-review.md",
            self.repo / "packages" / "web" / ".claude" / "skills" / "code-review" / "SKILL.md",
        )
        for path in cases:
            with self.subTest(path=str(path.relative_to(self.tmp))):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("---\ndescription: x\n---\n", encoding="utf-8")
                result: dict[str, Any] = self.check()
                self.assertTrue(result["run"], result)
                self.assertEqual(result["command"], "/review --stack")
                path.unlink()

    def test_legacy_commands_on_both_names_skip(self) -> None:
        self.stack_run()
        for name in ("code-review", "review"):
            path: Path = self.repo / ".claude" / "commands" / f"{name}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n", encoding="utf-8")
        result: dict[str, Any] = self.check()
        self.assertFalse(result["run"])
        self.assertEqual(result["reason"], "code-review-shadowed")

    def test_both_names_shadowed_skips(self) -> None:
        self.stack_run()
        self.add_skill(self.repo, "code-review")
        self.add_skill(self.home, "review")
        result: dict[str, Any] = self.check()
        self.assertFalse(result["run"])
        self.assertEqual(result["reason"], "code-review-shadowed")

    def test_settings_that_hide_the_bundled_skill_skip(self) -> None:
        self.stack_run()
        cases: tuple[tuple[Path, dict[str, Any]], ...] = (
            (self.home / ".claude" / "settings.json", {"disableBundledSkills": True}),
            (self.repo / ".claude" / "settings.json", {"skillOverrides": {"code-review": "off"}}),
            (self.repo / ".claude" / "settings.local.json", {"skillOverrides": {"review": "user-invocable-only"}}),
        )
        for path, data in cases:
            with self.subTest(path=path.name, data=data):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(self.check()["reason"], "code-review-hidden")
                path.unlink()
        visible: Path = self.repo / ".claude" / "settings.json"
        visible.write_text(json.dumps({"skillOverrides": {"code-review": "name-only"}}), encoding="utf-8")
        self.assertTrue(self.check()["run"])

    def test_unpushed_commits_on_local_main_are_not_a_stack(self) -> None:
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        commit(self.repo, "local-only.txt")
        self.flat_run()
        self.assertEqual(self.check()["reason"], "not-stacked")

    def test_run_from_integration_branch_is_not_a_stack(self) -> None:
        git(self.repo, "switch", "-q", "-c", "dev")
        commit(self.repo, "dev.txt")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
        self.flat_run()
        self.assertEqual(self.check()["reason"], "not-stacked")

    def test_master_default_without_origin_head(self) -> None:
        git(self.repo, "branch", "-m", "main", "master")
        self.stack_run()
        result: dict[str, Any] = self.check()
        self.assertEqual(result["default_branch"], "master")
        self.assertTrue(result["run"], result)

    def test_origin_head_names_the_default(self) -> None:
        git(self.repo, "branch", "-m", "main", "trunk")
        git(self.repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.stack_run()
        result: dict[str, Any] = self.check()
        self.assertEqual(result["default_branch"], "trunk")
        self.assertTrue(result["run"], result)

    def test_uncommitted_run_on_a_stack_still_runs(self) -> None:
        """With builders sharing the tree, the run's work can be uncommitted; the base still decides."""
        git(self.repo, "switch", "-q", "-c", "feature-a")
        commit(self.repo, "b.txt")
        git(self.repo, "update-ref", BASE_REF, "HEAD")
        git(self.repo, "switch", "-q", "-c", "dts2/20261222-120000/main")
        (self.repo / "b.txt").write_text("changed\n", encoding="utf-8")
        self.assertTrue(self.check()["run"])

    def test_missing_base_ref_skips(self) -> None:
        self.flat_run()
        git(self.repo, "update-ref", "-d", BASE_REF)
        result: dict[str, Any] = self.check()
        self.assertFalse(result["run"])
        self.assertEqual(result["reason"], "stack-unknown")

    def test_unsafe_base_is_refused(self) -> None:
        self.stack_run()
        self.assertEqual(stack_review.check(self.repo, "--output=x")["reason"], "stack-unknown")

    def test_cli_prints_json(self) -> None:
        self.stack_run()
        done = subprocess.run([sys.executable, str(SCRIPT), "check", "--repo", str(self.repo), "--base", BASE_REF],
                              capture_output=True, text=True, check=False, env=dict(os.environ))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(json.loads(done.stdout)["run"])


class StackReviewText(unittest.TestCase):
    def test_ship_phase_runs_the_gate_before_commit(self) -> None:
        text: str = read_rel("skills/run/phase-4-ship.md")
        self.assertIn("**Stack review (Claude lead only).**", text)
        self.assertIn('stack_review.py" check --repo . --base refs/dts2/<stamp>/base', text)
        self.assertIn("/code-review --stack", text)
        self.assertIn("Stack review skipped: <reason>.", text)
        self.assertIn(".harness/runs/<stamp>/code-review-stack.md", text)
        self.assertLess(text.index("**Companion gates.**"), text.index("**Stack review (Claude lead only).**"))

    def test_discipline_names_the_rule(self) -> None:
        self.assertIn("/code-review --stack", read_rel("templates/discipline.md"))

    def test_docs_list_the_script(self) -> None:
        for doc in ("docs/INVENTORY.md", "docs/COMMANDS.md"):
            self.assertIn("`stack_review.py`", read_rel(doc), doc)


if __name__ == "__main__":
    unittest.main()


class UntrackedRuleTests(unittest.TestCase):
    def test_ship_text_counts_untracked_files_as_the_runs(self) -> None:
        text: str = read_rel("skills/run/phase-4-ship.md")
        self.assertIn("git ls-files --others --exclude-standard", text)
        self.assertIn("`changed_lines`", text)
