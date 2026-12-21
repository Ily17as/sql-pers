"""Complete CASE exchanges with strict string concatenation and default TRIM."""
from sqlglot import exp

from content_extraction_v4 import properties as base
from content_extraction_v6.pipeline import PathChecker, _complete_exchange
from content_extraction_v7.checker import STEPS as VALUE_STEPS, ValueChecker
from content_extraction_v8.properties import FinalProperties, TEXT_STEPS, default_trim
from semantic_effect import ALLOWED_FUNCTIONS, FORBIDDEN_NODES, PARSE_DEFAULTS, _parse


VERSION = "restricted-sql-effect-final-text-1"
PROOF_STEPS = VALUE_STEPS | TEXT_STEPS


class FinalChecker(ValueChecker):
    def _checked_parse(self, sql):
        if self.trees is not None and isinstance(sql, str) and sql in self.trees:
            return self.trees[sql].copy()
        # The frozen input gate has no extension hook. Apply the same restrictions
        # and permit one additional deterministic function signature on the tree.
        tree = _parse(sql, PARSE_DEFAULTS)
        relations = self.schema.keys() | {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
        references = 0
        for node in tree.walk():
            name = type(node).__name__
            if name in FORBIDDEN_NODES:
                raise ValueError("Unsupported or nondeterministic query construct: " + name)
            if isinstance(node, exp.With) and node.args.get("recursive"):
                raise ValueError("Recursive queries are unsupported")
            if isinstance(node, exp.Func) and type(node) is not exp.And and name not in ALLOWED_FUNCTIONS:
                if not default_trim(node):
                    raise ValueError("Unsupported or potentially nondeterministic function: " + name)
            if isinstance(node, exp.Table):
                references += 1
                if node.catalog or node.db or node.name not in relations:
                    raise ValueError("Only declared local relations and CTEs are supported")
        if references > self.config["max_table_references"]:
            raise ValueError("Table-reference bound exceeded")
        if self.trees is not None and len(self.trees) < 32:
            self.trees[sql] = tree.copy()
        return tree

    def _orient_matched_swaps(self, left, right, binding_audit):
        # FinalProperties extends the v7 value domain. Run its combined pass
        # once, after all pre-v7 proofs have had their usual priority.
        evidence = PathChecker._orient_matched_swaps(self, left, right, binding_audit)
        if left.find(exp.Length, exp.Coalesce, exp.DPipe, exp.Trim, exp.Cast) is None:
            return evidence
        right_cases = {base._ast_path(case): case for case in right.find_all(exp.Case)}
        occupied = [tuple(s["path"]) for side in evidence.values() for s in side]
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
                old_view = FinalProperties(left, self._declarations)
                new_view = FinalProperties(right, self._declarations)
            tests, old, new = match
            proof = _proof(old_view, new_view, tests, old, new)
            if proof is not None:
                test_before, test_after, side = tests
                flipped = peer if side == "after" else case
                proof.update(path=list(path), case_fingerprint=base._digest(base._term(flipped)))
                evidence[side].append(proof)
                occupied.append(path)
                pending.append((case, peer, flipped, test_before, test_after))
        for case, peer, flipped, test_before, test_after in pending:
            arm = flipped.args["ifs"][0]
            yes, no = arm.args["true"], flipped.args["default"]
            arm.set("true", no.copy())
            flipped.set("default", yes.copy())
            case.args["ifs"][0].set("this", test_before.copy())
            peer.args["ifs"][0].set("this", test_after.copy())
        return evidence

    def compare(self, before_sql, after_sql, ordered=False):
        result = super().compare(before_sql, after_sql, ordered)
        cert = result.get("certificate") or {}
        steps = (s for group in cert.get("case_swaps", {}).values() for s in group)
        if any(TEXT_STEPS.intersection(s.get("property_steps", ())) or TEXT_STEPS.intersection(s.get("arm_steps", ()))
               for s in steps):
            cert["checker_version"] = VERSION
        return result


def _proof(old_view, new_view, tests, old, new):
    guard = old_view.fact(tests[0])
    if not guard or guard.dtype != "BOOLEAN" or not guard.states or guard != new_view.fact(tests[1]):
        return None
    yes, no = old_view.fact(old[1]), old_view.fact(old[2])
    if not yes or not no or yes.dtype != no.dtype or yes.dtype not in base.TYPES.values():
        return None
    if (yes, no) != (new_view.fact(new[2]), new_view.fact(new[1])):
        return None
    if not PROOF_STEPS.intersection(guard.steps | yes.steps | no.steps):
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
