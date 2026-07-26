# DOS/Windows 98 USB preparation tools

Safe, dependency-light tools for preparing installation media from **legally
obtained** MS-DOS 6.22 and Windows 98 files. This repository does not include
operating-system payloads, disk images, product keys, or copyrighted setup
files.

## Components

| File | Purpose |
| --- | --- |
| `doit.py` | Interactive, root-required wizard that merges DOS setup files and stages a FAT USB installation. |
| `mscompress.py` | Dependency-free KWAJ/SZDD encoder. |
| `msexpand.py` | Dependency-free, one-input KWAJ/SZDD decoder. |
| `msexpand-1.py` | Preserved compatibility copy of the decoder. |
| `kwajd.c` | Read-only upstream libmspack KWAJ decoder reference; it is not a standalone build target. |

## Safety model

`doit.py` mounts the selected ISO read-only, requires `/mnt/usb` to be its own
writable FAT mount, preserves the boot files already at the USB root, stages
the new files on the USB filesystem, verifies the staging area, and makes a
backup before committing. It deliberately refuses to install `IO.SYS`,
`MSDOS.SYS`, or `COMMAND.COM`.

Run it only from a work directory that contains one or more of `disk1/`,
`disk2/`, `disk3/`, and `supp/`. The wizard asks for an ISO and performs
privileged mount and USB operations:

```sh
sudo python3 /path/to/doit.py
```

See [docs/USAGE.md](docs/USAGE.md) for prerequisites, expected layout, and
recovery details.

## Compression tools

```sh
python3 mscompress.py COMMAND.COM
python3 msexpand.py COMMAND.CO_
```

`mscompress.py` and `msexpand.py` use only the Python standard library. See
`python3 mscompress.py --help` and [MSCOMPRESS_README.txt](MSCOMPRESS_README.txt)
for supported methods and metadata options.

## Development

Python 3.11 or newer is recommended. No third-party Python packages are
required.

```sh
python3 -m unittest discover -s tests -v
```

The suite includes unit tests for wizard safety helpers and archive limits,
round trips for all supported encoder methods, CLI smoke tests, and source
inventory checks. The C reference needs libmspack's private headers and is
therefore intentionally not compiled by this standalone repository.

## License and provenance

The original Python files in this repository are available under the
[MIT License](LICENSE). `kwajd.c` is an unmodified libmspack source reference
under LGPL-2.1-or-later; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
The `winworldpc.com.txt` notice is retained as supplied provenance and does not
grant a license to any operating-system media.

## Contributing and automation

Read [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md), and
[.github/copilot-instructions.md](.github/copilot-instructions.md) before
submitting changes or using an AI coding assistant.

