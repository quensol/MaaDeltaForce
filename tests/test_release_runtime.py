from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.build_release import bundle_msvc_runtime


class ReleaseRuntimeTests(unittest.TestCase):
    def test_cpp_runtime_is_available_without_importing_qt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            qt_dir = runtime / "Lib" / "site-packages" / "PySide6"
            qt_dir.mkdir(parents=True)
            for name in ("msvcp140.dll", "msvcp140_1.dll", "concrt140.dll"):
                (qt_dir / name).write_bytes(name.encode())
            # Embedded Python already provides this DLL; do not replace it.
            (runtime / "vcruntime140.dll").write_bytes(b"python runtime")
            (qt_dir / "vcruntime140.dll").write_bytes(b"qt runtime")
            bundle_msvc_runtime(runtime)
            for name in ("msvcp140.dll", "msvcp140_1.dll", "concrt140.dll"):
                self.assertEqual((runtime / name).read_bytes(), name.encode())
            self.assertEqual((runtime / "vcruntime140.dll").read_bytes(), b"python runtime")

    def test_missing_cpp_runtime_fails_the_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                bundle_msvc_runtime(Path(tmp))


if __name__ == "__main__":
    unittest.main()
