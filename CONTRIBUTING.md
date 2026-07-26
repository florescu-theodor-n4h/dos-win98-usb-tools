# Contributing

Keep changes focused and preserve the safety guarantees around mounts, boot
files, staged copies, and output naming. Do not add operating-system payloads,
ISOs, product keys, or other proprietary installation media to the repository.

Run the complete standard-library test suite before opening a pull request:

```sh
python3 -m unittest discover -s tests -v
```

Document user-visible changes in `README.md` or `docs/USAGE.md`. Keep
`msexpand.py` and `msexpand-1.py` synchronized when changing the compatibility
decoder.

