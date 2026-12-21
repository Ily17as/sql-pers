"""Extend v5's complete CASE exchange proof on ordered paths and strict text calls."""
from pathlib import Path
import sys

from sqlglot import exp

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from content_extraction_v4 import properties as base
from content_extraction_v5.pipeline import ContentPipeline as PreviousPipeline
from content_extraction_v5.pipeline import EvaluationChecker, EventCache, WitnessChecked
from content_extraction_v6.properties import PathProperties


VERSION = "restricted-sql-effect-case-path-text-1"
STEPS = {"ordered_case_null_facts", "strict_lower", "strict_upper"}


def _has_extension(tree):
    return any(type(node) in (exp.Lower, exp.Upper)
               or (isinstance(node, exp.Case) and len(node.args.get("ifs") or ()) > 1)
               for node in tree.walk())


def _complete_exchange(case, peer):
    old, new = base._single_case(case), base._single_case(peer)
    if old is None or new is None or old[2] is None or new[2] is None:
        return None
    tests = base._flipped_tests(old[0], new[0])
    if tests is None:
        return None
    yes, no = base._term(old[1]), base._term(old[2])
    if yes == no or yes != base._term(new[2]) or no != base._term(new[1]):
        return None
    return tests, old, new


def _proof(old_view, new_view, tests, old, new):
    guard = old_view.fact(tests[0])
    if guard is None or guard.dtype != "BOOLEAN" or not guard.states or guard != new_view.fact(tests[1]):
        return None
    yes, no = old_view.fact(old[1]), old_view.fact(old[2])
    if yes is None or no is None or yes.dtype not in base.TYPES.values() or yes.dtype != no.dtype:
        return None
    if (yes, no) != (new_view.fact(new[2]), new_view.fact(new[1])):
        return None
    if not STEPS.intersection(guard.steps | yes.steps | no.steps):
        return None
    null_sources = []
    if base.N in guard.states:
        null_sources = old_view.coincident_nulls(tests[0], old[1], old[2])
        if not null_sources or null_sources != new_view.coincident_nulls(tests[1], new[1], new[2]):
            return None
    return {"proof": "same_typed_null_on_unknown" if null_sources else "total_guard",
            "condition": tests[0].sql(dialect="duckdb"), "branch_type": yes.dtype,
            "truth_set": sorted(guard.states), "property_steps": sorted(guard.steps),
            "arm_steps": sorted(yes.steps | no.steps),
            "bound_columns": sorted(map(list, guard.origins | yes.origins | no.origins)),
            "null_source_alternatives": list(map(list, null_sources))}


class PathChecker(EvaluationChecker):
    def _orient_matched_swaps(self, left, right, binding_audit):
        evidence = super()._orient_matched_swaps(left, right, binding_audit)
        if not _has_extension(left):
            return evidence
        # Disjoint additions can compose with an already proven v5 sibling.
        occupied = [tuple(s["path"]) for side in evidence.values() for s in side]
        right_cases = {base._ast_path(c): c for c in right.find_all(exp.Case)}
        old_view = new_view = None
        pending = []
        for case in left.find_all(exp.Case):
            path = base._ast_path(case)
            if any(path[:len(used)] == used or used[:len(path)] == path for used in occupied):
                continue
            peer = right_cases.get(path)
            match = _complete_exchange(case, peer)
            if match is None:
                continue
            if old_view is None:
                old_view = PathProperties(left, self._declarations)
                new_view = PathProperties(right, self._declarations)
            tests, old, new = match
            proof = _proof(old_view, new_view, tests, old, new)
            if proof is not None:
                left_test, right_test, side = tests
                flipped = peer if side == "after" else case
                proof.update(path=list(path), case_fingerprint=base._digest(base._term(flipped)))
                evidence[side].append(proof)
                occupied.append(path)
                pending.append((case, peer, flipped, left_test, right_test))
        # Bindings and memoized properties refer to the unmodified node identities.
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
        steps = (s for side in cert.get("case_swaps", {}).values() for s in side)
        if any(STEPS.intersection(s.get("property_steps", ())) or STEPS.intersection(s.get("arm_steps", ()))
               for s in steps):
            cert["checker_version"] = VERSION
        return result


class ContentPipeline(PreviousPipeline):
    def __init__(self, schema, fixtures, *, properties=True, witnesses=True, cache_size=128, reuse_within_event=True):
        if type(properties) is not bool:
            raise ValueError("properties must be Boolean")
        fixtures = list(fixtures)
        super().__init__(schema, fixtures, properties=False, witnesses=witnesses, cache_size=cache_size,
                         reuse_within_event=reuse_within_event)
        if properties:
            try:
                checker = PathChecker(schema, fixtures)
            except Exception:
                self.close()
                raise
            self.checker._checker.close()
            self.checker._checker = WitnessChecked(checker) if witnesses else checker
            self.checker = EventCache(self.checker, checker)
            self.reuse_within_event = reuse_within_event and cache_size > 0
