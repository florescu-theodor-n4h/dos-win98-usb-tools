# Agent guidance

## Scope and safety

- Never add, fetch, or commit operating-system media, product keys, secrets, or
  other copyrighted payloads.
- Treat `/mnt/usb`, loop devices, mounts, and destructive file operations as
  high-risk. Unit-test helpers with temporary directories instead of touching
  real removable media.
- Preserve the boot-file policy: the wizard must not replace `IO.SYS`,
  `MSDOS.SYS`, or `COMMAND.COM`.

## Engineering rules

- Use the Python standard library unless a dependency is explicitly justified.
- Keep `msexpand.py` and `msexpand-1.py` byte-identical compatibility copies.
- Add or update unit tests for every behavior change and run
  `python3 -m unittest discover -s tests -v`.
- Keep documentation accurate and do not claim support that was not tested.
- Do not edit the upstream `kwajd.c` reference without preserving provenance
  and its LGPL licensing context.

