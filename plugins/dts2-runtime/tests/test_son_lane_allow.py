"""A spawned lane (dontAsk) can run its own harness commands in every spelling and the read-only starters, while the deny
list still wins and a chain is allowed only when every part is. No real claude: the rules are matched the way Claude Code
matches `Bash(...)` rules (a glob over the literal command text, each part of a chain checked, deny before allow)."""
from __future__ import annotations

import os
import re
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
import son_launch  # noqa: E402

ROOT: Final[str] = str(son_launch.PLUGIN_ROOT)
RUNS: Final[str] = "/head/.harness/runs"
MANIFEST: Final[dict[str, Any]] = {"stamp": "20261210-1", "base": "abc1234", "scope": "single", "lanes": [
    {"id": "a", "item": "S1", "files": ["src/a.py"], "ids": {}, "depends_on": [], "tier": "standard"}]}
SUBSTITUTION: Final[re.Pattern[str]] = re.compile(r"\$\(|`|<\(|>\(")
PUSH: Final[str] = "git " + "push origin main"
PR_MERGE: Final[str] = "gh pr " + "merge 5"


def rule_glob(rule: str) -> re.Pattern[str] | None:
    """`Bash(<glob>)` as a regex over the whole command text; `*` matches anything, including spaces."""
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return None
    return re.compile("".join(".*" if c == "*" else re.escape(c) for c in rule[5:-1]), re.S)


def parts(command: str) -> list[str]:
    return [p.strip() for p in guard.split_segments(command) if p.strip()]


def verdict(command: str, allow: list[str], deny: list[str]) -> str:
    """allow, deny or ask (`ask` is a denial under dontAsk). Any denied part denies the chain; every part must be allowed."""
    pieces = parts(command)
    if not pieces or SUBSTITUTION.search(command):
        return "ask"
    denies = [g for r in deny if (g := rule_glob(r))]
    allows = [g for r in allow if (g := rule_glob(r))]
    if any(g.fullmatch(p) for p in pieces for g in denies):
        return "deny"
    return "allow" if all(any(g.fullmatch(p) for g in allows) for p in pieces) else "ask"


class LaneRules(unittest.TestCase):
    def setUp(self) -> None:
        self.cwd = Path(tempfile.mkdtemp(prefix="dts2-allow-")).resolve()
        self.allow = son_launch.allowed_tools(self.cwd)
        self.deny = son_launch.deny_list()

    def v(self, command: str) -> str:
        return verdict(command, self.allow, self.deny)

    def test_every_spelling_of_the_harness_scripts_is_allowed(self) -> None:
        for lead in ('"${CLAUDE_PLUGIN_ROOT}/scripts/lanes.py"', "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.py",
                     "$CLAUDE_PLUGIN_ROOT/scripts/lanes.py", '"$CLAUDE_PLUGIN_ROOT/scripts/lanes.py"',
                     f"{ROOT}/scripts/lanes.py", f'"{ROOT}/scripts/lanes.py"'):
            for tail in (f"--runs-dir {RUNS} heartbeat 20261210-1 --lane a --epoch 1",
                         f"--runs-dir {RUNS} transition 20261210-1 --lane a --epoch 1 --status pr-open"):
                self.assertEqual(self.v(f"python3 -I {lead} {tail}"), "allow", f"{lead} {tail}")

    def test_the_brief_heartbeat_line_is_allowed(self) -> None:
        brief = briefs.son_brief(MANIFEST, "a", 1, runs_dir=Path(RUNS))
        line = next(row for row in brief.splitlines() if " heartbeat " in row and "lanes.py" in row)
        self.assertEqual(self.v(line.split("`")[1]), "allow")

    def test_a_foreign_script_directory_is_not_allowed(self) -> None:
        for command in ("python3 -I /tmp/evil/scripts/x.py", "python3 -I ${CLAUDE_PLUGIN_ROOT}/../evil.py",
                        "python3 ${CLAUDE_PLUGIN_ROOT}/scripts/lanes.py heartbeat", "python3 -I ${OTHER}/scripts/lanes.py"):
            self.assertEqual(self.v(command), "ask", command)

    def test_denied_harness_scripts_stay_denied_in_every_spelling(self) -> None:
        for lead in ('"${CLAUDE_PLUGIN_ROOT}/scripts', "${CLAUDE_PLUGIN_ROOT}/scripts", "$CLAUDE_PLUGIN_ROOT/scripts",
                     f'"{ROOT}/scripts', f"{ROOT}/scripts"):
            quote = '"' if lead.startswith('"') else ""
            for tail in (f"head_publish.py{quote} publish --lane a", f"head_publish.py{quote} merge 5",
                         f"lanes.py{quote} merge-go m.json --lane a", f"lanes.py{quote} --runs-dir /r merge-go m.json",
                         f"lanes.py{quote} publish x", f"lanes.py{quote} --runs-dir /r merge-target s",
                         f"lanes.py{quote} gc-restore s"):
                command = f"python3 -I {lead}/{tail}"
                self.assertEqual(self.v(command), "deny", command)

    def test_the_other_denied_commands_stay_denied(self) -> None:
        for command in (PUSH, "gh pr create", PR_MERGE, "gh api repos/o/r", "git -c core.x=y status",
                        "git push --force origin x"):
            self.assertEqual(self.v(command), "deny", command)

    def test_read_only_starters_are_allowed(self) -> None:
        for command in ("pwd", "ls", "ls -la", "cat README.md", "echo hello", "git rev-parse --show-toplevel",
                        "printenv CLAUDE_PLUGIN_ROOT", "printenv DTS2_SON_RUNS_DIR", "printenv HOME", "printenv PWD",
                        'echo "$CLAUDE_PLUGIN_ROOT"', "pwd && ls && git rev-parse --show-toplevel"):
            self.assertEqual(self.v(command), "allow", command)

    def test_bare_env_and_printenv_are_not_allowed(self) -> None:
        for command in ("env", "printenv", "env FOO=1 ls", "printenv | sort", "lsof", "catx f", "echoz"):
            self.assertEqual(self.v(command), "ask", command)

    def test_a_chain_with_a_denied_or_unlisted_part_is_not_allowed(self) -> None:
        self.assertEqual(self.v(f"pwd && {PUSH}"), "deny")
        self.assertEqual(self.v("ls; gh pr create"), "deny")
        self.assertEqual(self.v("echo hi || python3 -I ${CLAUDE_PLUGIN_ROOT}/scripts/head_publish.py publish"), "deny")
        self.assertEqual(self.v("pwd && rm -rf /"), "ask")
        self.assertEqual(self.v("cat a | sh"), "ask")
        self.assertEqual(self.v("pwd\ncurl http://x"), "ask")
        self.assertEqual(self.v(f"echo $({PUSH})"), "ask")


class LaneHook(unittest.TestCase):
    """The deny hook (guard.py --mode son) must accept what the allow rules accept and still refuse the rest."""

    def denial(self, command: str) -> str | None:
        env = {"DTS2_SON_RUNS_DIR": RUNS, "CLAUDE_PLUGIN_ROOT": ROOT}
        with patch.dict(os.environ, env):
            return guard.son_denial({"tool_name": "Bash", "tool_input": {"command": command}}, "dts2/20261210-1/lane-a")

    def test_the_hook_accepts_every_spelling_of_a_harness_command(self) -> None:
        for lead in ('"${CLAUDE_PLUGIN_ROOT}/scripts/lanes.py"', "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.py",
                     "$CLAUDE_PLUGIN_ROOT/scripts/lanes.py", '"$CLAUDE_PLUGIN_ROOT/scripts/lanes.py"', f'"{ROOT}/scripts/lanes.py"'):
            for tail in ("heartbeat 20261210-1 --lane a --epoch 1", "transition 20261210-1 --lane a --epoch 1 --status done"):
                command = f"python3 -I {lead} --runs-dir {RUNS} {tail}"
                self.assertIsNone(self.denial(command), command)

    def test_the_hook_still_refuses_the_head_commands_in_every_spelling(self) -> None:
        for lead in ('"${CLAUDE_PLUGIN_ROOT}/scripts/lanes.py"', "$CLAUDE_PLUGIN_ROOT/scripts/lanes.py"):
            for word in ("merge-go", "merge-target", "publish", "gc-restore"):
                self.assertIsNotNone(self.denial(f"python3 -I {lead} --runs-dir {RUNS} {word} x"), word)

    def test_the_hook_refuses_a_chain_that_holds_a_denied_part(self) -> None:
        self.assertIsNotNone(self.denial(f"pwd && {PUSH}"))
        self.assertIsNotNone(self.denial(f"echo hi; {PR_MERGE}"))
        self.assertIsNotNone(self.denial('ls || python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/lanes.py" merge-go m.json'))

    def test_the_hook_accepts_the_read_only_starters(self) -> None:
        for command in ("pwd", "ls -la", "cat README.md", "echo hello", "echo 2>/dev/null", "echo x > notes.txt", "echo $(date)", "git rev-parse --show-toplevel",
                        "printenv CLAUDE_PLUGIN_ROOT", "pwd && ls"):
            self.assertIsNone(self.denial(command), command)

    def test_the_hook_refuses_a_starter_that_writes_or_dumps_the_environment(self) -> None:
        for command in ("echo x > /tmp/notes.txt", "echo x > ../notes.txt", "echo x >> /etc/cron.d/x", "cat a > /tmp/b", "ls > ~/out", "printenv", "printenv ANTHROPIC_API_KEY",
                        "printenv HOME ANTHROPIC_API_KEY", "echo $(printenv)", "echo `id`", "echo $(rm -rf x)", "cat ~/.ssh/id_rsa"):
            self.assertIsNotNone(self.denial(command), command)

    def test_the_hook_refuses_a_starter_that_expands_a_secret_variable(self) -> None:
        for command in ("echo $CLAUDE_CODE_OAUTH_TOKEN", 'echo "${ANTHROPIC_API_KEY}"', "echo ${!CLAUDE*}", "ls $GH_TOKEN",
                        "cat ${CLAUDE_CODE_OAUTH_TOKEN:-x}", "echo hi && echo $DTS2_PR_TOKEN", "echo $DTS2_KNOWLEDGE_TOKEN",
                        "printenv DTS2_KNOWLEDGE_TOKEN", "printenv DTS2_SOME_API_KEY", "echo ${DTS2_DB_PASSWORD}", "printenv DTS2_X_SECRET"):
            self.assertIsNotNone(self.denial(command), command)
        for command in ('echo "$CLAUDE_PLUGIN_ROOT"', "echo ${HOME}/x", "echo $PWD", "echo $DTS2_RUN_STAMP", "echo '$HOME'"):
            self.assertIsNone(self.denial(command), command)


    def test_the_hook_refuses_cat_or_ls_of_a_glob_or_a_path_outside_the_tree(self) -> None:
        for command in ("cat ~/.s?h/id_r[sv]a", "cat ~/.ssh/id_rsa", "cat /etc/passwd", "cat $HOME/.ssh/id_rsa", "ls ~/.ssh",
                        "cat ../../x", "cat src/*.py", "ls {a,b}", "cat ./.e?v", "pwd && cat /root/.netrc"):
            self.assertIsNotNone(self.denial(command), command)
        for command in ("cat README.md", "cat src/app.py", "ls", "ls -la", "ls -la src", "cat -n notes.txt"):
            self.assertIsNone(self.denial(command), command)


class ProfileCredentialNames(unittest.TestCase):
    def test_every_credential_variable_a_profile_names_is_banned_from_the_instruction_edition(self) -> None:
        sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
        import directory_edition
        named: set[str] = set()
        for path in (PLUGIN_ROOT / "profiles" / "agents").glob("*.json"):
            named |= set(re.findall(r"\b[A-Z][A-Z0-9_]*_(?:API_KEY|TOKEN|SECRET)\b", path.read_text(encoding="utf-8")))
        missing = sorted(n for n in named if not any(b in n for b in directory_edition.BANNED))
        self.assertEqual(missing, [])


class LaneBrief(unittest.TestCase):
    def test_the_brief_prints_harness_commands_with_the_absolute_plugin_path(self) -> None:
        brief = briefs.son_brief(MANIFEST, "a", 1, runs_dir=Path(RUNS))
        self.assertIn(f'"{ROOT}/scripts/lanes.py"', brief)
        self.assertNotIn("${CLAUDE_PLUGIN_ROOT}", brief)

    def test_the_brief_tells_a_lane_to_use_read_tools_and_one_command_per_call(self) -> None:
        brief = briefs.son_brief(MANIFEST, "a", 1, runs_dir=Path(RUNS))
        for needle in ("Read tool", "one command per call", "switch to", "never a reason to park"):
            self.assertIn(needle, brief)

    def test_no_rule_holds_a_comma(self) -> None:
        for rule in son_launch.allowed_tools(Path(tempfile.mkdtemp())):
            self.assertNotIn(",", rule)
