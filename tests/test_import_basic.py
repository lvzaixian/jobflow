import csv
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1] / "scripts" / "import_basic.py"
spec = importlib.util.spec_from_file_location("import_basic", MODULE)
basic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(basic)


class ImportBasicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.source = self.base / "certificate.txt"
        self.source.write_bytes(b"education evidence\n")
        self.plan = [self.record("B001", self.source)]

    def record(self, source_id, path):
        return dict(source_id=source_id, source_path=str(path),
                    kind="original", derived_from="")

    def rows(self):
        with (self.root / ".local/originals/manifest.csv").open(newline="") as f:
            return list(csv.DictReader(f))

    def test_copy_preserves_source_and_private_notes(self):
        notes = self.root / ".local/profile.md"
        notes.parent.mkdir()
        notes.write_text("manual notes\n")
        source_before = self.source.stat()
        result = basic.import_basic(self.plan, self.root)
        row = self.rows()[0]
        target = self.root / ".local" / row["local_path"]
        self.assertEqual(result["copied"], 1)
        self.assertEqual(target.read_bytes(), b"education evidence\n")
        self.assertEqual(self.source.stat().st_mtime_ns, source_before.st_mtime_ns)
        self.assertEqual(self.source.stat().st_mode, source_before.st_mode)
        self.assertEqual(notes.read_text(), "manual notes\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(basic.verify(self.plan, self.root), {"verified": 1})

    def test_aliases_and_repeated_import_share_one_copy(self):
        alias = self.base / "renamed.pdf"
        alias.write_bytes(self.source.read_bytes())
        self.plan.append(self.record("B002", alias))
        basic.import_basic(self.plan, self.root)
        manifest = (self.root / ".local/originals/manifest.csv").read_bytes()
        result = basic.import_basic(self.plan, self.root)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(len({row["local_path"] for row in self.rows()}), 1)
        self.assertEqual(result, {"copied": 0, "added": 0})
        self.assertEqual((self.root / ".local/originals/manifest.csv").read_bytes(), manifest)

    def test_existing_copy_reused_as_source_preserves_its_permissions(self):
        basic.import_basic(self.plan, self.root)
        target = self.root / ".local" / self.rows()[0]["local_path"]
        target.chmod(0o640)
        copied_source = [self.record("B002", target)]
        self.assertEqual(basic.import_basic(copied_source, self.root), {"copied": 0, "added": 1})
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        self.assertEqual(basic.verify(copied_source, self.root), {"verified": 1})

    def test_same_names_and_changed_sources_preserve_old_versions(self):
        other = self.base / "other"
        other.mkdir()
        same_name = other / self.source.name
        same_name.write_bytes(b"different version")
        basic.import_basic(self.plan + [self.record("B002", same_name)], self.root)
        old_targets = {row["local_path"]: (self.root / ".local" / row["local_path"]).read_bytes()
                       for row in self.rows()}
        self.source.write_bytes(b"updated evidence")
        basic.import_basic(self.plan, self.root)
        self.assertEqual(len(self.rows()), 3)
        for path, content in old_targets.items():
            self.assertEqual((self.root / ".local" / path).read_bytes(), content)
        self.assertEqual(basic.verify(self.plan, self.root), {"verified": 1})

    def test_copy_interruption_leaves_no_valid_record_and_can_retry(self):
        def interrupted(source, target):
            target.write(b"incomplete")
            raise OSError("simulated interruption")
        with patch.object(basic.shutil, "copyfileobj", side_effect=interrupted):
            with self.assertRaises(OSError):
                basic.import_basic(self.plan, self.root)
        self.assertFalse((self.root / ".local/originals/manifest.csv").exists())
        self.assertEqual(list((self.root / ".local/originals/basic").iterdir()), [])
        basic.import_basic(self.plan, self.root)
        self.assertEqual(basic.verify(self.plan, self.root), {"verified": 1})

    def test_manifest_failure_recovers_final_copy_even_through_alias(self):
        alias = self.base / "alias.pdf"
        alias.write_bytes(self.source.read_bytes())
        with patch.object(basic.os, "replace", side_effect=OSError("registration interrupted")):
            with self.assertRaises(OSError):
                basic.import_basic(self.plan, self.root)
        self.assertFalse((self.root / ".local/originals/manifest.csv").exists())
        result = basic.import_basic([self.record("B002", alias)] + self.plan, self.root)
        self.assertEqual(result["copied"], 0)
        self.assertEqual(len(list((self.root / ".local/originals/basic").iterdir())), 1)
        self.assertEqual(basic.verify(self.plan, self.root), {"verified": 1})

    def test_damaged_or_escaping_manifest_is_not_overwritten(self):
        basic.import_basic(self.plan, self.root)
        manifest = self.root / ".local/originals/manifest.csv"
        valid = manifest.read_text()
        for broken in ["wrong,header\n", valid.replace("originals/basic/", "../outside/"),
                       valid.replace("original,", "invalid,"), valid + valid.splitlines()[1] + "\n"]:
            with self.subTest(broken=broken[:12]):
                manifest.write_text(broken)
                with self.assertRaises(ValueError):
                    basic.import_basic(self.plan, self.root)
                self.assertEqual(manifest.read_text(), broken)
        manifest.write_text(valid)
        target = self.root / ".local" / self.rows()[0]["local_path"]
        target.write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            basic.import_basic(self.plan, self.root)
        self.assertEqual(target.read_bytes(), b"damaged")

    def test_rejects_symlink_target_and_invalid_plan(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / ".local").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            basic.import_basic(self.plan, self.root)
        self.assertEqual(list(outside.iterdir()), [])
        (self.root / ".local").unlink()
        for entry in [dict(self.plan[0], unexpected="value"),
                      dict(self.plan[0], source_path="relative.txt"),
                      dict(self.plan[0], source_id="../B001")]:
            with self.assertRaises(ValueError):
                basic.import_basic([entry], self.root)

    def test_source_changed_during_copy_is_not_registered(self):
        original_copy = basic.shutil.copyfileobj
        def changing(source, target):
            original_copy(source, target)
            self.source.write_bytes(b"changed during copy")
        with patch.object(basic.shutil, "copyfileobj", side_effect=changing):
            with self.assertRaises(ValueError):
                basic.import_basic(self.plan, self.root)
        self.assertFalse((self.root / ".local/originals/manifest.csv").exists())

    def test_cli_uses_script_root_and_only_outputs_counts(self):
        script = self.root / "scripts/import_basic.py"
        script.parent.mkdir()
        script.write_bytes(MODULE.read_bytes())
        plan_file = self.base / "plan.json"
        plan_file.write_text(json.dumps(self.plan))
        result = subprocess.run([sys.executable, str(script), str(plan_file)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"copied": 1, "added": 1, "verified": 1})
        self.assertEqual(result.stderr, "")
        self.source.unlink()
        failed = subprocess.run([sys.executable, str(script), str(plan_file)],
                                capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(json.loads(failed.stderr), {"failed": 1})
        self.assertEqual(failed.stdout, "")


if __name__ == "__main__":
    unittest.main()
