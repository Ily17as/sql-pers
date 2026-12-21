# Verify the skill

## Installed copy

The installer runs [self_test.py](../skills/sql-memory-v11/scripts/self_test.py) with the project's Python. It creates a temporary store, sends a style correction through the adapter, starts new processes for later requests and checks both literal preservation and project isolation. The test supplies a fixed host decision and needs no API key. Run it again using [the verification commands](../INSTALL.md#3-verify-and-hand-off).

## Source checkout

Use a fresh Python 3.12 environment. The installation tests create temporary projects, so their installers also need access to the pinned wheels.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: --no-deps -r skills/sql-memory-v11/scripts/requirements.txt
.venv/bin/python -I -B -m unittest discover -s tests -v
```

For an offline run, use `--no-index --find-links /path/to/wheels` on the pip command and set `SQL_MEMORY_TEST_WHEELS` to that directory before running the suite. Run from the repository root. The `-B` option prevents bytecode caches from appearing inside the verified skill.

- [Memory tests](../tests/test_memory.py) cover repeated and conflicting edits, temporary rules, refusals, withdrawals, pending evidence, separation by profile and schema, one-off overrides, unsupported SQL, stale tickets, concurrent commits, corruption and bounded deletion.
- [Installation tests](../tests/test_install.py) use the example requests in the skill documentation. They verify a write through the Codex layout and a later read through the Claude Code layout, repeat installation, separate projects with the same folder name, non-ASCII paths and refusal to overwrite existing files or follow a destination symlink.

These tests exercise local commands. For a live host check, start a fresh agent session in a disposable project and follow the [three-threshold example](../README.md#try-it). Inspect the delivered SQL after each turn. The host is responsible for interpreting feedback and invoking the adapter.

## Editing the distribution

The installer compares files with `skills/sql-memory-v11/SHA256SUMS`. Review intentional changes before regenerating it. If you change a research module, update its entry and provenance in `scripts/origin.json` and repeat the parity check against the research archive before making any claim of equivalence.

```sh
python3 -B tools/manifest.py --write
python3 -B tools/manifest.py
```
