"""resolve_base: a bare local branch name prefers its origin/<name> twin, so a stale local branch cannot widen the scope check."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Final

from helpers import PLUGIN_ROOT

sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
import checks  # noqa: E402

STAMP: Final[str] = "20261104-1"


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


class ResolveBaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="dts2-base-"))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("a", encoding="utf-8")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "one")
        self.sha = git(self.repo, "rev-parse", "HEAD")

    def record(self, text: str) -> None:
        path = checks.run_dir(self.repo, STAMP) / checks.BASE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")

    def add_origin_main(self) -> None:
        git(self.repo, "update-ref", "refs/remotes/origin/main", self.sha)

    def test_recorded_main_becomes_origin_main(self) -> None:
        self.add_origin_main()
        self.record("main")
        self.assertEqual(checks.resolve_base(self.repo, STAMP, None), "origin/main")

    def test_explicit_main_becomes_origin_main(self) -> None:
        self.add_origin_main()
        self.assertEqual(checks.resolve_base(self.repo, STAMP, "main"), "origin/main")

    def test_main_stays_main_without_origin_main(self) -> None:
        self.record("main")
        self.assertEqual(checks.resolve_base(self.repo, STAMP, None), "main")

    def test_a_sha_stays_a_sha(self) -> None:
        self.add_origin_main()
        self.record(self.sha)
        self.assertEqual(checks.resolve_base(self.repo, STAMP, None), self.sha)

    def test_a_remote_ref_stays_as_given(self) -> None:
        self.add_origin_main()
        self.assertEqual(checks.resolve_base(self.repo, STAMP, "origin/main"), "origin/main")
        self.assertEqual(checks.resolve_base(self.repo, STAMP, "release/1"), "release/1")

    def test_nothing_resolves_fails_closed(self) -> None:
        self.assertIsNone(checks.resolve_base(self.repo, STAMP, None))


if __name__ == "__main__":
    unittest.main()
