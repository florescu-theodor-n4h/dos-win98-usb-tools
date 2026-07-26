from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
PYTHON_TOOLS = ("doit.py", "mscompress.py", "msexpand.py", "msexpand-1.py")


class RepositorySmokeTests(unittest.TestCase):
    def test_all_python_tools_compile(self) -> None:
        subprocess.run(
            [sys.executable, "-m", "py_compile", *(str(ROOT / path) for path in PYTHON_TOOLS)],
            check=True,
        )

    def test_compression_tools_show_help(self) -> None:
        for tool in ("mscompress.py", "msexpand.py", "msexpand-1.py"):
            with self.subTest(tool=tool):
                result = subprocess.run(
                    [sys.executable, str(ROOT / tool), "--help"],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0)
                self.assertIn("usage", result.stdout.lower())

    def test_c_reference_source_is_attributed_and_documented(self) -> None:
        source = (ROOT / "kwajd.c").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("libmspack", source)
        self.assertIn("kwajd.c", readme)

