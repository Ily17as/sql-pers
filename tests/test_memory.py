"""Independent state boundaries, cross-process delivery and offline clean install."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
NAME = "sql-memory-v11"
sys.path.insert(0, str(HERE.parent / "skills" / NAME / "scripts"))
import memory as mm

SCHEMA = {"cargo": {"depot": "VARCHAR", "weight": "INTEGER"}}
BEFORE = (
    "SELECT CASE WHEN depot IS NULL THEN 'old' ELSE depot END AS d FROM cargo WHERE weight >= 2"
)
AFTER = "SELECT COALESCE(depot, 'old') AS d FROM cargo WHERE weight >= 2"
EDIT = dict(
    project="shipping",
    run="r1",
    task="Отчёт по складам.",
    edit_id="e1",
    before_sql=BEFORE,
    after_sql=AFTER,
    feedback="В этом проекте для depot по умолчанию используй COALESCE.",
)
DRAFT = BEFORE.replace("'old'", "'new'").replace(">= 2", ">= 99")
QUERY = dict(
    project="shipping",
    run="r2",
    task="STYLE ONLY: Preserve existing values and output names.",
    draft_sql=DRAFT,
)
STYLE = dict(kind="style", op="replace", clause_id=1, change_id=1, scope="project")
INTENT = dict(learning="allow", intents=[STYLE])
BUSINESS = dict(
    kind="business", op="replace", clause_id=1, scope="project", subject_id=2, term="priority"
)
TERM = dict(
    EDIT,
    before_sql=BEFORE,
    after_sql=BEFORE,
    feedback="In this project priority means weight >= 18.",
)
LIST = dict(QUERY, task="Show priority cargo.")


class SkillState(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.call = lambda op, d, **kw: mm.command(self.root, op, d, **kw)
        self.call("init", {"schema": SCHEMA})

    def learn(self, event, intent):
        preview = self.call("prepare", event)
        return self.call("learn", dict(event, ticket=preview["ticket"], intent=intent))

    def payload(self, q=QUERY, **kwargs):
        return self.call("context", dict(q, **kwargs))["memory_context"]

    def test_preview_commit_is_idempotent_and_preserves_new_literals(self):
        p = self.call("prepare", EDIT)
        self.assertEqual(p["actual_changes"][0]["change"], 1)
        self.assertEqual(self.payload()["rules"], [])
        commit = dict(EDIT, intent=INTENT, ticket=p["ticket"])
        self.assertEqual(self.call("learn", commit)["accepted_atoms"], 1)
        self.assertEqual(self.call("learn", commit)["status"], "duplicate")
        self.assertRaisesRegex(
            ValueError, "edit_id_conflict", self.call, "learn", dict(commit, feedback="Different")
        )
        q = self.call("context", QUERY)
        out = self.call("finish", dict(QUERY, sql=DRAFT, ticket=q["ticket"]))
        self.assertEqual(out["sql"], AFTER.replace("'old'", "'new'").replace(">= 2", ">= 99"))
        state = next((self.root / ".sql-memory-v11").glob("*.json"))
        self.assertNotIn("SELECT ", state.read_text())
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(state.parent.stat().st_mode & 0o777, 0o700)

    def test_profiles_projects_and_schema_separation(self):
        self.learn(EDIT, INTENT)
        self.assertEqual(self.payload(project="other")["rules"], [])
        for params in [dict(profile="another"), dict(space="another")]:
            self.assertEqual(self.call("status", {}, **params)["status"], "uninitialized")
            self.call("init", dict(schema=SCHEMA), **params)
            self.assertFalse(self.call("context", QUERY, **params)["memory_context"]["rules"])
        self.assertRaisesRegex(
            ValueError, "schema_mismatch", self.call, "init", {"schema": {"cargo": {"a": "DOUBLE"}}}
        )
        self.assertRaisesRegex(
            ValueError, "invalid_schema", self.call, "init", {"schema": {"cargo": {"a": "DATE"}}}
        )

    def test_temporary_threshold_restores_wider_rule(self):
        self.learn(TERM, dict(learning="allow", intents=[BUSINESS]))
        self.learn(
            dict(TERM, edit_id="e2", feedback="Only for this run, priority means weight >= 42."),
            dict(learning="allow", intents=[dict(BUSINESS, scope="task")]),
        )
        local = self.payload(LIST, run="r1")["rules"]
        self.assertEqual(len(local), 1)
        self.assertEqual(local[0]["scope"], "task")
        self.assertIn("42", local[0]["default_only_if_unspecified"])
        self.assertIn("18", self.payload(LIST)["rules"][0]["default_only_if_unspecified"])
        text = "For this run treat priority as weight >= 7."
        self.assertIn("default_only_if_unspecified", self.payload(LIST, task=text)["rules"][0])
        one = dict(LIST, task=text, override_terms=["priority"])
        ctx = self.call("context", one)
        self.assertEqual(ctx["memory_context"]["rules"], [])
        result = self.call(
            "finish",
            dict(one, sql="SELECT depot FROM cargo WHERE weight >= 7", ticket=ctx["ticket"]),
        )
        self.assertIn(">= 7", result["sql"])
        self.assertIn("18", self.payload(LIST)["rules"][0]["default_only_if_unspecified"])
        self.assertRaisesRegex(
            ValueError, "override_must", self.call, "context", dict(LIST, override_terms=["other"])
        )

    def test_explicit_value_preserves_independent_style(self):
        self.learn(EDIT, INTENT)
        self.learn(dict(TERM, edit_id="e2"), dict(learning="allow", intents=[BUSINESS]))
        self.assertEqual(len(self.payload(LIST)["rules"]), 2)
        only = self.payload(
            LIST, override_terms=["priority"], task="For priority use weight >= 7 instead."
        )
        self.assertEqual([r["subject"] for r in only["rules"]], ["cargo.depot"])

    def test_pending_and_replacement(self):
        result = self.learn(
            TERM,
            dict(
                learning="application",
                intents=[dict(kind="application", op="repair", clause_id=1, scope="task")],
            ),
        )
        self.assertEqual(result["pending_atoms"], 1)
        self.assertTrue(self.payload(LIST)["pending_evidence"])
        self.assertNotIn("pending_evidence", self.payload(LIST, override_terms=["priority"]))
        self.assertNotIn("pending_evidence", self.payload(LIST, project="other"))
        self.learn(
            dict(TERM, edit_id="e2", feedback="In this project priority now means weight >= 29."),
            dict(learning="allow", intents=[BUSINESS]),
        )
        self.assertNotIn("pending_evidence", self.payload(LIST))
        self.assertIn("29", self.payload(LIST)["rules"][0]["default_only_if_unspecified"])

    def test_revocation_and_override(self):
        self.learn(EDIT, INTENT)
        self.assertEqual(
            self.payload(
                task="STYLE ONLY: For this answer ignore my defaults and keep the exact notation in the draft."
            )["rules"],
            [],
        )
        self.assertTrue(self.payload()["rules"])
        self.learn(
            dict(EDIT, edit_id="e2", feedback="Revoke the depot rule. Keep the original form."),
            dict(
                learning="allow",
                intents=[
                    dict(kind="control", op="revoke", scope="project", clause_id=1, target="R1")
                ],
            ),
        )
        self.assertFalse(self.payload()["rules"])

    def test_refusal_and_stale_commit(self):
        self.assertEqual(
            self.call(
                "prepare", dict(EDIT, feedback="Do not remember anything from this example.")
            )["status"],
            "ignored",
        )
        self.assertEqual(self.call("status", {})["observations"], 0)
        t = self.call("prepare", EDIT)["ticket"]
        self.assertRaisesRegex(
            ValueError, "invalid_or_missing_intent", self.call, "learn", dict(EDIT, ticket=t)
        )
        self.assertRaisesRegex(
            ValueError,
            "stale_or_mismatched_ticket",
            self.call,
            "learn",
            dict(EDIT, ticket=t, intent=INTENT, feedback="Changed"),
        )
        self.learn(dict(EDIT, edit_id="e2"), INTENT)
        self.assertRaisesRegex(
            ValueError,
            "stale_or_mismatched_ticket",
            self.call,
            "learn",
            dict(EDIT, ticket=t, intent=INTENT),
        )
        self.assertEqual(self.call("status", {})["observations"], 1)

    def test_local_repair_only_for_matching_previous_answer(self):
        t = self.call("context", QUERY)["ticket"]
        self.call("finish", dict(QUERY, sql=DRAFT, ticket=t))
        fix = dict(
            EDIT,
            run="r2",
            before_sql=DRAFT,
            after_sql=AFTER.replace("'old'", "'new'").replace(">= 2", ">= 99"),
            feedback="Fixed this extract. No new permanent rules.",
        )
        self.assertEqual(self.call("prepare", dict(fix, run="other"))["status"], "ignored")
        p = self.call("prepare", fix)
        self.assertEqual(p["status"], "local")
        self.assertEqual(
            self.call("learn", dict(fix, ticket=p["ticket"]))["status"], "working_only"
        )
        self.assertEqual(self.payload()["rules"][0]["scope"], "task")
        self.assertFalse(self.payload(run="new")["rules"])

    def test_unknown_unsafe_and_unbound_sql(self):
        for sql in (
            "DELETE FROM cargo",
            "SELECT weight FROM other",
            "SELECT missing FROM cargo",
            "SELECT * FROM cargo; SELECT * FROM cargo",
            "SELECT * FROM cargo JOIN cargo ON true",
        ):
            with self.subTest(sql=sql):
                self.assertRaisesRegex(
                    ValueError,
                    "unsupported_or_unbound_select",
                    self.call,
                    "context",
                    dict(QUERY, draft_sql=sql),
                )
                self.assertRaisesRegex(
                    ValueError,
                    "unsupported_or_unbound_select",
                    self.call,
                    "prepare",
                    dict(EDIT, after_sql=sql),
                )
        t = self.call("context", QUERY)["ticket"]
        self.assertRaisesRegex(
            ValueError,
            "unsupported_or_unbound_select",
            self.call,
            "finish",
            dict(QUERY, ticket=t, sql="DROP TABLE cargo"),
        )
        self.assertEqual(self.call("status", {})["observations"], 0)

    def test_explicit_erase_only_current_store_and_revision(self):
        self.call("init", dict(schema=SCHEMA), profile="other")
        v = self.call("status", {})["revision"]
        self.learn(EDIT, INTENT)
        self.assertRaisesRegex(
            ValueError, "explicit_current_revision", self.call, "erase", dict(confirm=v)
        )
        self.call("erase", dict(confirm=self.call("status", {})["revision"]))
        self.assertEqual(self.call("status", {})["status"], "uninitialized")
        self.assertEqual(self.call("status", {}, profile="other")["status"], "ready")

    def test_corruption_stops_read_and_write(self):
        path = next((self.root / ".sql-memory-v11").glob("*.json"))
        path.write_text("broken")
        self.assertRaisesRegex(ValueError, "state_integrity", self.call, "context", QUERY)
        self.assertRaisesRegex(
            ValueError, "state_integrity", self.call, "init", dict(schema=SCHEMA)
        )
        self.assertEqual(path.read_text(), "broken")

    def test_racing_commit_keeps_one_update(self):
        data = dict(EDIT, ticket=self.call("prepare", EDIT)["ticket"], intent=INTENT)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(lambda _: self.call("learn", data)["status"], range(2)))
        self.assertEqual(outcomes, ["duplicate", "updated"])
        self.assertEqual(self.call("status", {})["observations"], 1)


if __name__ == "__main__":
    unittest.main()
