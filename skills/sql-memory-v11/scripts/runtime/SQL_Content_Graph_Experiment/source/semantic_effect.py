"""Bounded three-way SQL effect checking with explicit restricted identities.

A differing finite fixture is a witness. Matching fixtures alone are not a
certificate. Equivalence is issued only when guarded normalization makes both
complete queries structurally identical. This is not a general SQL prover or
a sandbox for arbitrary SQL; unsupported/nondeterministic inputs stay unknown.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import date, datetime, time
from decimal import Decimal
import math
import threading

import duckdb
from sqlglot import exp

from legacy_rewrite_memory import DEFAULTS as PARSE_DEFAULTS, _digest, _key, _parse
from typed_rewrite_memory import TypedRewriteMemory, _audit, _term


VERSION = "restricted-sql-effect-1"
DEFAULT_CONFIG = {
    "query_timeout_ms": 1000,
    "max_fixtures": 32,
    "max_fixture_rows": 128,
    "max_output_rows": 2048,
    "max_table_references": 8,
    "max_normalization_passes": 8,
    "memory_limit_mb": 128,
}
ALLOWED_FUNCTIONS = {
    "Case", "If", "Coalesce", "Count", "Sum", "Min", "Max", "Avg",
    "Cast", "TryCast", "Abs", "Lower", "Upper", "Length", "Round", "Nullif",
}
FORBIDDEN_NODES = {
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "Command",
    "Copy", "Attach", "Detach", "Into", "Lock", "Transaction", "Use", "Pragma",
    "Window", "Limit", "Offset", "Fetch", "Sample", "TableSample", "Pivot", "Unpivot",
}


def _encoded(value):
    """Preserve result types in JSON-safe witness values."""
    if value is None or type(value) in {str, bool, int}:
        return value
    if isinstance(value, float):
        if value == 0.0:
            return 0.0
        return value if math.isfinite(value) else {"type": "float", "value": str(value)}
    if isinstance(value, Decimal):
        return {"type": "decimal", "value": str(value)}
    if isinstance(value, (datetime, date, time)):
        return {"type": type(value).__name__, "value": value.isoformat()}
    if isinstance(value, bytes):
        return {"type": "bytes", "hex": value.hex()}
    if isinstance(value, (tuple, list)):
        return [_encoded(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _encoded(item) for key, item in value.items()}
    raise ValueError("Unsupported result value type")


def _literal(node):
    return isinstance(node, (exp.Literal, exp.Boolean, exp.Null)) or (
        isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string)


def _single_case(node):
    if (not isinstance(node, exp.Case) or node.this is not None
            or len(node.args.get("ifs") or []) != 1):
        return None
    branch = node.args["ifs"][0]
    if not isinstance(branch, exp.If) or branch.args.get("false") is not None:
        return None
    return branch.this, branch.args.get("true"), node.args.get("default")


class SemanticChecker:
    """Compare deterministic, bounded queries over declared finite fixtures."""

    def __init__(self, schema, fixtures, config=None):
        self.config = {**DEFAULT_CONFIG, **dict(config or {})}
        if (set(self.config) != set(DEFAULT_CONFIG)
                or any(type(value) is not int or value < 1 for value in self.config.values())):
            raise ValueError("Invalid effect-checker bounds")
        self.binder = TypedRewriteMemory(schema)
        self.schema = deepcopy(self.binder.schema)
        self.fixtures = deepcopy(list(fixtures))
        self._closed = False
        self._connections = {}
        if not self.fixtures or len(self.fixtures) > self.config["max_fixtures"]:
            self.close()
            raise ValueError("A bounded nonempty fixture list is required")
        try:
            ids = set()
            for fixture in self.fixtures:
                if (not isinstance(fixture, dict) or not isinstance(fixture.get("id"), str)
                        or not fixture["id"] or fixture["id"] in ids
                        or not isinstance(fixture.get("tables"), dict)):
                    raise ValueError("Fixtures need unique IDs and table-row mappings")
                ids.add(fixture["id"])
                if not set(fixture["tables"]).issubset(self.schema):
                    raise ValueError("Fixture contains an undeclared relation")
                count = 0
                for table, rows in fixture["tables"].items():
                    if not isinstance(rows, list):
                        raise ValueError("Fixture rows must be a list")
                    count += len(rows)
                    for row in rows:
                        if not isinstance(row, dict) or set(row) != set(self.schema[table]):
                            raise ValueError("Fixture row fields must match the declared schema")
                        _key(row)
                if count > self.config["max_fixture_rows"]:
                    raise ValueError("Fixture row bound exceeded")
        except Exception:
            self.close()
            raise

    def close(self):
        for connection in self._connections.values():
            connection.close()
        self._connections = {}
        self.binder.close()
        self._closed = True

    def _checked_parse(self, sql):
        tree = _parse(sql, PARSE_DEFAULTS)
        cte_names = {node.alias_or_name for node in tree.find_all(exp.CTE)}
        references = 0
        for node in tree.walk():
            name = type(node).__name__
            if name in FORBIDDEN_NODES:
                raise ValueError("Unsupported or nondeterministic query construct: " + name)
            if isinstance(node, exp.With) and node.args.get("recursive"):
                raise ValueError("Recursive queries are unsupported")
            if isinstance(node, exp.Func) and name not in ALLOWED_FUNCTIONS:
                raise ValueError("Unsupported or potentially nondeterministic function: " + name)
            if isinstance(node, exp.Table):
                references += 1
                if node.catalog or node.db or node.name not in set(self.schema) | cte_names:
                    raise ValueError("Only declared local relations and CTEs are supported")
        if references > self.config["max_table_references"]:
            raise ValueError("Table-reference bound exceeded")
        return tree

    def _connection(self, fixture):
        identity = fixture["id"]
        if identity not in self._connections:
            connection = duckdb.connect(config={
                "enable_external_access": False, "threads": 1,
                "memory_limit": str(self.config["memory_limit_mb"]) + "MB",
            })
            quote = lambda name: '"' + name.replace('"', '""') + '"'
            try:
                for table, columns in self.schema.items():
                    names = list(columns)
                    fields = ", ".join(quote(name) + " " + columns[name] for name in names)
                    connection.execute("CREATE TABLE " + quote(table) + " (" + fields + ")")
                    rows = fixture["tables"].get(table, [])
                    if rows:
                        connection.executemany("INSERT INTO " + quote(table) + " VALUES ("
                                               + ", ".join("?" for _ in names) + ")",
                                               [tuple(row[name] for name in names) for row in rows])
                self._connections[identity] = connection
            except Exception:
                connection.close()
                raise
        return self._connections[identity]

    def _execute(self, sql, fixture, audit):
        connection = self._connection(fixture)
        timer = threading.Timer(self.config["query_timeout_ms"] / 1000, connection.interrupt)
        timer.daemon = True
        timer.start()
        audit["query_executions"] += 1
        try:
            cursor = connection.execute(sql)
            columns = [[column[0], str(column[1])] for column in cursor.description]
            rows = cursor.fetchmany(self.config["max_output_rows"] + 1)
            if len(rows) > self.config["max_output_rows"]:
                raise ValueError("Query output row bound exceeded")
            return {"columns": columns, "rows": [_encoded(row) for row in rows]}
        finally:
            timer.cancel()
            timer.join()

    @staticmethod
    def _same_outputs(left, right, ordered):
        if left["columns"] != right["columns"]:
            return False
        left_rows = [_key(row) for row in left["rows"]]
        right_rows = [_key(row) for row in right["rows"]]
        return left_rows == right_rows if ordered else Counter(left_rows) == Counter(right_rows)

    def _normalize(self, tree, audit):
        """Normalize only declared identities, using original-schema type maps."""
        identities = []
        current = tree.copy()
        for _ in range(self.config["max_normalization_passes"]):
            types = self.binder._types(current, audit["binding"])

            def category(node):
                return types.get(_key(_term(node)), set())

            def boolean(node):
                return category(node) == {"boolean"}

            def visit(node):
                # Resolve predicates from the current tree before recursively
                # normalizing them, so annotation keys remain comparable.
                original = node
                copied = node.copy()
                for key, value in list(copied.args.items()):
                    if isinstance(value, exp.Expression):
                        copied.set(key, visit(value))
                    elif isinstance(value, list):
                        copied.set(key, [visit(item) if isinstance(item, exp.Expression) else item for item in value])
                shape = _single_case(original)
                if shape is not None:
                    predicate, truth, default = shape
                    normalized_shape = _single_case(copied)
                    norm_predicate, norm_truth, norm_default = normalized_shape
                    if (isinstance(predicate, exp.Is) and isinstance(predicate.expression, exp.Null)
                            and isinstance(predicate.this, exp.Column) and isinstance(default, exp.Column)
                            and _term(predicate.this) == _term(default) and _literal(truth)):
                        column_type, fallback_type = category(predicate.this), category(truth)
                        if (len(column_type) == 1 and None not in column_type
                                and (isinstance(truth, exp.Null) or fallback_type == column_type)):
                            identities.append("null_case_as_coalesce")
                            return exp.Coalesce(this=norm_default.copy(), expressions=[norm_truth.copy()])
                    if (boolean(predicate) and isinstance(truth, exp.Boolean) and truth.this is True
                            and isinstance(default, exp.Boolean) and default.this is False):
                        identities.append("boolean_case_as_coalesce_false")
                        return exp.Coalesce(this=norm_predicate.copy(), expressions=[exp.Boolean(this=False)])
                if isinstance(original, exp.Count) and not original.args.get("expressions"):
                    shape = _single_case(original.this)
                    if shape is not None:
                        predicate, truth, default = shape
                        if (boolean(predicate) and isinstance(truth, exp.Literal) and not truth.is_string
                                and truth.this == "1" and (default is None or isinstance(default, exp.Null))):
                            normalized_case = _single_case(copied.this)
                            if normalized_case is not None:
                                norm_predicate = normalized_case[0]
                                identities.append("conditional_count_as_filter")
                                return exp.Filter(this=exp.Count(this=exp.Star(), big_int=original.args.get("big_int")),
                                                  expression=exp.Where(this=norm_predicate.copy()))
                if (isinstance(original, exp.Is) and isinstance(original.expression, exp.Boolean)
                        and original.expression.this is True and boolean(original.this)):
                    identities.append("boolean_is_true_as_coalesce_false")
                    return exp.Coalesce(this=copied.this.copy(), expressions=[exp.Boolean(this=False)])
                if isinstance(copied, exp.Case) and isinstance(copied.args.get("default"), exp.Null):
                    identities.append("explicit_else_null")
                    copied.set("default", None)
                return copied

            updated = visit(current)
            if _term(updated) == _term(current):
                return updated, identities
            current = updated
        raise ValueError("Normalization pass bound exceeded")

    def compare(self, before_sql, after_sql, ordered=False):
        audit = {"query_executions": 0, "fixtures_checked": 0, "binding": _audit(), "model_api_calls": 0}
        result = {"status": "unresolved", "certificate": None, "witness": None,
                  "reason": "no_supported_equivalence_certificate", "audit": audit}
        try:
            if self._closed:
                raise ValueError("Semantic checker is closed")
            if type(ordered) is not bool:
                raise ValueError("ordered must be Boolean")
            before, after = self._checked_parse(before_sql), self._checked_parse(after_sql)
            # Binding all inputs also validates empty fixtures and output schema.
            before_columns = self.binder._describe(before_sql, audit["binding"])
            after_columns = self.binder._describe(after_sql, audit["binding"])
            for fixture in self.fixtures:
                left = self._execute(before_sql, fixture, audit)
                right = self._execute(after_sql, fixture, audit)
                audit["fixtures_checked"] += 1
                if not self._same_outputs(left, right, ordered):
                    result.update(status="result_changing", reason="finite_counterexample",
                                  witness={"fixture_id": fixture["id"], "tables": deepcopy(fixture["tables"]),
                                           "before": left, "after": right, "ordered": ordered})
                    return result
            if before_columns != after_columns:
                # Normally the first fixture already reports this mismatch.
                raise ValueError("Output schema mismatch without an executable witness")
            if _term(before) == _term(after):
                identities = ["exact_structural_identity"]
                normalized = before
            else:
                left, left_ids = self._normalize(before, audit)
                right, right_ids = self._normalize(after, audit)
                if _term(left) != _term(right):
                    return result
                normalized, identities = left, sorted(set(left_ids + right_ids))
                if not identities:
                    return result
                # Verify serializer and binder behavior for the normal form.
                normal_sql = normalized.sql(dialect="duckdb")
                normal_tree = self._checked_parse(normal_sql)
                if _term(normal_tree) != _term(normalized):
                    raise ValueError("Normal-form serialization changed structural grouping")
                if self.binder._describe(normal_sql, audit["binding"]) != before_columns:
                    raise ValueError("Supported identity changes output schema")
            result.update(status="equivalent", reason="supported_identity_certificate",
                          certificate={"checker_version": VERSION, "kind": "restricted_identity",
                                       "identities": identities, "schema_fingerprint": _digest(self.schema),
                                       "normal_form_fingerprint": _digest(_term(normalized)),
                                       "preconditions": ["declared deterministic bounded SQL subset", "successful declared-schema binding",
                                                         "same output names and SQL types", "identity-specific Boolean/literal/column guards"],
                                       "fixture_checks_are_not_equivalence_proof": True})
            return result
        except Exception as error:
            result.update(reason="unsupported_or_failed_check", error_type=type(error).__name__, detail=str(error)[:500])
            return result


__all__ = ["SemanticChecker", "VERSION", "DEFAULT_CONFIG"]
