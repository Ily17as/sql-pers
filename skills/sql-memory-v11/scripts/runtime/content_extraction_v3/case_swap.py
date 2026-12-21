"""Restricted DuckDB certificate for exchanging the arms of a two-valued CASE."""
from __future__ import annotations

from pathlib import Path
import sys

from sqlglot import exp

_SOURCE = Path(__file__).resolve().parents[1] / "SQL_Content_Graph_Experiment" / "source"
if str(_SOURCE) not in sys.path:
    sys.path.insert(0, str(_SOURCE))
from legacy_rewrite_memory import _digest, _key
from semantic_effect import SemanticChecker, _single_case
from typed_rewrite_memory import _term


VERSION = "restricted-sql-effect-case-swap-1"
IDENTITY = "two_valued_case_branch_swap"


def _unparen(expression):
    while isinstance(expression, exp.Paren) and set(expression.args) == {"this"}:
        expression = expression.this
    return expression


def _arm_type(expression):
    """Prove one concrete arm type without guessing from its surrounding projection."""
    expression = _unparen(expression)
    if isinstance(expression, exp.Boolean):
        return "BOOLEAN"
    if isinstance(expression, exp.Literal) and expression.is_string:
        return "VARCHAR"
    # DuckDB assigns in-range integer literals INTEGER. Exclude wider integers,
    # decimal/exponent spellings and column coercions, even if a fixture agrees.
    negative = isinstance(expression, exp.Neg)
    literal = expression.this if negative else expression
    if isinstance(literal, exp.Literal) and not literal.is_string:
        digits = literal.this
        if digits.isascii() and digits.isdecimal() and len(digits) <= 10:
            value = int(digits) * (-1 if negative else 1)
            # The positive operand of unary minus must itself be an INTEGER.
            if abs(value) <= 2147483647:
                return "INTEGER"
    # Explicit primitive casts allow typed columns as arms even inside a
    # larger arithmetic expression. Matching types exclude order-dependent
    # inference of a common type. Do not admit collations or parameterized types.
    if type(expression) in {exp.Cast, exp.TryCast}:
        source, target = expression.this, expression.args.get("to")
        if isinstance(source, (exp.Column, exp.Literal)) and isinstance(target, exp.DataType):
            name = target.sql(dialect="duckdb")
            return {"BOOLEAN": "BOOLEAN", "INT": "INTEGER", "BIGINT": "BIGINT", "DOUBLE": "DOUBLE"}.get(name)
    return None


def _ast_path(node):
    reversed_path = []
    while node.parent is not None:
        if node.index is not None:
            reversed_path.append(node.index)
        reversed_path.append(node.arg_key)
        node = node.parent
    return tuple(reversed(reversed_path))


def _case_shape(case):
    shape = _single_case(case)
    if shape is None:
        return None
    predicate, yes, no = shape
    if no is None:
        return None
    condition = _unparen(predicate)
    negated = isinstance(condition, exp.Not) and set(condition.args) == {"this"}
    test = _unparen(condition.this) if negated else condition
    if (not isinstance(test, exp.Is) or not isinstance(test.this, exp.Column)
            or not isinstance(test.expression, (exp.Null, exp.Boolean))):
        return None
    arm_type = _arm_type(yes)
    if arm_type is None or arm_type != _arm_type(no):
        return None
    return test, negated, yes, no, arm_type


class CaseSemanticChecker(SemanticChecker):
    """Preserve the frozen verdict when it has a proof, a witness, or an error."""

    def _orient_matched_swaps(self, left, right, binding_audit):
        evidence = {"before": [], "after": []}
        right_cases = {_ast_path(node): node for node in right.find_all(exp.Case)}
        left_types = right_types = None
        for case in list(left.find_all(exp.Case)):
            path = _ast_path(case)
            peer = right_cases.get(path)
            if peer is None:
                continue
            old, new = _case_shape(case), _case_shape(peer)
            if old is None or new is None:
                continue
            test, negated, yes, no, arm_type = old
            new_test, new_negated, new_yes, new_no, _ = new
            if negated == new_negated or _term(test) != _term(new_test):
                continue
            if _term(yes) == _term(no) or _term(yes) != _term(new_no) or _term(no) != _term(new_yes):
                continue
            if isinstance(test.expression, exp.Boolean):
                if left_types is None:
                    left_types = self.binder._types(left, binding_audit)
                    right_types = self.binder._types(right, binding_audit)
                column_key = _key(_term(test.this))
                if left_types.get(column_key) != {"boolean"} or right_types.get(column_key) != {"boolean"}:
                    continue
            # Orient only this witnessed syntactic swap at the same path.
            # A matching negative CASE in an unrelated column provides no proof.
            flipped = case if negated else peer
            evidence["before" if negated else "after"].append(
                {"path": list(path), "case_fingerprint": _digest(_term(flipped)),
                 "condition": "IS " + test.expression.sql(dialect="duckdb"), "branch_type": arm_type})
            change_arm = flipped.args["ifs"][0]
            old_true, old_false = change_arm.args["true"], flipped.args["default"]
            change_arm.set("true", old_false.copy())
            flipped.set("default", old_true.copy())
            case.args["ifs"][0].set("this", test.copy())
            peer.args["ifs"][0].set("this", new_test.copy())
        return evidence

    def compare(self, before_sql, after_sql, ordered=False):
        result = super().compare(before_sql, after_sql, ordered)
        if result["reason"] != "no_supported_equivalence_certificate":
            return result
        audit = result["audit"]
        try:
            left, right = self._checked_parse(before_sql), self._checked_parse(after_sql)
            if not any(node.find(exp.Not) for tree in (left, right) for node in tree.find_all(exp.Case)):
                return result
            swaps = self._orient_matched_swaps(left, right, audit["binding"])
            if not (swaps["before"] or swaps["after"]):
                return result
            identities = {IDENTITY}
            if _term(left) != _term(right):
                # Compose with the frozen identities so unrelated certified
                # siblings can still appear in the same complete correction.
                left, left_ids = self._normalize(left, audit)
                right, right_ids = self._normalize(right, audit)
                identities.update(left_ids + right_ids)
            if _term(left) != _term(right):
                return result
            normal_sql = left.sql(dialect="duckdb")
            if _term(self._checked_parse(normal_sql)) != _term(left):
                raise ValueError("CASE normal form did not survive SQL serialization")
            expected = self.binder._describe(before_sql, audit["binding"])
            if self.binder._describe(normal_sql, audit["binding"]) != expected:
                raise ValueError("CASE normal form changed the output schema")
            result.update(status="equivalent", reason="supported_identity_certificate",
                          certificate={"checker_version": VERSION, "kind": "restricted_identity",
                                       "identities": sorted(identities), "schema_fingerprint": _digest(self.schema),
                                       "normal_form_fingerprint": _digest(_term(left)),
                                       "preconditions": ["bound deterministic SQL", "one searched WHEN and explicit ELSE",
                                                         "IS NULL or typed Boolean IS TRUE/FALSE on a column",
                                                         "same proven scalar type of both arms",
                                                         "complete arm exchange and full normalized AST equality",
                                                         "unchanged output names and types"],
                                       "case_swaps": swaps,
                                       "fixture_checks_are_not_equivalence_proof": True})
        except Exception as error:
            # Match the underlying failure contract; an interrupted proof must
            # not be retained as a completed comparison by the shared LRU.
            result.update(reason="unsupported_or_failed_check", error_type=type(error).__name__, detail=str(error)[:500])
        return result
