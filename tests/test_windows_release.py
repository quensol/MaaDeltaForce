from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from tools import build_release


class WindowsReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.stage = cls.root / "DeltaForceMaa-v1.0.0-win64-portable"
        cls.stage.mkdir()
        build_release.copy_project_files(cls.stage, "1.0.0")

    def assert_windows_payload(self, paths):
        modules = {p for p in paths if p.startswith("agent/")}
        self.assertEqual(modules, {f"agent/{name}" for name in build_release.WINDOWS_AGENT_FILES})
        self.assertTrue({"agent/actions.py", "agent/profit_service.py", "agent/updater.py"} <= modules)
        self.assertTrue({"gui_app.py", "maa_runner.py", "capture_screen.py"} <= paths)
        self.assertNotIn("agent/controller_plugins.py", paths)
        self.assertFalse([p for p in paths if "iphone" in p.lower() or p.endswith((".command", ".dylib"))])

    def test_installer_source_tree_has_no_mirroring_code_or_instructions(self):
        files = {p.relative_to(self.stage).as_posix(): p for p in self.stage.rglob("*") if p.is_file()}
        self.assert_windows_payload(files.keys())
        for name, path in files.items():
            if path.suffix == ".py" or name == "README.md":
                with self.subTest(file=name):
                    self.assertNotRegex(path.read_text(encoding="utf-8"), r"(?i)iphone|pyobjc|MacOSController")

    def test_portable_and_update_archives_have_only_windows_controllers(self):
        for archive, build, prefix in (
            ("portable.zip", build_release.create_zip_archive, self.stage.name + "/"),
            ("update.zip", build_release.create_app_update_archive, ""),
        ):
            with self.subTest(archive=archive):
                output = self.root / archive
                build(self.stage, output)
                with zipfile.ZipFile(output) as package:
                    paths = {name.removeprefix(prefix) for name in package.namelist()}
                    self.assert_windows_payload(paths)

    def test_source_and_packaged_entry_points_advertise_available_controllers(self):
        for script in ("maa_runner.py", "capture_screen.py"):
            for cwd in (self.stage, build_release.PROJECT_ROOT):
                with self.subTest(script=script, directory=cwd):
                    result = subprocess.run(
                        [sys.executable, "-B", "-E", "-X", "utf8", script, "--help"],
                        cwd=cwd,
                        capture_output=True,
                        encoding="utf-8",
                        check=True,
                        timeout=30,
                    )
                    if cwd == self.stage:
                        self.assertIn("{cloud,cdp,native}", result.stdout)
                        self.assertNotIn("iphone", result.stdout.lower())
                    else:
                        self.assertIn("{cloud,cdp,native,iphone}", result.stdout)
