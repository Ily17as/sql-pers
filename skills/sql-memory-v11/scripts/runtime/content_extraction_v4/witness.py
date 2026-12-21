"""Look for a reproducible difference on bounded, literal-guided DuckDB inputs."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
import math

from sqlglot import exp


MAX_COLUMNS = 4
MAX_VALUES = 6
MAX_ROWS = 32
MAX_BATCHES = 3
_MISSING = object()
_INT_BITS = {"TINYINT": 8, "SMALLINT": 16, "INT": 32, "INTEGER": 32, "BIGINT": 64}
_COMPARISONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Is, exp.NullSafeEQ, exp.NullSafeNEQ)


def _literal(node, datatype):
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Null):
        return None
    if isinstance(node, exp.Boolean) and datatype == "BOOLEAN":
        return node.this
    negative = isinstance(node, exp.Neg)
    if negative:
        node = node.this
    if not isinstance(node, exp.Literal) or len(node.this) > 128:
        return _MISSING
    if node.is_string:
        return node.this if datatype in {"VARCHAR", "TEXT"} and not negative else _MISSING
    text = ("-" if negative else "") + node.this
    try:
        if datatype in _INT_BITS:
            value = int(text)
            bound = 1 << (_INT_BITS[datatype] - 1)
            return value if -bound <= value < bound else _MISSING
        if datatype in {"DOUBLE", "FLOAT", "REAL"}:
            value = float(text)
            if math.isfinite(value) and (datatype == "DOUBLE" or abs(value) <= 3.4028234e38):
                return value
    except ValueError:
        pass
    return _MISSING


def _domains(trees, columns):
    literals = {}
    boolean_columns = set()
    for tree in trees:
        for node in tree.walk():
            if isinstance(node, exp.Column) and columns.get(node.name) == "BOOLEAN":
                boolean_columns.add(node.name)
            if isinstance(node, _COMPARISONS):
                pairs = ((node.this, node.expression), (node.expression, node.this))
            elif isinstance(node, exp.In):
                pairs = ((node.this, literal) for literal in node.expressions)
            elif isinstance(node, exp.Between):
                pairs = ((node.this, node.args.get(key)) for key in ("low", "high"))
            else:
                continue
            for column, literal in pairs:
                if isinstance(column, exp.Column) and column.name in columns:
                    value = _literal(literal, columns[column.name])
                    if value is not _MISSING:
                        choices = literals.setdefault(column.name, [])
                        if value not in choices:
                            choices.append(value)
    if not literals or len(set(literals) | boolean_columns) > MAX_COLUMNS:
        return {}
    for name in sorted(boolean_columns):
        literals.setdefault(name, [])
    output = {}
    for name, targets in literals.items():
        kind = columns[name]
        if kind == "BOOLEAN":
            values = [None, *targets, True, False]
        else:
            values = [*targets, None]
            for target in targets:
                if target is None:
                    continue
                if kind in _INT_BITS:
                    bound = 1 << (_INT_BITS[kind] - 1)
                    values.extend(v for v in (target - 1, target + 1) if -bound <= v < bound)
                elif kind in {"FLOAT", "REAL", "DOUBLE"}:
                    # Adjacent doubles cover strict vs inclusive comparisons.
                    # A wider step also reaches a distinct FLOAT after binding.
                    neighbors = [math.nextafter(target, -math.inf), math.nextafter(target, math.inf),
                                 target - max(1.0, abs(target) * 1e-6), target + max(1.0, abs(target) * 1e-6)]
                    values.extend(v for v in neighbors if math.isfinite(v) and
                                  (kind == "DOUBLE" or abs(v) <= 3.4028234e38))
        output[name] = list(dict.fromkeys(values))[:MAX_VALUES]
    return output


def _rows(checker, table, domains, limit):
    seeds = [row for fixture in checker.fixtures for row in fixture["tables"].get(table, [])]
    # Prefer populated fixtures, so untouched sibling expressions get useful
    # values even when the edited predicate concerns only one column.
    seeds.sort(key=lambda row: -sum(value is not None for value in row.values()))
    if not seeds:
        seeds = [dict.fromkeys(checker.schema[table])]
    # Include a second seed only if it differs on a column we will not replace.
    first = seeds[0]
    other = next((row for row in seeds[1:]
                  if any(row[key] != first[key] for key in row if key not in domains)), None)
    seeds = [first, other] if other is not None else [first]
    keys = list(domains)
    indices = product(*(range(len(domains[key])) for key in keys))
    # Traverse combinations by distance from the literal/NULL anchor so early
    # axes still vary under the row cap. At most 6**4 index tuples are ranked.
    rows = []
    for combination in sorted(indices, key=sum):
        overrides = {key: domains[key][i] for key, i in zip(keys, combination)}
        for seed in seeds:
            rows.append({**seed, **overrides})
            if len(rows) == limit:
                return rows
    return rows


def find_witness(checker, before_sql, after_sql, ordered, unresolved_result):
    """Return original evidence or an execution witness, including actual extra work.

    The checker is the frozen-effect-compatible *delegate*, before its LRU.
    Each attempted search owns one scoped connection and closes it on every exit.
    Only a differing output on identical materialized input can change the status.
    """
    if (unresolved_result["status"] != "unresolved" or
            unresolved_result["reason"] != "no_supported_equivalence_certificate"):
        return unresolved_result
    result = deepcopy(unresolved_result)
    audit = result["audit"]
    search = {"status": "inapplicable", "rows_generated": 0, "batches_checked": 0,
              "extra_query_executions": 0}
    audit["witness_search"] = search
    if checker._closed or type(ordered) is not bool:
        result["reason"] = "targeted_witness_search_unavailable"
        return result
    try:
        trees = [checker._checked_parse(sql) for sql in (before_sql, after_sql)]
    except ValueError:
        return result
    tables = []
    for tree in trees:
        relations = list(tree.find_all(exp.Table))
        if (not isinstance(tree, exp.Select) or len(relations) != 1
                or len(list(tree.find_all(exp.Select))) != 1
                or tree.args.get("joins") or tree.args.get("with_")):
            return result
        tables.append(relations[0].name)
    if tables[0] != tables[1] or tables[0] not in checker.schema:
        return result
    table = tables[0]
    domains = _domains(trees, checker.schema[table])
    if not domains:
        return result
    max_batches = min(MAX_BATCHES, checker.config["max_fixtures"] - len(checker.fixtures))
    if max_batches <= 0:
        search["status"] = "fixture_budget_exhausted"
        return result
    limit = min(MAX_ROWS, checker.config["max_fixture_rows"], checker.config["max_output_rows"])
    rows = _rows(checker, table, domains, limit)
    search["rows_generated"] = len(rows)
    # A singleton avoids cancellation between rows. The larger batch permits
    # cross-row or aggregate effects. Try a second singleton on no difference.
    batches = [rows[:1]]
    if len(rows) > 1:
        batches.extend((rows, rows[1:2]))
    scratch_key = object()  # cannot collide with any supplied string fixture ID
    scratch = {"id": scratch_key, "tables": {}}
    executions = audit["query_executions"]
    try:
        connection = checker._connection(scratch)
        name = '"' + table.replace('"', '""') + '"'
        columns = list(checker.schema[table])
        insert = "INSERT INTO " + name + " VALUES (" + ", ".join("?" for _ in columns) + ")"
        for batch in batches[:max_batches]:
            connection.execute("DELETE FROM " + name)
            connection.executemany(insert, [tuple(row[k] for k in columns) for row in batch])
            left = checker._execute(before_sql, scratch, audit)
            right = checker._execute(after_sql, scratch, audit)
            audit["fixtures_checked"] += 1
            search["batches_checked"] += 1
            if not checker._same_outputs(left, right, ordered):
                data = {table: batch}
                fingerprint = sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()[:16]
                result.update(status="result_changing", reason="targeted_finite_counterexample", certificate=None,
                              witness={"fixture_id": "targeted-" + fingerprint, "tables": deepcopy(data),
                                       "before": left, "after": right, "ordered": ordered})
                search["status"] = "witness"
                return result
        search["status"] = "no_witness"
    except Exception as error:
        # In particular, a failed cast or timeout is not a witnessed change.
        # Keep transient errors out of the frozen LRU's cacheable outcomes.
        search.update(status="failed", error_type=type(error).__name__)
        result["reason"] = "targeted_witness_search_failed"
    finally:
        search["extra_query_executions"] = audit["query_executions"] - executions
        connection = checker._connections.pop(scratch_key, None)
        if connection is not None:
            connection.close()
    return result
