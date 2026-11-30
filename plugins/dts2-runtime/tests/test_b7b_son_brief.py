"""B1 (son): son mode has its own brief of about 4 KB, built from a template by scripts/briefs.py."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Final

from helpers import PLUGIN_ROOT

sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
import briefs  # noqa: E402

TEMPLATE: Final[Path] = PLUGIN_ROOT / "templates" / "son-brief.md"
BRIEFS: Final[Path] = PLUGIN_ROOT / "scripts" / "briefs.py"
MANIFEST: Final[dict[str, Any]] = {
    "stamp": "20261105-1", "base": "abc1234", "scope": "single",
    "lanes": [{"id": "a", "item": "S1", "files": ["src/b.py", "src/a.py"], "ids": {}, "depends_on": ["z"], "tier": "standard"}],
}


class SonBriefTests(unittest.TestCase):
    def test_template_is_about_four_kilobytes(self) -> None:
        size: int = len(TEMPLATE.read_bytes())
        self.assertTrue(3000 <= size <= 4600, size)

    def test_brief_carries_the_lane_fields(self) -> None:
        text: str = briefs.son_brief(MANIFEST, "a", 3)
        self.assertNotIn("{{", text)
        for needle in ("20261105-1", "lane-a", "dts2/20261105-1/lane-a", "epoch: 3", "src/a.py", "src/b.py", "MAX_BUNDLE: 5",
                       "S1", "abc1234", "pr-open", "questions/", "report.md"):
            self.assertIn(needle, text)
        self.assertLessEqual(text.index("src/a.py"), text.index("src/b.py"))

    def test_brief_stays_near_four_kilobytes(self) -> None:
        self.assertLessEqual(len(briefs.son_brief(MANIFEST, "a", 3).encode()), 4800)

    def test_generated_heartbeat_from_son_updates_head(self) -> None:
        with tempfile.TemporaryDirectory(prefix="son heartbeat ") as directory:
            head = Path(directory) / "head"
            son = Path(directory) / "son"
            subprocess.run(["git", "init", "-q", str(head)], check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "--allow-empty", "-qm", "fixture"], cwd=head, check=True)
            subprocess.run(["git", "worktree", "add", "--detach", str(son)], cwd=head, check=True, capture_output=True)
            manifest = head / "lanes.json"
            manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
            rendered = subprocess.check_output([sys.executable, "-I", str(BRIEFS), "son-brief", str(manifest),
                                                "--lane", "a", "--epoch", "3"], cwd=head, text=True)
            line = next(line for line in rendered.splitlines() if " heartbeat " in line)
            command = shlex.split(line.split("`")[1].replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN_ROOT)))
            subprocess.run([sys.executable, *command[1:]], cwd=son, check=True, capture_output=True)
            record = Path(".harness/runs") / MANIFEST["stamp"] / "a" / "status.json"
            self.assertTrue((head / record).exists(), "generated heartbeat missed the head run")
            self.assertEqual(json.loads((head / record).read_text(encoding="utf-8"))["epoch"], 3)
            self.assertFalse((son / record).exists())

    def test_unknown_lane_is_an_error(self) -> None:
        with self.assertRaises(briefs.BriefError):
            briefs.son_brief(MANIFEST, "zz", 1)

    def test_cli_writes_brief_md(self) -> None:
        root: Path = Path(tempfile.mkdtemp(prefix="dts2-brief-"))
        manifest: Path = root / "lanes.json"
        manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
        out: Path = root / "brief.md"
        done = subprocess.run([sys.executable, "-I", str(BRIEFS), "son-brief", str(manifest), "--lane", "a", "--epoch", "2",
                               "--out", str(out)], capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["bytes"], len(out.read_bytes()))
        self.assertIn("epoch: 2", out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
