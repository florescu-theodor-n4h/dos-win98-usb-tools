#!/usr/bin/env python3
"""
One-argument, dependency-free Microsoft EXPAND-style decompressor.

Usage:
    python3 msexpand.py FILE.SY_

The destination is always created beside the input. Its DOS name is selected
in this order: KWAJ embedded filename/extension fields, the normal SZDD
missing-character field, then conservative filename/content inference such as
.SY_ -> .SYS, .EX_ -> .EXE and .CO_ -> .COM.

Supported containers:
  * Microsoft KWAJ methods 0 through 4
  * normal Microsoft SZDD
  * the QBasic SZDD variant

Safety properties:
  * exactly one input argument; no output path or overwrite switch
  * strict signatures, method values, offsets and optional-header bounds
  * unknown KWAJ flag bits are preserved as opaque header-gap metadata
  * bounded input/output, LZSS windows, Huffman trees and MSZIP frames
  * declared output length is enforced whenever present
  * input symlinks and non-regular files are refused
  * destination symlinks, existing paths and non-regular files are refused
  * output is committed from a same-directory temporary file
  * embedded DOS path syntax, control characters and device names are refused

This program expands one file; it is not an archive extractor.
"""

from __future__ import annotations

import dataclasses
import errno
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import zlib
from typing import Optional, Sequence


VERSION = "2.1"

KWAJ_SIGNATURE = b"KWAJ\x88\xF0\x27\xD1"
SZDD_SIGNATURE = b"SZDD\x88\xF0\x27\x33"
SZDD_QBASIC_SIGNATURE = b"SZ \x88\xF0\x27\x33\xD1"

KWAJ_FIXED_HEADER_SIZE = 0x0E
KWAJ_KNOWN_FLAGS = 0x003F

FLAG_LENGTH = 0x0001
FLAG_UNKNOWN1 = 0x0002
FLAG_UNKNOWN2 = 0x0004
FLAG_FILENAME = 0x0008
FLAG_EXTENSION = 0x0010
FLAG_EXTRA_TEXT = 0x0020

METHOD_NAMES = {
    0: "none",
    1: "xor-ff",
    2: "qbasic-lzss",
    3: "lz-huffman",
    4: "mszip",
}

DEFAULT_MAX_INPUT = 512 * 1024 * 1024
DEFAULT_MAX_OUTPUT = 512 * 1024 * 1024
MSZIP_FRAME_SIZE = 32768
LZSS_WINDOW_SIZE = 4096
LZSS_WINDOW_FILL = 0x20


class ExpandError(Exception):
    """Base class for controlled, user-facing failures."""


class FormatError(ExpandError):
    """Malformed, unsupported, or internally inconsistent input."""


class LimitError(ExpandError):
    """A configured resource limit would be exceeded."""


class IntegrityError(ExpandError):
    """Decoded output conflicts with a declared size or stream boundary."""


class BitEOF(Exception):
    """Not enough physical bits remain in the compressed stream."""


@dataclasses.dataclass(frozen=True)
class ContainerInfo:
    kind: str
    data_offset: int
    declared_length: Optional[int]
    method: Optional[int] = None
    flags: int = 0
    unknown_flags: int = 0
    filename_raw: Optional[bytes] = None
    extension_raw: Optional[bytes] = None
    unknown1: Optional[bytes] = None
    unknown2: Optional[bytes] = None
    extra_text: Optional[bytes] = None
    header_gap: bytes = b""
    szdd_missing_char: Optional[int] = None
    header_end: int = 0

    @property
    def method_name(self) -> str:
        if self.kind.startswith("SZDD"):
            return "lzss"
        if self.method is None:
            return "unknown"
        return METHOD_NAMES.get(self.method, f"unknown-{self.method}")

    @property
    def embedded_base(self) -> Optional[str]:
        if self.filename_raw is None:
            return None
        return self.filename_raw.decode("cp437")

    @property
    def embedded_extension(self) -> Optional[str]:
        if self.extension_raw is None:
            return None
        return self.extension_raw.decode("cp437")

    @property
    def embedded_name(self) -> Optional[str]:
        if self.filename_raw is None and self.extension_raw is None:
            return None
        base = self.embedded_base or ""
        ext = self.embedded_extension or ""
        return base + (("." + ext) if ext else "")


class BoundedOutput:
    """Accumulates bytes while enforcing maximum and declared lengths."""

    __slots__ = ("_data", "max_output", "expected")

    def __init__(self, max_output: int, expected: Optional[int]) -> None:
        if max_output < 0:
            raise ValueError("max_output must be non-negative")
        if expected is not None and expected > max_output:
            raise LimitError(
                f"declared output length {expected} exceeds limit {max_output}"
            )
        self._data = bytearray()
        self.max_output = max_output
        self.expected = expected

    def __len__(self) -> int:
        return len(self._data)

    def reserve(self, count: int, context: str) -> None:
        if count < 0:
            raise FormatError(f"negative output count in {context}")
        new_len = len(self._data) + count
        if new_len > self.max_output:
            raise LimitError(
                f"{context} would expand output to {new_len} bytes; "
                f"limit is {self.max_output}"
            )
        if self.expected is not None and new_len > self.expected:
            raise IntegrityError(
                f"{context} would exceed declared output length "
                f"{self.expected}"
            )

    def append(self, value: int, context: str = "decoder") -> None:
        self.reserve(1, context)
        self._data.append(value & 0xFF)

    def extend(self, values: bytes | bytearray, context: str = "decoder") -> None:
        self.reserve(len(values), context)
        self._data.extend(values)

    def complete(self) -> bytes:
        if self.expected is not None and len(self._data) != self.expected:
            raise IntegrityError(
                f"decoded {len(self._data)} bytes, expected exactly "
                f"{self.expected}"
            )
        return bytes(self._data)


class MSBBitReader:
    """Simple MSB-first bit reader with physical EOF, never zero-padding."""

    __slots__ = ("data", "bitpos")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.bitpos = 0

    @property
    def remaining(self) -> int:
        return len(self.data) * 8 - self.bitpos

    def read(self, count: int) -> int:
        if count < 0:
            raise ValueError("negative bit count")
        if self.remaining < count:
            raise BitEOF
        value = 0
        for _ in range(count):
            byte = self.data[self.bitpos >> 3]
            shift = 7 - (self.bitpos & 7)
            value = (value << 1) | ((byte >> shift) & 1)
            self.bitpos += 1
        return value


class CanonicalHuffman:
    """Strict complete canonical Huffman tree, decoded MSB-first."""

    __slots__ = ("codes", "max_bits")

    def __init__(self, lengths: Sequence[int], label: str) -> None:
        if not lengths:
            raise FormatError(f"empty Huffman length list for {label}")
        if any(length < 0 or length > 15 for length in lengths):
            raise FormatError(f"Huffman code length outside 0..15 in {label}")

        max_bits = max(lengths)
        if max_bits == 0:
            raise FormatError(f"all Huffman code lengths are zero in {label}")

        counts = [0] * (max_bits + 1)
        for length in lengths:
            if length:
                counts[length] += 1

        # A complete prefix tree has exactly zero slots left. This mirrors the
        # reference decoder, which rejects both over-subscribed and incomplete
        # length sets.
        slots = 1
        for bits in range(1, max_bits + 1):
            slots = (slots << 1) - counts[bits]
            if slots < 0:
                raise FormatError(f"over-subscribed Huffman tree in {label}")
        if slots != 0:
            raise FormatError(f"incomplete Huffman tree in {label}")

        next_code = [0] * (max_bits + 1)
        code = 0
        for bits in range(1, max_bits + 1):
            code = (code + counts[bits - 1]) << 1
            next_code[bits] = code

        codes: dict[tuple[int, int], int] = {}
        for symbol, length in enumerate(lengths):
            if length:
                symbol_code = next_code[length]
                next_code[length] += 1
                key = (length, symbol_code)
                if key in codes:
                    raise FormatError(f"duplicate Huffman code in {label}")
                codes[key] = symbol

        self.codes = codes
        self.max_bits = max_bits

    def decode(self, reader: MSBBitReader) -> int:
        code = 0
        for length in range(1, self.max_bits + 1):
            code = (code << 1) | reader.read(1)
            symbol = self.codes.get((length, code))
            if symbol is not None:
                return symbol
        raise FormatError("bit sequence does not exist in Huffman tree")


def _u16le(data: bytes, offset: int, label: str) -> int:
    end = offset + 2
    if end > len(data):
        raise FormatError(f"truncated {label}")
    return struct.unpack_from("<H", data, offset)[0]


def _u32le(data: bytes, offset: int, label: str) -> int:
    end = offset + 4
    if end > len(data):
        raise FormatError(f"truncated {label}")
    return struct.unpack_from("<I", data, offset)[0]


def _take(
    data: bytes,
    pos: int,
    count: int,
    label: str,
    *,
    limit: Optional[int] = None,
) -> tuple[bytes, int]:
    boundary = len(data) if limit is None else min(limit, len(data))
    if count < 0 or pos < 0 or pos + count > boundary:
        raise FormatError(f"truncated {label}")
    return data[pos : pos + count], pos + count


def _read_c_string(
    data: bytes,
    pos: int,
    max_chars: int,
    label: str,
    *,
    limit: Optional[int] = None,
) -> tuple[bytes, int]:
    # KWAJ stores DOS 8.3 components as NUL-terminated strings. The filename
    # may occupy at most 8 bytes plus NUL, and the extension 3 bytes plus NUL.
    boundary = len(data) if limit is None else min(limit, len(data))
    max_stored = max_chars + 1
    end = min(boundary, pos + max_stored)
    if pos >= boundary:
        raise FormatError(f"truncated {label}")
    terminator = data.find(b"\x00", pos, end)
    if terminator < 0:
        raise FormatError(
            f"{label} is not NUL-terminated within {max_stored} bytes "
            "before the compressed-data offset"
        )
    return data[pos:terminator], terminator + 1


def parse_kwaj(data: bytes) -> ContainerInfo:
    """Parse KWAJ exactly in the optional-field order used by kwajd.c.

    The 16-bit data offset is authoritative. Known fields must fit entirely
    before it. Bytes between the final known field and the data offset are
    preserved as an opaque header gap; this safely supports producer padding
    and future/unknown flag fields without misidentifying them as payload.
    """
    if len(data) < KWAJ_FIXED_HEADER_SIZE:
        raise FormatError("file is shorter than the 14-byte KWAJ header")
    if data[:8] != KWAJ_SIGNATURE:
        raise FormatError("invalid KWAJ signature")

    method = _u16le(data, 0x08, "KWAJ compression method")
    data_offset = _u16le(data, 0x0A, "KWAJ data offset")
    flags = _u16le(data, 0x0C, "KWAJ flags")

    if method not in METHOD_NAMES:
        raise FormatError(f"unsupported KWAJ compression method {method}")
    if data_offset < KWAJ_FIXED_HEADER_SIZE:
        raise FormatError(
            f"KWAJ data offset 0x{data_offset:04X} points inside fixed header"
        )
    if data_offset > len(data):
        raise FormatError(
            f"KWAJ data offset {data_offset} is beyond file size {len(data)}"
        )

    unknown_flags = flags & ~KWAJ_KNOWN_FLAGS
    pos = KWAJ_FIXED_HEADER_SIZE
    declared_length: Optional[int] = None
    unknown1: Optional[bytes] = None
    unknown2: Optional[bytes] = None
    filename_raw: Optional[bytes] = None
    extension_raw: Optional[bytes] = None
    extra_text: Optional[bytes] = None

    if flags & FLAG_LENGTH:
        field, pos = _take(
            data, pos, 4, "KWAJ decompressed length", limit=data_offset
        )
        declared_length = struct.unpack("<I", field)[0]

    if flags & FLAG_UNKNOWN1:
        unknown1, pos = _take(
            data, pos, 2, "KWAJ unknown 2-byte field", limit=data_offset
        )

    if flags & FLAG_UNKNOWN2:
        length_bytes, pos = _take(
            data, pos, 2, "KWAJ unknown section length", limit=data_offset
        )
        length = struct.unpack("<H", length_bytes)[0]
        unknown2, pos = _take(
            data, pos, length, "KWAJ unknown section", limit=data_offset
        )

    if flags & FLAG_FILENAME:
        filename_raw, pos = _read_c_string(
            data, pos, 8, "KWAJ filename", limit=data_offset
        )

    if flags & FLAG_EXTENSION:
        extension_raw, pos = _read_c_string(
            data, pos, 3, "KWAJ extension", limit=data_offset
        )

    if flags & FLAG_EXTRA_TEXT:
        length_bytes, pos = _take(
            data, pos, 2, "KWAJ extra-text length", limit=data_offset
        )
        length = struct.unpack("<H", length_bytes)[0]
        extra_text, pos = _take(
            data, pos, length, "KWAJ extra text", limit=data_offset
        )

    # This is both alignment/padding and storage for fields selected by flag
    # bits newer than the six understood by libmspack's kwajd.c.
    header_gap = data[pos:data_offset]

    return ContainerInfo(
        kind="KWAJ",
        method=method,
        data_offset=data_offset,
        declared_length=declared_length,
        flags=flags,
        unknown_flags=unknown_flags,
        filename_raw=filename_raw,
        extension_raw=extension_raw,
        unknown1=unknown1,
        unknown2=unknown2,
        extra_text=extra_text,
        header_gap=header_gap,
        header_end=pos,
    )

def parse_szdd(data: bytes) -> ContainerInfo:
    if data.startswith(SZDD_SIGNATURE):
        if len(data) < 14:
            raise FormatError("truncated normal SZDD header")
        if data[8] != 0x41:
            raise FormatError(
                f"unsupported SZDD compression mode 0x{data[8]:02X}; expected 0x41"
            )
        return ContainerInfo(
            kind="SZDD",
            data_offset=14,
            declared_length=_u32le(data, 10, "SZDD output length"),
            szdd_missing_char=data[9],
            header_end=14,
        )

    if data.startswith(SZDD_QBASIC_SIGNATURE):
        if len(data) < 12:
            raise FormatError("truncated QBasic SZDD header")
        return ContainerInfo(
            kind="SZDD-QBASIC",
            data_offset=12,
            declared_length=_u32le(data, 8, "QBasic SZDD output length"),
            header_end=12,
        )

    raise FormatError("invalid SZDD signature")


def detect_container(data: bytes) -> ContainerInfo:
    if data.startswith(KWAJ_SIGNATURE[:4]):
        return parse_kwaj(data)
    if data.startswith(b"SZ"):
        return parse_szdd(data)
    raise FormatError(
        "unrecognized signature; expected KWAJ, normal SZDD, or QBasic SZDD"
    )


def decompress_lzss(
    payload: bytes,
    *,
    qbasic: bool,
    expected: Optional[int],
    max_output: int,
) -> bytes:
    window = bytearray([LZSS_WINDOW_FILL]) * LZSS_WINDOW_SIZE
    pos = LZSS_WINDOW_SIZE - (18 if qbasic else 16)
    src = 0
    out = BoundedOutput(max_output, expected)

    while src < len(payload):
        control = payload[src]
        src += 1

        for bit in range(8):
            # EOF at a token boundary is the format's normal terminator.
            if src >= len(payload):
                return out.complete()

            if control & (1 << bit):
                value = payload[src]
                src += 1
                out.append(value, "LZSS literal")
                window[pos] = value
                pos = (pos + 1) & 0xFFF
            else:
                # A match token must contain both bytes. One remaining byte is
                # corruption, not a clean token-boundary EOF.
                if src + 2 > len(payload):
                    raise FormatError("truncated LZSS match token")
                low = payload[src]
                high_len = payload[src + 1]
                src += 2
                match_pos = low | ((high_len & 0xF0) << 4)
                match_len = (high_len & 0x0F) + 3
                out.reserve(match_len, "LZSS match")
                for _ in range(match_len):
                    value = window[match_pos]
                    out._data.append(value)
                    window[pos] = value
                    pos = (pos + 1) & 0xFFF
                    match_pos = (match_pos + 1) & 0xFFF

            if expected is not None and len(out) == expected:
                # The declared length is authoritative. Any remaining bits in
                # the current control byte are padding/unused producer state.
                return out.complete()

    return out.complete()


def _read_lzh_lengths(
    reader: MSBBitReader, encoding_type: int, count: int, label: str
) -> list[int]:
    if encoding_type not in (0, 1, 2, 3):
        raise FormatError(f"invalid LZH length encoding type {encoding_type}")

    if encoding_type == 0:
        implied = {16: 4, 32: 5, 64: 6, 256: 8}.get(count)
        if implied is None:
            raise FormatError(f"unsupported LZH table size {count}")
        return [implied] * count

    try:
        if encoding_type == 1:
            current = reader.read(4)
            lengths = [current]
            for _ in range(1, count):
                if reader.read(1) == 0:
                    pass
                elif reader.read(1) == 0:
                    current += 1
                    if current > 15:
                        raise FormatError(
                            f"Huffman length overflow in {label} type-1 encoding"
                        )
                else:
                    current = reader.read(4)
                lengths.append(current)
            return lengths

        if encoding_type == 2:
            current = reader.read(4)
            lengths = [current]
            for _ in range(1, count):
                selector = reader.read(2)
                if selector == 3:
                    current = reader.read(4)
                else:
                    current += selector - 1
                    if current < 0 or current > 15:
                        raise FormatError(
                            f"Huffman length outside 0..15 in {label} "
                            "type-2 encoding"
                        )
                lengths.append(current)
            return lengths

        return [reader.read(4) for _ in range(count)]
    except BitEOF as exc:
        raise FormatError(f"truncated Huffman length list for {label}") from exc


def decompress_lzh(
    payload: bytes, *, expected: Optional[int], max_output: int
) -> bytes:
    reader = MSBBitReader(payload)
    try:
        encoding_types = [reader.read(4) for _ in range(6)]
    except BitEOF as exc:
        raise FormatError("truncated LZH encoding-type header") from exc

    if any(value > 3 for value in encoding_types):
        raise FormatError(
            "LZH encoding-type nybbles must each be in the range 0..3"
        )

    specs = (
        ("MATCHLEN1", 16),
        ("MATCHLEN2", 16),
        ("LITLEN", 32),
        ("OFFSET", 64),
        ("LITERAL", 256),
    )
    trees: dict[str, CanonicalHuffman] = {}
    for index, (label, count) in enumerate(specs):
        lengths = _read_lzh_lengths(
            reader, encoding_types[index], count, label
        )
        trees[label] = CanonicalHuffman(lengths, label)

    window = bytearray([LZSS_WINDOW_FILL]) * LZSS_WINDOW_SIZE
    pos = 0
    literal_run_was_short = False
    out = BoundedOutput(max_output, expected)

    def eof_result() -> bytes:
        if expected is not None and len(out) != expected:
            raise IntegrityError(
                f"LZH stream ended after {len(out)} bytes, expected {expected}"
            )
        return out.complete()

    while True:
        if expected is not None and len(out) == expected:
            return out.complete()

        try:
            tree_name = "MATCHLEN2" if literal_run_was_short else "MATCHLEN1"
            match_code = trees[tree_name].decode(reader)
        except BitEOF:
            return eof_result()

        if match_code > 0:
            match_len = match_code + 2
            try:
                high = trees["OFFSET"].decode(reader)
                low = reader.read(6)
            except BitEOF:
                return eof_result()

            offset = (high << 6) | low
            out.reserve(match_len, "LZH match")
            literal_run_was_short = False
            for _ in range(match_len):
                value = window[(pos + 4096 - offset) & 0xFFF]
                out._data.append(value)
                window[pos] = value
                pos = (pos + 1) & 0xFFF
            continue

        try:
            literal_len = trees["LITLEN"].decode(reader) + 1
        except BitEOF:
            return eof_result()

        out.reserve(literal_len, "LZH literal run")
        literal_run_was_short = literal_len != 32
        for _ in range(literal_len):
            try:
                value = trees["LITERAL"].decode(reader)
            except BitEOF:
                # Match libmspack's EOF behavior: already-decoded literals in
                # the run remain valid; the incomplete next symbol is ignored.
                return eof_result()
            out._data.append(value)
            window[pos] = value
            pos = (pos + 1) & 0xFFF


def _inflate_raw_block(compressed: bytes, history: bytes, block_index: int) -> bytes:
    try:
        if history:
            inflater = zlib.decompressobj(wbits=-15, zdict=history)
        else:
            inflater = zlib.decompressobj(wbits=-15)
        decoded = inflater.decompress(compressed, MSZIP_FRAME_SIZE + 1)
    except zlib.error as exc:
        raise FormatError(f"MSZIP block {block_index}: DEFLATE error: {exc}") from exc

    if len(decoded) > MSZIP_FRAME_SIZE:
        raise FormatError(
            f"MSZIP block {block_index} expands beyond 32768 bytes"
        )
    if inflater.unconsumed_tail:
        # With max_length=32769 this indicates either an over-sized frame or
        # data that could not be consumed before the output cap.
        raise FormatError(
            f"MSZIP block {block_index} exceeds its 32768-byte output frame"
        )
    if not inflater.eof:
        raise FormatError(f"MSZIP block {block_index} has no DEFLATE end marker")
    if inflater.unused_data:
        raise FormatError(
            f"MSZIP block {block_index} contains {len(inflater.unused_data)} "
            "trailing byte(s) after the DEFLATE stream"
        )

    try:
        flushed = inflater.flush()
    except zlib.error as exc:
        raise FormatError(f"MSZIP block {block_index}: flush error: {exc}") from exc
    if flushed:
        decoded += flushed
        if len(decoded) > MSZIP_FRAME_SIZE:
            raise FormatError(
                f"MSZIP block {block_index} expands beyond 32768 bytes"
            )
    return decoded


def decompress_mszip(
    payload: bytes, *, expected: Optional[int], max_output: int
) -> bytes:
    pos = 0
    block_index = 0
    history = b""
    out = BoundedOutput(max_output, expected)
    saw_terminator = False

    while True:
        if pos + 2 > len(payload):
            raise FormatError("MSZIP stream is missing its zero-length terminator")
        block_len = _u16le(payload, pos, "MSZIP block length")
        pos += 2
        if block_len == 0:
            saw_terminator = True
            break

        block_index += 1
        if block_len < 2:
            raise FormatError(
                f"MSZIP block {block_index} length {block_len} is too small for CK"
            )
        if pos + block_len > len(payload):
            raise FormatError(
                f"MSZIP block {block_index} declares {block_len} bytes but only "
                f"{len(payload) - pos} remain"
            )

        block = payload[pos : pos + block_len]
        pos += block_len
        if block[:2] != b"CK":
            raise FormatError(f"MSZIP block {block_index} is missing CK signature")

        decoded = _inflate_raw_block(block[2:], history, block_index)
        out.extend(decoded, f"MSZIP block {block_index}")
        history = (history + decoded)[-MSZIP_FRAME_SIZE:]

        if expected is not None and len(out) == expected:
            # Even when the declared length has been reached, require the
            # structural zero terminator next; this catches hidden extra blocks.
            if pos + 2 > len(payload) or payload[pos : pos + 2] != b"\x00\x00":
                raise IntegrityError(
                    "MSZIP reached declared output length before stream terminator"
                )

    if not saw_terminator:  # defensive; loop exits only through terminator
        raise FormatError("MSZIP stream has no terminator")
    if any(payload[pos:]):
        raise FormatError("non-zero trailing bytes after MSZIP terminator")
    return out.complete()


def decompress_container(
    data: bytes, info: ContainerInfo, max_output: int
) -> bytes:
    payload = data[info.data_offset :]
    expected = info.declared_length

    if info.kind == "SZDD":
        return decompress_lzss(
            payload, qbasic=False, expected=expected, max_output=max_output
        )
    if info.kind == "SZDD-QBASIC":
        return decompress_lzss(
            payload, qbasic=True, expected=expected, max_output=max_output
        )

    assert info.kind == "KWAJ"
    assert info.method is not None

    if info.method == 0:
        out = BoundedOutput(max_output, expected)
        out.extend(payload, "KWAJ uncompressed payload")
        return out.complete()
    if info.method == 1:
        out = BoundedOutput(max_output, expected)
        out.extend(bytes(value ^ 0xFF for value in payload), "KWAJ XOR payload")
        return out.complete()
    if info.method == 2:
        return decompress_lzss(
            payload, qbasic=True, expected=expected, max_output=max_output
        )
    if info.method == 3:
        return decompress_lzh(payload, expected=expected, max_output=max_output)
    if info.method == 4:
        return decompress_mszip(payload, expected=expected, max_output=max_output)

    raise FormatError(f"unsupported KWAJ method {info.method}")


_DOS_DEVICE_STEMS = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

# COMPRESS.EXE normally replaces the final extension character with an
# underscore. KWAJ can store the exact extension, and normal SZDD stores the
# missing final character. These guesses are used only when neither source of
# exact metadata is available.
_COMMON_COMPRESSED_EXTENSIONS = {
    "38_": "386",
    "AC_": "ACM",
    "BA_": "BAT",
    "BM_": "BMP",
    "CA_": "CAT",
    "CH_": "CHM",
    "CM_": "CMD",
    "CN_": "CNT",
    "CO_": "COM",
    "CR_": "CRT",
    "CU_": "CUR",
    "DA_": "DAT",
    "DL_": "DLL",
    "DR_": "DRV",
    "EX_": "EXE",
    "FO_": "FON",
    "GI_": "GID",
    "GR_": "GRP",
    "HL_": "HLP",
    "IC_": "ICO",
    "KE_": "KEY",
    "LO_": "LOG",
    "LS_": "LST",
    "NL_": "NLS",
    "OC_": "OCX",
    "OV_": "OVL",
    "PI_": "PIF",
    "RT_": "RTF",
    "SC_": "SCR",
    "SY_": "SYS",
    "TL_": "TLB",
    "TS_": "TSP",
    "TT_": "TTF",
    "TX_": "TXT",
    "VB_": "VBX",
    "VX_": "VXD",
    "WA_": "WAV",
    "WR_": "WRI",
}


def _split_dos_name(name: str) -> tuple[str, str]:
    dot = name.rfind(".")
    if dot <= 0:
        return name, ""
    return name[:dot], name[dot + 1 :]


def _apply_case_like(value: str, model: str) -> str:
    if model.islower():
        return value.lower()
    if model.isupper():
        return value.upper()
    return value.upper()


def _looks_like_inf(data: bytes) -> bool:
    # INF and INI both use sectioned text. These markers are strongly associated
    # with setup INF files; otherwise INI is the conservative DOS-era default.
    sample = data[:131072].decode("latin-1", errors="ignore").upper()
    return any(
        marker in sample
        for marker in (
            "[VERSION]",
            "SIGNATURE=",
            "[MANUFACTURER]",
            "[DEFAULTINSTALL]",
            "COPYFILES=",
            "ADDSERVICE=",
        )
    )


def _pe_is_dll(data: bytes) -> bool:
    if len(data) < 0x40 or data[:2] != b"MZ":
        return False
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return False
    characteristics = struct.unpack_from("<H", data, pe_offset + 22)[0]
    return bool(characteristics & 0x2000)


def guess_extension(input_extension: str, input_base: str, decoded: bytes) -> Optional[str]:
    """Recover a likely final extension only when exact metadata is absent."""
    compressed = input_extension.upper()

    if compressed == "IN_":
        guessed = "INF" if _looks_like_inf(decoded) else "INI"
    elif compressed == "CP_":
        # DOS code-page files normally begin with 0xFF + "FONT"; Windows
        # Control Panel applets are executable modules.
        if decoded.startswith(b"\xFFFONT") or input_base.upper() in {
            "EGA", "EGA2", "EGA3", "ISO", "CPI"
        }:
            guessed = "CPI"
        elif decoded.startswith(b"MZ"):
            guessed = "CPL"
        else:
            guessed = "CPI"
    elif compressed == "DO_":
        guessed = "DOT" if input_base.upper() in {"NORMAL", "GLOBAL"} else "DOC"
    elif compressed == "MI_":
        guessed = "MID" if decoded.startswith(b"MThd") else "MIF"
    else:
        guessed = _COMMON_COMPRESSED_EXTENSIONS.get(compressed)

    if guessed is not None:
        return _apply_case_like(guessed, input_extension)

    # Last-resort content hints are deliberately narrow. They are used only
    # for an underscore extension that is otherwise unknown.
    if input_extension.endswith("_"):
        if decoded.startswith(b"MZ"):
            guessed = "DLL" if _pe_is_dll(decoded) else "EXE"
        elif decoded.startswith(b"MThd"):
            guessed = "MID"
        elif decoded.startswith(b"RIFF") and decoded[8:12] == b"WAVE":
            guessed = "WAV"
        elif decoded.startswith(b"BM"):
            guessed = "BMP"
        elif decoded.startswith(b"\x00\x00\x01\x00"):
            guessed = "ICO"
        elif decoded.startswith(b"\x00\x00\x02\x00"):
            guessed = "CUR"
        else:
            return None
        return _apply_case_like(guessed, input_extension)

    return None


def sanitize_output_name(name: str) -> str:
    if not name:
        raise FormatError("inferred output filename is empty")
    if name in (".", ".."):
        raise FormatError("inferred output filename is not safe")
    if any(ch in name for ch in '<>:"/\\|?*'):
        raise FormatError("inferred output filename contains unsafe path characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise FormatError("inferred output filename contains control characters")
    if name.endswith((" ", ".")):
        raise FormatError("inferred output filename has an unsafe trailing space or dot")
    stem = name.split(".", 1)[0].rstrip(" .").upper()
    if stem in _DOS_DEVICE_STEMS:
        raise FormatError(f"inferred output filename {name!r} is a reserved DOS device")
    if len(name.encode("utf-8")) > 255:
        raise FormatError("inferred output filename is too long")
    return name


def infer_output_path(
    input_path: Path, info: ContainerInfo, decoded: bytes
) -> tuple[Path, str]:
    """Infer the destination beside the input, preferring exact metadata."""
    input_name = input_path.name
    input_base, input_ext = _split_dos_name(input_name)

    # Normal SZDD stores the exact character that COMPRESS.EXE replaced with
    # the final underscore. This reconstructs the whole current source name.
    if (
        info.kind == "SZDD"
        and info.szdd_missing_char not in (None, 0)
        and input_name.endswith("_")
    ):
        missing = chr(info.szdd_missing_char)
        candidate = sanitize_output_name(input_name[:-1] + missing)
        return input_path.with_name(candidate), "SZDD missing-character header"

    embedded_base = info.embedded_base
    embedded_ext = info.embedded_extension
    has_base_field = info.filename_raw is not None
    has_ext_field = info.extension_raw is not None

    if has_base_field or has_ext_field:
        base = embedded_base if embedded_base else input_base
        ext = embedded_ext if embedded_ext else None
        source_parts = []
        if has_base_field:
            source_parts.append("KWAJ filename field")
        if has_ext_field:
            source_parts.append("KWAJ extension field")

        if not ext:
            ext = guess_extension(input_ext, input_base, decoded)
            if ext:
                source_parts.append("extension guess")

        candidate = base + (("." + ext) if ext else "")
        candidate = sanitize_output_name(candidate)
        return input_path.with_name(candidate), " + ".join(source_parts)

    guessed_ext = guess_extension(input_ext, input_base, decoded)
    if guessed_ext:
        candidate = sanitize_output_name(input_base + "." + guessed_ext)
        return input_path.with_name(candidate), "compressed-extension/content guess"

    candidate = sanitize_output_name(input_name + ".expanded")
    return input_path.with_name(candidate), "safe fallback"


def validate_output_absent(path: Path) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ExpandError(f"cannot inspect output path {path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise ExpandError(f"refusing existing output symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ExpandError(f"refusing existing non-regular output: {path}")
    raise ExpandError(f"output already exists: {path}")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write")
        written += count


def _fsync_directory(parent: Path) -> None:
    try:
        dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_write_new(path: Path, data: bytes) -> None:
    """Commit a new file without ever replacing an existing path.

    A same-directory temporary file is fully written first. Where hard links
    are supported, link() provides an atomic no-clobber commit. FAT and other
    filesystems without hard links fall back to O_EXCL creation, which still
    guarantees no overwrite; a failed partial fallback file is removed.
    """
    parent = path.parent
    if not parent.exists() or not parent.is_dir():
        raise ExpandError(f"output directory does not exist: {parent}")
    validate_output_absent(path)

    fd = -1
    temp_name: Optional[str] = None
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
        )
        _write_all(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = -1

        try:
            hard_link = getattr(os, "link", None)
            if hard_link is None:
                raise OSError(getattr(errno, "EOPNOTSUPP", errno.EPERM), "hard links unavailable")
            hard_link(temp_name, path)
        except FileExistsError as exc:
            raise ExpandError(f"output already exists: {path}") from exc
        except OSError as exc:
            unsupported = {
                errno.EPERM,
                errno.EACCES,
                getattr(errno, "EOPNOTSUPP", errno.EPERM),
                getattr(errno, "ENOTSUP", errno.EPERM),
                errno.EXDEV,
            }
            if exc.errno not in unsupported:
                raise

            out_fd = -1
            created = False
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                out_fd = os.open(path, flags, 0o600)
                created = True
                _write_all(out_fd, data)
                os.fsync(out_fd)
            except FileExistsError as create_exc:
                raise ExpandError(f"output already exists: {path}") from create_exc
            except OSError:
                if created:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                raise
            finally:
                if out_fd >= 0:
                    os.close(out_fd)

        try:
            os.unlink(temp_name)
            temp_name = None
        except OSError:
            # The destination is already committed. Cleanup is retried below,
            # but a stale temporary hard link must not turn success into a
            # false decompression failure.
            pass
        _fsync_directory(parent)
    except ExpandError:
        raise
    except OSError as exc:
        raise ExpandError(f"failed to create {path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass

def read_input(path: Path, max_input: int) -> bytes:
    # Refuse input symlinks and bind all validation to the opened descriptor,
    # rather than trusting a path that could be swapped between stat() and read().
    try:
        before = path.lstat()
    except OSError as exc:
        raise ExpandError(f"cannot inspect input {path}: {exc}") from exc
    if stat.S_ISLNK(before.st_mode):
        raise ExpandError(f"refusing input symlink: {path}")
    if not stat.S_ISREG(before.st_mode):
        raise ExpandError(f"input is not a regular file: {path}")
    if before.st_size > max_input:
        raise LimitError(
            f"input is {before.st_size} bytes; configured input limit is {max_input}"
        )

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ExpandError(f"cannot open input {path}: {exc}") from exc

    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ExpandError(f"opened input is not a regular file: {path}")
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ExpandError("input path changed while being opened")
        if opened.st_size > max_input:
            raise LimitError(
                f"input is {opened.st_size} bytes; configured input limit is {max_input}"
            )

        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_input - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_input:
                raise LimitError(
                    f"input grew beyond configured input limit {max_input}"
                )
            chunks.append(chunk)

        after = os.fstat(fd)
        if (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino):
            raise ExpandError("opened input object changed while being read")
        if total != after.st_size or after.st_size != opened.st_size:
            raise ExpandError(
                "input size changed while it was being read; refusing inconsistent data"
            )
        if getattr(after, "st_mtime_ns", None) != getattr(opened, "st_mtime_ns", None):
            raise ExpandError(
                "input modification time changed while it was being read"
            )
        return b"".join(chunks)
    except OSError as exc:
        raise ExpandError(f"cannot read input {path}: {exc}") from exc
    finally:
        os.close(fd)


def human_size(value: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    number = float(value)
    for unit in units:
        if number < 1024.0 or unit == units[-1]:
            return f"{value} B" if unit == "B" else f"{number:.2f} {unit}"
        number /= 1024.0
    return f"{value} B"


def _metadata_preview(data: Optional[bytes], limit: int = 48) -> str:
    if data is None:
        return "not present"
    shown = data[:limit]
    suffix = "..." if len(data) > limit else ""
    return shown.hex(" ") + suffix


def _text_preview(data: Optional[bytes], limit: int = 120) -> str:
    if data is None:
        return "not present"
    text = data[:limit].decode("cp437")
    escaped = text.encode("unicode_escape").decode("ascii")
    return escaped + ("..." if len(data) > limit else "")


def print_result(
    input_path: Path,
    output_path: Path,
    data: bytes,
    decoded: bytes,
    info: ContainerInfo,
    naming_source: str,
) -> None:
    print(f"expanded: {input_path} -> {output_path}")
    print(
        f"format: {info.kind}; compression: {info.method_name}; "
        f"{len(data)} -> {len(decoded)} bytes"
    )
    print(f"name source: {naming_source}")

    if info.kind == "KWAJ":
        print(
            f"KWAJ header: method={info.method}; data_offset=0x{info.data_offset:04X}; "
            f"flags=0x{info.flags:04X}"
        )
        if info.flags & FLAG_LENGTH:
            print(f"  original length: {info.declared_length}")
        if info.flags & FLAG_UNKNOWN1:
            print(f"  unknown1: {_metadata_preview(info.unknown1)}")
        if info.flags & FLAG_UNKNOWN2:
            print(
                f"  unknown2: {len(info.unknown2 or b'')} byte(s): "
                f"{_metadata_preview(info.unknown2)}"
            )
        if info.flags & FLAG_FILENAME:
            print(f"  original base: {info.embedded_base!r}")
        if info.flags & FLAG_EXTENSION:
            print(f"  original extension: {info.embedded_extension!r}")
        if info.flags & FLAG_EXTRA_TEXT:
            print(
                f"  extra text: {len(info.extra_text or b'')} byte(s): "
                f"{_text_preview(info.extra_text)}"
            )
        if info.unknown_flags:
            print(f"  unknown flag bits: 0x{info.unknown_flags:04X}")
        if info.header_gap:
            print(
                f"  opaque header gap: {len(info.header_gap)} byte(s): "
                f"{_metadata_preview(info.header_gap)}"
            )
    elif info.kind == "SZDD":
        missing = info.szdd_missing_char or 0
        print(f"SZDD missing filename character: 0x{missing:02X}")


def usage(program: str) -> str:
    return (
        f"Usage: {program} FILE\n"
        "Expand one KWAJ/SZDD file beside the input. The output name is taken "
        "from embedded metadata or safely inferred. Existing files are never replaced."
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    program = Path(sys.argv[0]).name or "msexpand.py"

    if arguments in (["-h"], ["--help"], ["/?"]):
        print(usage(program))
        return 0
    if arguments in (["-V"], ["--version"]):
        print(f"{program} {VERSION}")
        return 0
    if len(arguments) != 1:
        print(usage(program), file=sys.stderr)
        return 2

    try:
        input_path = Path(arguments[0])
        data = read_input(input_path, DEFAULT_MAX_INPUT)
        info = detect_container(data)

        if info.declared_length is not None and info.declared_length > DEFAULT_MAX_OUTPUT:
            raise LimitError(
                f"declared output length {info.declared_length} exceeds fixed "
                f"safety limit {DEFAULT_MAX_OUTPUT}"
            )

        decoded = decompress_container(data, info, DEFAULT_MAX_OUTPUT)
        output_path, naming_source = infer_output_path(input_path, info, decoded)

        if input_path.resolve(strict=False) == output_path.resolve(strict=False):
            raise ExpandError("inferred output path is the input path")

        atomic_write_new(output_path, decoded)
        print_result(input_path, output_path, data, decoded, info, naming_source)
        return 0

    except (ExpandError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
