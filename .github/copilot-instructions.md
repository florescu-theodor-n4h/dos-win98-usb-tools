# Copilot instructions

Follow `AGENTS.md` as the repository standard. Make narrowly scoped changes,
prefer temporary-directory tests over live mount operations, and preserve the
existing boot-file and atomic-commit safety behavior. Do not add dependencies,
operating-system payloads, credentials, or product keys. Run
`python3 -m unittest discover -s tests -v` after code changes.

