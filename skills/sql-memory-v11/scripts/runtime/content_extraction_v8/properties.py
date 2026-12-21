"""Bounded text contracts for the pinned DuckDB execution engine."""
from sqlglot import exp

from content_extraction_v4.properties import N, VALUE, _fact, _unparen
from content_extraction_v5.properties import COMPARISONS
from content_extraction_v7.properties import Constant, ValueProperties


# Default, two-sided DuckDB 1.4.1 TRIM removes Unicode space separators.
# In particular tabs, line breaks and zero-width spaces remain significant.
TRIM_SPACES = " \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"
TEXT_STEPS = {"strict_text_concatenation", "integral_to_varchar", "default_text_trim"}


def default_trim(node):
    return (type(node) is exp.Trim and node.args.get("position") in (None, "BOTH")
            and node.args.get("expression") is None and node.args.get("collation") is None)


class FinalProperties(ValueProperties):
    def _infer(self, node):
        if type(node) is exp.DPipe:
            left, right = self.fact(node.this), self.fact(node.expression)
            if not left or not right or left.dtype != "VARCHAR" or right.dtype != "VARCHAR":
                return None
            states = {N} if N in left.states or N in right.states else set()
            if VALUE in left.states and VALUE in right.states:
                states.add(VALUE)
            return _fact("VARCHAR", states, "strict_text_concatenation", left, right)
        if type(node) is exp.Trim:
            source = self.fact(node.this)
            if default_trim(node) and source and source.dtype == "VARCHAR":
                return _fact("VARCHAR", source.states, "default_text_trim", source)
            return None
        if type(node) is exp.Cast and node.to.is_type(exp.DataType.Type.TEXT):
            source = self.fact(node.this)
            if source and source.dtype in {"INTEGER", "BIGINT"}:
                return _fact("VARCHAR", source.states, "integral_to_varchar", source)
        return super()._infer(node)

    def _null_origin(self, node):
        node = _unparen(node)
        if default_trim(node) and self.fact(node) is not None:
            return self._null_origin(node.this)
        return super()._null_origin(node)

    def _null_sources(self, node):
        """Return all possible origins of NULL for a strict text expression."""
        node = _unparen(node)
        fact = self.fact(node)
        if fact is None:
            return None
        if N not in fact.states:
            return set()
        if type(node) is exp.DPipe:
            lhs, rhs = self._null_sources(node.this), self._null_sources(node.expression)
            return None if lhs is None or rhs is None else lhs | rhs
        if type(node) in (exp.Cast, exp.Neg, exp.Length, exp.Lower, exp.Upper, exp.Trim):
            return self._null_sources(node.this)
        key = self._null_origin(node)
        return {key} if key is not None else None

    def agreeing_values(self, guard, yes, no):
        if guard.find(exp.DPipe) is None:
            return super().agreeing_values(guard, yes, no)
        guard = _unparen(guard)
        if type(guard) is exp.Not:
            return self.agreeing_values(guard.this, yes, no)
        if not isinstance(guard, COMPARISONS):
            return None
        lhs, rhs = self._null_sources(guard.this), self._null_sources(guard.expression)
        if lhs is None or rhs is None:
            return None
        values = []
        for key in sorted(lhs | rhs):
            local = self.assuming(key, True)
            if local is None:
                return None
            value = local.constant(yes)
            if value is None or value != local.constant(no):
                return None
            values.append({"source": list(key), "type": value.dtype, "value": value.value})
        return values or None

    def _constant(self, node):
        if default_trim(node) and self.fact(node):
            source = self.constant(node.this)
            if source is not None:
                return Constant("VARCHAR", None if source.value is None else source.value.strip(TRIM_SPACES))
        if type(node) is exp.DPipe and self.fact(node):
            lhs, rhs = self.constant(node.this), self.constant(node.expression)
            if lhs is not None and rhs is not None and lhs.value is not None and rhs.value is not None:
                return Constant("VARCHAR", lhs.value + rhs.value)
        if type(node) is exp.Cast and node.to.is_type(exp.DataType.Type.TEXT) and self.fact(node):
            source = self.constant(node.this)
            if source is not None and source.dtype in {"INTEGER", "BIGINT"}:
                return Constant("VARCHAR", None if source.value is None else str(source.value))
        return super()._constant(node)
