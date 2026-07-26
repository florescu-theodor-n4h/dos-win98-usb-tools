from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("doit", ROOT / "doit.py")
assert SPEC and SPEC.loader
doit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(doit)


class DoitUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        doit.BOM.clear()

    def test_dos_name_normalization_and_payload_policy(self) -> None:
        self.assertEqual(doit.normalize_dos_name("command.co_"), "COMMAND.CO_")
        self.assertEqual(doit.guessed_output_name("command.co_"), "COMMAND.COM")
        self.assertTrue(doit.plausible_dos_filename("HIMEM.SYS"))
        self.assertFalse(doit.plausible_dos_filename("TOO-LONG-NAME.SYS"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = root / "HIMEM.SYS"
            payload.write_bytes(b"payload")
            self.assertTrue(doit.is_dos_payload_file(payload))
            (root / "SETUP.EXE").write_bytes(b"setup")
            self.assertFalse(doit.is_dos_payload_file(root / "SETUP.EXE"))

    def test_python_zip_extraction_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "HIMEM.SY_"
            candidate = root / "result"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("HIMEM.SYS", b"expanded payload")

            method, name = doit.try_python_archive(source, candidate)

            self.assertEqual(method, "python-zip")
            self.assertEqual(name, "HIMEM.SYS")
            self.assertEqual(candidate.read_bytes(), b"expanded payload")

    def test_python_zip_over_limit_leaves_no_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "TOO-LARGE.SY_"
            candidate = root / "result"
            with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("TOO-LARGE.SYS", b"x" * 32)

            original_limit = doit.MAX_DECOMPRESSED_FILE
            try:
                doit.MAX_DECOMPRESSED_FILE = 16
                method, name = doit.try_python_archive(source, candidate)
            finally:
                doit.MAX_DECOMPRESSED_FILE = original_limit

            self.assertEqual((method, name), ("", ""))
            self.assertFalse(candidate.exists())

    def test_tree_bom_uses_final_destination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            stage = root / "stage"
            final = root / "final"
            source.mkdir()
            (source / "SETUP.EXE").write_bytes(b"setup")

            doit.copy_tree_with_bom(
                source,
                stage,
                "install-win98",
                "copy",
                bom_destination_root=final,
            )

            self.assertEqual((stage / "SETUP.EXE").read_bytes(), b"setup")
            self.assertEqual(Path(doit.BOM[-1]["destination"]), final / "SETUP.EXE")

