"""Complete CASE exchange certificates using constants on the guard's UNKNOWN paths."""
from sqlglot import exp

from content_extraction_v4 import properties as base
from content_extraction_v6.pipeline import PathChecker, _complete_exchange
from content_extraction_v7.properties import ValueProperties


VERSION = "restricted-sql-effect-case-values-1"
STEPS = {"strict_varchar_length", "range_checked_bigint_negation", "homogeneous_coalesce"}


def _value_proof(old_view, new_view, tests, old, new):
    guard = old_view.fact(tests[0])
    if not guard or guard.dtype != "BOOLEAN" or not guard.states or guard != new_view.fact(tests[1]):
        return None
    yes, no = old_view.fact(old[1]), old_view.fact(old[2])
    if not yes or not no or yes.dtype != no.dtype or yes.dtype not in base.TYPES.values():
        return None
    if (yes, no) != (new_view.fact(new[2]), new_view.fact(new[1])):
        return None
    if not STEPS.intersection(guard.steps | yes.steps | no.steps):
        return None
    values = []
    proof = "total_guard"
    if base.N in guard.states:
        values = old_view.agreeing_values(tests[0], old[1], old[2])
        if not values or values != new_view.agreeing_values(tests[1], new[1], new[2]):
            return None
        proof = ("same_typed_null_on_unknown" if all(v["value"] is None for v in values)
                 else "same_typed_constant_on_unknown")
    return {"proof": proof, "condition": tests[0].sql(dialect="duckdb"), "branch_type": yes.dtype,
            "truth_set": sorted(guard.states), "property_steps": sorted(guard.steps),
            "arm_steps": sorted(yes.steps | no.steps),
            "bound_columns": sorted(map(list, guard.origins | yes.origins | no.origins)),
            "null_source_alternatives": [v["source"] for v in values], "unknown_values": values}


class ValueChecker(PathChecker):
    def _orient_matched_swaps(self, left, right, binding_audit):
        evidence = super()._orient_matched_swaps(left, right, binding_audit)
        if left.find(exp.Length, exp.Coalesce) is None:
            return evidence
        occupied = [tuple(s["path"]) for side in evidence.values() for s in side]
        right_cases = {base._ast_path(case): case for case in right.find_all(exp.Case)}
        old_view = new_view = None
        pending = []
        for case in left.find_all(exp.Case):
            path = base._ast_path(case)
            if any(path[:len(used)] == used or used[:len(path)] == path for used in occupied):
                continue
            peer = right_cases.get(path)
            match = _complete_exchange(case, peer)
            if match is None or case.find(exp.Length, exp.Coalesce) is None:
                continue
            if old_view is None:
                old_view = ValueProperties(left, self._declarations)
                new_view = ValueProperties(right, self._declarations)
            tests, old, new = match
            proof = _value_proof(old_view, new_view, tests, old, new)
            if proof is not None:
                left_test, right_test, side = tests
                flipped = peer if side == "after" else case
                proof.update(path=list(path), case_fingerprint=base._digest(base._term(flipped)))
                evidence[side].append(proof)
                occupied.append(path)
                pending.append((case, peer, flipped, left_test, right_test))
        for case, peer, flipped, left_test, right_test in pending:
            arm = flipped.args["ifs"][0]
            yes, no = arm.args["true"], flipped.args["default"]
            arm.set("true", no.copy())
            flipped.set("default", yes.copy())
            case.args["ifs"][0].set("this", left_test.copy())
            peer.args["ifs"][0].set("this", right_test.copy())
        return evidence

    def compare(self, before_sql, after_sql, ordered=False):
        result = super().compare(before_sql, after_sql, ordered)
        cert = result.get("certificate") or {}
        steps = [s for group in cert.get("case_swaps", {}).values() for s in group]
        if any("unknown_values" in step for step in steps):
            cert["checker_version"] = VERSION
            cert["preconditions"] = ["bound deterministic SQL", "complete same-path exchange of two typed arms",
                                     "each nullable guard has equal typed arm values on every UNKNOWN source",
                                     "identical normalized trees and unchanged output schema"]
            nullable = [step for step in steps if step.get("proof") in
                        {"same_typed_null_on_unknown", "same_typed_constant_on_unknown"}]
            ids = set(cert["identities"])
            if nullable:
                ids.add("case_branch_swap_equal_on_unknown")
            if len(nullable) == len(steps):
                ids.discard("two_valued_case_branch_swap")
            cert["identities"] = sorted(ids)
        return result
