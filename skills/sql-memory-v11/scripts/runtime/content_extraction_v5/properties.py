"""Conservative CASE exchange proofs with row-local column null facts."""
from __future__ import annotations

from pathlib import Path
import sys

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
from content_extraction_v4 import properties as prev


VERSION = "restricted-sql-effect-scoped-1"
T, F, N = prev.T, prev.F, prev.N
COMPARISONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)
MAX_LOCAL_FACTS = 4
MAX_LOCAL_CONTEXTS = 32


def _bindings(tree, declarations):
    """Keep provenance for typing and a distinct row-source key for each in-scope alias."""
    outputs, resolved, keys = {}, {}, {}
    for index, scope in enumerate(traverse_scope(tree)):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        if any(j.args.get("using") or j.args.get("method") == "NATURAL" for j in select.args.get("joins", [])):
            continue
        sources = {}
        for alias, (reference, source) in scope.selected_sources.items():
            alias = prev._identifier(alias)
            if isinstance(reference, exp.Table) and reference.alias_column_names:
                # This rename belongs to one consumer, separate from the CTE output list.
                columns = None
            elif isinstance(source, Scope):
                columns = outputs.get(id(source))
            elif isinstance(source, exp.Table) and not source.alias_column_names and not source.db and not source.catalog:
                columns = declarations.get(prev._identifier(source.name))
            else:
                columns = None
            if columns is None or alias is None or alias in sources:
                break
            sources[alias] = columns
        else:
            aliases = {prev._identifier(item.alias) for item in select.expressions if item.alias}
            for col in scope.columns:
                name = prev._identifier(col.name)
                if (name is None or col.db or col.catalog or col.find_ancestor(exp.Select) is not select
                        or (not col.table and name in aliases)):
                    continue
                names = [prev._identifier(col.table)] if col.table else sources
                matches = [(alias, sources[alias][name]) for alias in names if name in sources.get(alias, {})]
                if len(matches) == 1 and matches[0][1] is not None:
                    alias, origin = matches[0]
                    resolved[id(col)] = origin
                    keys[id(col)] = (index, alias, name)
            # A complete, unique positional list names a transparent projection.
            # Unresolved expressions never convey a schema type to their consumer.
            outer = scope.outer_columns
            if outer and len(outer) != len(select.expressions):
                continue
            columns = {}
            for pos, item in enumerate(select.expressions):
                name = prev._identifier(outer[pos] if outer else item.alias_or_name)
                expr = item.this if isinstance(item, exp.Alias) else item
                if not name or name in columns or item.is_star:
                    break
                columns[name] = resolved.get(id(expr)) if isinstance(expr, exp.Column) else None
            else:
                outputs[id(scope)] = columns
    return resolved, keys


class ScopedProperties(prev._Properties):
    """Views share scope bindings and memoize each node under its own assumptions."""

    def __init__(self, tree, declarations):
        self.bindings, self.keys = _bindings(tree, declarations)
        self.memo = {}
        self.assumptions = frozenset()
        self.memos = {self.assumptions: self.memo}

    def assuming(self, key, is_null):
        if (key, is_null) in self.assumptions:
            return self
        if (key, not is_null) in self.assumptions or len(self.assumptions) >= MAX_LOCAL_FACTS:
            return None
        assumptions = self.assumptions | {(key, is_null)}
        if assumptions not in self.memos and len(self.memos) >= MAX_LOCAL_CONTEXTS:
            return None
        view = object.__new__(type(self))
        view.bindings, view.keys, view.memos = self.bindings, self.keys, self.memos
        view.memo, view.assumptions = self.memos.setdefault(assumptions, {}), assumptions
        return view

    def _infer(self, node):
        if isinstance(node, exp.Column) and self.assumptions:
            fact = super()._infer(node)
            if fact is None:
                return None
            key = self.keys.get(id(node))
            if (key, True) in self.assumptions:
                return prev._fact(fact.dtype, {N}, "known_null_in_branch", fact)
            if (key, False) in self.assumptions:
                return prev._fact(fact.dtype, fact.states - {N}, "known_non_null_in_branch", fact)
            return fact
        if isinstance(node, exp.And):
            left, right = self.fact(node.this), self.fact(node.expression)
            if any(x is None or x.dtype not in {"BOOLEAN", "NULL"} for x in (left, right)):
                return None
            states = {F if F in (a, b) else N if N in (a, b) else T for a in left.states for b in right.states}
            return prev._fact("BOOLEAN", states, "three_valued_and", left, right)
        if isinstance(node, COMPARISONS + (exp.NullSafeEQ, exp.NullSafeNEQ)):
            left, right = self.fact(node.this), self.fact(node.expression)
            if left and right and {left.dtype, right.dtype} in ({"INTEGER", "DOUBLE"}, {"INTEGER", "BIGINT"}):
                # Exact widening from int32; external comparison still treats NULL normally.
                states = set(prev.BOOLEAN)
                if isinstance(node, COMPARISONS) and N in left.states | right.states:
                    states.add(N)
                return prev._fact("BOOLEAN", states, "lossless_numeric_comparison", left, right)
        if isinstance(node, exp.Neg):
            child = prev._unparen(node.this)
            fact = self.fact(child)
            if fact and fact.dtype == "DOUBLE":
                return prev._fact("DOUBLE", fact.states, "strict_negation", fact)
            if fact and fact.dtype == "BIGINT" and type(child) is exp.Cast:
                src = self.fact(child.this)
                if src and src.dtype == "INTEGER":
                    # Every int32 value, including its minimum, can be negated after widening.
                    return prev._fact("BIGINT", fact.states, "strict_widened_negation", fact)
        if isinstance(node, exp.Case):
            parts = prev._single_case(node)
            if parts is not None and parts[2] is not None:
                guard, yes, no = parts
                null_test = prev._unparen(guard)
                inverted = isinstance(null_test, exp.Not)
                if inverted:
                    null_test = prev._unparen(null_test.this)
                if isinstance(null_test, exp.Is) and isinstance(null_test.expression, exp.Null):
                    key = self.keys.get(id(prev._unparen(null_test.this)))
                    if key is not None:
                        condition = self.fact(guard)
                        if condition and condition.states <= prev.BOOLEAN:
                            outcomes = []
                            for value, arm, is_null in ((T, yes, not inverted), (F, no, inverted)):
                                if value in condition.states:
                                    local = self.assuming(key, is_null)
                                    if local is None:
                                        break
                                    outcomes.append(local.fact(arm))
                                else:
                                    # Even an unreachable arm participates in the CASE result type.
                                    outcomes.append(self.fact(arm))
                            if len(outcomes) == 2 and all(x and x.dtype in {"BOOLEAN", "NULL"} for x in outcomes):
                                states = set().union(*(x.states for v, x in zip((T, F), outcomes) if v in condition.states))
                                dtype = "BOOLEAN" if any(x.dtype == "BOOLEAN" for x in outcomes) else "NULL"
                                return prev._fact(dtype, states, "branch_local_nullability", condition, *outcomes)
        return super()._infer(node)

    def _null_origin(self, node):
        """For supported strict operations, a NULL output implies a NULL source column."""
        node = prev._unparen(node)
        if isinstance(node, exp.Column):
            return self.keys.get(id(node))
        if type(node) in (exp.Cast, exp.Neg) and self.fact(node) is not None:
            return self._null_origin(node.this)
        return None

    def coincident_nulls(self, guard, yes, no):
        """Prove equal typed NULL arms on every possible source of UNKNOWN."""
        guard = prev._unparen(guard)
        if isinstance(guard, exp.Not):
            return self.coincident_nulls(guard.this, yes, no)
        if isinstance(guard, COMPARISONS):
            operands = (guard.this, guard.expression)
        elif isinstance(guard, exp.Column):
            operands = (guard,)
        else:
            return None
        keys = set()
        for operand in operands:
            fact = self.fact(operand)
            if fact is None:
                return None
            if N in fact.states:
                key = self._null_origin(operand)
                if key is None:
                    return None
                keys.add(key)
        if not keys:
            return None
        for key in keys:
            local = self.assuming(key, True)
            if local is None or any((f := local.fact(arm)) is None or f.states != {N} for arm in (yes, no)):
                return None
        return sorted(keys)


class ScopedChecker(prev.PropertyChecker):
    """Use one fixture pass, retaining v3 identities and extending the v4 scalar proof."""

    def _orient_matched_swaps(self, left, right, binding_audit):
        evidence = prev.CaseSemanticChecker._orient_matched_swaps(self, left, right, binding_audit)
        right_cases = {prev._ast_path(c): c for c in right.find_all(exp.Case)}
        left_props = right_props = None
        pending = []
        for case in left.find_all(exp.Case):
            path = prev._ast_path(case)
            if any(path[:len(ancestor)] == ancestor for ancestor, *_ in pending):
                continue
            peer = right_cases.get(path)
            old, new = prev._single_case(case), prev._single_case(peer)
            if old is None or new is None or old[2] is None or new[2] is None:
                continue
            flipped = prev._flipped_tests(old[0], new[0])
            if not flipped:
                continue
            yes, no = prev._term(old[1]), prev._term(old[2])
            if yes == no or yes != prev._term(new[2]) or no != prev._term(new[1]):
                continue
            if left_props is None:
                left_props = ScopedProperties(left, self._declarations)
                right_props = ScopedProperties(right, self._declarations)
            test, new_test, side = flipped
            guard = left_props.fact(test)
            if guard is None or guard.dtype != "BOOLEAN" or not guard.states or guard != right_props.fact(new_test):
                continue
            arms = [left_props.fact(old[1]), left_props.fact(old[2])]
            if any(x is None or x.dtype not in prev.TYPES.values() for x in arms) or arms[0].dtype != arms[1].dtype:
                continue
            if arms != [right_props.fact(new[2]), right_props.fact(new[1])]:
                continue
            null_keys = None
            if N in guard.states:
                null_keys = left_props.coincident_nulls(test, old[1], old[2])
                if not null_keys or null_keys != right_props.coincident_nulls(new_test, new[1], new[2]):
                    continue
            flip = peer if side == "after" else case
            evidence[side].append({"path": list(path), "case_fingerprint": prev._digest(prev._term(flip)),
                                   "condition": test.sql(dialect="duckdb"), "branch_type": arms[0].dtype,
                                   "truth_set": sorted(guard.states), "property_steps": sorted(guard.steps),
                                   "arm_steps": sorted(arms[0].steps | arms[1].steps),
                                   "null_source_alternatives": [list(k) for k in (null_keys or [])],
                                   "proof": "same_typed_null_on_unknown" if null_keys else "total_guard",
                                   "bound_columns": sorted([list(o) for o in guard.origins | arms[0].origins | arms[1].origins])})
            pending.append((path, case, peer, test, new_test, flip))
        for _, case, peer, test, new_test, flip in pending:
            arm = flip.args["ifs"][0]
            yes, no = arm.args["true"], flip.args["default"]
            arm.set("true", no.copy())
            flip.set("default", yes.copy())
            case.args["ifs"][0].set("this", test.copy())
            peer.args["ifs"][0].set("this", new_test.copy())
        return evidence

    def compare(self, before_sql, after_sql, ordered=False):
        result = super().compare(before_sql, after_sql, ordered)
        cert = result.get("certificate") or {}
        steps = [s for group in cert.get("case_swaps", {}).values() for s in group]
        if any("proof" in step for step in steps):
            cert["checker_version"] = VERSION
            cert["preconditions"] = ["bound deterministic SQL", "complete same-path exchange of two typed arms",
                                     "guard is total or the two arms yield the same typed NULL on all UNKNOWN paths",
                                     "identical normalized trees and unchanged output schema"]
            if any(s.get("proof") == "same_typed_null_on_unknown" for s in steps):
                ids = set(cert["identities"])
                if all(s.get("proof") == "same_typed_null_on_unknown" for s in steps):
                    ids.discard("two_valued_case_branch_swap")
                cert["identities"] = sorted(ids | {"case_branch_swap_equal_on_unknown"})
        return result
