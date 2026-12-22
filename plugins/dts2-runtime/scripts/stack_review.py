#!/usr/bin/env python3
"""Gate for the stack review at the ship checkpoint: Claude Code's bundled `/code-review --stack`.

  check --repo DIR --base REF [--default-branch NAME]   print {"run", "reason", "command", ...} as JSON

The review runs as the last gate before `git commit`, and only when all of these hold:
  - `lead_provider` is `claude` (other leads keep their own review path),
  - the `claude` CLI on PATH is 2.1.352 or later (the release that added `--stack`),
  - the bundled command can be reached: when a personal or project skill named `code-review` (the companion that
    first contact installs) shadows `/code-review`, the bundled skill's `/review` alias is used instead; when both
    names are shadowed, or `disableBundledSkills` or a `skillOverrides` entry hides the skill from Claude, it skips,
  - the run sits on a stack: its base commit (`--base`, the run's refs/dts2/<stamp>/base) is on none of the trunks
    (the default branch, local or on origin, and a long-lived `dev` or `develop` on origin), so the run builds on
    another branch that has not landed yet.
Any check that cannot be answered skips the review with a reason; Phase 3 has already reviewed the run's own diff.
The exit code is 0 whenever the JSON was printed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings_cache  # noqa: E402

CLAUDE_LEAD: Final[str] = "claude"
MIN_CLAUDE_VERSION: Final[tuple[int, int, int]] = (2, 1, 352)
STACK_FLAG: Final[str] = "--stack"
# The bundled review skill and its alias, in the order they are tried.
REVIEW_NAMES: Final[tuple[str, ...]] = ("code-review", "review")
PRUNED_DIRS: Final[frozenset[str]] = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__"})
HIDDEN_OVERRIDES: Final[frozenset[str]] = frozenset({"off", "user-invocable-only"})
SETTINGS_FILES: Final[tuple[str, ...]] = (".claude/settings.json", ".claude/settings.local.json")
FALLBACK_DEFAULTS: Final[tuple[str, ...]] = ("main", "master")
INTEGRATION_BRANCHES: Final[tuple[str, ...]] = ("dev", "develop")
TIMEOUT_S: Final[int] = 30
VERSION_RE: Final[re.Pattern[str]] = re.compile(r"(\d+)\.(\d+)\.(\d+)")
SAFE_REF: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][\w./-]{0,199}", re.ASCII)
IS_ANCESTOR: Final[int] = 0
NOT_ANCESTOR: Final[int] = 1


def tool_cmd(env_name: str, default: str) -> list[str]:
    """The binary to call, overridable for tests; a .py override runs under this interpreter."""
    value: str = os.environ.get(env_name, default)
    return [sys.executable, value] if value.endswith(".py") else [value]


def run(cmd: list[str], repo: Path) -> tuple[int, str] | None:
    """(returncode, stdout) of one call; None when the binary is missing or the call times out."""
    try:
        done = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True,
                              timeout=TIMEOUT_S, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.returncode, done.stdout


def git(repo: Path, *args: str) -> tuple[int, str] | None:
    return run([*tool_cmd("DTS2_GIT_BIN", "git"), *args], repo)


def parse_version(text: str) -> tuple[int, int, int] | None:
    match: re.Match[str] | None = VERSION_RE.search(text)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def claude_version(repo: Path) -> tuple[int, int, int] | None:
    result: tuple[int, str] | None = run([*tool_cmd("DTS2_CLAUDE_BIN", "claude"), "--version"], repo)
    if result is None or result[0] != 0:
        return None
    return parse_version(result[1])


def lead_provider(repo: Path) -> str:
    """`lead_provider` from the repo's settings; `claude` (the harness default) when unset."""
    return str(settings_cache.build(repo)["local"]["lead_provider"]).strip().lower()


def claude_dirs(repo: Path) -> list[Path]:
    """Every `.claude` directory that can supply skills or commands: the user's, the repo root's, and nested ones in
    subfolders (Claude Code also loads those). `.git` and dependency folders are not searched."""
    found: list[Path] = [Path.home() / ".claude"]
    for root, dirs, _files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in PRUNED_DIRS]
        if ".claude" in dirs:
            found.append(Path(root) / ".claude")
    return found


def shadowed(repo: Path, name: str) -> bool:
    """True when anything but the bundled skill could answer `/<name>`: a personal, project or nested skill, or a
    legacy command file (`.claude/commands/**/<name>.md`, which Claude Code also matches by file name)."""
    for base in claude_dirs(repo):
        if (base / "skills" / name).exists():
            return True
        commands: Path = base / "commands"
        if commands.is_dir() and any(commands.rglob(f"{name}.md")):
            return True
    return False


def read_settings(path: Path) -> dict[str, Any]:
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def bundled_hidden(repo: Path) -> bool:
    """True when user or project settings turn bundled skills off or hide the review skill from Claude."""
    files: list[Path] = [Path.home() / ".claude" / "settings.json", *(repo / rel for rel in SETTINGS_FILES)]
    for data in (read_settings(path) for path in files):
        if data.get("disableBundledSkills") is True:
            return True
        overrides: Any = data.get("skillOverrides")
        if isinstance(overrides, dict) and any(overrides.get(name) in HIDDEN_OVERRIDES for name in REVIEW_NAMES):
            return True
    return False


def review_command(repo: Path) -> str | None:
    """`/code-review --stack`, or `/review --stack` when a skill shadows `/code-review`; None when both are shadowed."""
    for name in REVIEW_NAMES:
        if not shadowed(repo, name):
            return f"/{name} {STACK_FLAG}"
    return None


def resolve(repo: Path, ref: str) -> str | None:
    if not SAFE_REF.fullmatch(ref):
        return None
    result: tuple[int, str] | None = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return result[1].strip() if result and result[0] == 0 and result[1].strip() else None


def default_tips(repo: Path, branch: str) -> list[str]:
    """Tips of the default branch on origin and locally: unpushed commits on local main are trunk, not a stack."""
    return [sha for sha in (resolve(repo, f"origin/{branch}"), resolve(repo, branch)) if sha]


def default_branch(repo: Path) -> str:
    """The repo's default branch from origin/HEAD, else the first of main and master that exists, else `main`."""
    result: tuple[int, str] | None = git(repo, "symbolic-ref", "refs/remotes/origin/HEAD")
    name: str = result[1].strip().removeprefix("refs/remotes/origin/") if result and result[0] == 0 else ""
    if SAFE_REF.fullmatch(name):
        return name
    return next((cand for cand in FALLBACK_DEFAULTS if default_tips(repo, cand)), FALLBACK_DEFAULTS[0])


def trunk_tips(repo: Path, branch: str) -> list[str]:
    """The default branch's tips plus long-lived integration branches on origin."""
    extra: list[str | None] = [resolve(repo, f"origin/{name}") for name in INTEGRATION_BRANCHES if name != branch]
    return list(dict.fromkeys([*default_tips(repo, branch), *(sha for sha in extra if sha)]))


def on_trunk(repo: Path, base_sha: str, tip: str) -> bool | None:
    result: tuple[int, str] | None = git(repo, "merge-base", "--is-ancestor", base_sha, tip)
    if result is None or result[0] not in (IS_ANCESTOR, NOT_ANCESTOR):
        return None
    return result[0] == IS_ANCESTOR


def stacked(repo: Path, base: str, branch: str) -> bool | None:
    """True when the base commit is on none of the trunks; None when git cannot tell."""
    base_sha: str | None = resolve(repo, base)
    tips: list[str] = trunk_tips(repo, branch)
    if base_sha is None or not tips:
        return None
    answers: list[bool | None] = [on_trunk(repo, base_sha, tip) for tip in tips]
    if any(answers):
        return False
    return None if None in answers else True


def version_text(version: tuple[int, int, int] | None) -> str | None:
    return ".".join(str(part) for part in version) if version else None


def check(repo: Path, base: str, branch: str | None = None) -> dict[str, Any]:
    lead: str = lead_provider(repo)
    out: dict[str, Any] = {"run": False, "command": None, "lead": lead, "base": base}
    if lead != CLAUDE_LEAD:
        return {**out, "reason": "lead-not-claude"}
    version: tuple[int, int, int] | None = claude_version(repo)
    out["claude_version"] = version_text(version)
    out["min_version"] = version_text(MIN_CLAUDE_VERSION)
    if version is None:
        return {**out, "reason": "claude-version-unknown"}
    if version < MIN_CLAUDE_VERSION:
        return {**out, "reason": "claude-too-old"}
    if bundled_hidden(repo):
        return {**out, "reason": "code-review-hidden"}
    command: str | None = review_command(repo)
    if command is None:
        return {**out, "reason": "code-review-shadowed"}
    out["command"] = command
    target: str = branch or default_branch(repo)
    on_stack: bool | None = stacked(repo, base, target)
    out.update({"default_branch": target, "stacked": on_stack})
    if on_stack is None:
        return {**out, "reason": "stack-unknown"}
    if not on_stack:
        return {**out, "reason": "not-stacked"}
    return {**out, "run": True, "reason": "stacked"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    chk = sub.add_parser("check")
    chk.add_argument("--repo", default=".")
    chk.add_argument("--base", required=True, help="the run's base ref, refs/dts2/<stamp>/base")
    chk.add_argument("--default-branch", default=None, help="default: origin/HEAD, else main or master")
    args = parser.parse_args()
    print(json.dumps(check(Path(args.repo).resolve(), args.base, args.default_branch)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
