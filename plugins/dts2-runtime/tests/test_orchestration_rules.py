"""Contracts for Rule 9 (orchestration) and Rule 10 (branches, worktrees, PRs)."""
from __future__ import annotations

import unittest
from pathlib import Path
from typing import Final

from helpers import PLUGIN_ROOT

DISCIPLINE: Final[Path] = PLUGIN_ROOT / "templates" / "discipline.md"
RUN_SKILL: Final[Path] = PLUGIN_ROOT / "skills" / "run"
BUILDER: Final[Path] = PLUGIN_ROOT / "agents" / "builder.md"
LEAD: Final[Path] = PLUGIN_ROOT / "agents" / "lead.md"
LOCAL_TEMPLATE: Final[Path] = PLUGIN_ROOT / "templates" / "dts2-harness.local.md"
PUBLISHER: Final[str] = "Dobeu Tech Solutions LLC"
ONBOARD: Final[Path] = PLUGIN_ROOT / "skills" / "onboard" / "SKILL.md"
PERSONAL_STRINGS: Final[tuple[str, ...]] = (
    "Jeremy", "Neptune", "07753", "Unique Staffing", "Dobeu Tech Solutions LLC",
    "Bal" + "dor",  # split so this public tree has no literal employer name
)
SUFFIXES: Final[frozenset[str]] = frozenset({".md", ".py", ".sh"})  # G-77: scripts and hooks are scanned too
# Scripts, hooks and skills must not hard-code the org that owns the marketplace; they read it from plugin.json or the git remote.
ORG_STRINGS: Final[tuple[str, ...]] = ("Dobeu-tech-eco",)
ORG_SUFFIXES: Final[frozenset[str]] = frozenset({".py", ".sh"})


def _read(path: Path) -> str:
    if path.is_dir():
        return "\n".join(f.read_text(encoding="utf-8") for f in sorted(path.glob("*.md")))
    return path.read_text(encoding="utf-8")


class OrchestrationRulesTests(unittest.TestCase):
    def assert_contains(self, path: Path, phrases: list[str]) -> None:
        text: str = _read(path)
        for phrase in phrases:
            self.assertIn(phrase, text, f"{path.name} is missing: {phrase}")

    def test_discipline_rules(self) -> None:
        self.assert_contains(DISCIPLINE, [
            "Rule 9", "Rule 10", "Lead thinks, workers type", "Worker contract",
            "Ruling: <what> — <why> — <cost if wrong>", "review-pr", "git worktree remove",
        ])

    def test_run_skill_isolation_and_review_mode(self) -> None:
        self.assert_contains(RUN_SKILL, [
            "## Isolation (Rule 10)", "dts2/<stamp>/main-b<n>", ".harness/wt/<n>/",
            "## review-pr mode", "gh pr checkout", "one tier up",
            "Every dispatch names a model AND an effort (Rule 9.2).",
        ])

    def test_agents_and_template(self) -> None:
        self.assert_contains(BUILDER, ["Worker contract"])
        self.assert_contains(LEAD, ["Rules: follow .harness/discipline.md"])
        self.assert_contains(LOCAL_TEMPLATE, ["one worktree per builder"])
        self.assert_contains(ONBOARD, ["review-pr"])

    def test_no_person_specific_content(self) -> None:
        for path in PLUGIN_ROOT.rglob("*"):
            if not path.is_file() or path.suffix not in SUFFIXES or path.name == Path(__file__).name:
                continue
            if path.suffix != ".md" and "tests" in path.relative_to(PLUGIN_ROOT).parts[:1]:
                continue  # test code names the strings it checks for; shipped scripts and hooks may not
            text: str = path.read_text(encoding="utf-8", errors="ignore")
            for needle in PERSONAL_STRINGS:
                if path == PLUGIN_ROOT / "README.md" and needle in (PUBLISHER, "Jeremy"):
                    continue  # the plugin README names its publisher and the author's note; skills, agents, scripts and hooks may not
                self.assertNotIn(needle, text, f"{path} contains {needle}")

    def test_no_hard_coded_org_in_code_or_skills(self) -> None:
        for path in PLUGIN_ROOT.rglob("*"):
            if not path.is_file() or path.name == Path(__file__).name or "tests" in path.relative_to(PLUGIN_ROOT).parts[:1]:
                continue
            in_skills: bool = path.suffix == ".md" and "skills" in path.relative_to(PLUGIN_ROOT).parts[:1]
            if path.suffix not in ORG_SUFFIXES and not in_skills:
                continue
            text: str = path.read_text(encoding="utf-8", errors="ignore")
            for needle in ORG_STRINGS:
                self.assertNotIn(needle, text, f"{path} contains {needle}")


if __name__ == "__main__":
    unittest.main()
