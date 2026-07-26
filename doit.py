#!/usr/bin/env python3
"""
MS-DOS 6.22 + Windows 98 USB preparation wizard.

Run from a directory containing:
    disk1/  disk2/  disk3/  supp/  merged/

The script:
  * merges and attempts to decompress Microsoft setup files;
  * writes a detailed BOM/manifest in the current directory;
  * installs DOS payload files into /mnt/usb/DOS;
  * preserves root boot files already present on /mnt/usb;
  * mounts a selected Windows 98 ISO read-only through a loop device;
  * copies the ISO's WIN98 setup directory into /mnt/usb/WIN98;
  * writes CONFIG.SYS, AUTOEXEC.BAT, and INSTALL.BAT safely.

No command-line settings are required.
"""

from __future__ import print_function

import atexit
import bz2
import csv
import datetime as _dt
import fnmatch
import gzip
import hashlib
import json
import lzma
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import zipfile
from pathlib import Path


SOURCE_DIR_NAMES = ("disk1", "disk2", "disk3", "supp")
USB_ROOT = Path("/mnt/usb")
DOS_DIR_NAME = "DOS"
WIN98_DIR_NAME = "WIN98"

SHORT_TIMEOUT = 20
DECOMPRESS_TIMEOUT = 60
MOUNT_TIMEOUT = 30
SYNC_TIMEOUT = 60
MAX_DECOMPRESSED_FILE = 256 * 1024 * 1024

ROOT_BOOT_FILES = {
    "IO.SYS",
    "MSDOS.SYS",
    "COMMAND.COM",
    "DRVSPACE.BIN",
    "DBLSPACE.BIN",
}

ROOT_CONFIG_FILES = {
    "CONFIG.SYS",
    "AUTOEXEC.BAT",
    "INSTALL.BAT",
}

INSTALLER_OR_METADATA_PATTERNS = (
    "SETUP.*",
    "PACKING.LST",
    "README*",
    "UPGRADE.*",
    "NETWORKS.TXT",
    "OEMSETUP.*",
)

DOS_PAYLOAD_EXTENSIONS = {
    "EXE", "COM", "SYS", "BAT", "OVL", "DLL", "DRV", "BIN", "386",
    "CPI", "CPX", "GRB", "VID", "INI", "TXT", "HLP", "DAT", "CFG",
    "FON", "PRO", "PIF", "INF", "LST", "KEY", "KBD", "TBL", "LIB",
}

RESTORE_EXTENSION = {
    "EX_": "EXE",
    "CO_": "COM",
    "SY_": "SYS",
    "BA_": "BAT",
    "TX_": "TXT",
    "HL_": "HLP",
    "CP_": "CPI",
    "OV_": "OVL",
    "GR_": "GRB",
    "VI_": "VID",
    "IN_": "INI",
    "38_": "386",
    "DL_": "DLL",
    "DR_": "DRV",
    "FO_": "FON",
    "BI_": "BIN",
    "DA_": "DAT",
    "CF_": "CFG",
    "PR_": "PRO",
    "PI_": "PIF",
    "IF_": "INF",
    "LS_": "LST",
}

BAD_OUTPUT_TEXT = (
    b"unsupported version",
    b"cannot open",
    b"not supported",
    b"usage:",
    b"error:",
    b"failed to",
    b"no files to process",
)


class WizardError(RuntimeError):
    pass


class Cancelled(WizardError):
    pass


class UI:
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    CYAN = "\033[36m"
    RESET = "\033[0m"
    CLEAR = "\033[2J\033[H"

    def __init__(self):
        self.tty = sys.stdin.isatty() and sys.stdout.isatty()

    def clear(self):
        if self.tty:
            print(self.CLEAR, end="")

    def header(self, subtitle=""):
        self.clear()
        print(self.BOLD + "MS-DOS 6.22 + Windows 98 USB Wizard" + self.RESET)
        if subtitle:
            print(self.CYAN + subtitle + self.RESET)
        print("=" * 68)

    def info(self, message):
        print(self.CYAN + "[i] " + self.RESET + message)

    def ok(self, message):
        print(self.GREEN + "[+] " + self.RESET + message)

    def warn(self, message):
        print(self.YELLOW + "[!] " + self.RESET + message)

    def error(self, message):
        print(self.RED + "[x] " + self.RESET + message, file=sys.stderr)

    def ask(self, prompt, default=None):
        suffix = ""
        if default is not None:
            suffix = " [{}]".format(default)
        try:
            value = input(self.BOLD + prompt + suffix + ": " + self.RESET).strip()
        except EOFError:
            raise Cancelled("Input closed")
        if not value and default is not None:
            return str(default)
        return value

    def confirm(self, prompt, default=False):
        marker = "Y/n" if default else "y/N"
        value = self.ask("{} ({})".format(prompt, marker)).lower()
        if not value:
            return default
        return value in ("y", "yes")

    def progress(self, current, total, label):
        if total <= 0:
            return
        label = str(label)
        if len(label) > 42:
            label = "..." + label[-39:]
        width = 20
        done = int(width * current / total)
        bar = "#" * done + "-" * (width - done)
        line = "\r[{}] {:>4}/{:<4} {}".format(bar, current, total, label)
        print(line, end="", flush=True)
        if current >= total:
            print()


UIX = UI()
BOM = []
CLEANUP_CALLBACKS = []
RUN_TIMESTAMP = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
BOM_BASENAME = "doswizard-bom-{}".format(RUN_TIMESTAMP)


def add_bom(phase, source="", destination="", action="", method="", detected_type="",
            size=0, sha256="", status="OK", note=""):
    BOM.append({
        "phase": str(phase),
        "source": str(source),
        "destination": str(destination),
        "action": str(action),
        "method": str(method),
        "detected_type": str(detected_type),
        "size": int(size or 0),
        "sha256": str(sha256),
        "status": str(status),
        "note": str(note),
    })


def run_command(args, timeout=SHORT_TIMEOUT, stdout_path=None, cwd=None, check=False):
    if not args:
        raise ValueError("Empty command")
    out_handle = None
    try:
        if stdout_path is not None:
            out_handle = open(str(stdout_path), "wb")
            stdout_target = out_handle
        else:
            stdout_target = subprocess.PIPE

        proc = subprocess.run(
            [str(x) for x in args],
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.DEVNULL,
            stdout=stdout_target,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        stdout_data = b"" if stdout_path is not None else (proc.stdout or b"")
        stderr_data = proc.stderr or b""
        if check and proc.returncode != 0:
            raise WizardError(
                "Command failed ({}): {}\n{}".format(
                    proc.returncode,
                    " ".join(shlex.quote(str(x)) for x in args),
                    stderr_data.decode("utf-8", "replace").strip(),
                )
            )
        return proc.returncode, stdout_data, stderr_data
    except subprocess.TimeoutExpired:
        raise WizardError("Command timed out: {}".format(
            " ".join(shlex.quote(str(x)) for x in args)
        ))
    finally:
        if out_handle is not None:
            out_handle.close()


def command_exists(name):
    return shutil.which(name) is not None


def sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb", buffering=1024 * 1024) as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def safe_size(path):
    try:
        return path.stat().st_size
    except OSError:
        return 0


def file_description(path):
    if command_exists("file"):
        try:
            rc, out, _ = run_command(["file", "-b", "--", str(path)], timeout=SHORT_TIMEOUT)
            if rc == 0:
                return out.decode("utf-8", "replace").strip()
        except WizardError:
            pass

    try:
        with open(str(path), "rb") as handle:
            magic = handle.read(16)
    except OSError:
        return "unreadable"

    if magic.startswith(b"SZDD"):
        return "Microsoft SZDD compressed data"
    if magic.startswith(b"KWAJ") or magic[:4] == b"KWAJ":
        return "Microsoft KWAJ compressed data"
    if magic.startswith(b"MZ"):
        return "DOS executable"
    if magic.startswith(b"PK\x03\x04"):
        return "ZIP archive"
    return "data"


def is_probably_compressed(path, description):
    name = path.name.upper()
    desc = description.upper()
    try:
        with open(str(path), "rb") as handle:
            magic = handle.read(12)
    except OSError:
        magic = b""

    if name.endswith("_"):
        return True
    if magic.startswith(b"SZDD") or magic.startswith(b"KWAJ"):
        return True
    return any(token in desc for token in (
        "MS COMPRESS", "KWAJ", "SZDD", "COMPRESSED ARCHIVE", "CABINET"
    ))


def normalize_dos_name(name):
    name = Path(str(name)).name.strip().replace("\x00", "")
    if not name:
        return ""
    if any(ch in name for ch in "/\\:"):
        return ""
    return name.upper()


def plausible_dos_filename(name):
    name = normalize_dos_name(name)
    if not name or name in (".", ".."):
        return False
    if not re.match(r"^[A-Z0-9!#$%&'()@^_`{}~.-]+$", name):
        return False
    if name.count(".") > 1:
        return False
    stem, dot, ext = name.partition(".")
    return 1 <= len(stem) <= 8 and (not dot or 1 <= len(ext) <= 3)


def guessed_output_name(source_name):
    upper = normalize_dos_name(source_name)
    if not upper:
        return "UNKNOWN.BIN"
    if len(upper) >= 3:
        suffix = upper[-3:]
        if suffix in RESTORE_EXTENSION:
            stem = upper[:-3]
            return stem + RESTORE_EXTENSION[suffix]
    if upper.endswith("_"):
        return upper[:-1]
    return upper


def probe_archived_name(path):
    candidates = []

    if command_exists("cabextract"):
        try:
            rc, out, _ = run_command(["cabextract", "-l", str(path)], timeout=SHORT_TIMEOUT)
            if rc == 0:
                text = out.decode("utf-8", "replace")
                for line in text.splitlines():
                    token = line.strip().split()[-1] if line.strip().split() else ""
                    token = normalize_dos_name(token)
                    if "." in token and plausible_dos_filename(token):
                        candidates.append(token)
        except WizardError:
            pass

    if command_exists("7z"):
        try:
            rc, out, _ = run_command(["7z", "l", "-slt", str(path)], timeout=SHORT_TIMEOUT)
            if rc == 0:
                text = out.decode("utf-8", "replace")
                for line in text.splitlines():
                    if line.startswith("Path = "):
                        token = normalize_dos_name(line[7:].strip())
                        if "." in token and plausible_dos_filename(token):
                            candidates.append(token)
        except WizardError:
            pass

    source_upper = normalize_dos_name(path.name)
    for candidate in candidates:
        if candidate != source_upper and not candidate.endswith("_"):
            return candidate
    return ""


def validate_decompressed(candidate, source):
    try:
        size = candidate.stat().st_size
    except OSError:
        return False, "output missing"

    if size <= 0:
        return False, "empty output"
    if size > MAX_DECOMPRESSED_FILE:
        return False, "implausibly large output"

    try:
        with open(str(candidate), "rb") as handle:
            head = handle.read(2048).lower()
    except OSError as exc:
        return False, "cannot read output: {}".format(exc)

    for marker in BAD_OUTPUT_TEXT:
        if marker in head:
            return False, "tool error text was redirected into output"

    desc = file_description(candidate).upper()
    if "KWAJ" in desc or "SZDD" in desc or "MS COMPRESS" in desc:
        return False, "output is still compressed"

    try:
        if size == source.stat().st_size and sha256_file(candidate) == sha256_file(source):
            return False, "tool merely reproduced the compressed input"
    except OSError:
        pass

    return True, ""


def copy_file_atomic(source, destination, timeout=None):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.parent / ("." + destination.name + ".tmp-{}".format(os.getpid()))
    try:
        if temp.exists():
            temp.unlink()
        size = safe_size(source)
        if timeout is None:
            timeout = min(1800, max(120, int(size / (1024 * 1024)) * 4 + 60))
        if command_exists("cp"):
            rc, _, err = run_command(
                ["cp", "--reflink=never", "--", str(source), str(temp)],
                timeout=timeout,
            )
            if rc != 0:
                raise WizardError(err.decode("utf-8", "replace").strip() or "cp failed")
        else:
            shutil.copy2(str(source), str(temp))
        if not temp.is_file() or temp.stat().st_size != source.stat().st_size:
            raise WizardError("copy verification failed for {}".format(source))
        os.replace(str(temp), str(destination))
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass


def copy_tree_with_bom(
    source_root,
    destination_root,
    phase,
    action,
    progress_prefix="",
    bom_destination_root=None,
):
    files = sorted([p for p in source_root.rglob("*") if p.is_file()])
    total = len(files)
    for index, source in enumerate(files, 1):
        relative = source.relative_to(source_root)
        destination = destination_root / relative
        UIX.progress(index, total, "{}{}".format(progress_prefix, relative))
        copy_file_atomic(source, destination)
        size = destination.stat().st_size
        digest = sha256_file(destination)
        bom_destination = (
            bom_destination_root / relative
            if bom_destination_root is not None
            else destination
        )
        add_bom(
            phase=phase,
            source=source,
            destination=bom_destination,
            action=action,
            method="verified-copy",
            detected_type=file_description(source),
            size=size,
            sha256=digest,
            status="OK",
        )


def try_python_archive(source, candidate):
    methods = []
    try:
        if zipfile.is_zipfile(str(source)):
            methods.append("python-zip")
            with zipfile.ZipFile(str(source), "r") as archive:
                members = [m for m in archive.infolist() if not m.is_dir()]
                if len(members) == 1:
                    if members[0].file_size > MAX_DECOMPRESSED_FILE:
                        raise WizardError("archive output exceeds safety limit")
                    with archive.open(members[0], "r") as inp, open(str(candidate), "wb") as out:
                        total = 0
                        while True:
                            block = inp.read(1024 * 1024)
                            if not block:
                                break
                            total += len(block)
                            if total > MAX_DECOMPRESSED_FILE:
                                raise WizardError("archive output exceeds safety limit")
                            out.write(block)
                    return "python-zip", normalize_dos_name(Path(members[0].filename).name)
    except Exception:
        pass

    openers = (
        (gzip.open, "python-gzip"),
        (bz2.open, "python-bzip2"),
        (lzma.open, "python-lzma"),
    )
    for opener, method in openers:
        try:
            with opener(str(source), "rb") as inp, open(str(candidate), "wb") as out:
                total = 0
                while True:
                    block = inp.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_DECOMPRESSED_FILE:
                        raise WizardError("decompressed output exceeds safety limit")
                    out.write(block)
            if candidate.exists() and candidate.stat().st_size > 0:
                return method, ""
        except Exception:
            try:
                candidate.unlink()
            except OSError:
                pass
    return "", ""


def attempt_decompression(source, work_dir):
    archived_name = probe_archived_name(source)
    attempts = []

    def attempt_stdout(method, args):
        candidate = work_dir / (method + ".out")
        try:
            candidate.unlink()
        except OSError:
            pass
        try:
            rc, _, err = run_command(args, timeout=DECOMPRESS_TIMEOUT, stdout_path=candidate)
        except WizardError as exc:
            attempts.append("{}: {}".format(method, exc))
            return None
        valid, reason = validate_decompressed(candidate, source)
        if rc == 0 and valid:
            return candidate, method, archived_name
        attempts.append("{}: {}{}".format(
            method,
            reason or "exit {}".format(rc),
            ("; " + err.decode("utf-8", "replace").strip()) if err else "",
        ))
        try:
            candidate.unlink()
        except OSError:
            pass
        return None

    if command_exists("cabextract"):
        result = attempt_stdout("cabextract", ["cabextract", "-p", str(source)])
        if result:
            return result + (attempts,)

    if command_exists("msexpand"):
        explicit = work_dir / "msexpand-explicit.out"
        try:
            explicit.unlink()
        except OSError:
            pass
        try:
            rc, _, err = run_command(
                ["msexpand", str(source), str(explicit)],
                timeout=DECOMPRESS_TIMEOUT,
            )
            valid, reason = validate_decompressed(explicit, source)
            if rc == 0 and valid:
                return explicit, "msexpand-explicit", archived_name, attempts
            attempts.append("msexpand-explicit: {}{}".format(
                reason or "exit {}".format(rc),
                ("; " + err.decode("utf-8", "replace").strip()) if err else "",
            ))
        except WizardError as exc:
            attempts.append("msexpand-explicit: {}".format(exc))
        try:
            explicit.unlink()
        except OSError:
            pass

        # Some msexpand builds derive the output filename when no explicit
        # destination is supplied. Run that behavior only on a private copy so
        # the original source disks can never be modified.
        local_dir = work_dir / "msexpand-local"
        local_dir.mkdir(exist_ok=True)
        local_input = local_dir / source.name
        copy_file_atomic(source, local_input)
        local_stdout = local_dir / "stdout.out"
        try:
            rc, _, err = run_command(
                ["msexpand", str(local_input)],
                timeout=DECOMPRESS_TIMEOUT,
                stdout_path=local_stdout,
                cwd=local_dir,
            )
            local_outputs = [
                p for p in local_dir.iterdir()
                if p.is_file() and p not in (local_input, local_stdout)
            ]
            if local_stdout.exists() and local_stdout.stat().st_size > 0:
                local_outputs.append(local_stdout)
            for produced in local_outputs:
                valid, reason = validate_decompressed(produced, source)
                if valid:
                    produced_name = normalize_dos_name(produced.name)
                    if produced is local_stdout or not plausible_dos_filename(produced_name):
                        produced_name = archived_name
                    return produced, "msexpand-derived", produced_name, attempts
                attempts.append("msexpand-derived: {}".format(reason))
            if rc != 0:
                attempts.append("msexpand-derived: exit {}; {}".format(
                    rc, err.decode("utf-8", "replace").strip()
                ))
        except WizardError as exc:
            attempts.append("msexpand-derived: {}".format(exc))

    if command_exists("7z"):
        result = attempt_stdout("7z", ["7z", "x", "-so", "-y", str(source)])
        if result:
            return result + (attempts,)

    if command_exists("bsdtar"):
        result = attempt_stdout("bsdtar", ["bsdtar", "-xOf", str(source)])
        if result:
            return result + (attempts,)

    if command_exists("unar"):
        unar_dir = work_dir / "unar"
        unar_dir.mkdir(exist_ok=True)
        try:
            rc, _, err = run_command(
                ["unar", "-q", "-f", "-o", str(unar_dir), str(source)],
                timeout=DECOMPRESS_TIMEOUT,
            )
            extracted = [p for p in unar_dir.rglob("*") if p.is_file()]
            if rc == 0 and len(extracted) == 1:
                valid, reason = validate_decompressed(extracted[0], source)
                if valid:
                    return extracted[0], "unar", normalize_dos_name(extracted[0].name), attempts
                attempts.append("unar: {}".format(reason))
            else:
                attempts.append("unar: exit {}; {} files; {}".format(
                    rc, len(extracted), err.decode("utf-8", "replace").strip()
                ))
        except WizardError as exc:
            attempts.append("unar: {}".format(exc))

    python_candidate = work_dir / "python-archive.out"
    method, py_name = try_python_archive(source, python_candidate)
    if method:
        valid, reason = validate_decompressed(python_candidate, source)
        if valid:
            return python_candidate, method, py_name or archived_name, attempts
        attempts.append("{}: {}".format(method, reason))

    return None, "", archived_name, attempts


def is_metadata_or_root_file(name):
    upper = normalize_dos_name(name)
    if upper in ROOT_BOOT_FILES or upper in ROOT_CONFIG_FILES:
        return True
    return any(fnmatch.fnmatch(upper, pattern) for pattern in INSTALLER_OR_METADATA_PATTERNS)


def is_dos_payload_file(path):
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    name = normalize_dos_name(path.name)
    if not plausible_dos_filename(name):
        return False
    if name.endswith("_") or is_metadata_or_root_file(name):
        return False
    if "." not in name:
        return False
    extension = name.rsplit(".", 1)[1]
    return extension in DOS_PAYLOAD_EXTENSIONS


def process_sources(cwd, merged_stage, failures_dir):
    existing_merged = cwd / "merged"

    if existing_merged.is_dir():
        existing_files = sorted([p for p in existing_merged.rglob("*") if p.is_file()])
        for source in existing_files:
            if source.parent != existing_merged:
                continue
            if not is_dos_payload_file(source):
                continue
            destination = merged_stage / normalize_dos_name(source.name)
            copy_file_atomic(source, destination)
            add_bom(
                phase="merge",
                source=source,
                destination=destination,
                action="preserve-existing-fallback",
                method="verified-copy",
                detected_type=file_description(source),
                size=destination.stat().st_size,
                sha256=sha256_file(destination),
                status="FALLBACK",
                note="Retained until a source disk provides a verified replacement",
            )

    source_files = []
    for directory_name in SOURCE_DIR_NAMES:
        directory = cwd / directory_name
        if not directory.is_dir():
            UIX.warn("Missing source directory: {}".format(directory))
            add_bom("preflight", source=directory, action="source-directory", status="MISSING")
            continue
        for path in sorted(directory.iterdir()):
            if path.is_file():
                source_files.append((directory_name, path))

    if not source_files:
        raise WizardError("No source files were found in disk1, disk2, disk3, or supp")

    for index, (directory_name, source) in enumerate(source_files, 1):
        UIX.progress(index, len(source_files), "{}/{}".format(directory_name, source.name))
        description = file_description(source)
        compressed = is_probably_compressed(source, description)
        guessed_name = guessed_output_name(source.name)

        if is_metadata_or_root_file(source.name):
            add_bom(
                phase="merge",
                source=source,
                destination="",
                action="skip",
                method="policy",
                detected_type=description,
                size=source.stat().st_size,
                sha256=sha256_file(source),
                status="SKIPPED",
                note="Installer metadata or root boot/configuration file",
            )
            continue

        if compressed:
            with tempfile.TemporaryDirectory(prefix="doswizard-decompress-") as temp_dir_name:
                temp_dir = Path(temp_dir_name)
                result, method, archived_name, attempts = attempt_decompression(source, temp_dir)
                final_name = normalize_dos_name(archived_name) if plausible_dos_filename(archived_name) else guessed_name
                destination = merged_stage / final_name

                if result is not None:
                    copy_file_atomic(result, destination)
                    add_bom(
                        phase="merge",
                        source=source,
                        destination=destination,
                        action="decompress",
                        method=method,
                        detected_type=description,
                        size=destination.stat().st_size,
                        sha256=sha256_file(destination),
                        status="OK",
                        note="; ".join(attempts[-3:]),
                    )
                else:
                    fallback = merged_stage / final_name
                    failure_copy = failures_dir / (directory_name + "_" + normalize_dos_name(source.name))
                    copy_file_atomic(source, failure_copy)
                    if fallback.is_file() and fallback.stat().st_size > 0:
                        status = "FALLBACK"
                        note = "All decompressors failed; retained existing merged file. " + "; ".join(attempts[-4:])
                    else:
                        status = "FAILED"
                        note = "All decompressors failed. " + "; ".join(attempts[-4:])
                    add_bom(
                        phase="merge",
                        source=source,
                        destination=fallback if fallback.exists() else failure_copy,
                        action="decompress",
                        method="hail-mary",
                        detected_type=description,
                        size=source.stat().st_size,
                        sha256=sha256_file(source),
                        status=status,
                        note=note,
                    )
        else:
            final_name = normalize_dos_name(source.name)
            if not plausible_dos_filename(final_name):
                add_bom(
                    phase="merge",
                    source=source,
                    action="skip",
                    method="filename-policy",
                    detected_type=description,
                    size=source.stat().st_size,
                    sha256=sha256_file(source),
                    status="SKIPPED",
                    note="Not a safe DOS 8.3 filename",
                )
                continue
            destination = merged_stage / final_name
            copy_file_atomic(source, destination)
            add_bom(
                phase="merge",
                source=source,
                destination=destination,
                action="copy-uncompressed",
                method="verified-copy",
                detected_type=description,
                size=destination.stat().st_size,
                sha256=sha256_file(destination),
                status="OK",
            )

    payload_count = len([p for p in merged_stage.iterdir() if is_dos_payload_file(p)])
    if payload_count < 10:
        raise WizardError("Only {} usable DOS payload files were produced; refusing installation".format(payload_count))


def commit_merged(cwd, merged_stage):
    merged = cwd / "merged"
    backup = cwd / "merged.backup-{}".format(RUN_TIMESTAMP)
    try:
        if merged.exists():
            if backup.exists():
                raise WizardError("Backup path already exists: {}".format(backup))
            os.replace(str(merged), str(backup))
        os.replace(str(merged_stage), str(merged))
    except Exception:
        if not merged.exists() and backup.exists():
            os.replace(str(backup), str(merged))
        raise
    add_bom(
        phase="merge",
        source=merged_stage,
        destination=merged,
        action="commit-final-merged-directory",
        method="atomic-rename",
        status="OK",
        note="Previous merged directory: {}".format(backup if backup.exists() else "none"),
    )
    return merged, backup if backup.exists() else None


def get_original_user_home():
    user = os.environ.get("SUDO_USER")
    if user:
        try:
            import pwd
            return Path(pwd.getpwnam(user).pw_dir)
        except Exception:
            pass
    return Path.home()


def path_input_with_completion(prompt):
    try:
        import glob
        import readline

        def completer(text, state):
            expanded = os.path.expanduser(text)
            matches = glob.glob(expanded + "*")
            values = []
            for match in matches:
                if os.path.isdir(match):
                    match += os.sep
                values.append(match)
            return values[state] if state < len(values) else None

        readline.set_completer_delims("\t\n")
        readline.parse_and_bind("tab: complete")
        readline.set_completer(completer)
    except Exception:
        pass
    raw = UIX.ask(prompt)
    raw = raw.strip().strip("\"").strip("'")
    return Path(os.path.expanduser(raw)).resolve()


def scan_iso_candidates(cwd):
    candidates = []
    seen = set()
    roots = [cwd, get_original_user_home() / "Downloads"]
    original_user = os.environ.get("SUDO_USER") or os.environ.get("USER") or ""
    if original_user:
        roots.extend([
            Path("/media") / original_user,
            Path("/run/media") / original_user,
        ])

    for root in roots:
        if not root.is_dir():
            continue
        root_depth = len(root.parts)
        try:
            for current, dirs, files in os.walk(str(root)):
                depth = len(Path(current).parts) - root_depth
                if depth >= 3:
                    dirs[:] = []
                for filename in files:
                    if filename.lower().endswith((".iso", ".img")):
                        path = (Path(current) / filename).resolve()
                        key = str(path)
                        if key not in seen:
                            seen.add(key)
                            candidates.append(path)
                        if len(candidates) >= 30:
                            return sorted(candidates)
        except OSError:
            continue
    return sorted(candidates)


def choose_iso(cwd):
    UIX.header("Step 1 of 4 — Select the Windows 98 installation ISO")
    candidates = scan_iso_candidates(cwd)
    if candidates:
        print("Detected images:")
        for index, path in enumerate(candidates, 1):
            print("  {:>2}. {} ({:.1f} MiB)".format(index, path, safe_size(path) / 1048576.0))
        print("   0. Enter another path")
        print("   q. Quit")
        while True:
            answer = UIX.ask("Selection", "1").lower()
            if answer == "q":
                raise Cancelled("Cancelled by user")
            if answer == "0":
                selected = path_input_with_completion("Path to Windows 98 ISO")
                break
            try:
                selected = candidates[int(answer) - 1]
                break
            except (ValueError, IndexError):
                UIX.warn("Choose one of the displayed numbers")
    else:
        UIX.info("No ISO was found automatically. Tab completion is available.")
        selected = path_input_with_completion("Path to Windows 98 ISO")

    if not selected.is_file():
        raise WizardError("ISO does not exist or is not a regular file: {}".format(selected))
    description = file_description(selected)
    if "ISO 9660" not in description.upper() and selected.suffix.lower() != ".iso":
        raise WizardError("The selected file does not appear to be an ISO 9660 image: {}".format(description))
    return selected


class LoopMount:
    def __init__(self, iso_path):
        self.iso_path = Path(iso_path)
        self.loop_device = None
        self.mount_dir = None
        self.mounted = False

    def __enter__(self):
        if not command_exists("losetup") or not command_exists("mount") or not command_exists("umount"):
            raise WizardError("losetup, mount, and umount are required")
        rc, out, err = run_command(
            ["losetup", "--find", "--show", "--read-only", str(self.iso_path)],
            timeout=MOUNT_TIMEOUT,
        )
        if rc != 0:
            raise WizardError("Could not allocate a read-only loop device: {}".format(
                err.decode("utf-8", "replace").strip()
            ))
        self.loop_device = out.decode("ascii", "replace").strip()
        if not self.loop_device.startswith("/dev/loop"):
            raise WizardError("Unexpected loop device response: {}".format(self.loop_device))

        self.mount_dir = Path(tempfile.mkdtemp(prefix="doswizard-iso-", dir="/mnt"))
        rc, _, err = run_command(
            [
                "mount", "-t", "iso9660",
                "-o", "ro,nosuid,nodev,noexec",
                self.loop_device, str(self.mount_dir),
            ],
            timeout=MOUNT_TIMEOUT,
        )
        if rc != 0:
            self.cleanup()
            raise WizardError("Could not mount ISO: {}".format(
                err.decode("utf-8", "replace").strip()
            ))
        self.mounted = True
        CLEANUP_CALLBACKS.append(self.cleanup)
        return self.mount_dir

    def cleanup(self):
        if self.mounted and self.mount_dir:
            try:
                run_command(["umount", str(self.mount_dir)], timeout=MOUNT_TIMEOUT)
            except Exception:
                try:
                    run_command(["umount", "-l", str(self.mount_dir)], timeout=MOUNT_TIMEOUT)
                except Exception:
                    pass
            self.mounted = False
        if self.loop_device:
            try:
                run_command(["losetup", "-d", self.loop_device], timeout=MOUNT_TIMEOUT)
            except Exception:
                pass
            self.loop_device = None
        if self.mount_dir:
            try:
                self.mount_dir.rmdir()
            except OSError:
                pass
            self.mount_dir = None
        try:
            CLEANUP_CALLBACKS.remove(self.cleanup)
        except ValueError:
            pass

    def __exit__(self, exc_type, exc_value, traceback):
        self.cleanup()
        return False


def find_win98_source(mount_root):
    best_path = None
    best_score = -1
    root_depth = len(mount_root.parts)

    for current, dirs, files in os.walk(str(mount_root)):
        current_path = Path(current)
        depth = len(current_path.parts) - root_depth
        if depth >= 4:
            dirs[:] = []
        names = {name.upper() for name in files}
        score = 0
        if "SETUP.EXE" in names:
            score += 8
        if "PRECOPY1.CAB" in names:
            score += 8
        if "MINI.CAB" in names:
            score += 4
        score += min(12, sum(1 for name in names if fnmatch.fnmatch(name, "WIN98_*.CAB")))
        score += min(5, sum(1 for name in names if name.endswith(".CAB")))
        if current_path.name.upper() == "WIN98":
            score += 6
        if score > best_score:
            best_score = score
            best_path = current_path

    if best_path is None or best_score < 12:
        raise WizardError("Could not locate a valid Windows 98 setup directory inside the ISO")
    return best_path, best_score


def directory_size(path):
    total = 0
    count = 0
    for item in path.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
            count += 1
    return total, count


def findmnt_usb():
    if not command_exists("findmnt"):
        raise WizardError("findmnt is required for safe mount verification")
    rc, out, err = run_command(
        ["findmnt", "-n", "-T", str(USB_ROOT), "-o", "TARGET,FSTYPE,OPTIONS,SOURCE"],
        timeout=SHORT_TIMEOUT,
    )
    if rc != 0:
        raise WizardError("{} is not on a mounted filesystem: {}".format(
            USB_ROOT, err.decode("utf-8", "replace").strip()
        ))
    line = out.decode("utf-8", "replace").strip()
    parts = line.split(None, 3)
    if len(parts) < 4:
        raise WizardError("Could not parse findmnt output: {}".format(line))
    target, fstype, options, source = parts
    if Path(target).resolve() != USB_ROOT.resolve():
        raise WizardError(
            "{} is not itself a mount point; findmnt resolved it to {}. Refusing to touch the host filesystem.".format(
                USB_ROOT, target
            )
        )
    if "ro" in options.split(","):
        raise WizardError("{} is mounted read-only".format(USB_ROOT))
    if fstype.lower() not in ("vfat", "msdos", "fat", "umsdos"):
        raise WizardError(
            "{} is mounted as {}, not a DOS-readable FAT filesystem".format(USB_ROOT, fstype)
        )
    return target, fstype, options, source


def find_case_insensitive(directory, wanted_name):
    wanted = wanted_name.upper()
    try:
        for child in directory.iterdir():
            if child.name.upper() == wanted:
                return child
    except OSError:
        return None
    return None


def verify_boot_files_present():
    missing = []
    found = []
    for name in ("IO.SYS", "MSDOS.SYS", "COMMAND.COM"):
        path = find_case_insensitive(USB_ROOT, name)
        if path is None or not path.is_file() or path.stat().st_size <= 0:
            missing.append(name)
        else:
            found.append(path)
    if missing:
        raise WizardError(
            "The USB root is missing {}. This wizard was asked not to install kernel/COMMAND files, so it will not guess or replace them.".format(
                ", ".join(missing)
            )
        )
    return found


def backup_existing_usb(cwd):
    backup_root = cwd / "usb-backup-{}".format(RUN_TIMESTAMP)
    backup_root.mkdir(parents=True, exist_ok=False)
    items = [DOS_DIR_NAME, WIN98_DIR_NAME, "CONFIG.SYS", "AUTOEXEC.BAT", "INSTALL.BAT"]
    copied_any = False

    for name in items:
        source = find_case_insensitive(USB_ROOT, name)
        if source is None:
            continue
        destination = backup_root / name
        copied_any = True
        if source.is_dir():
            copy_tree_with_bom(source, destination, "backup", "backup-existing-usb", "backup ")
        elif source.is_file():
            copy_file_atomic(source, destination)
            add_bom(
                phase="backup",
                source=source,
                destination=destination,
                action="backup-existing-usb",
                method="verified-copy",
                detected_type=file_description(source),
                size=destination.stat().st_size,
                sha256=sha256_file(destination),
                status="OK",
            )

    if not copied_any:
        try:
            backup_root.rmdir()
        except OSError:
            pass
        return None
    return backup_root


def write_dos_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    data = normalized.encode("ascii", "replace")
    temp = path.parent / ("." + path.name + ".tmp-{}".format(os.getpid()))
    with open(str(temp), "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(str(temp), str(path))


def build_config_files(stage_root, dos_payload_names):
    config_lines = []
    if "HIMEM.SYS" in dos_payload_names:
        config_lines.append("DEVICE=C:\\DOS\\HIMEM.SYS")
    config_lines.extend([
        "DOS=HIGH" if "HIMEM.SYS" in dos_payload_names else "DOS=LOW",
        "FILES=40",
        "BUFFERS=30",
        "LASTDRIVE=Z",
    ])
    if "SETVER.EXE" in dos_payload_names:
        config_lines.append("DEVICE=C:\\DOS\\SETVER.EXE")
    config_lines.append("SHELL=C:\\COMMAND.COM C:\\ /P /E:512")

    autoexec_lines = [
        "@ECHO OFF",
        "PROMPT $P$G",
        "PATH C:\\DOS;C:\\WIN98",
        "SET TEMP=C:\\TEMP",
        "SET TMP=C:\\TEMP",
    ]
    if "SMARTDRV.EXE" in dos_payload_names:
        autoexec_lines.append("C:\\DOS\\SMARTDRV.EXE")
    autoexec_lines.extend([
        "ECHO.",
        "ECHO MS-DOS 6.22 is ready.",
        "ECHO Run C:\\INSTALL.BAT to start Windows 98 Setup.",
    ])

    install_lines = [
        "@ECHO OFF",
        "C:",
        "CD \\WIN98",
        "IF NOT EXIST SETUP.EXE GOTO NOSETUP",
        "SETUP.EXE",
        "GOTO END",
        ":NOSETUP",
        "ECHO Windows 98 SETUP.EXE was not found in C:\\WIN98.",
        ":END",
    ]

    files = {
        "CONFIG.SYS": "\n".join(config_lines) + "\n",
        "AUTOEXEC.BAT": "\n".join(autoexec_lines) + "\n",
        "INSTALL.BAT": "\n".join(install_lines) + "\n",
    }
    for name, contents in files.items():
        destination = stage_root / name
        write_dos_text(destination, contents)
        add_bom(
            phase="configure",
            source="generated",
            destination=USB_ROOT / name,
            action="write-dos-configuration",
            method="ascii-crlf",
            detected_type="DOS text",
            size=destination.stat().st_size,
            sha256=sha256_file(destination),
            status="OK",
        )


def copy_dos_payload_to_stage(merged, stage_dos):
    payload = sorted([p for p in merged.iterdir() if is_dos_payload_file(p)])
    if not payload:
        raise WizardError("The merged directory contains no installable DOS payload files")
    names = set()
    for index, source in enumerate(payload, 1):
        name = normalize_dos_name(source.name)
        destination = stage_dos / name
        UIX.progress(index, len(payload), "DOS/{}".format(name))
        copy_file_atomic(source, destination)
        names.add(name)
        add_bom(
            phase="install-dos",
            source=source,
            destination=USB_ROOT / DOS_DIR_NAME / name,
            action="install-dos-payload",
            method="verified-copy",
            detected_type=file_description(source),
            size=destination.stat().st_size,
            sha256=sha256_file(destination),
            status="OK",
        )
    return names


def verify_stage(stage_root, expected_dos_count, expected_win_count):
    dos_files = [p for p in (stage_root / DOS_DIR_NAME).rglob("*") if p.is_file()]
    win_files = [p for p in (stage_root / WIN98_DIR_NAME).rglob("*") if p.is_file()]
    if len(dos_files) != expected_dos_count:
        raise WizardError("DOS staging verification failed: expected {}, found {}".format(
            expected_dos_count, len(dos_files)
        ))
    if len(win_files) != expected_win_count:
        raise WizardError("Windows staging verification failed: expected {}, found {}".format(
            expected_win_count, len(win_files)
        ))
    if not find_case_insensitive(stage_root / WIN98_DIR_NAME, "SETUP.EXE"):
        raise WizardError("Windows staging verification failed: SETUP.EXE is missing")
    for name in ROOT_CONFIG_FILES:
        path = stage_root / name
        if not path.is_file() or path.stat().st_size <= 0:
            raise WizardError("Configuration staging verification failed: {}".format(name))


def remove_path(path):
    if path is None or not path.exists():
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(str(path))
    else:
        path.unlink()


def restore_usb_backup(backup_root):
    if backup_root is None or not backup_root.is_dir():
        return
    UIX.warn("Restoring the previous USB files from backup...")
    for name in (DOS_DIR_NAME, WIN98_DIR_NAME, "CONFIG.SYS", "AUTOEXEC.BAT", "INSTALL.BAT"):
        current = find_case_insensitive(USB_ROOT, name)
        if current is not None:
            remove_path(current)
        source = backup_root / name
        if not source.exists():
            continue
        destination = USB_ROOT / name
        if source.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
            copy_tree_with_bom(source, destination, "restore", "restore-after-failure")
        else:
            copy_file_atomic(source, destination)


def commit_usb_stage(stage_root, backup_root):
    names = (DOS_DIR_NAME, WIN98_DIR_NAME, "CONFIG.SYS", "AUTOEXEC.BAT", "INSTALL.BAT")
    committed = []
    try:
        for name in names:
            existing = find_case_insensitive(USB_ROOT, name)
            if existing is not None:
                remove_path(existing)
            source = stage_root / name
            destination = USB_ROOT / name
            os.replace(str(source), str(destination))
            committed.append(destination)
            add_bom(
                phase="commit",
                source=source,
                destination=destination,
                action="commit-usb-installation",
                method="same-filesystem-rename",
                status="OK",
            )
        try:
            stage_root.rmdir()
        except OSError:
            pass
    except Exception as exc:
        add_bom(
            phase="commit",
            source=stage_root,
            destination=USB_ROOT,
            action="commit-usb-installation",
            method="same-filesystem-rename",
            status="FAILED",
            note=str(exc),
        )
        restore_usb_backup(backup_root)
        raise


def free_bytes(path):
    usage = shutil.disk_usage(str(path))
    return usage.free


def write_bom_files(cwd, final_status):
    json_path = cwd / (BOM_BASENAME + ".json")
    csv_path = cwd / (BOM_BASENAME + ".csv")
    txt_path = cwd / (BOM_BASENAME + ".txt")

    summary = {}
    for entry in BOM:
        key = "{}:{}".format(entry.get("phase", ""), entry.get("status", ""))
        summary[key] = summary.get(key, 0) + 1

    document = {
        "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "cwd": str(cwd),
        "usb_root": str(USB_ROOT),
        "final_status": final_status,
        "summary": summary,
        "entries": BOM,
    }

    with open(str(json_path), "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False)
        handle.write("\n")

    fields = [
        "phase", "source", "destination", "action", "method", "detected_type",
        "size", "sha256", "status", "note",
    ]
    with open(str(csv_path), "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(BOM)

    with open(str(txt_path), "w", encoding="utf-8") as handle:
        handle.write("MS-DOS 6.22 + Windows 98 USB Wizard BOM\n")
        handle.write("Generated: {}\n".format(document["generated_at"]))
        handle.write("Status: {}\n".format(final_status))
        handle.write("Working directory: {}\n".format(cwd))
        handle.write("USB root: {}\n\n".format(USB_ROOT))
        handle.write("Summary\n-------\n")
        for key in sorted(summary):
            handle.write("{:<34} {}\n".format(key, summary[key]))
        handle.write("\nBill of materials\n-----------------\n")
        for entry in BOM:
            handle.write(
                "[{status}] {phase}: {action} | {source} -> {destination} | "
                "{method} | {size} bytes | {sha256} | {note}\n".format(**entry)
            )

    return json_path, csv_path, txt_path, summary


def cleanup_all():
    for callback in list(reversed(CLEANUP_CALLBACKS)):
        try:
            callback()
        except Exception:
            pass


def signal_handler(signum, frame):
    raise Cancelled("Interrupted by signal {}".format(signum))


def elevate_if_needed():
    if os.geteuid() == 0:
        return
    script = Path(sys.argv[0]).resolve()
    if not script.is_file():
        raise WizardError("Run this saved script with sudo: sudo python3 dos_win98_wizard.py")
    UIX.info("Root access is required for the loop mount and /mnt/usb installation.")
    os.execvp("sudo", ["sudo", sys.executable, str(script)])


def display_preflight(cwd, iso_path, win_source, win_size, win_count, merged_preview_count, mount_info):
    target, fstype, options, source = mount_info
    helpers = [name for name in ("cabextract", "msexpand", "7z", "bsdtar", "unar") if command_exists(name)]
    missing = [name for name in ("cabextract", "msexpand", "7z", "bsdtar", "unar") if not command_exists(name)]

    UIX.header("Step 2 of 4 — Review the installation plan")
    print("Working directory : {}".format(cwd))
    print("Source directories: {}".format(", ".join(SOURCE_DIR_NAMES)))
    print("Current merged DOS: {} usable fallback files".format(merged_preview_count))
    print("Windows 98 ISO    : {}".format(iso_path))
    print("ISO setup folder  : {}".format(win_source))
    print("Windows setup data: {} files, {:.1f} MiB".format(win_count, win_size / 1048576.0))
    print("USB mount         : {} from {} ({}, {})".format(target, source, fstype, options))
    print("Decompressors     : {}".format(", ".join(helpers) if helpers else "none"))
    if missing:
        UIX.warn("Optional helpers not installed and therefore skipped: {}".format(", ".join(missing)))
    print()
    print("The wizard will preserve the existing USB DOS/WIN98/configuration files")
    print("in a timestamped backup under the current working directory, stage the")
    print("new installation, verify it, and then commit it to /mnt/usb.")


def main():
    cwd = Path.cwd().resolve()
    final_status = "FAILED"
    bom_paths = None
    merged_stage = None
    usb_stage = None

    try:
        elevate_if_needed()
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
        atexit.register(cleanup_all)

        UIX.header("Preflight")
        for name in SOURCE_DIR_NAMES:
            if not (cwd / name).is_dir():
                UIX.warn("{} is missing; the wizard will continue with the remaining disks".format(name))
        if not any((cwd / name).is_dir() for name in SOURCE_DIR_NAMES):
            raise WizardError("Run this script from the work directory containing disk1/disk2/disk3/supp")

        iso_path = choose_iso(cwd)

        mount_info = findmnt_usb()
        boot_files = verify_boot_files_present()
        for boot_file in boot_files:
            add_bom(
                phase="preflight",
                source=boot_file,
                destination=boot_file,
                action="verify-existing-root-boot-file",
                method="preserve",
                detected_type=file_description(boot_file),
                size=boot_file.stat().st_size,
                sha256=sha256_file(boot_file),
                status="OK",
                note="Intentionally not copied or replaced",
            )

        with LoopMount(iso_path) as iso_mount:
            win_source, win_score = find_win98_source(iso_mount)
            win_size, win_count = directory_size(win_source)
            existing_merged = cwd / "merged"
            merged_preview_count = 0
            if existing_merged.is_dir():
                merged_preview_count = len([p for p in existing_merged.iterdir() if is_dos_payload_file(p)])

            display_preflight(
                cwd, iso_path, win_source, win_size, win_count,
                merged_preview_count, mount_info,
            )

            estimated_dos = sum(
                p.stat().st_size
                for name in SOURCE_DIR_NAMES
                for p in ((cwd / name).iterdir() if (cwd / name).is_dir() else [])
                if p.is_file()
            )
            required = int((estimated_dos + win_size) * 1.15) + 16 * 1024 * 1024
            available = free_bytes(USB_ROOT)
            print("Estimated required USB space: {:.1f} MiB".format(required / 1048576.0))
            print("Available USB space         : {:.1f} MiB".format(available / 1048576.0))
            if available < required:
                raise WizardError("Not enough free space on the USB for safe staging")

            if not UIX.confirm("Proceed with merge, backup, and installation", default=False):
                raise Cancelled("Cancelled before making changes")

            UIX.header("Step 3 of 4 — Merge and recover the DOS files")
            merged_stage = cwd / ".doswizard-merged-stage-{}".format(os.getpid())
            failures_dir = cwd / "hailmary-failures-{}".format(RUN_TIMESTAMP)
            if merged_stage.exists():
                remove_path(merged_stage)
            merged_stage.mkdir(parents=True)
            failures_dir.mkdir(parents=True, exist_ok=True)
            process_sources(cwd, merged_stage, failures_dir)
            merged, merged_backup = commit_merged(cwd, merged_stage)
            merged_stage = None
            UIX.ok("Final merged directory committed: {}".format(merged))
            if merged_backup:
                UIX.info("Previous merged directory retained at: {}".format(merged_backup))

            UIX.header("Step 4 of 4 — Install DOS and Windows 98 setup files")
            backup_root = backup_existing_usb(cwd)
            if backup_root:
                UIX.ok("Existing USB installation backed up to: {}".format(backup_root))
            else:
                UIX.info("No previous DOS/WIN98 installation required backup")

            usb_stage = USB_ROOT / ".doswizard-stage-{}".format(os.getpid())
            if usb_stage.exists():
                remove_path(usb_stage)
            (usb_stage / DOS_DIR_NAME).mkdir(parents=True)
            (usb_stage / WIN98_DIR_NAME).mkdir(parents=True)
            (usb_stage / "TEMP").mkdir(parents=True)

            dos_names = copy_dos_payload_to_stage(merged, usb_stage / DOS_DIR_NAME)
            copy_tree_with_bom(
                win_source,
                usb_stage / WIN98_DIR_NAME,
                phase="install-win98",
                action="copy-win98-setup-file",
                progress_prefix="WIN98/",
                bom_destination_root=USB_ROOT / WIN98_DIR_NAME,
            )
            build_config_files(usb_stage, dos_names)

            expected_dos = len([p for p in (usb_stage / DOS_DIR_NAME).rglob("*") if p.is_file()])
            expected_win = len([p for p in (usb_stage / WIN98_DIR_NAME).rglob("*") if p.is_file()])
            verify_stage(usb_stage, expected_dos, expected_win)

            # TEMP is intentionally created directly because it is not part of the
            # five-item atomic commit and contains no files to preserve.
            final_temp = USB_ROOT / "TEMP"
            final_temp.mkdir(parents=True, exist_ok=True)

            commit_usb_stage(usb_stage, backup_root)
            usb_stage = None

            if command_exists("sync"):
                try:
                    run_command(["sync", "-f", str(USB_ROOT)], timeout=SYNC_TIMEOUT)
                except WizardError:
                    run_command(["sync"], timeout=SYNC_TIMEOUT)

            final_status = "SUCCESS"

        bom_paths = write_bom_files(cwd, final_status)
        json_path, csv_path, txt_path, summary = bom_paths

        UIX.header("Completed successfully")
        merge_ok = sum(1 for e in BOM if e["phase"] == "merge" and e["status"] == "OK")
        merge_failed = sum(1 for e in BOM if e["phase"] == "merge" and e["status"] == "FAILED")
        fallbacks = sum(1 for e in BOM if e["status"] == "FALLBACK")
        dos_installed = sum(1 for e in BOM if e["phase"] == "install-dos" and e["status"] == "OK")
        win_installed = sum(1 for e in BOM if e["phase"] == "install-win98" and e["status"] == "OK")

        print("DOS merge operations : {} verified, {} fallback, {} unrecovered".format(
            merge_ok, fallbacks, merge_failed
        ))
        print("DOS files installed  : {} into {}".format(dos_installed, USB_ROOT / DOS_DIR_NAME))
        print("Win98 files installed: {} into {}".format(win_installed, USB_ROOT / WIN98_DIR_NAME))
        print("Boot files preserved : IO.SYS, MSDOS.SYS, COMMAND.COM")
        print("Startup configuration: CONFIG.SYS and AUTOEXEC.BAT")
        print("Windows setup launcher: {}".format(USB_ROOT / "INSTALL.BAT"))
        print()
        print("BOM JSON: {}".format(json_path))
        print("BOM CSV : {}".format(csv_path))
        print("BOM text: {}".format(txt_path))
        print()
        UIX.ok("The ISO loop mount was removed. The USB remains mounted at /mnt/usb.")
        print("Boot the USB, then run C:\\INSTALL.BAT when you are ready for Windows 98 Setup.")
        return 0

    except Cancelled as exc:
        final_status = "CANCELLED"
        UIX.warn(str(exc))
        return_code = 130
    except WizardError as exc:
        final_status = "FAILED"
        UIX.error(str(exc))
        return_code = 1
    except Exception as exc:
        final_status = "FAILED"
        UIX.error("Unexpected failure: {}: {}".format(type(exc).__name__, exc))
        return_code = 1
    finally:
        cleanup_all()
        for stage in (merged_stage, usb_stage):
            try:
                if stage is not None and Path(stage).exists():
                    remove_path(Path(stage))
            except Exception:
                pass
        if bom_paths is None:
            try:
                paths = write_bom_files(cwd, final_status)
                UIX.info("Partial BOM written to: {}".format(paths[2]))
            except Exception as exc:
                UIX.error("Could not write the partial BOM: {}".format(exc))

    return return_code


if __name__ == "__main__":
    sys.exit(main())
