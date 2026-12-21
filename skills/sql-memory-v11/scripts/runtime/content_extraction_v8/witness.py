"""One bounded SQL replay for an otherwise unresolved complete CASE exchange."""
from copy import deepcopy
from math import isqrt

from sqlglot import exp

from content_extraction_v4.pipeline import WitnessChecked
from content_extraction_v6.pipeline import _complete_exchange
from content_extraction_v4.properties import _ast_path
from legacy_rewrite_memory import _digest


def _exchange_table(checker, left, right):
    if not isinstance(left, exp.Select) or not isinstance(right, exp.Select):
        return None
    layouts = []
    for tree in (left, right):
        refs = list(tree.find_all(exp.Table))
        tables = {t.name for t in refs if t.name in checker.schema}
        if len(refs) not in (1, 2) or len(tables) != 1 or len(list(tree.find_all(exp.Select))) > 2:
            return None
        layouts.append((next(iter(tables)), len(refs)))
    if layouts[0] != layouts[1]:
        return None
    peers = {_ast_path(node): node for node in right.find_all(exp.Case)}
    if not any(_complete_exchange(case, peers.get(_ast_path(case))) for case in left.find_all(exp.Case)):
        return None
    return layouts[0]


def _probe_rows(checker, table, tree, limit):
    """Vary one bound field at a time; keep equal join keys in companion rows."""
    columns = checker.schema[table]
    if not limit or len(columns) > 16:
        return []
    seeds = (r for f in checker.fixtures for r in f["tables"].get(table, []))
    seed = max(seeds, key=lambda row: sum(x is not None for x in row.values()), default=dict.fromkeys(columns))
    # A mixed-case value discriminates case conversions when another field is NULL.
    # Literals that themselves can make NULLIF return NULL have priority.
    strings = []
    for fn in tree.find_all(exp.Nullif):
        arg = fn.expression
        if isinstance(arg, exp.Literal) and arg.is_string and len(arg.this) <= 128:
            strings.append(arg.this)
    strings.extend(node.this for node in tree.find_all(exp.Literal) if node.is_string and len(node.this) <= 128)
    strings = list(dict.fromkeys(strings))[:4]
    populated = dict(seed)
    for name, kind in columns.items():
        if kind in {"VARCHAR", "TEXT"}:
            populated[name] = "Ab"
        elif kind == "BOOLEAN":
            populated[name] = True
    rows = [populated]
    for name, kind in columns.items():
        choices = [None]
        if kind in {"VARCHAR", "TEXT"}:
            choices.extend(strings)
            choices.append("")
        elif kind == "BOOLEAN":
            choices.append(False)
        for value in choices:
            row = {**populated, name: value}
            if row not in rows:
                rows.append(row)
    return rows[:limit]


class FinalWitnessChecked(WitnessChecked):
    def compare(self, before_sql, after_sql, ordered=False):
        result = super().compare(before_sql, after_sql, ordered)
        audit = result["audit"]
        search = audit.get("witness_search", {})
        if (result["reason"] != "no_supported_equivalence_certificate" or search.get("status") != "inapplicable"
                or len(self.checker.fixtures) >= self.checker.config["max_fixtures"]
                or "case" not in before_sql.lower()):
            return result
        checker = self.checker
        scratch_key = object()
        executions = audit["query_executions"]
        try:
            left, right = checker._checked_parse(before_sql), checker._checked_parse(after_sql)
            target = _exchange_table(checker, left, right)
            if target is None:
                return result
            table, refs = target
            output_bound = checker.config["max_output_rows"]
            limit = min(16, checker.config["max_fixture_rows"], isqrt(output_bound) if refs == 2 else output_bound)
            rows = _probe_rows(checker, table, left, limit)
            if not rows:
                return result
            fixture = {"id": scratch_key, "tables": {table: rows}}
            search.update(strategy="single_field_variation", rows_generated=len(rows), batches_checked=1)
            first = checker._execute(before_sql, fixture, audit)
            second = checker._execute(after_sql, fixture, audit)
            audit["fixtures_checked"] += 1
            if checker._same_outputs(first, second, ordered):
                search["status"] = "no_witness"
            else:
                search["status"] = "witness"
                result.update(status="result_changing", reason="targeted_finite_counterexample",
                              witness={"fixture_id": "single-field-" + _digest(fixture["tables"])[:16],
                                       "tables": deepcopy(fixture["tables"]), "before": first,
                                       "after": second, "ordered": ordered})
        except Exception as error:
            result["reason"] = "targeted_witness_search_failed"
            search.update(status="failed", error_type=type(error).__name__)
        finally:
            search["extra_query_executions"] = audit["query_executions"] - executions
            connection = checker._connections.pop(scratch_key, None)
            if connection is not None:
                connection.close()
        return result
