mscompress.py 1.2
=================

A Python-standard-library-only Microsoft COMPRESS-style encoder for KWAJ and
SZDD files. It is designed to pair with the included one-argument msexpand.py.
It produces format-compatible streams; it does not claim byte-for-byte identity
with Microsoft's proprietary match-selection and Huffman heuristics.

Default MS-DOS 6.22-style use
-----------------------------

    python3 mscompress.py COMMAND.COM

This creates COMMAND.CO_ as KWAJ method 3 (LZ + canonical Huffman), with the
uncompressed-length field enabled. With no other header options, flags are
0x0001 and compressed data begins at offset 0x0012.

Methods
-------

    --method dos622          KWAJ method 3; default 6.22-style layout
    --method kwaj-lzh        KWAJ method 3, LZ + canonical Huffman
    --method kwaj-szdd       KWAJ method 2, QBasic-style LZSS
    --method kwaj-mszip      KWAJ method 4, framed raw DEFLATE
    --method kwaj-store      KWAJ method 0, stored bytes
    --method kwaj-xor        KWAJ method 1, bytes XORed with FF
    --method szdd            normal SZDD container
    --method szdd-qbasic     QBasic SZDD container
    --method auto            smallest of KWAJ methods 0, 2, 3 and 4

Aliases kwaj0 through kwaj4, store, xor, lzh, mszip and qbasic are accepted.
Compression levels 0 through 9 are available with --level.

KWAJ optional fields
--------------------

    --store-name             store the input base name, at most 8 CP437 bytes
    --store-extension        store its extension, at most 3 CP437 bytes
    --store-full-name        store both independent fields
    --header-name NAME       explicit base-name field; "" is present-but-empty
    --header-extension EXT   explicit extension; "" is present-but-empty
    --unknown1 HEX           exact two-byte opaque field
    --unknown2 HEX           16-bit-length-prefixed opaque field
    --extra-text TEXT        16-bit-length-prefixed CP437 text
    --extra-hex HEX          arbitrary length-prefixed bytes
    --header-gap HEX         unflagged bytes before the authoritative data offset
    --no-length              omit the optional uncompressed-length field
    --fixed-huffman          force the five fixed method-3 Huffman tables

Filename and extension flags remain independent. A final empty name component
gets a harmless one-byte look-ahead gap when otherwise followed by physical EOF,
for compatibility with the reference KWAJ reader. The declared data offset is
then adjusted and remains authoritative.

Examples
--------

    python3 mscompress.py IO.SYS
    python3 mscompress.py --method auto DRIVER.SYS
    python3 mscompress.py --method szdd PROGRAM.EXE
    python3 mscompress.py --store-full-name COMMAND.COM
    python3 mscompress.py --header-name CONFIG --header-extension SYS CONFIG.SYS
    python3 mscompress.py --unknown1 "12 34" --unknown2 DEADBEEF FILE.DAT
    python3 mscompress.py --extra-text "Setup payload" FILE.DAT
    python3 mscompress.py --no-length --fixed-huffman FILE.BIN

Safety and resource behavior
----------------------------

The CLI accepts exactly one input file and infers the traditional underscore
output name unless -o is supplied. It refuses symlink and non-regular inputs,
refuses existing output unless --force is explicit, never follows an output
symlink, writes through a same-directory temporary file, and uses no-clobber
commit semantics where supported.

The default input limit is 16 MiB and can be changed deliberately with
--max-input SIZE. LZ matching retains only the active 4 KiB dictionary and the
encoders consume LZ tokens as a stream rather than materializing one token per
input byte. Public compression calls validate methods, levels, metadata lengths,
embedded NULs, and SZDD missing-character values with controlled errors.

Testing
-------

    python3 -m unittest -v test_mscompress.py
    python3 stress_mscompress.py
    python3 test_msexpand.py

The stress harness has bounded deterministic defaults. It forces every method,
method-3 physical-EOF decoding, all 64 optional-field flag combinations, exact
4 KiB and 32 KiB boundaries, larger files, malformed decoder mutations, API
argument torture, actual CLI round trips, no-clobber behavior and symlink safety.
