"""The worker receives only package-relative names from the manager."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from worker import run
from pc_layout import RESOURCE_MANIFEST, _bundle_index


class ManagedBindings(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("QAQR_TEST_TMP"))
        self.addCleanup(temporary.cleanup)
        self.addCleanup(_bundle_index.cache_clear)
        self.base = Path(temporary.name).resolve()
        self.mod = self.base / "Mods/角色/DISABLED_测试"
        self.first = self.make("one", "a", True)
        self.second = self.make("two", "b", False)

    def make(self, folder, stem, physical):
        target = self.mod / folder
        target.mkdir(parents=True)
        (target / "resource.skel").write_bytes(stem.encode())
        row = {"file": "resource.skel", "target": "shared.skel", "bundle": f"chararts/{stem}.ab",
               "appearanceAliases": [stem]}
        if physical:
            (target / RESOURCE_MANIFEST).write_text(json.dumps({
                "schemaVersion": 1, "resources": [row], "bundleAssets": {row["bundle"]: ["asset/a"]}}))
        return {**row, "file": f"{folder}/resource.skel"}

    def test_analyze_and_copy_preserve_scoped_names_assets_and_aliases(self):
        payload = {"source": str(self.mod), "bindings": [
            {**self.first, "bundle": "shadowed.ab"}, self.second,
            {"file": "DISABLED_unused/a.png", "target": "skip.png", "bundle": "inactive.ab"}],
            "bindingAssets": {"chararts/b.ab": ["asset/b"]}}
        scan = run(payload)
        self.assertEqual(scan["managedBindingsVersion"], 1)
        self.assertEqual([item["bundle"] for item in scan["plans"]], ["chararts/a.ab", "chararts/b.ab"])
        output = self.base / "export"
        copied = run({**payload, "output": str(output)})
        self.assertEqual(copied["plans"], scan["plans"])
        self.assertEqual(copied["written"], 2)
        manifest = json.loads((output / RESOURCE_MANIFEST).read_text())
        self.assertEqual(manifest["bundleAssets"], {"chararts/a.ab": ["asset/a"], "chararts/b.ab": ["asset/b"]})
        self.assertEqual([item["appearanceAliases"] for item in manifest["resources"]], [["a"], ["b"]])
        self.assertEqual([(output / item["file"]).read_bytes() for item in manifest["resources"]], [b"a", b"b"])
        self.assertFalse((self.mod / "two" / RESOURCE_MANIFEST).exists())

    def test_invalid_or_duplicate_paths_are_rejected_before_export(self):
        for invalid in [[{**self.second, "file": "../outside.skel"}],
                        [{**self.second, "target": "sub/name"}],
                        [{**self.second, "bundle": "not-a-bundle"}],
                        [self.second, self.second], "invalid"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                run({"source": str(self.mod), "bindings": invalid})

    def test_multi_scope_reload_matches_only_supplied_and_physical_bundles(self):
        game = self.base / "game/Arknights.exe"
        game.parent.mkdir()
        game.write_bytes(b"unused")
        bundles = game.parent / "Arknights_Data/StreamingAssets/AB/Windows/chararts"
        bundles.mkdir(parents=True)
        for stem in "abc":
            (bundles / (stem + ".ab")).write_bytes(b"unused")
        source = self.base / "deployed"
        source.mkdir()
        first = self.mod / "one"
        second = self.mod / "two"
        payload = {"action": "build-bundles", "source": str(source), "gamePath": str(game),
                   "scopeSources": [str(first), str(second)], "output": str(self.base / "patch"),
                   "scopeBindings": [None, {"bindings": [{**self.second, "file": "resource.skel"}]}]}
        with self.assertRaisesRegex(ValueError, "scope bindings"):
            run({**payload, "scopeBindings": [None]})
        with patch("bundle_builder.bundle_records", side_effect=AssertionError("No package parsing needed")):
            result = run(payload)
        self.assertEqual(result["managedBindingsVersion"], 1)
        self.assertEqual(sorted(item["logical"] for item in result["removedBundles"]), ["chararts/a.ab", "chararts/b.ab"])
