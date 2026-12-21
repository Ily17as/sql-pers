#!/bin/sh
set -eu
skill=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
root=$(CDPATH= cd -- "$skill/../../.." && pwd -P)
case "$skill" in
    "$root/.agents/skills/sql-memory-v11"|"$root/.claude/skills/sql-memory-v11") ;;
    *) echo "Use scripts/install.py codex or scripts/install.py claude first." >&2; exit 2 ;;
esac
cd "$root"
exec "$root/.sql-memory-v11/venv/bin/python" -I -B "$skill/scripts/memory.py" "$@"
