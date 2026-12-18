"""The marketplace lists only `dt`, from the full harness, and every plugin folder carries one version."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any, Final

from helpers import PLUGIN_ROOT

REPO: Final[Path] = PLUGIN_ROOT.parent.parent
MARKETPLACE: Final[Path] = REPO / ".claude-plugin" / "marketplace.json"
PLUGINS: Final[Path] = REPO / "plugins"
RUNTIME_SOURCE: Final[str] = "./plugins/dts2-runtime"
LISTED_NAME: Final[str] = "dt"
MANIFEST: Final[str] = ".claude-plugin/plugin.json"
EDITION: Final[Path] = PLUGINS / "dts2-harness"


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _listing() -> dict[str, Any]:
    return _load(MARKETPLACE)["plugins"][0]


class MarketplaceListingTests(unittest.TestCase):
    def test_lists_exactly_one_plugin_named_dt(self) -> None:
        plugins = _load(MARKETPLACE)["plugins"]
        self.assertEqual([entry["name"] for entry in plugins], [LISTED_NAME])

    def test_source_is_the_full_harness(self) -> None:
        listing = _listing()
        self.assertEqual(listing["source"], RUNTIME_SOURCE)
        self.assertTrue((REPO / listing["source"] / "hooks" / "hooks.json").is_file())

    def test_listing_version_matches_the_runtime_manifest(self) -> None:
        runtime = _load(PLUGIN_ROOT / MANIFEST)
        self.assertEqual(_listing()["version"], runtime["version"])

    def test_no_plugin_folder_is_newer_than_the_listing(self) -> None:
        listed = _version_key(_listing()["version"])
        for manifest in sorted(PLUGINS.glob(f"*/{MANIFEST}")):
            with self.subTest(manifest=manifest.relative_to(REPO).as_posix()):
                self.assertLessEqual(_version_key(_load(manifest)["version"]), listed)

    def test_instruction_edition_carries_the_runtime_version(self) -> None:
        edition = _load(EDITION / MANIFEST)
        runtime = _load(PLUGIN_ROOT / MANIFEST)
        self.assertEqual(edition["version"], runtime["version"])


if __name__ == "__main__":
    unittest.main()
