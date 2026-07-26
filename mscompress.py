#!/usr/bin/env python3
"""
Dependency-free Microsoft COMPRESS-style encoder for KWAJ and SZDD files.

The default command:

    python3 mscompress.py COMMAND.COM

creates COMMAND.CO_ using the common MS-DOS 6.22 KWAJ layout: method 3
(LZ + canonical Huffman), a decompressed-length field, flags 0x0001, and
compressed data beginning at offset 0x0012.

Only the Python standard library is used. KWAJ methods 0 through 4, normal
SZDD, and QBasic SZDD are supported. The compressor writes standards-valid
streams; it does not claim bit-for-bit identity with Microsoft's proprietary
match-selection and Huffman heuristics.
"""

from __future__ import annotations

import argparse
from collections import deque
import dataclasses
import errno
import heapq
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import zlib
from typing import Iterable, Optional, Sequence


VERSION = "1.2"

KWAJ_SIGNATURE = b"KWAJ\x88\xF0\x27\xD1"
SZDD_SIGNATURE = b"SZDD\x88\xF0\x27\x33"
SZDD_QBASIC_SIGNATURE = b"SZ \x88\xF0\x27\x33\xD1"

FLAG_LENGTH = 0x0001
FLAG_UNKNOWN1 = 0x0002
FLAG_UNKNOWN2 = 0x0004
FLAG_FILENAME = 0x0008
FLAG_EXTENSION = 0x0010
FLAG_EXTRA_TEXT = 0x0020

KWAJ_FIXED_HEADER_SIZE = 0x0E
LZSS_WINDOW_SIZE = 4096
LZSS_FILL = 0x20
MSZIP_FRAME_SIZE = 32768
DEFAULT_MAX_INPUT = 16 * 1024 * 1024

METHOD_ALIASES = {
    "dos622": "kwaj-lzh",
    "kwaj-lzh": "kwaj-lzh",
    "kwaj3": "kwaj-lzh",
    "lzh": "kwaj-lzh",
    "kwaj-szdd": "kwaj-szdd",
    "kwaj2": "kwaj-szdd",
    "kwaj-mszip": "kwaj-mszip",
    "kwaj4": "kwaj-mszip",
    "mszip": "kwaj-mszip",
    "kwaj-store": "kwaj-store",
    "kwaj0": "kwaj-store",
    "store": "kwaj-store",
    "kwaj-xor": "kwaj-xor",
    "kwaj1": "kwaj-xor",
    "xor": "kwaj-xor",
    "szdd": "szdd",
    "szdd-qbasic": "szdd-qbasic",
    "qbasic": "szdd-qbasic",
    "auto": "auto",
}

KWAJ_METHOD_NUMBER = {
    "kwaj-store": 0,
    "kwaj-xor": 1,
    "kwaj-szdd": 2,
    "kwaj-lzh": 3,
    "kwaj-mszip": 4,
}


class CompressError(Exception):
    """Controlled, user-facing compressor failure."""


class LimitError(CompressError):
    """A configured size limit was exceeded."""


@dataclasses.dataclass(frozen=True, slots=True)
class Match:
    length: int
    distance: Optional[int]

    @property
    def virtual_space(self) -> bool:
        return self.distance is None


@dataclasses.dataclass(frozen=True, slots=True)
class LZToken:
    literal: Optional[int] = None
    length: int = 0
    distance: Optional[int] = None

    @property
    def is_literal(self) -> bool:
        return self.literal is not None


@dataclasses.dataclass(frozen=True, slots=True)
class LZHToken:
    literals: Optional[bytes] = None
    length: int = 0
    distance: int = 0

    @property
    def is_literal_run(self) -> bool:
        return self.literals is not None


@dataclasses.dataclass(frozen=True, slots=True)
class HuffmanPlan:
    encoding_type: int
    lengths: tuple[int, ...]
    codes: tuple[Optional[tuple[int, int]], ...]
    length_bits: tuple[tuple[int, int], ...]
    total_bits: int


class MSBBitWriter:
    __slots__ = ("_out", "_current", "_used", "bit_count")

    def __init__(self) -> None:
        self._out = bytearray()
        self._current = 0
        self._used = 0
        self.bit_count = 0

    def write(self, value: int, count: int) -> None:
        if count < 0:
            raise ValueError("negative bit count")
        if count == 0:
            return
        if value < 0 or value >= (1 << count):
            raise ValueError(f"value {value} does not fit in {count} bits")
        for shift in range(count - 1, -1, -1):
            self._current = (self._current << 1) | ((value >> shift) & 1)
            self._used += 1
            self.bit_count += 1
            if self._used == 8:
                self._out.append(self._current)
                self._current = 0
                self._used = 0

    def write_pairs(self, pairs: Iterable[tuple[int, int]]) -> None:
        for value, count in pairs:
            self.write(value, count)

    def finish(self, pad_bit: int = 0) -> bytes:
        if pad_bit not in (0, 1):
            raise ValueError("pad bit must be 0 or 1")
        if self._used:
            remaining = 8 - self._used
            self._current <<= remaining
            if pad_bit:
                self._current |= (1 << remaining) - 1
            self._out.append(self._current)
            self._current = 0
            self._used = 0
        return bytes(self._out)


def _chain_limit(level: int) -> int:
    return (0, 4, 8, 16, 32, 64, 128, 256, 512, 1024)[level]


def _match_length(data: bytes, position: int, distance: int, maximum: int) -> int:
    length = 0
    end = min(len(data), position + maximum)
    while position + length < end:
        if data[position + length] != data[position + length - distance]:
            break
        length += 1
    return length


def _space_run(data: bytes, position: int, maximum: int) -> int:
    length = 0
    end = min(len(data), position + maximum)
    while position + length < end and data[position + length] == LZSS_FILL:
        length += 1
    return length


ChainEntry = int | deque[int]


def _key3(data: bytes, position: int) -> int:
    """Return a compact integer key for three input bytes."""
    return (data[position] << 16) | (data[position + 1] << 8) | data[position + 2]


def _find_match(
    data: bytes,
    position: int,
    maximum: int,
    chains: dict[int, ChainEntry],
    chain_limit: int,
) -> Match:
    if maximum < 3 or position + 3 > len(data) or chain_limit == 0:
        return Match(0, 0)

    best_length = 0
    best_distance: Optional[int] = 0
    entry = chains.get(_key3(data, position))
    if entry is not None:
        candidates: Iterable[int]
        if isinstance(entry, int):
            candidates = (entry,)
        else:
            candidates = reversed(entry)
        checked = 0
        for candidate in candidates:
            distance = position - candidate
            if distance <= 0:
                continue
            # A 12-bit ring index represents a logical distance of 4096 as
            # offset zero. Rejecting it loses a valid edge of the window.
            if distance > LZSS_WINDOW_SIZE:
                break
            checked += 1
            length = _match_length(data, position, distance, maximum)
            if length > best_length or (
                length == best_length
                and length >= 3
                and isinstance(best_distance, int)
                and distance < best_distance
            ):
                best_length = length
                best_distance = distance
                if length == maximum:
                    break
            if checked >= chain_limit:
                break

    if best_length < 3:
        return Match(0, 0)
    return Match(best_length, best_distance)


def _expire_chain_position(
    data: bytes, position: int, chains: dict[int, ChainEntry]
) -> None:
    """Discard the position that has just moved outside the 4 KiB window."""
    expired = position - LZSS_WINDOW_SIZE
    if expired < 0 or expired + 3 > len(data):
        return
    key = _key3(data, expired)
    entry = chains.get(key)
    if entry is None:
        return
    if isinstance(entry, int):
        if entry <= expired:
            del chains[key]
        return
    while entry and entry[0] <= expired:
        entry.popleft()
    if not entry:
        del chains[key]
    elif len(entry) == 1:
        chains[key] = entry[0]


def _remember_positions(
    data: bytes,
    start: int,
    count: int,
    chains: dict[int, ChainEntry],
) -> None:
    end = min(len(data), start + count)
    for position in range(start, end):
        _expire_chain_position(data, position, chains)
        if position + 3 > len(data):
            break
        key = _key3(data, position)
        entry = chains.get(key)
        if entry is None:
            chains[key] = position
        elif isinstance(entry, int):
            chains[key] = deque((entry, position))
        else:
            entry.append(position)


def _iter_lz_tokens(
    data: bytes, *, max_match: int, level: int
) -> Iterable[LZToken]:
    """Yield LZ tokens while retaining only the active 4 KiB match window."""
    if not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 9:
        raise CompressError("compression level must be an integer from 0 through 9")
    chains: dict[int, ChainEntry] = {}
    limit = _chain_limit(level)
    position = 0

    while position < len(data):
        maximum = min(max_match, len(data) - position)
        match = _find_match(data, position, maximum, chains, limit)
        if match.length >= 3:
            token = LZToken(length=match.length, distance=match.distance)
            consumed = match.length
        else:
            token = LZToken(literal=data[position])
            consumed = 1
        _remember_positions(data, position, consumed, chains)
        position += consumed
        yield token


def tokenize_lz(data: bytes, *, max_match: int, level: int) -> list[LZToken]:
    """Materialize tokens for diagnostics/tests; encoders use the stream."""
    return list(_iter_lz_tokens(data, max_match=max_match, level=level))


def encode_lzss(data: bytes, *, qbasic: bool, level: int) -> bytes:
    tokens = iter(_iter_lz_tokens(data, max_match=18, level=level))
    initial_position = 4096 - (18 if qbasic else 16)
    output_position = 0
    out = bytearray()

    while True:
        group: list[LZToken] = []
        for _ in range(8):
            try:
                group.append(next(tokens))
            except StopIteration:
                break
        if not group:
            break
        control = 0
        body = bytearray()
        for bit, token in enumerate(group):
            if token.is_literal:
                control |= 1 << bit
                body.append(token.literal or 0)
                output_position += 1
                continue

            if token.distance is None:
                match_position = 0
            else:
                ring_position = (initial_position + output_position) & 0xFFF
                match_position = (ring_position - token.distance) & 0xFFF
            length = token.length
            if not 3 <= length <= 18:
                raise AssertionError("invalid LZSS match length")
            body.append(match_position & 0xFF)
            body.append(((match_position >> 4) & 0xF0) | (length - 3))
            output_position += length

        out.append(control)
        out.extend(body)

    return bytes(out)


def _group_lzh_tokens(tokens: Iterable[LZToken]) -> list[LZHToken]:
    grouped: list[LZHToken] = []
    pending = bytearray()

    def flush() -> None:
        while pending:
            chunk = bytes(pending[:32])
            del pending[:32]
            grouped.append(LZHToken(literals=chunk))

    for token in tokens:
        if token.is_literal:
            pending.append(token.literal or 0)
            if len(pending) == 32:
                flush()
            continue
        flush()
        distance = 1 if token.distance is None else token.distance
        grouped.append(
            LZHToken(length=token.length, distance=distance)
        )
    flush()
    return grouped


def _huffman_lengths(frequencies: Sequence[int]) -> Optional[list[int]]:
    active: list[tuple[int, int, object]] = []
    serial = 0
    for symbol, frequency in enumerate(frequencies):
        if frequency > 0:
            heapq.heappush(active, (frequency, serial, symbol))
            serial += 1

    if not active:
        heapq.heappush(active, (1, serial, 0))
        serial += 1
        heapq.heappush(active, (1, serial, 1))
        serial += 1
    elif len(active) == 1:
        used = active[0][2]
        dummy = 0 if used != 0 else 1
        heapq.heappush(active, (1, serial, dummy))
        serial += 1

    while len(active) > 1:
        weight_a, _serial_a, node_a = heapq.heappop(active)
        weight_b, _serial_b, node_b = heapq.heappop(active)
        node = (node_a, node_b)
        heapq.heappush(active, (weight_a + weight_b, serial, node))
        serial += 1

    lengths = [0] * len(frequencies)
    root = active[0][2]
    stack: list[tuple[object, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, int):
            lengths[node] = max(depth, 1)
        else:
            left, right = node
            stack.append((right, depth + 1))
            stack.append((left, depth + 1))

    # The reference decoder accepts lengths through 16. A value of 16 cannot
    # be written directly in a four-bit field, but encodings 1 and 2 can reach
    # it by incrementing from 15.
    if max(lengths) > 16:
        return None
    return lengths


def _canonical_codes(lengths: Sequence[int]) -> tuple[Optional[tuple[int, int]], ...]:
    max_bits = max(lengths, default=0)
    counts = [0] * (max_bits + 1)
    for length in lengths:
        if length:
            counts[length] += 1

    slots = 1
    for bits in range(1, max_bits + 1):
        slots = (slots << 1) - counts[bits]
        if slots < 0:
            raise AssertionError("oversubscribed Huffman lengths")
    if max_bits == 0 or slots != 0:
        raise AssertionError("incomplete Huffman lengths")

    next_code = [0] * (max_bits + 1)
    code = 0
    for bits in range(1, max_bits + 1):
        code = (code + counts[bits - 1]) << 1
        next_code[bits] = code

    result: list[Optional[tuple[int, int]]] = [None] * len(lengths)
    for symbol, length in enumerate(lengths):
        if length:
            result[symbol] = (next_code[length], length)
            next_code[length] += 1
    return tuple(result)


def _length_encoding_pairs(
    lengths: Sequence[int], encoding_type: int
) -> Optional[tuple[tuple[int, int], ...]]:
    if encoding_type == 0:
        return ()
    pairs: list[tuple[int, int]] = []
    if encoding_type == 3:
        if any(value > 15 for value in lengths):
            return None
        return tuple((value, 4) for value in lengths)

    current = lengths[0]
    if current > 15:
        return None
    pairs.append((current, 4))
    if encoding_type == 1:
        for value in lengths[1:]:
            if value == current:
                pairs.append((0, 1))
            elif value == current + 1 and current < 16:
                pairs.append((2, 2))  # binary 10
                current = value
            else:
                if value > 15:
                    return None
                pairs.append((3, 2))  # binary 11
                pairs.append((value, 4))
                current = value
        return tuple(pairs)

    if encoding_type == 2:
        for value in lengths[1:]:
            delta = value - current
            if delta == -1:
                pairs.append((0, 2))
            elif delta == 0:
                pairs.append((1, 2))
            elif delta == 1:
                pairs.append((2, 2))
            else:
                if value > 15:
                    return None
                pairs.append((3, 2))
                pairs.append((value, 4))
            current = value
        return tuple(pairs)

    raise ValueError("invalid Huffman length encoding type")


def _pair_bit_count(pairs: Sequence[tuple[int, int]]) -> int:
    return sum(count for _value, count in pairs)


def _fixed_lengths(symbol_count: int) -> list[int]:
    return [
        {16: 4, 32: 5, 64: 6, 256: 8}[symbol_count]
    ] * symbol_count


def _make_huffman_plan(
    frequencies: Sequence[int], *, force_fixed: bool
) -> HuffmanPlan:
    symbol_count = len(frequencies)
    fixed = _fixed_lengths(symbol_count)
    fixed_cost = sum(frequency * fixed[symbol] for symbol, frequency in enumerate(frequencies))
    fixed_plan = HuffmanPlan(
        encoding_type=0,
        lengths=tuple(fixed),
        codes=_canonical_codes(fixed),
        length_bits=(),
        total_bits=fixed_cost,
    )
    if force_fixed:
        return fixed_plan

    dynamic = _huffman_lengths(frequencies)
    if dynamic is None:
        return fixed_plan

    dynamic_symbol_cost = sum(
        frequency * dynamic[symbol]
        for symbol, frequency in enumerate(frequencies)
    )
    candidates: list[HuffmanPlan] = [fixed_plan]
    for encoding_type in (1, 2, 3):
        pairs = _length_encoding_pairs(dynamic, encoding_type)
        if pairs is None:
            continue
        total = dynamic_symbol_cost + _pair_bit_count(pairs)
        candidates.append(
            HuffmanPlan(
                encoding_type=encoding_type,
                lengths=tuple(dynamic),
                codes=_canonical_codes(dynamic),
                length_bits=pairs,
                total_bits=total,
            )
        )
    return min(candidates, key=lambda plan: (plan.total_bits, plan.encoding_type))


def _write_huffman_symbol(writer: MSBBitWriter, plan: HuffmanPlan, symbol: int) -> None:
    code = plan.codes[symbol]
    if code is None:
        raise AssertionError(f"symbol {symbol} has no Huffman code")
    writer.write(code[0], code[1])


def _decode_padding_symbol(
    pattern: int,
    bit_count: int,
    position: int,
    plan: HuffmanPlan,
) -> tuple[Optional[int], int]:
    """Decode one symbol using only real byte-alignment padding bits.

    ``None`` means that a physical-EOF decoder must consume an injected bit
    before it can complete the symbol, so it stops without producing output.
    """
    by_code = {
        (length, value): symbol
        for symbol, entry in enumerate(plan.codes)
        if entry is not None
        for value, length in (entry,)
    }
    code = 0
    for length in range(1, max(plan.lengths, default=0) + 1):
        if position >= bit_count:
            return None, position
        shift = bit_count - 1 - position
        code = (code << 1) | ((pattern >> shift) & 1)
        position += 1
        symbol = by_code.get((length, code))
        if symbol is not None:
            return symbol, position
    raise AssertionError("complete Huffman table failed to decode a bit prefix")


def _lzh_padding_is_safe(
    pattern: int,
    bit_count: int,
    plans: dict[str, HuffmanPlan],
    short_literal_run: bool,
) -> bool:
    """Whether this suffix cannot complete another output-producing token."""
    position = 0
    match_name = "MATCHLEN2" if short_literal_run else "MATCHLEN1"
    match_symbol, position = _decode_padding_symbol(
        pattern, bit_count, position, plans[match_name]
    )
    if match_symbol is None:
        return True

    if match_symbol > 0:
        offset_symbol, position = _decode_padding_symbol(
            pattern, bit_count, position, plans["OFFSET"]
        )
        if offset_symbol is None:
            return True
        # The reference decoder emits a match only after all six low offset
        # bits have been consumed successfully.
        return bit_count - position < 6

    literal_length, position = _decode_padding_symbol(
        pattern, bit_count, position, plans["LITLEN"]
    )
    if literal_length is None:
        return True
    first_literal, _position = _decode_padding_symbol(
        pattern, bit_count, position, plans["LITERAL"]
    )
    # Completing the first literal code would already append one extra byte.
    return first_literal is None


def _choose_lzh_padding(
    writer: MSBBitWriter,
    plans: dict[str, HuffmanPlan],
    short_literal_run: bool,
) -> Optional[tuple[int, int]]:
    padding_bits = (-writer.bit_count) & 7
    if padding_bits == 0:
        return (0, 0)
    for pattern in range(1 << padding_bits):
        if _lzh_padding_is_safe(
            pattern, padding_bits, plans, short_literal_run
        ):
            return pattern, padding_bits
    return None


def encode_kwaj_lzh(
    data: bytes,
    *,
    level: int,
    force_fixed_huffman: bool = False,
    declared_length_present: bool = True,
) -> bytes:
    tokens = _group_lzh_tokens(
        _iter_lz_tokens(data, max_match=17, level=level)
    )

    frequencies = {
        "MATCHLEN1": [0] * 16,
        "MATCHLEN2": [0] * 16,
        "LITLEN": [0] * 32,
        "OFFSET": [0] * 64,
        "LITERAL": [0] * 256,
    }

    short_literal_run = False
    for token in tokens:
        match_table = "MATCHLEN2" if short_literal_run else "MATCHLEN1"
        if token.is_literal_run:
            literal_bytes = token.literals or b""
            frequencies[match_table][0] += 1
            frequencies["LITLEN"][len(literal_bytes) - 1] += 1
            for value in literal_bytes:
                frequencies["LITERAL"][value] += 1
            short_literal_run = len(literal_bytes) < 32
        else:
            frequencies[match_table][token.length - 2] += 1
            encoded_offset = 0 if token.distance == 4096 else token.distance
            frequencies["OFFSET"][encoded_offset >> 6] += 1
            short_literal_run = False

    # Without a declared length there is no formal EOF symbol. Fixed tables
    # guarantee that at most seven byte-padding bits cannot complete a token
    # that emits output, matching the traditional physical-EOF convention.
    force_fixed = force_fixed_huffman or not declared_length_present
    order = ("MATCHLEN1", "MATCHLEN2", "LITLEN", "OFFSET", "LITERAL")
    plans = {
        name: _make_huffman_plan(frequencies[name], force_fixed=force_fixed)
        for name in order
    }

    writer = MSBBitWriter()
    for name in order:
        writer.write(plans[name].encoding_type, 4)
    writer.write(0, 4)  # sixth alignment nybble is read but unused

    for name in order:
        writer.write_pairs(plans[name].length_bits)

    short_literal_run = False
    for token in tokens:
        match_table = "MATCHLEN2" if short_literal_run else "MATCHLEN1"
        if token.is_literal_run:
            literal_bytes = token.literals or b""
            _write_huffman_symbol(writer, plans[match_table], 0)
            _write_huffman_symbol(writer, plans["LITLEN"], len(literal_bytes) - 1)
            for value in literal_bytes:
                _write_huffman_symbol(writer, plans["LITERAL"], value)
            short_literal_run = len(literal_bytes) < 32
        else:
            _write_huffman_symbol(writer, plans[match_table], token.length - 2)
            encoded_offset = 0 if token.distance == 4096 else token.distance
            _write_huffman_symbol(writer, plans["OFFSET"], encoded_offset >> 6)
            writer.write(encoded_offset & 0x3F, 6)
            short_literal_run = False

    padding = _choose_lzh_padding(writer, plans, short_literal_run)
    if padding is None:
        # Dynamic tables can theoretically make every suffix begin a complete
        # token. Fixed tables always leave too few real bits to emit output,
        # so rebuild instead of relying on the optional declared length.
        if force_fixed:
            raise AssertionError("fixed LZH tables have no safe EOF padding")
        return encode_kwaj_lzh(
            data,
            level=level,
            force_fixed_huffman=True,
            declared_length_present=declared_length_present,
        )
    pattern, padding_bits = padding
    writer.write(pattern, padding_bits)
    return writer.finish(0)


def encode_mszip(data: bytes, *, level: int) -> bytes:
    out = bytearray()
    history = b""
    for start in range(0, len(data), MSZIP_FRAME_SIZE):
        frame = data[start : start + MSZIP_FRAME_SIZE]
        if history:
            compressor = zlib.compressobj(level=level, wbits=-15, zdict=history)
        else:
            compressor = zlib.compressobj(level=level, wbits=-15)
        compressed = compressor.compress(frame) + compressor.flush(zlib.Z_FINISH)
        block = b"CK" + compressed
        if len(block) > 0xFFFF:
            raise CompressError("MSZIP block exceeds 65535-byte framing limit")
        out.extend(struct.pack("<H", len(block)))
        out.extend(block)
        history = (history + frame)[-MSZIP_FRAME_SIZE:]
    out.extend(b"\x00\x00")
    return bytes(out)


def _validate_component(
    value: str, maximum: int, label: str, *, allow_empty: bool = False
) -> bytes:
    if not value and not allow_empty:
        raise CompressError(f"{label} must not be empty")
    if any(char in value for char in "\\/:\x00"):
        raise CompressError(f"{label} contains DOS path syntax or NUL")
    try:
        encoded = value.encode("cp437")
    except UnicodeEncodeError as exc:
        raise CompressError(f"{label} is not representable in DOS CP437") from exc
    if len(encoded) > maximum:
        raise CompressError(f"{label} exceeds {maximum} DOS bytes")
    return encoded


def _parse_hex(value: Optional[str], label: str, *, exact: Optional[int] = None) -> Optional[bytes]:
    if value is None:
        return None
    cleaned = "".join(value.split()).replace(":", "").replace("-", "")
    if len(cleaned) % 2:
        raise CompressError(f"{label} must contain a whole number of hexadecimal bytes")
    try:
        decoded = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise CompressError(f"{label} is not valid hexadecimal") from exc
    if exact is not None and len(decoded) != exact:
        raise CompressError(f"{label} must be exactly {exact} bytes")
    if len(decoded) > 0xFFFF:
        raise CompressError(f"{label} exceeds 65535 bytes")
    return decoded


def _input_dos_components(path: Path) -> tuple[str, str]:
    name = path.name
    dot = name.rfind(".")
    if dot > 0 and dot < len(name) - 1:
        return name[:dot], name[dot + 1 :]
    return name, ""


def build_kwaj(
    data: bytes,
    payload: bytes,
    method: int,
    *,
    include_length: bool,
    filename: Optional[bytes],
    extension: Optional[bytes],
    unknown1: Optional[bytes],
    unknown2: Optional[bytes],
    extra_text: Optional[bytes],
    header_gap: bytes,
) -> bytes:
    if not 0 <= method <= 4:
        raise CompressError("KWAJ compression method must be from 0 through 4")
    if include_length and len(data) > 0xFFFFFFFF:
        raise CompressError("input exceeds the KWAJ 32-bit length field")

    flags = 0
    optional = bytearray()

    if include_length:
        flags |= FLAG_LENGTH
        optional.extend(struct.pack("<I", len(data)))
    if unknown1 is not None:
        if len(unknown1) != 2:
            raise CompressError("KWAJ unknown1 must be exactly 2 bytes")
        flags |= FLAG_UNKNOWN1
        optional.extend(unknown1)
    if unknown2 is not None:
        flags |= FLAG_UNKNOWN2
        optional.extend(struct.pack("<H", len(unknown2)))
        optional.extend(unknown2)
    if filename is not None:
        flags |= FLAG_FILENAME
        optional.extend(filename)
        optional.append(0)
    if extension is not None:
        flags |= FLAG_EXTENSION
        optional.extend(extension)
        optional.append(0)
    if extra_text is not None:
        flags |= FLAG_EXTRA_TEXT
        optional.extend(struct.pack("<H", len(extra_text)))
        optional.extend(extra_text)

    # libmspack's KWAJ reader requests at least two bytes while reading a
    # filename/extension C string. A final empty string at physical EOF would
    # therefore be rejected even though its NUL terminator is present. Put one
    # unflagged byte before the authoritative data offset when no later byte
    # exists to provide that harmless look-ahead.
    final_empty_cstring = extra_text is None and (
        (extension == b"") or (extension is None and filename == b"")
    )
    if final_empty_cstring and not header_gap and not payload:
        header_gap = b"\x00"

    data_offset = KWAJ_FIXED_HEADER_SIZE + len(optional) + len(header_gap)
    if data_offset > 0xFFFF:
        raise CompressError("KWAJ optional header exceeds 16-bit data-offset limit")

    fixed = KWAJ_SIGNATURE + struct.pack("<HHH", method, data_offset, flags)
    return fixed + bytes(optional) + header_gap + payload


def _validate_optional_bytes(
    value: Optional[bytes], label: str, maximum: int, *, exact: Optional[int] = None
) -> None:
    if value is None:
        return
    if not isinstance(value, bytes):
        raise CompressError(f"{label} must be bytes or None")
    if exact is not None and len(value) != exact:
        raise CompressError(f"{label} must be exactly {exact} bytes")
    if len(value) > maximum:
        raise CompressError(f"{label} exceeds {maximum} bytes")


def _validate_compress_request(
    data: bytes,
    method_name: str,
    *,
    level: int,
    include_length: bool,
    filename: Optional[bytes],
    extension: Optional[bytes],
    unknown1: Optional[bytes],
    unknown2: Optional[bytes],
    extra_text: Optional[bytes],
    header_gap: bytes,
    szdd_missing_char: int,
) -> str:
    if not isinstance(data, bytes):
        raise CompressError("input data must be bytes")
    if not isinstance(method_name, str):
        raise CompressError("compression method must be a string")
    if not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 9:
        raise CompressError("compression level must be an integer from 0 through 9")
    if not isinstance(include_length, bool):
        raise CompressError("include_length must be boolean")
    if not isinstance(szdd_missing_char, int) or isinstance(szdd_missing_char, bool):
        raise CompressError("SZDD missing character must be an integer byte")
    if not 0 <= szdd_missing_char <= 0xFF:
        raise CompressError("SZDD missing character must be from 0 through 255")

    _validate_optional_bytes(filename, "KWAJ filename", 8)
    _validate_optional_bytes(extension, "KWAJ extension", 3)
    _validate_optional_bytes(unknown1, "KWAJ unknown1", 2, exact=2)
    _validate_optional_bytes(unknown2, "KWAJ unknown2", 0xFFFF)
    _validate_optional_bytes(extra_text, "KWAJ extra text", 0xFFFF)
    if not isinstance(header_gap, bytes):
        raise CompressError("KWAJ header gap must be bytes")
    if len(header_gap) > 0xFFFF:
        raise CompressError("KWAJ header gap exceeds 65535 bytes")
    for value, label in ((filename, "KWAJ filename"), (extension, "KWAJ extension")):
        if value is not None and b"\x00" in value:
            raise CompressError(f"{label} contains an embedded NUL")

    canonical = METHOD_ALIASES.get(method_name, method_name)
    if canonical not in KWAJ_METHOD_NUMBER and canonical not in (
        "szdd", "szdd-qbasic", "auto"
    ):
        raise CompressError(f"unknown compression method {method_name!r}")
    if canonical in ("szdd", "szdd-qbasic"):
        if any(
            value is not None
            for value in (filename, extension, unknown1, unknown2, extra_text)
        ) or header_gap:
            raise CompressError("KWAJ optional fields cannot be used with SZDD")
        if len(data) > 0xFFFFFFFF:
            raise CompressError("input exceeds the SZDD 32-bit length field")
    elif include_length and len(data) > 0xFFFFFFFF:
        raise CompressError("input exceeds the KWAJ 32-bit length field")
    return canonical


def compress_bytes(
    data: bytes,
    method_name: str,
    *,
    level: int,
    include_length: bool = True,
    filename: Optional[bytes] = None,
    extension: Optional[bytes] = None,
    unknown1: Optional[bytes] = None,
    unknown2: Optional[bytes] = None,
    extra_text: Optional[bytes] = None,
    header_gap: bytes = b"",
    force_fixed_huffman: bool = False,
    szdd_missing_char: int = 0,
) -> tuple[bytes, str]:
    method_name = _validate_compress_request(
        data,
        method_name,
        level=level,
        include_length=include_length,
        filename=filename,
        extension=extension,
        unknown1=unknown1,
        unknown2=unknown2,
        extra_text=extra_text,
        header_gap=header_gap,
        szdd_missing_char=szdd_missing_char,
    )

    if method_name == "szdd":
        payload = encode_lzss(data, qbasic=False, level=level)
        return (
            SZDD_SIGNATURE
            + bytes((0x41, szdd_missing_char))
            + struct.pack("<I", len(data))
            + payload,
            "szdd",
        )

    if method_name == "szdd-qbasic":
        payload = encode_lzss(data, qbasic=True, level=level)
        return (
            SZDD_QBASIC_SIGNATURE + struct.pack("<I", len(data)) + payload,
            "szdd-qbasic",
        )

    def kwaj_payload(name: str) -> bytes:
        if name == "kwaj-store":
            return data
        if name == "kwaj-xor":
            return bytes(value ^ 0xFF for value in data)
        if name == "kwaj-szdd":
            return encode_lzss(data, qbasic=True, level=level)
        if name == "kwaj-lzh":
            return encode_kwaj_lzh(
                data,
                level=level,
                force_fixed_huffman=force_fixed_huffman,
                declared_length_present=include_length,
            )
        if name == "kwaj-mszip":
            return encode_mszip(data, level=level)
        raise CompressError(f"unknown compression method {name!r}")

    if method_name == "auto":
        candidates: list[tuple[int, int, str, bytes]] = []
        # Stable tie preference: LZH, MSZIP, SZDD, stored. This keeps the
        # historical KWAJ style when sizes are equal.
        preferences = {
            "kwaj-lzh": 0,
            "kwaj-mszip": 1,
            "kwaj-szdd": 2,
            "kwaj-store": 3,
        }
        for candidate_name in preferences:
            candidate_payload = kwaj_payload(candidate_name)
            candidates.append(
                (
                    len(candidate_payload),
                    preferences[candidate_name],
                    candidate_name,
                    candidate_payload,
                )
            )
        _size, _preference, selected, payload = min(candidates)
        method_name = selected
    else:
        if method_name not in KWAJ_METHOD_NUMBER:
            raise CompressError(f"unknown compression method {method_name!r}")
        payload = kwaj_payload(method_name)

    method = KWAJ_METHOD_NUMBER[method_name]
    encoded = build_kwaj(
        data,
        payload,
        method,
        include_length=include_length,
        filename=filename,
        extension=extension,
        unknown1=unknown1,
        unknown2=unknown2,
        extra_text=extra_text,
        header_gap=header_gap,
    )
    return encoded, method_name


def infer_compressed_name(path: Path) -> tuple[Path, int]:
    name = path.name
    dot = name.rfind(".")
    missing = 0
    if dot > 0 and dot < len(name) - 1:
        extension = name[dot + 1 :]
        try:
            encoded_last = extension[-1].encode("cp437")
            missing = encoded_last[0] if len(encoded_last) == 1 else 0
        except UnicodeEncodeError:
            missing = 0
        compressed = name[: dot + 1] + extension[:-1] + "_"
    else:
        compressed = name + "._"
    candidate = path.with_name(compressed)
    if candidate == path:
        candidate = path.with_name(path.name + ".compressed")
    return candidate, missing


def parse_size(value: str) -> int:
    text = value.strip().lower().replace("_", "")
    multipliers = {
        "": 1,
        "b": 1,
        "k": 1024,
        "kb": 1024,
        "kib": 1024,
        "m": 1024**2,
        "mb": 1024**2,
        "mib": 1024**2,
        "g": 1024**3,
        "gb": 1024**3,
        "gib": 1024**3,
    }
    index = 0
    while index < len(text) and text[index].isdigit():
        index += 1
    if index == 0:
        raise argparse.ArgumentTypeError("size must begin with a non-negative integer")
    number = int(text[:index])
    suffix = text[index:]
    if suffix not in multipliers:
        raise argparse.ArgumentTypeError(f"unknown size suffix {suffix!r}")
    return number * multipliers[suffix]


def read_regular_file(path: Path, maximum: int) -> bytes:
    try:
        before = path.lstat()
    except OSError as exc:
        raise CompressError(f"cannot inspect input {path}: {exc}") from exc
    if stat.S_ISLNK(before.st_mode):
        raise CompressError(f"refusing input symlink: {path}")
    if not stat.S_ISREG(before.st_mode):
        raise CompressError(f"input is not a regular file: {path}")
    if before.st_size > maximum:
        raise LimitError(f"input is {before.st_size} bytes; limit is {maximum}")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise CompressError(f"cannot open input {path}: {exc}") from exc

    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise CompressError("opened input is not a regular file")
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise CompressError("input changed while being opened")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(1024 * 1024, maximum - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > maximum:
                raise LimitError(f"input grew beyond limit {maximum}")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        if total != after.st_size or after.st_size != opened.st_size:
            raise CompressError("input size changed while being read")
        if getattr(after, "st_mtime_ns", None) != getattr(opened, "st_mtime_ns", None):
            raise CompressError("input modification time changed while being read")
        return b"".join(chunks)
    except OSError as exc:
        raise CompressError(f"cannot read input {path}: {exc}") from exc
    finally:
        os.close(descriptor)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        written = os.write(descriptor, view[offset:])
        if written <= 0:
            raise OSError("short write")
        offset += written


def atomic_write(path: Path, data: bytes, *, force: bool) -> None:
    parent = path.parent
    if not parent.is_dir():
        raise CompressError(f"output directory does not exist: {parent}")

    exists = False
    try:
        existing = path.lstat()
        exists = True
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise CompressError(f"cannot inspect output {path}: {exc}") from exc

    if exists:
        assert existing is not None
        if stat.S_ISLNK(existing.st_mode):
            raise CompressError(f"refusing output symlink: {path}")
        if not stat.S_ISREG(existing.st_mode):
            raise CompressError(f"refusing non-regular output: {path}")
        if not force:
            raise CompressError(f"output already exists: {path}")

    descriptor = -1
    temporary: Optional[str] = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
        )
        _write_all(descriptor, data)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1

        if force:
            # Recheck immediately before replacement so a newly introduced
            # symlink or special file is never silently replaced.
            try:
                current = path.lstat()
            except FileNotFoundError:
                current = None
            if current is not None and (
                stat.S_ISLNK(current.st_mode) or not stat.S_ISREG(current.st_mode)
            ):
                raise CompressError(f"refusing unsafe output replacement: {path}")
            os.replace(temporary, path)
            temporary = None
        else:
            try:
                hard_link = getattr(os, "link", None)
                if hard_link is None:
                    raise OSError(getattr(errno, "EOPNOTSUPP", errno.EPERM), "hard links unavailable")
                hard_link(temporary, path)
                os.unlink(temporary)
                temporary = None
            except FileExistsError as exc:
                raise CompressError(f"output already exists: {path}") from exc
            except OSError as exc:
                unsupported = {
                    errno.EPERM,
                    errno.EACCES,
                    errno.EXDEV,
                    getattr(errno, "EOPNOTSUPP", errno.EPERM),
                    getattr(errno, "ENOTSUP", errno.EPERM),
                }
                if exc.errno not in unsupported:
                    raise
                out_fd = -1
                created = False
                try:
                    out_fd = os.open(
                        path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                        0o600,
                    )
                    created = True
                    _write_all(out_fd, data)
                    os.fsync(out_fd)
                except BaseException:
                    if created:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                    raise
                finally:
                    if out_fd >= 0:
                        os.close(out_fd)
                os.unlink(temporary)
                temporary = None
    except CompressError:
        raise
    except OSError as exc:
        raise CompressError(f"failed to create {path}: {exc}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mscompress.py",
        description=(
            "Compress one file as KWAJ or SZDD. The default is the common "
            "MS-DOS 6.22 KWAJ method-3 layout."
        ),
    )
    parser.add_argument("input", help="one regular input file")
    parser.add_argument(
        "-m",
        "--method",
        default="dos622",
        choices=sorted(METHOD_ALIASES),
        help="compression/container method (default: dos622)",
    )
    parser.add_argument("-o", "--output", help="output path; otherwise infer FILE.??_")
    parser.add_argument("-f", "--force", action="store_true", help="replace an existing regular output file")
    parser.add_argument("-l", "--level", type=int, choices=range(0, 10), default=6, metavar="0..9")
    parser.add_argument("--max-input", type=parse_size, default=DEFAULT_MAX_INPUT, metavar="SIZE")
    parser.add_argument("--no-length", action="store_true", help="omit the optional KWAJ decompressed-length field")
    parser.add_argument("--fixed-huffman", action="store_true", help="force KWAJ method 3 to use the five fixed type-0 tables")

    names = parser.add_argument_group("KWAJ DOS name fields")
    names.add_argument("--store-name", action="store_true", help="store the input base name (maximum 8 CP437 bytes)")
    names.add_argument("--store-extension", action="store_true", help="store the full input extension (maximum 3 CP437 bytes)")
    names.add_argument("--store-full-name", action="store_true", help="store both DOS 8.3 components")
    names.add_argument("--header-name", help="explicit embedded base name")
    names.add_argument("--header-extension", help="explicit embedded extension without dot")

    fields = parser.add_argument_group("other KWAJ optional fields")
    fields.add_argument("--unknown1", metavar="HEX", help="exactly two opaque bytes")
    fields.add_argument("--unknown2", metavar="HEX", help="length-prefixed opaque bytes")
    extra = fields.add_mutually_exclusive_group()
    extra.add_argument("--extra-text", help="length-prefixed CP437 text")
    extra.add_argument("--extra-hex", help="length-prefixed arbitrary bytes")
    fields.add_argument("--header-gap", metavar="HEX", help="opaque bytes before the data offset, with no flag bit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def _resolve_metadata(args: argparse.Namespace, input_path: Path, method: str) -> tuple[
    Optional[bytes], Optional[bytes], Optional[bytes], Optional[bytes], Optional[bytes], bytes
]:
    is_kwaj = method not in ("szdd", "szdd-qbasic")
    uses_kwaj_fields = any(
        (
            args.store_name,
            args.store_extension,
            args.store_full_name,
            args.header_name is not None,
            args.header_extension is not None,
            args.unknown1 is not None,
            args.unknown2 is not None,
            args.extra_text is not None,
            args.extra_hex is not None,
            args.header_gap is not None,
            args.no_length,
            args.fixed_huffman,
        )
    )
    if not is_kwaj and uses_kwaj_fields:
        raise CompressError("KWAJ header options cannot be used with an SZDD container")

    base, extension = _input_dos_components(input_path)
    store_base = args.store_name or args.store_full_name
    store_extension = args.store_extension or args.store_full_name

    header_name: Optional[bytes] = None
    header_extension: Optional[bytes] = None
    if args.header_name is not None:
        # Explicit empty strings intentionally emit a present-but-empty field.
        # KWAJ filename and extension flags are independent.
        header_name = _validate_component(
            args.header_name, 8, "KWAJ filename", allow_empty=True
        )
    elif store_base:
        header_name = _validate_component(base, 8, "input base name")

    if args.header_extension is not None:
        header_extension = _validate_component(
            args.header_extension.lstrip("."),
            3,
            "KWAJ extension",
            allow_empty=True,
        )
    elif store_extension:
        if not extension:
            raise CompressError("input has no extension to store")
        header_extension = _validate_component(extension, 3, "input extension")

    unknown1 = _parse_hex(args.unknown1, "unknown1", exact=2)
    unknown2 = _parse_hex(args.unknown2, "unknown2")
    header_gap = _parse_hex(args.header_gap, "header gap") or b""
    if args.extra_text is not None:
        try:
            extra_text = args.extra_text.encode("cp437")
        except UnicodeEncodeError as exc:
            raise CompressError("extra text is not representable in DOS CP437") from exc
        if len(extra_text) > 0xFFFF:
            raise CompressError("extra text exceeds 65535 bytes")
    else:
        extra_text = _parse_hex(args.extra_hex, "extra text")

    return header_name, header_extension, unknown1, unknown2, extra_text, header_gap


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        input_path = Path(args.input)
        output_path, missing_char = infer_compressed_name(input_path)
        if args.output:
            output_path = Path(args.output)

        try:
            same = input_path.resolve(strict=False) == output_path.resolve(strict=False)
        except OSError:
            same = input_path.absolute() == output_path.absolute()
        if same:
            raise CompressError("output path is the input path")

        method = METHOD_ALIASES[args.method]
        metadata = _resolve_metadata(args, input_path, method)
        data = read_regular_file(input_path, args.max_input)
        encoded, selected = compress_bytes(
            data,
            method,
            level=args.level,
            include_length=not args.no_length,
            filename=metadata[0],
            extension=metadata[1],
            unknown1=metadata[2],
            unknown2=metadata[3],
            extra_text=metadata[4],
            header_gap=metadata[5],
            force_fixed_huffman=args.fixed_huffman,
            szdd_missing_char=missing_char,
        )
        atomic_write(output_path, encoded, force=args.force)

        ratio = (len(encoded) / len(data)) if data else 0.0
        print(f"compressed: {input_path} -> {output_path}")
        print(
            f"format: {selected}; {len(data)} -> {len(encoded)} bytes; "
            f"ratio {ratio:.3f}"
        )
        if selected == "kwaj-lzh" and not any(
            (
                args.store_name,
                args.store_extension,
                args.store_full_name,
                args.header_name is not None,
                args.header_extension is not None,
                args.unknown1 is not None,
                args.unknown2 is not None,
                args.extra_text is not None,
                args.extra_hex is not None,
                args.header_gap is not None,
                args.no_length,
                args.fixed_huffman,
            )
        ):
            print("header: DOS 6.22-style KWAJ method 3, flags 0x0001, data offset 0x0012")
        return 0
    except (CompressError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
