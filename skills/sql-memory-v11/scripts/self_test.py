"""Exercise the installed adapter in fresh processes without touching a real store."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile


def call(root, verb, **request):
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).with_name("memory.py")), verb],
        cwd=root,
        text=True,
        input=json.dumps(request),
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def verify(root):
    call(root, "init", schema={"cargo": {"depot": "VARCHAR", "weight": "INTEGER"}})
    before = (
        "SELECT CASE WHEN depot IS NULL THEN 'old' ELSE depot END AS d FROM cargo WHERE weight >= 2"
    )
    after = "SELECT COALESCE(depot, 'old') AS d FROM cargo WHERE weight >= 2"
    edit = dict(
        project="shipping",
        run="april",
        task="List depots.",
        edit_id="edit-1",
        before_sql=before,
        after_sql=after,
        feedback="In this project use COALESCE by default for depot.",
    )
    preview = call(root, "prepare", **edit)
    # A recorded decision stands in for the host agent during this test.
    intent = dict(
        learning="allow",
        intents=[
            dict(
                kind="style",
                op="replace",
                scope="project",
                clause_id=1,
                change_id=preview["actual_changes"][0]["change"],
            )
        ],
    )
    update = call(root, "learn", **edit, ticket=preview["ticket"], intent=intent)
    if update.get("accepted_atoms") != 1:
        raise RuntimeError("The test preference was not learned")
    draft = before.replace("'old'", "'new'").replace(">= 2", ">= 99")
    query = dict(
        project="shipping",
        run="may",
        task="STYLE ONLY: Preserve existing values and output names.",
        draft_sql=draft,
    )
    ctx = call(root, "context", **query)
    delivered = call(root, "finish", **query, ticket=ctx["ticket"], sql=draft)
    expected = after.replace("'old'", "'new'").replace(">= 2", ">= 99")
    if delivered["sql"] != expected:
        raise RuntimeError("The transfer did not preserve the new query")
    other = call(root, "context", **dict(query, project="other"))
    if other["memory_context"]["rules"]:
        raise RuntimeError("The preference escaped its project")
    print("PASS: learned a preference, kept the new values and respected project scope.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        verify(Path(folder))
