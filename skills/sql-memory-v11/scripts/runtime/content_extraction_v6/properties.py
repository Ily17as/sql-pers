"""Path-sensitive facts for ordered searched CASE and plain text transforms."""
from pathlib import Path
import sys

from sqlglot import exp

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
from content_extraction_v4.properties import BOOLEAN, F, N, T, _fact, _unparen
from content_extraction_v5.properties import ScopedProperties


# These unary DuckDB functions map plain VARCHAR to VARCHAR. NULL maps to NULL,
# and every non-NULL input string has a non-NULL result. Keep operand provenance.
TEXT_CONTRACTS = {exp.Lower: "strict_lower", exp.Upper: "strict_upper"}


class PathProperties(ScopedProperties):
    def _infer(self, node):
        contract = TEXT_CONTRACTS.get(type(node))
        if contract is not None:
            if set(node.args) != {"this"}:
                return None
            source = self.fact(node.this)
            if source is None or source.dtype != "VARCHAR":
                return None
            return _fact("VARCHAR", source.states, contract, source)
        if isinstance(node, exp.Case) and node.this is None:
            arms = node.args.get("ifs", [])
            if len(arms) > 1:
                tests = [self._column_null_test(arm.this) for arm in arms]
                if any(test is not None for test in tests):
                    return self._ordered_case(arms, tests, node.args.get("default"))
        return super()._infer(node)

    def _column_null_test(self, predicate):
        node = _unparen(predicate)
        negated = isinstance(node, exp.Not)
        if negated:
            node = _unparen(node.this)
        if not isinstance(node, exp.Is) or not isinstance(node.expression, exp.Null):
            return None
        key = self.keys.get(id(_unparen(node.this)))
        return (key, not negated) if key is not None else None

    def _ordered_case(self, arms, tests, default):
        """Keep one fall-through context; each THEN arm is a separate leaf."""
        remaining = self
        inputs, states = [], set()
        has_boolean = False
        for arm, test in zip(arms, tests, strict=True):
            view = remaining if remaining is not None else self
            condition = view.fact(arm.this)
            if condition is None or condition.dtype not in {"BOOLEAN", "NULL"}:
                return None
            matched = remaining is not None and T in condition.states
            falls_through = remaining is not None and bool(condition.states & {F, N})
            chosen = view
            if test is not None and condition.states <= BOOLEAN:
                key, when_null = test
                if matched:
                    # At capacity retain the less specific view; no reachable path is discarded.
                    chosen = view.assuming(key, when_null) or view
                if falls_through:
                    remaining = view.assuming(key, not when_null) or view
            value = chosen.fact(arm.args["true"])
            if value is None or value.dtype not in {"BOOLEAN", "NULL"}:
                return None
            has_boolean |= value.dtype == "BOOLEAN"
            inputs.extend((condition, value))
            if matched:
                states.update(value.states)
            if not falls_through:
                remaining = None

        # Even an unreachable arm matters for the type selected by DuckDB.
        view = remaining if remaining is not None else self
        fallback = view.fact(default) if default is not None else _fact("NULL", {N}, "implicit_else")
        if fallback is None or fallback.dtype not in {"BOOLEAN", "NULL"}:
            return None
        if remaining is not None:
            states.update(fallback.states)
        dtype = "BOOLEAN" if has_boolean or fallback.dtype == "BOOLEAN" else "NULL"
        return _fact(dtype, states, "ordered_case_null_facts", *inputs, fallback)
