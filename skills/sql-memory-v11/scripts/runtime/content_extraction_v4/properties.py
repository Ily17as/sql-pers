"""Compositional scalar properties for the guarded DuckDB CASE-swap proof."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

_V3 = Path(__file__).resolve().parents[1] / "content_extraction_v3"
if str(_V3) not in sys.path:
    sys.path.insert(0, str(_V3))
from case_swap import CaseSemanticChecker, _arm_type, _ast_path, _unparen
from legacy_rewrite_memory import _digest
from semantic_effect import _single_case
from typed_rewrite_memory import _term


VERSION = "restricted-sql-effect-properties-1"
T, F, N, VALUE = "TRUE", "FALSE", "UNKNOWN", "NON_NULL"
BOOLEAN = frozenset((T, F))
TYPES = {"BOOL": "BOOLEAN", "BOOLEAN": "BOOLEAN", "INTEGER": "INTEGER", "INT": "INTEGER",
         "BIGINT": "BIGINT", "DOUBLE": "DOUBLE", "VARCHAR": "VARCHAR", "TEXT": "VARCHAR"}


@dataclass(frozen=True)
class Fact:
    dtype: str
    states: frozenset
    steps: frozenset
    origins: frozenset


def _fact(dtype, states, step, *inputs):
    return Fact(dtype, frozenset(states), frozenset([step]).union(*(x.steps for x in inputs)),
                frozenset().union(*(x.origins for x in inputs)))


def _identifier(name):
    # DuckDB uses ASCII case-insensitive identifiers, including quoted names.
    return name.lower() if isinstance(name, str) and name.isascii() else None


def _column_bindings(tree, declarations):
    """Resolve unambiguous base columns and unambiguous bare-column projections."""
    outputs, resolved = {}, {}
    for scope in traverse_scope(tree):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        if any(join.args.get("using") or join.args.get("method") == "NATURAL" for join in select.args.get("joins", [])):
            continue
        sources = {}
        for alias, (_, source) in scope.selected_sources.items():
            alias = _identifier(alias)
            if isinstance(source, Scope):
                columns = outputs.get(id(source))
            elif isinstance(source, exp.Table) and not source.alias_column_names and not source.db and not source.catalog:
                columns = declarations.get(_identifier(source.name))
            else:
                columns = None
            if columns is None or alias is None or alias in sources:
                break
            sources[alias] = columns
        else:
            aliases = {_identifier(item.alias) for item in select.expressions if item.alias}
            for col in scope.columns:
                name = _identifier(col.name)
                if (name is None or col.db or col.catalog or col.find_ancestor(exp.Select) is not select
                        or (not col.table and name in aliases)):
                    continue
                available = [sources.get(_identifier(col.table), {})] if col.table else sources.values()
                matches = [table[name] for table in available if name in table]
                if len(matches) == 1 and matches[0] is not None:
                    resolved[id(col)] = matches[0]
            # Only transparent projections have a portable declared type here.
            # A renamed column list, star or duplicate name can shift bindings.
            columns = {}
            for item in select.expressions:
                name = _identifier(item.alias_or_name)
                source = item.this if isinstance(item, exp.Alias) else item
                if not name or name in columns or item.is_star or scope.outer_columns:
                    break
                columns[name] = resolved.get(id(source)) if isinstance(source, exp.Column) else None
            else:
                outputs[id(scope)] = columns
    return resolved


class _Properties:
    """Infer over-approximations of possible values under SQL three-valued logic."""

    def __init__(self, tree, declarations):
        self.bindings = _column_bindings(tree, declarations)
        self.memo = {}

    def fact(self, node):
        node = _unparen(node)
        if id(node) not in self.memo:
            self.memo[id(node)] = self._infer(node)
        return self.memo[id(node)]

    def _infer(self, node):
        if isinstance(node, exp.Column):
            origin = self.bindings.get(id(node))
            if origin is not None:
                dtype = origin[2]
                possibles = BOOLEAN | {N} if dtype == "BOOLEAN" else {N, VALUE}
                return Fact(dtype, frozenset(possibles), frozenset(["declared_column"]), frozenset([origin]))
            return None
        if isinstance(node, exp.Null):
            return _fact("NULL", {N}, "null_literal")
        if isinstance(node, exp.Boolean):
            return _fact("BOOLEAN", {T if node.this else F}, "boolean_literal")
        if isinstance(node, (exp.Literal, exp.Neg)):
            dtype = _arm_type(node)
            return _fact(dtype, {VALUE}, "scalar_literal") if dtype else None
        if type(node) in {exp.Cast, exp.TryCast}:
            src = self.fact(node.this)
            dtype = TYPES.get(node.args["to"].sql(dialect="duckdb"))
            if src is None or dtype is None:
                return None
            if src.dtype == dtype:
                return _fact(dtype, src.states, "explicit_type", src)
            if src.dtype == "NULL":
                return _fact(dtype, {N}, "typed_null", src)
            safe_conversions = {("INTEGER", "BIGINT"), ("INTEGER", "DOUBLE"), ("BOOLEAN", "INTEGER")}
            if type(node) is exp.Cast and (src.dtype, dtype) not in safe_conversions:
                # The absence of conversion errors on a fixture does not make
                # a narrowing or textual cast total on every admitted row.
                return None
            states = set()
            if src.states - {N}:
                states.update(BOOLEAN if dtype == "BOOLEAN" else {VALUE})
            if N in src.states or isinstance(node, exp.TryCast):
                states.add(N)
            return _fact(dtype, states, "explicit_type", src)
        if isinstance(node, exp.Not):
            arg = self.fact(node.this)
            if arg is not None and arg.dtype in {"BOOLEAN", "NULL"}:
                return _fact("BOOLEAN", ({T: F, F: T, N: N}[v] for v in arg.states), "three_valued_not", arg)
            return None
        if isinstance(node, exp.Is):
            arg, rhs = self.fact(node.this), node.expression
            if arg is None:
                return None
            if isinstance(rhs, exp.Null):
                wanted = N
            elif isinstance(rhs, exp.Boolean) and arg.dtype in {"BOOLEAN", "NULL"}:
                wanted = T if rhs.this else F
            else:
                return None
            return _fact("BOOLEAN", (T if v == wanted else F for v in arg.states), "total_is_test", arg)
        if isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ, exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
            left, right = self.fact(node.this), self.fact(node.expression)
            if left is None or right is None or (left.dtype != right.dtype and "NULL" not in {left.dtype, right.dtype}):
                return None
            null_safe = isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ))
            states = set()
            for a in left.states:
                for b in right.states:
                    if N in (a, b):
                        if null_safe:
                            equal = a == b
                            yes = equal if isinstance(node, exp.NullSafeEQ) else not equal
                            states.add(T if yes else F)
                        else:
                            states.add(N)
                    elif left.dtype == right.dtype == "BOOLEAN" and isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ, exp.EQ, exp.NEQ)):
                        equal = a == b
                        yes = equal if isinstance(node, (exp.NullSafeEQ, exp.EQ)) else not equal
                        states.add(T if yes else F)
                    else:
                        states.update(BOOLEAN)
            return _fact("BOOLEAN", states, "null_safe_comparison" if null_safe else "nullable_comparison", left, right)
        if isinstance(node, exp.Coalesce):
            args = [self.fact(x) for x in [node.this, *node.expressions]]
            if any(x is None or x.dtype not in {"BOOLEAN", "NULL"} for x in args):
                return None
            states = set()
            for arg in args:
                states.update(arg.states - {N})
                if N not in arg.states:
                    break
            else:
                states.add(N)
            dtype = "BOOLEAN" if any(x.dtype == "BOOLEAN" for x in args) else "NULL"
            return _fact(dtype, states, "first_non_null", *args)
        if isinstance(node, exp.Nullif):
            left, right = self.fact(node.this), self.fact(node.expression)
            if left is not None and right is not None and right.dtype in {left.dtype, "NULL"}:
                return _fact(left.dtype, left.states | {N}, "nullable_nullif", left, right)
            return None
        if isinstance(node, exp.Case) and node.this is None:
            fallback = self.fact(node.args["default"]) if node.args.get("default") is not None else _fact("NULL", {N}, "implicit_else")
            states, inputs, reachable = set(), [], True
            has_boolean_result = fallback is not None and fallback.dtype == "BOOLEAN"
            for arm in node.args.get("ifs", []):
                condition = self.fact(arm.this)
                value = self.fact(arm.args["true"])
                if any(x is None or x.dtype not in {"NULL", "BOOLEAN"} for x in (value, condition)):
                    return None
                if reachable and T in condition.states:
                    states.update(value.states)
                reachable = reachable and bool(condition.states & {N, F})
                has_boolean_result |= value.dtype == "BOOLEAN"
                inputs.extend([value, condition])
            if fallback is None or fallback.dtype not in {"NULL", "BOOLEAN"}:
                return None
            if reachable:
                states.update(fallback.states)
            inputs.append(fallback)
            return _fact("BOOLEAN" if has_boolean_result else "NULL", states, "searched_case_reachability", *inputs)
        return None


def _flipped_tests(old, new):
    for flipped, plain, side in ((new, old, "after"), (old, new, "before")):
        flipped, plain = _unparen(flipped), _unparen(plain)
        if isinstance(flipped, exp.Not) and set(flipped.args) == {"this"}:
            inner = _unparen(flipped.this)
            if _term(inner) == _term(plain):
                return (plain, inner, side) if side == "after" else (inner, plain, side)
    return None


class PropertyChecker(CaseSemanticChecker):
    def __init__(self, schema, fixtures, config=None):
        super().__init__(schema, fixtures, config)
        # Respect supplied descriptors: the frozen binder can serialize an
        # explicitly collated VARCHAR as plain TEXT. That is insufficient here.
        self._declarations = {}
        for table, columns in schema.items():
            decl = {}
            for column, descriptor in columns.items():
                dtype = TYPES.get(descriptor.strip().upper())
                decl[_identifier(column)] = (table, column, dtype) if dtype is not None else None
            self._declarations[_identifier(table)] = decl

    def _orient_matched_swaps(self, left, right, binding_audit):
        evidence = super()._orient_matched_swaps(left, right, binding_audit)
        right_cases = {_ast_path(n): n for n in right.find_all(exp.Case)}
        left_props = right_props = None
        pending = []
        for case in list(left.find_all(exp.Case)):
            path = _ast_path(case)
            if any(path[:len(ancestor)] == ancestor for ancestor, *_ in pending):
                continue
            peer = right_cases.get(path)
            old = _single_case(case)
            new = _single_case(peer) if peer is not None else None
            if old is None or new is None or old[2] is None or new[2] is None:
                continue
            tests = _flipped_tests(old[0], new[0])
            if tests is None or _term(old[1]) == _term(old[2]):
                continue
            if _term(old[1]) != _term(new[2]) or _term(old[2]) != _term(new[1]):
                continue
            if left_props is None:
                left_props = _Properties(left, self._declarations)
                right_props = _Properties(right, self._declarations)
            left_test, right_test, side = tests
            conditions = [left_props.fact(left_test), right_props.fact(right_test)]
            arms = [left_props.fact(old[1]), left_props.fact(old[2]),
                    right_props.fact(new[2]), right_props.fact(new[1])]
            if any(x is None or x.dtype != "BOOLEAN" or not x.states or not x.states <= BOOLEAN for x in conditions):
                continue
            if any(x is None or x.dtype not in TYPES.values() for x in arms):
                continue
            if len({x.dtype for x in arms}) != 1 or arms[0] != arms[2] or arms[1] != arms[3] or conditions[0] != conditions[1]:
                continue
            flip = peer if side == "after" else case
            evidence[side].append({"path": list(path), "case_fingerprint": _digest(_term(flip)),
                                   "condition": left_test.sql(dialect="duckdb"), "branch_type": arms[0].dtype,
                                   "truth_set": sorted(conditions[0].states),
                                   "property_steps": sorted(conditions[0].steps),
                                   "bound_columns": sorted([list(o) for o in conditions[0].origins | arms[0].origins | arms[1].origins])})
            pending.append((path, case, peer, left_test, right_test, flip))
        # Scope bindings and property memo entries refer to the unmodified
        # trees. Commit only after selecting the disjoint, fully checked pairs.
        for _, case, peer, left_test, right_test, flip in pending:
            arm = flip.args["ifs"][0]
            yes, no = arm.args["true"], flip.args["default"]
            arm.set("true", no.copy())
            flip.set("default", yes.copy())
            case.args["ifs"][0].set("this", left_test.copy())
            peer.args["ifs"][0].set("this", right_test.copy())
        return evidence

    def compare(self, before_sql, after_sql, ordered=False):
        # The inherited method runs fixtures exactly once. Its virtual hook
        # above adds proof work only after a completed, inconclusive comparison.
        result = super().compare(before_sql, after_sql, ordered)
        certificate = result.get("certificate") or {}
        swaps = certificate.get("case_swaps", {})
        if any("truth_set" in step for steps in swaps.values() for step in steps):
            certificate["checker_version"] = VERSION
            certificate["preconditions"] = ["bound deterministic SQL", "one searched WHEN and explicit ELSE",
                                            "opposite guards on the same AST path; UNKNOWN excluded on both sides",
                                            "same exact supported scalar branch type and corresponding bound columns",
                                            "complete exchange of distinct arms and equal normalized full AST",
                                            "unchanged output names and types"]
        return result
