"""Heredocs and gh flag values that come from a shell expansion (field report, routeready 2026-12-21).

A heredoc fed to a data command (`cat`, `tee`, `git commit -F -`, `gh pr create --body-file -`) is text, not commands: its
body must not be parsed as shell lines by the policy gate or the merge guard. A heredoc fed to a shell or interpreter, an
unquoted body's `$(...)`, and an unquoted expansion in a gh command (the shell splits it, so it can add `--admin`) all stay
refused, as do force pushes, deploys and free `$` arguments. Each refused case below has its own test line."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Final

SCRIPTS: Final[Path] = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import guard  # noqa: E402
import policy_gate  # noqa: E402

CWD: Final[Path] = Path(__file__).resolve().parent


def denied(command: str) -> str | None:
    return policy_gate.deny_reason(policy_gate.load_policy(), command)


def merge_denied(command: str) -> str | None:
    return guard.merge_denial({"tool_name": "Bash", "tool_input": {"command": command}}, CWD)


PR_BODY: Final[str] = (
    'gh pr create --base main --title "fix: gate" --body "$(cat <<\'EOF\'\n'
    "## Summary\n"
    "- `gh pr merge --admin` is still refused; we don't push --force.\n"
    "EOF\n"
    ')"'
)

DATA_HEREDOCS: Final[tuple[str, ...]] = (
    PR_BODY,
    "cat > notes.md <<'EOF'\n`gh pr merge` needs approval\ngit push --force is denied, don't merge yet\nEOF",
    "git commit -F - <<'EOF'\nfix: never git push -f; it's denied\nEOF",
    "cat <<EOF > f.txt\nrun git push from $HOME, don't merge\nEOF",
    "cat <<-'EOF' >> notes.md\n\tgit push --force stays denied\n\tEOF",
    "gh pr comment 5 --body-file - <<'EOF'\n$(gh pr merge 5 --admin) is text here\nEOF",
)


class DataHeredocsPass(unittest.TestCase):
    def test_policy_gate_allows_data_heredocs(self) -> None:
        for command in DATA_HEREDOCS:
            with self.subTest(command=command):
                self.assertIsNone(denied(command))

    def test_merge_guard_allows_data_heredocs(self) -> None:
        for command in DATA_HEREDOCS:
            with self.subTest(command=command):
                self.assertIsNone(merge_denied(command))

    def test_command_after_a_data_heredoc_is_still_judged(self) -> None:
        self.assertTrue((denied("cat > a.md <<'EOF'\nhello\nEOF\ngit push --force") or "").startswith("force-push"))
        self.assertIsNotNone(merge_denied("cat > a.md <<'EOF'\nhello\nEOF\ngit push --force origin main"))


class GhValueExpansionsPass(unittest.TestCase):
    def test_quoted_values_of_value_flags_pass(self) -> None:
        for command in (
            'gh pr create --title "$T" --body "$B" --base main --head "$BR"',
            'gh pr list --limit "$N" --jq "$Q" --json number',
            'gh pr create --title "$(cat t.txt)" --body-file "$S/pr.md"',
            'gh -R "$REPO" pr view 5 --json title',
        ):
            with self.subTest(command=command):
                self.assertIsNone(denied(command))


class StillRefused(unittest.TestCase):
    def assert_refused(self, command: str, prefix: str) -> None:
        reason: str = denied(command) or ""
        self.assertTrue(reason.startswith(prefix), f"{command!r} -> {reason!r}")

    def test_literal_admin(self) -> None:
        for command in ("gh pr merge 5 --admin", "gh pr merge 5 --admin=true", "gh -R o/r pr merge 5 --squash --admin"):
            with self.subTest(command=command):
                self.assert_refused(command, "admin-flag")

    def test_admin_reachable_through_an_expansion(self) -> None:
        for command in (
            "gh pr merge 5 $FLAG",                      # free, unquoted
            'gh pr merge 5 "$FLAG"',                    # free, quoted: "--admin" is still one flag word
            "gh pr merge 5 --body $B",                  # a value, but unquoted: B='x --admin' splits
            "gh pr merge 5 --subject=$S",               # same, glued form
            "gh pr create --title $(cat t.txt)",        # unquoted command substitution can add a flag
            "gh pr merge 5 -b x `printf -- --admin`",   # backticks, unquoted
            "gh -R $REPO pr merge 5",                   # unquoted global value
            "F=--admin; gh pr merge 5 $F",
            "gh pr merge 5 --body \"$B\" $(echo --admin)",
            'gh pr merge 5 --body "$@"',                # quoted, but "$@" is many words
            'gh pr create --title "${ARGS[@]}"',        # same for an array
            'gh pr create -t "${!PRE@}"',
            'gh pr merge 5 -s "$X"',                    # -s is a boolean in gh pr merge, so "$X" is free
            'gh pr create -t "$T"',                     # short forms are not exempt: their meaning varies by sub-command
        ):
            with self.subTest(command=command):
                self.assert_refused(command, "admin-flag")

    def test_free_dollar_arguments(self) -> None:
        for command in ('gh run view "$id" --log-failed', 'gh pr view "$N"'):
            with self.subTest(command=command):
                self.assert_refused(command, "admin-flag")

    def test_force_pushes(self) -> None:
        for command in ("git push --force", "git push -f origin main", "git push origin +main", "git push --force-with-lease",
                        'git push origin "$BRANCH"', "git push --forc origin main"):
            with self.subTest(command=command):
                self.assert_refused(command, "force-push")

    def test_deploys(self) -> None:
        for command, prefix in (("vercel deploy --prod", "deploy-vercel"), ("vercel --prod", "deploy-vercel"),
                                ("npx wrangler deploy", "deploy-wrangler"), ("fly deploy", "deploy-fly"),
                                ("netlify deploy", "deploy-netlify"), ("supabase db push", "deploy-supabase")):
            with self.subTest(command=command):
                self.assert_refused(command, prefix)

    def test_heredoc_fed_to_a_shell(self) -> None:
        for command in (
            "bash <<'EOF'\ngh pr merge 5 --admin\nEOF",
            "sh -s <<'EOF'\ngit push --force\nEOF",
            "cat <<'EOF' | sh\ngit push --force\nEOF",
            "eval \"$(cat <<'EOF'\ngit push -f\nEOF\n)\"",
            "source /dev/stdin <<'EOF'\ngit push -f\nEOF",
            "ssh host <<'EOF'\ngit push --force\nEOF",
            "tee run.sh <<'EOF' >/dev/null && bash run.sh\ngit push -f\nEOF",
            "cat <<'EOF' > >(bash)\ngit push --force\nEOF",               # process substitution hides bash
            "tee >(sh) <<'EOF'\ngit push --force\nEOF",
            "cat > .git/hooks/pre-push <<'EOF'\ngit push --force origin main\nEOF\ngit push",
            "git -c core.hooksPath=h commit -F - <<'EOF'\ngit push --force\nEOF",
            'cat() { "$SHELL"; }; cat <<\'EOF\'\ngit push --force\nEOF',   # cat redefined as a shell
            "function cat { $SHELL; }; cat <<'EOF'\ngit push --force\nEOF",
            "hash -p /bin/sh cat; cat <<'EOF'\ngit push --force\nEOF",
            "PATH=.:$PATH cat <<'EOF'\ngit push --force\nEOF",
            "$RUNNER <<'EOF'\ngit push --force\nEOF",
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(denied(command))

    def test_heredoc_fed_to_an_interpreter(self) -> None:
        for command in (
            "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['git', 'push', '--force'])\nEOF",
            "node <<'EOF'\nrequire('child_process').execSync('gh pr merge 1 --admin')\nEOF",
            "xargs gh pr merge 5 <<'EOF'\n--admin\nEOF",
        ):
            with self.subTest(command=command):
                self.assert_refused(command, "heredoc-exec")

    def test_unquoted_body_substitution_runs(self) -> None:
        self.assert_refused("cat <<EOF\n$(gh pr merge 5 --admin)\nEOF", "admin-flag")
        self.assert_refused("cat <<EOF\n`git push --force`\nEOF", "force-push")
        self.assertIsNotNone(merge_denied("cat <<EOF\n$(git push --force origin main)\nEOF"))

    def test_lookalikes_are_not_heredocs(self) -> None:
        for command in (
            "cat <<'EOF'\ngit push --force",                       # never closed: judged as written
            'echo "<<EOF"; git push -f\nEOF',                       # quoted, not an operator
            "echo x # cat <<EOF\ngit push -f\nEOF",                 # a comment, not an operator
            "echo $((1<<2))\ngit push -f\n2",                       # arithmetic shift, not an operator
            "myscript <<'EOF'\ngit push -f\nEOF",                   # unknown receiver: fails closed
            # bash joins "a\" with "EOF", so the first body ends at the second EOF and git push -f runs
            "cat <<EOF\na\\\nEOF\ncat <<'X'\nEOF\ngit push -f\nX",
        ):
            with self.subTest(command=command):
                self.assert_refused(command, "force-push")


if __name__ == "__main__":
    unittest.main()
