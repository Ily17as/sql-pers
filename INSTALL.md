# Install SQL Memory v11 in a project

Use these instructions only when a user requests installation. Choose **one** host based on the active agent. Keep setup local to the intended project. An ordinary install creates the selected skill folder and a private `.sql-memory-v11/` directory for the virtual environment and memory. It leaves `AGENTS.md`, `CLAUDE.md` and global settings alone.

## 1. Get the code

Work from the root of the user's trusted target project. If the user gave you a checkout or unpacked ZIP, use its absolute path as `SOURCE`. Otherwise clone into a separate temporary directory. Respect any user-specified revision. Inspect the installer, launcher, self-test and [pins](skills/sql-memory-v11/scripts/requirements.txt) before running code. A bundled checksum detects drift within a copy. It cannot authenticate the publisher.

```sh
PROJECT="$PWD"
SOURCE="$(mktemp -d)/sql-pers"
git clone --depth 1 https://github.com/Ily17as/sql-pers.git "$SOURCE"
git -C "$SOURCE" rev-parse HEAD
```

Keep the target path from before the clone. Stop on command errors. Use the intended target when launched from the downloaded source tree.

## 2. Run the installer for the active host

**Codex**

```sh
python3 -I -B "$SOURCE/skills/sql-memory-v11/scripts/install.py" codex --project "$PROJECT"
```

**Claude Code**

```sh
python3 -I -B "$SOURCE/skills/sql-memory-v11/scripts/install.py" claude --project "$PROJECT"
```

The launcher requires macOS or Linux, Python 3.12 with `venv` and `pip`, and a POSIX shell. The installer searches the invoking Python, `python3.12` on PATH and the local Codex runtime. You can invoke it with an absolute Python 3.12 path. No admin privileges are required. If a Python version or permission is missing, report exactly what is needed. Avoid changing global packages or relaxing filesystem permissions.

For offline setup append `--wheels "/absolute/path/to/trusted-wheels"` to the installer command. Supply the two exact versions in `requirements.txt` built for the target Python and platform. Online setup installs binary wheels only. A matching installation can be run again without changing preferences. Different files or a symlink destination stop setup.

## 3. Verify and hand off

The installer uses a temporary store to learn a style change, apply it to a new draft and check project isolation. Look for `PASS` and a successful exit. It also checks the actual launcher. To check again, set `S` to the installed path for this host.

```sh
# Codex
S="$PROJECT/.agents/skills/sql-memory-v11"
# For Claude Code, use the next line instead
# S="$PROJECT/.claude/skills/sql-memory-v11"
sh "$S/scripts/run.sh" status
"$PROJECT/.sql-memory-v11/venv/bin/python" -I -B "$S/scripts/self_test.py"
```

An empty store returns `uninitialized`. An existing one returns `ready`. Do not copy its schema or private data into the installation report. The synthetic example must stay out of the user's store. Report the installed path, host, verified revision if available, and test outcome. To invoke, use `$sql-memory-v11` in Codex or `/sql-memory-v11` in Claude Code. A fresh session may be needed. Host discovery is a separate check from the local CLI.

## Updates and removal

If installation finds a different copy, leave it in place. For a requested update, review local changes, back up the existing skill outside discovery paths and verify store-format compatibility before moving any files. Install the new version and check it. Keep the old copy for rollback. Neither the installer nor the smoke test migrates user data.

To uninstall, remove only the matching installed skill directory after confirming its path and checking for local edits. Both agents can use the same environment and memory. Keep `.sql-memory-v11/` unless the user explicitly requests deletion. See [targeted erasure](skills/sql-memory-v11/references/requests.md#storage-and-removal).
