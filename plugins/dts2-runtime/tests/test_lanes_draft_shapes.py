"""lanes.py plan accepts the draft shapes agents write: a bare lane array and list-form ids."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Final

from helpers import PLUGIN_ROOT

SCRIPT: Final[Path] = PLUGIN_ROOT / "scripts" / "lanes.py"
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
from lanes.common import LaneError, lane_ids  # noqa: E402
from lanes.planner import load_draft  # noqa: E402

FAKE_GH: Final[str] = "#!/usr/bin/env python3\nprint('[]')\n"
STAMP: Final[str] = "20261104-1"


def lane(lane_id: str, files: list[str], ids: Any) -> dict[str, Any]:
    return {"id": lane_id, "item": f"S{lane_id}", "files": files, "ids": ids, "depends_on": [], "tier": "standard"}


class DraftShapeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="dts2-shapes-"))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.root / "gh.py").write_text(FAKE_GH, encoding="utf-8")
        self.checkin = self.root / "checkin.json"
        self.checkin.write_text(json.dumps({"outstanding_items": ["Sa", "Sb"]}), encoding="utf-8")

    def write(self, data: Any, name: str = "draft.json") -> Path:
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def plan(self, data: Any) -> tuple[int, dict[str, Any]]:
        env = {**os.environ, "DTS2_GH_BIN": str(self.root / "gh.py")}
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--cwd", str(self.repo), "--no-prs", "plan", "--from-checkin", str(self.checkin),
                               "--draft", str(self.write(data)), "--stamp", STAMP],
                              capture_output=True, text=True, env=env, check=False)
        self.assertNotIn("Traceback", done.stderr)
        return done.returncode, json.loads(done.stdout)

    def conflict_kinds(self, ids_a: Any, ids_b: Any) -> list[str]:
        _code, result = self.plan({"lanes": [lane("a", ["src/a.py"], ids_a), lane("b", ["src/b.py"], ids_b)]})
        return [c["kind"] for c in result["feasibility"]["conflicts"]]

    def test_bare_array_plans_like_object_form(self) -> None:
        lanes = [lane("a", ["src/a.py"], {"migration": ["0122"]}), lane("b", ["src/b.py"], {})]
        code_obj, as_object = self.plan({"lanes": lanes})
        code_arr, as_array = self.plan(lanes)
        self.assertEqual(code_arr, code_obj)
        self.assertEqual(as_array, as_object)
        self.assertEqual(len(as_array["manifest"]["lanes"]), 2)

    def test_list_ids_conflict_like_dict_ids(self) -> None:
        self.assertIn("ids", self.conflict_kinds({"migration": ["0122"]}, {"migration": ["0122"]}))
        self.assertIn("ids", self.conflict_kinds(["0122"], ["0122"]))
        self.assertIn("ids", self.conflict_kinds(["0122"], {"migration": ["0122"]}))

    def test_disjoint_ids_do_not_conflict(self) -> None:
        self.assertNotIn("ids", self.conflict_kinds({"migration": ["0122"]}, {"migration": ["0123"]}))
        self.assertNotIn("ids", self.conflict_kinds(["0122"], ["0123"]))

    def test_missing_none_empty_ids(self) -> None:
        for value in (None, [], {}):
            self.assertEqual(lane_ids(lane("a", [], value)), set())
        self.assertEqual(lane_ids({"id": "a"}), set())

    def test_invalid_ids_type_names_the_lane(self) -> None:
        for bad in ("0122", 5, {"migration": "0122"}):
            with self.subTest(bad=bad), self.assertRaises(LaneError) as ctx:
                lane_ids(lane("zed", [], bad))
            self.assertIn("zed", str(ctx.exception))
            self.assertIn('["id", ...]', str(ctx.exception))

    def test_invalid_ids_is_a_clean_cli_error(self) -> None:
        code, result = self.plan({"lanes": [lane("a", ["src/a.py"], "0122"), lane("b", ["src/b.py"], {})]})
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertIn("lane a", result["error"])

    def test_bad_draft_shape_states_expected_shape(self) -> None:
        for bad in ("lanes", {}, [], [1, 2], 7):
            with self.subTest(bad=bad), self.assertRaises(LaneError) as ctx:
                load_draft(self.write(bad))
            self.assertIn('{"lanes": [{"id", "item", "files", "ids", "depends_on", "tier"}]}', str(ctx.exception))

    def test_bare_array_load_draft(self) -> None:
        lanes = [lane("a", ["x"], [])]
        self.assertEqual(load_draft(self.write(lanes)), {"lanes": lanes})


if __name__ == "__main__":
    unittest.main()
