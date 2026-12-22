"""Text contracts for prompt and skill files: required phrases present, retired phrases absent.

Add one TestCase class per file under test. Each class mixes in TextContractMixin and calls
self.assert_contains(path, phrases) / self.assert_absent(path, phrases).
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import Final, Sequence

from helpers import PLUGIN_ROOT

AGENTS: Final[Path] = PLUGIN_ROOT / "agents"


def _read(path: Path) -> str:
    if path.is_dir():
        return "\n".join(f.read_text(encoding="utf-8") for f in sorted(path.glob("*.md")))
    return path.read_text(encoding="utf-8")


class TextContractMixin(unittest.TestCase):
    """Base with phrase assertions; not collected on its own because it defines no tests."""

    def assert_contains(self, path: Path, phrases: Sequence[str]) -> None:
        text: str = _read(path)
        missing: list[str] = [p for p in phrases if p not in text]
        self.assertEqual(missing, [], f"{path.name} is missing required phrases")

    def assert_absent(self, path: Path, phrases: Sequence[str]) -> None:
        text: str = _read(path)
        present: list[str] = [p for p in phrases if p in text]
        self.assertEqual(present, [], f"{path.name} contains retired phrases")


SUPABASE_ROUTE: Final[tuple[str, ...]] = (
    "dt:builder has no MCP tools", "supabase branches create", "supabase db query --linked",
    "supabase branches delete", "never `supabase branches get`", "prints keys",
    "resolves `-f` paths from the project root", "Initialising login role",
)


class LeadAgentTests(TextContractMixin):
    PATH: Final[Path] = AGENTS / "lead.md"

    def test_model_and_complexity_line(self) -> None:
        self.assert_contains(self.PATH, ["\nmodel: fable\n", "complexity: <mechanical|normal|design>"])

    def test_required_phrases(self) -> None:
        self.assert_contains(self.PATH, [
            "## Done", "Axes", "Skills table", "separate file sets", "### Builder 1",
            ".harness/end-state.md", ".harness/discipline.md", "roster.py", "coexist",
            "Team: <n> builders on separate file sets",
        ])

    def test_retired_phrases(self) -> None:
        self.assert_absent(self.PATH, ["Lane A", "Lane", "lane", "worktree", "Tier/Lanes"])


class ReviewerAgentTests(TextContractMixin):
    PATH: Final[Path] = AGENTS / "reviewer.md"

    def test_model_is_sonnet(self) -> None:
        self.assert_contains(self.PATH, ["\nmodel: sonnet\n"])

    def test_required_phrases(self) -> None:
        self.assert_contains(self.PATH, [
            "#### Preserve", "#### Fix", "#### Open questions", "0–4", "Never write fixes",
            "critique", "walkthrough-findings", "### Priorities", ".harness/review/screens/",
            "Impeccable critique report path", ".harness/review/critique-<stamp>.md",
            "The caller supplies the run stamp", "date +%Y%m%d-%H%M%S",
            "npm audit --json", "pip-audit --format json", "Issue / Impact / Evidence / Fix / Priority",
        ])


class VerifierAgentTests(TextContractMixin):
    PATH: Final[Path] = AGENTS / "verifier.md"

    def test_model_is_sonnet(self) -> None:
        self.assert_contains(self.PATH, ["\nmodel: sonnet\n"])

    def test_required_phrases(self) -> None:
        self.assert_contains(self.PATH, [
            "Walkthrough", ".harness/review/screens/", "no browser available", "dev_server",
            "ready_pattern", "python3 -m playwright", "npx playwright",
            "Walkthrough | SKIP | no browser available",
            "The caller supplies the run stamp", "date +%Y%m%d-%H%M%S",
        ])

    def test_pins_least_privilege_tools(self) -> None:
        self.assert_contains(self.PATH, ["tools: Read, Grep, Glob, Bash"])

    def test_head_guard(self) -> None:
        self.assert_contains(self.PATH, [
            "## HEAD guard", "git rev-parse HEAD", "at the start and again at the end",
            "| HEAD | PASS/MOVED | start <sha> / end <sha> |", "which commit each check ran against",
            "HEAD moved", "only for checks that cannot be attributed", "never a blanket BLOCKED",
        ])
        text: str = _read(self.PATH)
        self.assertLess(text.find("## HEAD guard"), text.find("## Checklist"))


class ScoutAgentTests(TextContractMixin):
    PATH: Final[Path] = AGENTS / "scout.md"

    def test_retired_phrases(self) -> None:
        self.assert_absent(self.PATH, ["Worktrees:"])

    def test_required_phrases(self) -> None:
        self.assert_contains(self.PATH, [
            "Harnesses:", "Marketing surface:", ".omc", ".flow", ".beads", ".conductor",
            ".agent", ".impeccable", ".agents", "AGENTS.md", "CLAUDE.md",
        ])


class SetupSkillContracts(TextContractMixin):
    PATH: Final[Path] = PLUGIN_ROOT / "skills" / "setup"

    def test_required_phrases(self) -> None:
        self.assert_contains(self.PATH, [
            "Paste any other repos", "what it serves", "context", "linked", "roster.py detect",
            "only Claude", "Continue anyway", "Clarity:", "end_state_threshold", "import",
            "coexist", "retire", "find-skills", "skill plan", "impeccable init",
            "serves component", "--scaffold-only", "pending approval",
        ])

    def test_retired_phrases(self) -> None:
        self.assert_absent(self.PATH, ["worktree"])

    def test_muse_login_wording(self) -> None:
        self.assert_contains(self.PATH, [
            "has no login check: gemini, grok, opencode, muse", "`muse login`",
        ])

    def test_round_order(self) -> None:
        text: str = _read(self.PATH)
        markers: list[str] = [
            "Round 1", "Round 2 ", "Round 2b", "Round 2c", "Round 3", "Round 4 ", "Round 4b",
            "Round 5", "## Part 2",
        ]
        positions: list[int] = [text.find(m) for m in markers]
        self.assertNotIn(-1, positions, "setup is missing a round heading")
        self.assertEqual(positions, sorted(positions), "setup rounds are out of order")


class LearnEnvironmentContracts(TextContractMixin):
    SKILL: Final[Path] = PLUGIN_ROOT / "skills" / "setup" / "learn-environment.md"
    ROUTER: Final[Path] = PLUGIN_ROOT / "skills" / "setup" / "SKILL.md"
    TEMPLATE: Final[Path] = PLUGIN_ROOT / "templates" / "dts2-harness.local.md"
    ONBOARD: Final[Path] = PLUGIN_ROOT / "skills" / "onboard" / "SKILL.md"
    OPTIONS: Final[tuple[str, ...]] = ("notebooklm", "gemini-notebook-api", "none")

    def test_setup_names_step_options_and_key(self) -> None:
        self.assert_contains(self.ROUTER, [
            "## Learn environment (optional, never blocks)", "Read `learn-environment.md` (same folder)",
        ])
        self.assert_contains(self.SKILL, [
            "learn_env: notebooklm | gemini-notebook-api | none",
            "notebooklm (recommended)", "uv tool install notebooklm-mcp-cli", "nlm login",
            "https://notebook.googleapis.com/mcp", "undocumented Google internal APIs",
            *[f"`{option}`" for option in self.OPTIONS],
        ])

    def test_setup_rules_explicit_yes_and_no_credentials(self) -> None:
        self.assert_contains(self.SKILL, [
            "only after an explicit yes", "user-scope MCP install outside this project",
            "Detect first", "claude mcp list", "Learn environment not installed",
            "No credentials", "never ask the user to paste a token into chat",
        ])

    def test_step_sits_after_personal_knowledge(self) -> None:
        text: str = _read(self.ROUTER)
        positions: list[int] = [
            text.find("## Personal knowledge"), text.find("## Learn environment"), text.find("## Mode"),
        ]
        self.assertNotIn(-1, positions)
        self.assertEqual(positions, sorted(positions), "Learn environment must follow Personal knowledge")

    def test_template_default_and_onboard_row(self) -> None:
        self.assert_contains(self.TEMPLATE, ["learn_env: notebooklm"])
        self.assert_contains(self.ONBOARD, ["Learn environment", "learn_env"])


class BuilderAgentTests(TextContractMixin):
    PATH: Final[Path] = AGENTS / "builder.md"

    def test_required_phrases(self) -> None:
        self.assert_contains(self.PATH, [
            "file set", "SECRET NEEDED: NAME — <what it unlocks> — <where consumed>",
            "never ask for or print its value", "not-configured path",
        ])

    def test_retired_phrases(self) -> None:
        self.assert_absent(self.PATH, ["lane", "Lane"])

    def test_supabase_cli_route(self) -> None:
        self.assert_contains(self.PATH, SUPABASE_ROUTE)


class RunSkillContracts(TextContractMixin):
    PATH: Final[Path] = PLUGIN_ROOT / "skills" / "run"
    ISOLATION_HEADING: Final[str] = "## Isolation (Rule 10)"

    def test_required_phrases(self) -> None:
        self.assert_contains(self.PATH, [
            "Plan checkpoint", "Ship checkpoint", "auto_learn", "provide now", "add later",
            "action-items.md", "add secret", "never print a value", "Finish pass", "Budget check",
            "roster.py probe", "costTier", "complexity", "frontier", "impeccable polish",
            "No end state yet", "evolve", "separate file sets", "Both checkpoints need a human",
            "escalate with what failed", "receipt",
            "Here is the plan, the done-criteria, and who does what. Approve, edit, or stop.",
            "Here is the receipt. Ship, fix the blocking items and re-check, or stop and revert.",
            "No end state yet; /dt:setup interviews to one.",
            "That changes the harness itself; use `/dt:evolve`.",
            "Cap at 5 rounds (1-3 Sonnet, 4-5 Opus via `delegate.py --fix-round N` `fixModel`). After 5, stop and escalate with what failed; record it in `.harness/state.md`.",
            "Finish pass skipped: Impeccable not installed (github.com/pbakaus/impeccable)",
            "Both checkpoints need a human. Headless runs stop at each and write what a human would have seen.",
            ".harness/review/critique-<stamp>.md", "ensure-ignored.py", "roster.py\" resolve",
            "test -n \"${NAME:-}\"", "gh secret set NAME", ".env.example", "deferred wiring",
            ".harness/handoff/<agent>/<n>.md", "templates/receipt.md", "## Decisions",
        ])

    def test_retired_phrases(self) -> None:
        self.assert_absent(self.PATH, ["Gate 1", "Gate 2"])

    def test_supabase_cli_route(self) -> None:
        self.assert_contains(self.PATH, SUPABASE_ROUTE)

    def test_dispatch_outcome_wording(self) -> None:
        self.assert_contains(self.PATH, [
            "Dropped: <agent> — <reason>", "classify --agent <name> --role <role> --exit-code <status>",
            "`dropForRun: true`", "unavailable (billing/quota)", "with the reset time when given",
            "Fallback: reviewer:security copilot -> grok (context budget)", "--usable <probe usable list>",
            "grok builders: edits allowed, no shell", "tell every codex builder `do not commit`",
            "the lead commits its work after review", "codex: `< /dev/null`",
        ])

    def test_prompts_travel_as_files(self) -> None:
        self.assert_contains(self.PATH, [
            ".harness/runs/<stamp>/prompts/", "--prompt-file <file>", "run its `shell` value as is",
            "Never paste the brief or the diff into a command line",
        ])
        self.assert_absent(self.PATH, ["with `{prompt}` replaced by", "`{prompt}` replaced by the review prompt"])

    def test_verifier_dispatch_mentions_head_guard(self) -> None:
        text: str = _read(self.PATH)
        block: str = text[text.find("## Phase 3 "):text.find("## Phase 3b")]
        for phrase in ("HEAD guard", "HEAD moved", "per check"):
            self.assertIn(phrase, block, phrase)

    def test_after_ship_commits_critique_report(self) -> None:
        text: str = _read(self.PATH / "phase-4-ship.md")
        after: str = text[text.find("## After ship"):]
        self.assertIn(".harness/review/critique-<stamp>.md", after)

    def test_gh_secret_presence_check(self) -> None:
        self.assert_contains(self.PATH, ["gh secret list | grep -qE '^NAME\\b'"])

    def test_ship_fills_receipt_approver(self) -> None:
        self.assert_contains(self.PATH, [
            "### Approved by", "git config user.name", "date +%Y-%m-%d", "replacing the template placeholder",
        ])

    def test_single_mode_text_has_no_worktree_or_lane(self) -> None:
        ops: str = _read(self.PATH / "operations.md")
        cut: int = ops.find(self.ISOLATION_HEADING)
        self.assertNotEqual(cut, -1, "run is missing the isolation heading")
        others: list[str] = [_read(p) for p in sorted(self.PATH.glob("*.md")) if p.name != "operations.md"]
        head: str = ("\n".join(others) + ops[:cut]).lower()
        self.assertNotIn("worktree", head)
        self.assertNotIn("lane", head)

    def test_review_order_walkthrough_before_reviewers(self) -> None:
        text: str = _read(self.PATH)
        phase3: int = text.find("## Phase 3")
        finish: int = text.find("## Phase 3b")
        self.assertTrue(-1 < phase3 < finish, "run needs Phase 3 then Phase 3b")
        block: str = text[phase3:finish]
        self.assertLess(block.find("walkthrough"), block.find("reviewers in parallel"))


class ReleaseContract(unittest.TestCase):
    VERSION: Final[str] = "6.5.0"
    SKILL_COUNT: Final[int] = 29
    AGENT_COUNT: Final[int] = 8
    REPO_ROOT: Final[Path] = PLUGIN_ROOT.parent.parent

    def test_manifests_report_release_version(self) -> None:
        plugin: dict = json.loads((PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        market: dict = json.loads((self.REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["version"], self.VERSION)
        self.assertEqual([p["version"] for p in market["plugins"] if p["name"] == "dt"], [self.VERSION])

    def test_root_readme_badge_matches_plugin_version(self) -> None:
        plugin: dict = json.loads((PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        readme: str = (self.REPO_ROOT / "README.md").read_text(encoding="utf-8")
        versions = set(re.findall(r"https://img\.shields\.io/badge/version-(\d+\.\d+\.\d+)-", readme))
        versions.update(re.findall(r"!\[Version (\d+\.\d+\.\d+)\]", readme))
        self.assertEqual(versions, {plugin["version"]})

    def test_readme_credits_upstreams(self) -> None:
        text: str = _read(self.REPO_ROOT / "README.md")
        for needle in ("oh-my-claudecode", "Impeccable", "marketingskills", "## Acknowledgements", "What's new in 3.0.0", "Known limits"):
            self.assertIn(needle, text)

    def test_skill_and_agent_counts(self) -> None:
        skills: list[str] = [d.name for d in (PLUGIN_ROOT / "skills").iterdir() if d.is_dir()]
        self.assertEqual(len(skills), self.SKILL_COUNT)
        self.assertIn("action-items", skills)
        self.assertEqual(len(list(AGENTS.iterdir())), self.AGENT_COUNT)


class ReceiptFieldsContract(unittest.TestCase):
    """Every place that builds or describes a receipt fills the door and evidence fields."""

    FIELDS: Final[tuple[str, ...]] = ("merge danger", "evidence")
    # Specific phrases, so unrelated words like "Gather evidence" cannot satisfy the check.
    BUILDER_PHRASES: Final[dict[Path, tuple[str, ...]]] = {
        PLUGIN_ROOT / "skills" / "ship" / "SKILL.md": (
            "`merge danger` (one-way door",
            "`evidence` (a test that failed before",
        ),
        PLUGIN_ROOT / "skills" / "run" / "phase-4-ship.md": (
            "merge danger (one-way or two-way door",
            "evidence (before and after from the verifier",
        ),
        PLUGIN_ROOT / "templates" / "discipline.md": (
            "merge danger (one-way or two-way door",
            "evidence (before and after)",
        ),
    }

    def test_template_has_fields(self) -> None:
        text: str = _read(PLUGIN_ROOT / "templates" / "receipt.md").lower()
        for field in self.FIELDS:
            self.assertIn(f"### {field}", text)

    def test_builders_fill_fields(self) -> None:
        for path, phrases in self.BUILDER_PHRASES.items():
            text: str = _read(path).lower()
            for phrase in phrases:
                with self.subTest(path=path.name, phrase=phrase):
                    self.assertIn(phrase.lower(), text)


if __name__ == "__main__":
    unittest.main()
