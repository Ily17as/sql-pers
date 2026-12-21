"""Small, memoized value proofs for nullable CASE guards in DuckDB."""
from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp

from content_extraction_v4.properties import F, N, T, _fact, _unparen
from content_extraction_v5.properties import COMPARISONS
from content_extraction_v6.properties import PathProperties, TEXT_CONTRACTS


BIGINT_MAX = 2**63 - 1
COALESCE_TYPES = {"VARCHAR", "INTEGER", "BIGINT", "BOOLEAN"}
STRICT_ORIGINS = {*TEXT_CONTRACTS, exp.Length}


@dataclass(frozen=True)
class Constant:
    dtype: str
    value: str | int | bool | None


class ValueProperties(PathProperties):
    """Integer ranges and exact values share the inherited per-assumption memo."""

    def _infer(self, node):
        if type(node) is exp.Length:
            source = self.fact(node.this)
            if set(node.args) == {"this"} and source and source.dtype == "VARCHAR":
                return _fact("BIGINT", source.states, "strict_varchar_length", source)
            return None
        if type(node) is exp.Neg:
            source = self.fact(node.this)
            if source and source.dtype == "BIGINT":
                bounds = self._integer_bounds(node.this)
                if bounds is not None and bounds[0] >= -BIGINT_MAX:
                    return _fact("BIGINT", source.states, "range_checked_bigint_negation", source)
        if type(node) is exp.Coalesce:
            args = [self.fact(x) for x in (node.this, *node.expressions)]
            if any(arg is None for arg in args):
                return None
            types = {arg.dtype for arg in args} - {"NULL"}
            if not types:
                return super()._infer(node)
            if len(types) != 1 or not types <= COALESCE_TYPES:
                return None
            states = set()
            for arg in args:
                states.update(arg.states - {N})
                if N not in arg.states:
                    break
            else:
                states.add(N)
            return _fact(types.pop(), states, "homogeneous_coalesce", *args)
        return super()._infer(node)

    def _integer_bounds(self, node):
        """Bounds on non-NULL results; never assume a free BIGINT excludes its minimum."""
        node = _unparen(node)
        key = ("bounds", id(node))
        if key in self.memo:
            return self.memo[key]
        bounds = None
        fact = self.fact(node)
        if fact and fact.dtype == "BIGINT":
            if type(node) is exp.Length:
                bounds = (0, BIGINT_MAX)
            elif type(node) is exp.Neg:
                inner = self._integer_bounds(node.this)
                if inner is not None:
                    bounds = (-inner[1], -inner[0])
            elif type(node) is exp.Cast and self.fact(node.this).dtype == "BIGINT":
                bounds = self._integer_bounds(node.this)
        self.memo[key] = bounds
        return bounds

    def _null_origin(self, node):
        node = _unparen(node)
        if type(node) in STRICT_ORIGINS and self.fact(node) is not None:
            return self._null_origin(node.this)
        return super()._null_origin(node)

    def constant(self, node):
        """Return a single proven value; Constant(dtype, None) represents a SQL NULL."""
        node = _unparen(node)
        key = ("constant", id(node))
        if key not in self.memo:
            self.memo[key] = self._constant(node)
        return self.memo[key]

    def _constant(self, node):
        fact = self.fact(node)
        if not fact:
            return None
        if fact.states == {N}:
            return Constant(fact.dtype, None)
        if fact.dtype == "BOOLEAN" and fact.states in ({T}, {F}):
            return Constant("BOOLEAN", fact.states == {T})
        if type(node) is exp.Literal:
            if node.is_string and fact.dtype == "VARCHAR":
                return Constant("VARCHAR", node.this)
            if fact.dtype == "INTEGER":
                return Constant("INTEGER", int(node.this))
        if type(node) is exp.Coalesce:
            for arg in (node.this, *node.expressions):
                if self.fact(arg).states == {N}:
                    continue
                # A potentially non-NULL unknown first argument can hide every later literal.
                value = self.constant(arg)
                return value if value is not None and value.dtype == fact.dtype else None
        if type(node) is exp.Cast:
            source = self.constant(node.this)
            if source and (source.dtype == fact.dtype or (source.dtype, fact.dtype) == ("INTEGER", "BIGINT")):
                return Constant(fact.dtype, source.value)
        if type(node) is exp.Neg and fact.dtype in {"INTEGER", "BIGINT"}:
            source = self.constant(node.this)
            if source is not None and source.value is not None:
                return Constant(fact.dtype, -source.value)
        return None

    def agreeing_values(self, guard, yes, no):
        """Partition UNKNOWN by nullable *bound row source*, checking every alternative."""
        guard = _unparen(guard)
        if type(guard) is exp.Not:
            return self.agreeing_values(guard.this, yes, no)
        if isinstance(guard, COMPARISONS):
            operands = (guard.this, guard.expression)
        elif type(guard) is exp.Column:
            operands = (guard,)
        else:
            return None
        keys = set()
        for operand in operands:
            fact = self.fact(operand)
            if fact is None:
                return None
            if N in fact.states:
                source = self._null_origin(operand)
                if source is None:
                    return None
                keys.add(source)
        if not keys:
            return None
        values = []
        for source in sorted(keys):
            local = self.assuming(source, True)
            if local is None:
                return None
            value = local.constant(yes)
            if value is None or value != local.constant(no):
                return None
            values.append({"source": list(source), "type": value.dtype, "value": value.value})
        return values
