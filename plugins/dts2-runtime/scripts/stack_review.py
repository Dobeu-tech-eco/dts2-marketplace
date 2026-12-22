#!/usr/bin/env python3
"""Gate for the stack review at the ship checkpoint: Claude Code's bundled `/code-review --stack`.

  check --repo DIR --base REF [--default-branch NAME]   print {"run", "reason", "command", ...} as JSON

The review runs as the last gate before `git commit`, and only when all of these hold:
  - `lead_provider` is `claude` (other leads keep their own review path),
  - the `claude` CLI is 2.1.352 or later (the release that added `--stack`),
  - no personal or project skill named `code-review` shadows the bundled command,
  - the run sits on a stack: its base commit (`--base`, the run's refs/dts2/<stamp>/base) is not yet on the
    default branch, so the run builds on another branch that has not merged.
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
REVIEW_COMMAND: Final[str] = "/code-review --stack"
REVIEW_SKILL: Final[str] = "code-review"
FALLBACK_DEFAULT: Final[str] = "main"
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


def shadowed(repo: Path) -> bool:
    """True when a personal or project skill named code-review would answer `/code-review` instead of the bundled one."""
    return any((base / ".claude" / "skills" / REVIEW_SKILL / "SKILL.md").is_file() for base in (repo, Path.home()))


def default_branch(repo: Path) -> str:
    """The repo's default branch from origin/HEAD, or `main` when git cannot say."""
    result: tuple[int, str] | None = git(repo, "symbolic-ref", "refs/remotes/origin/HEAD")
    name: str = result[1].strip().removeprefix("refs/remotes/origin/") if result and result[0] == 0 else ""
    return name if SAFE_REF.fullmatch(name) else FALLBACK_DEFAULT


def resolve(repo: Path, ref: str) -> str | None:
    if not SAFE_REF.fullmatch(ref):
        return None
    result: tuple[int, str] | None = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return result[1].strip() if result and result[0] == 0 and result[1].strip() else None


def default_tip(repo: Path, branch: str) -> str | None:
    """The default branch's tip, preferring the remote copy so a stale local branch does not hide a merge."""
    return resolve(repo, f"origin/{branch}") or resolve(repo, branch)


def stacked(repo: Path, base: str, branch: str) -> bool | None:
    """True when the base commit is not on the default branch yet; None when git cannot tell."""
    base_sha: str | None = resolve(repo, base)
    tip: str | None = default_tip(repo, branch)
    if base_sha is None or tip is None:
        return None
    result: tuple[int, str] | None = git(repo, "merge-base", "--is-ancestor", base_sha, tip)
    if result is None or result[0] not in (IS_ANCESTOR, NOT_ANCESTOR):
        return None
    return result[0] == NOT_ANCESTOR


def version_text(version: tuple[int, int, int] | None) -> str | None:
    return ".".join(str(part) for part in version) if version else None


def check(repo: Path, base: str, branch: str | None = None) -> dict[str, Any]:
    lead: str = lead_provider(repo)
    out: dict[str, Any] = {"run": False, "command": REVIEW_COMMAND, "lead": lead, "base": base}
    if lead != CLAUDE_LEAD:
        return {**out, "reason": "lead-not-claude"}
    version: tuple[int, int, int] | None = claude_version(repo)
    out["claude_version"] = version_text(version)
    out["min_version"] = version_text(MIN_CLAUDE_VERSION)
    if version is None:
        return {**out, "reason": "claude-version-unknown"}
    if version < MIN_CLAUDE_VERSION:
        return {**out, "reason": "claude-too-old"}
    if shadowed(repo):
        return {**out, "reason": "code-review-shadowed"}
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
    chk.add_argument("--default-branch", default=None, help="default: origin/HEAD, else main")
    args = parser.parse_args()
    print(json.dumps(check(Path(args.repo).resolve(), args.base, args.default_branch)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
