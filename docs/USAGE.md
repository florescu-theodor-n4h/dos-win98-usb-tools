# Usage guide

## Wizard prerequisites

1. Obtain MS-DOS 6.22 setup files and a Windows 98 ISO through a lawful source.
2. Mount the target USB at `/mnt/usb` as a writable FAT filesystem.
3. Ensure its root already contains non-empty `IO.SYS`, `MSDOS.SYS`, and
   `COMMAND.COM`. The wizard preserves rather than creates these boot files.
4. Create a work directory containing any available source directories:

   ```text
   work/
   ├── disk1/
   ├── disk2/
   ├── disk3/
   └── supp/
   ```

5. Run `sudo python3 /path/to/doit.py` from `work/`.

The host needs standard Linux utilities including `findmnt`, `losetup`,
`mount`, `umount`, `cp`, and `sync`. Decompression helpers such as
`cabextract`, `msexpand`, and `7z` are optional. Python's gzip, bzip2, lzma,
and single-file ZIP support provide limited fallbacks.

## What the wizard changes

The wizard scans the disk directories, recovers safe DOS payload files into
`merged/`, copies those files to `/mnt/usb/DOS`, and copies the Windows setup
directory from the mounted ISO to `/mnt/usb/WIN98`. It writes `CONFIG.SYS`,
`AUTOEXEC.BAT`, and `INSTALL.BAT` with CRLF line endings.

Before committing, it backs up any existing `DOS`, `WIN98`, and generated
configuration files to a timestamped `usb-backup-*` directory in the work
directory. Each run also writes JSON, CSV, and text bill-of-materials reports.

## Recovery

If staging or commit fails, the wizard restores the files saved in the USB
backup. Keep the work directory and its backup until the USB has been tested.
Do not unplug the target while the wizard is running.

## Compression tools

Use the encoder to create an underscore-style compressed file:

```sh
python3 mscompress.py --method dos622 COMMAND.COM
```

Use the decoder with exactly one input file. It derives a safe output name
beside the input and refuses to overwrite an existing file:

```sh
python3 msexpand.py COMMAND.CO_
```

Both tools enforce input/output limits and refuse symlink inputs or unsafe
output paths.

