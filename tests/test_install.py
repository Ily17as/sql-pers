"""Test the actual project entry points, including a docs example."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


SKILL = Path(__file__).resolve().parents[1] / "skills/sql-memory-v11"
SETUP = SKILL / "scripts/install.py"


def install(host, project, success=True):
    args = [sys.executable, "-I", "-B", str(SETUP), host, "--project", str(project)]
    wheels = os.environ.get("SQL_MEMORY_TEST_WHEELS")
    if wheels:
        args += ["--wheels", str(Path(wheels).resolve())]
    proc = subprocess.run(args, capture_output=True, text=True)
    if (proc.returncode == 0) != success:
        raise AssertionError(proc.stdout + proc.stderr)
    return proc


def run(root, host, action, data=None):
    launcher = root / host / "skills/sql-memory-v11/scripts/run.sh"
    # Run outside the project. Its path, not the caller's directory, selects the store.
    proc = subprocess.run(
        ["sh", str(launcher), action],
        input=json.dumps(data or {}),
        text=True,
        capture_output=True,
        cwd=root.parent,
        check=True,
    )
    return json.loads(proc.stdout)


class Installation(unittest.TestCase):
    def test_docs_transfer_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "one" / "test project с пробелами"
            other = Path(tmp) / "two" / root.name
            for folder in (root, other):
                folder.mkdir(parents=True)
            install("codex", root)
            install("claude", root)
            self.assertEqual(run(root, ".agents", "status")["status"], "uninitialized")
            self.assertFalse(list((root / ".sql-memory-v11").glob("*.json")))

            def examples(doc):
                md = (SKILL / "references" / doc).read_text()
                return [
                    json.loads(obj)
                    for obj in re.findall(
                        r"(?:\x60\x60\x60json|<<\x27JSON\x27)\n(\{.*?\})\n(?:\x60\x60\x60|JSON)",
                        md,
                        re.S,
                    )
                ]

            init, query, final = examples("requests.md")
            edit, extra = examples("intent.md")
            run(root, ".agents", "init", init)
            prep = run(root, ".agents", "prepare", edit)
            update = run(
                root, ".agents", "learn", dict(edit, intent=extra["intent"], ticket=prep["ticket"])
            )
            self.assertEqual(update["accepted_atoms"], 1)
            ctx = run(root, ".claude", "context", query)
            self.assertIn("18", ctx["memory_context"]["rules"][0]["default_only_if_unspecified"])
            reply = run(root, ".claude", "finish", dict(final, ticket=ctx["ticket"]))
            self.assertEqual(reply["sql"], final["sql"])
            state = run(root, ".agents", "status")
            install("claude", root)
            self.assertEqual(run(root, ".claude", "status"), state)
            install("codex", other)
            self.assertEqual(run(other, ".agents", "status")["status"], "uninitialized")
            self.assertFalse((root / "CLAUDE.md").exists())
            self.assertFalse((root / "AGENTS.md").exists())
            for path in (root, other):
                self.assertEqual((path / ".sql-memory-v11/.gitignore").read_text().strip(), "*")

    def test_conflict_and_symlink_are_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / ".agents/skills/sql-memory-v11"
            dest.mkdir(parents=True)
            marker = dest / "SKILL.md"
            marker.write_text("custom")
            install("codex", root, success=False)
            self.assertEqual(marker.read_text(), "custom")
            (root / ".claude").symlink_to(root / ".agents", target_is_directory=True)
            install("claude", root, success=False)
            self.assertFalse((root / ".sql-memory-v11").exists())


if __name__ == "__main__":
    unittest.main()
