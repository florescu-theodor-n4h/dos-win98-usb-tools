from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import mscompress
import msexpand


ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = (b"MS-DOS 6.22 payload\r\n" * 80) + bytes(range(256))


class FormatUnitTests(unittest.TestCase):
    def test_every_encoder_method_round_trips(self) -> None:
        methods = (
            "kwaj-store",
            "kwaj-xor",
            "kwaj-szdd",
            "kwaj-lzh",
            "kwaj-mszip",
            "szdd",
            "szdd-qbasic",
            "auto",
        )
        for method in methods:
            with self.subTest(method=method):
                metadata = (
                    {}
                    if method in ("szdd", "szdd-qbasic")
                    else {"filename": b"PAYLOAD", "extension": b"SYS"}
                )
                encoded, selected = mscompress.compress_bytes(
                    PAYLOAD, method, level=6, **metadata
                )
                info = msexpand.detect_container(encoded)
                self.assertEqual(msexpand.decompress_container(encoded, info, len(PAYLOAD)), PAYLOAD)
                self.assertTrue(selected)

    def test_cli_compress_and_expand_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "CONFIG.SYS"
            source.write_bytes(PAYLOAD)
            compressed = root / "CONFIG.SY_"

            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "mscompress.py"),
                    "--method",
                    "kwaj-lzh",
                    "-o",
                    str(compressed),
                    str(source),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            source.unlink()
            subprocess.run(
                [sys.executable, str(ROOT / "msexpand.py"), str(compressed)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(source.read_bytes(), PAYLOAD)
