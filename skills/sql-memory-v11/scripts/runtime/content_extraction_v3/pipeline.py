"""Split independently certified structural units and preserve coupled SQL edits."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
from time import perf_counter_ns

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from content_extraction_v2.pipeline import ContentPipeline as PreviousPipeline, _supported, visible_event
from edit_splitter import apply_edits


def _branches(edit_ids, paths):
    """Bucket disjoint AST paths by their first different child below the shared ancestor."""
    for level in zip(*(paths[edit] for edit in edit_ids)):
        if len(set(level)) > 1:
            groups = {}
            for edit, child in zip(edit_ids, level):
                groups.setdefault(child, []).append(edit)
            return list(groups.values())
    return []


class ContentPipeline(PreviousPipeline):
    def __init__(self, schema, fixtures, *, split_equivalent=True, case_swap=True, cache_size=128):
        if type(split_equivalent) is not bool or type(case_swap) is not bool:
            raise ValueError("Both feature switches must be Boolean")
        super().__init__(schema, fixtures, cache_size=cache_size)
        self.split_equivalent = split_equivalent
        if case_swap:
            # The frozen v2 LRU does not expose a checker factory. Swap only the
            # delegate at construction, before the first cache entry or comparison.
            try:
                from content_extraction_v3.case_swap import CaseSemanticChecker
                checker = CaseSemanticChecker(schema, fixtures)
            except Exception:
                self.close()
                raise
            self.checker._checker.close()
            self.checker._checker = checker

    def analyze(self, event):
        started = perf_counter_ns()
        analysis = super().analyze(event)
        if not self.split_equivalent or analysis["status"] != "analyzed":
            return analysis
        eligible = {"same_output_expression", "witnessed_projection_residual"}
        parents = [g for g in analysis["groups"] if len(g["edit_ids"]) >= 2 and set(g["reasons"]) <= eligible]
        if not parents:
            return analysis

        changes = analysis["changes"]
        paths = {change["id"]: change["path"] for change in changes}
        individual = {item["edit_id"]: item for item in analysis["individual_checks"]}
        before, after = event["before_sql"], event["after_sql"]
        comparisons = 0

        def compare(left, right):
            nonlocal comparisons
            comparisons += 1
            return self.checker.compare(left, right, ordered=event.get("ordered", False))

        def certified_group(ids, status, parent_id):
            if len(ids) == 1:
                item = individual[ids[0]]
                base, isolated = item["effect"], item["isolated_after_sql"]
            else:
                isolated = apply_edits(before, changes, ids)
                base = compare(before, isolated)
            if not _supported(base, status):
                return None
            complement = apply_edits(before, changes, [edit for edit in paths if edit not in ids])
            other = compare(complement, after)
            if not _supported(other, status):
                return None
            candidate = status == "equivalent"
            reason = "supported_equivalence_in_both_contexts" if candidate else "witness_in_both_contexts"
            return {"id": parent_id + "." + "-".join(ids), "edit_ids": ids,
                    "reasons": ["certified_structural_unit" if candidate else "witnessed_projection_residual"],
                    "isolated_before_sql": before, "isolated_after_sql": isolated, "other_edits_before_sql": complement,
                    "base_context_effect": base, "other_context_effect": other,
                    "effect": {**deepcopy(base), "reason": reason}, "candidate": candidate}

        def partition(group, root_id):
            ids = group["edit_ids"]
            branches = _branches(ids, paths)
            if not branches:
                return [group]
            status = group["effect"]["status"]
            if status not in {"equivalent", "result_changing"} or not all(
                _supported(group[key], status) for key in ("base_context_effect", "other_context_effect")
            ):
                return [group]
            children = []
            remainder = []
            for branch in branches:
                child = certified_group(branch, "equivalent", root_id)
                if child:
                    children.append(child)
                elif status == "equivalent":
                    # Preserve a coupled rule if its structural children cannot
                    # each be certified. No candidate is inferred from sampling.
                    return [group]
                else:
                    remainder.extend(branch)
            if status == "result_changing":
                if not children or not remainder:
                    return [group]
                # This also permits isolating a verified multi-site identity
                # next to a functional change. The entire residual stays intact.
                residual_ids = [edit for edit in ids if edit in remainder]
                residual = certified_group(residual_ids, "result_changing", root_id)
                if residual is None:
                    return [group]
                if len(children) > 1 and certified_group(
                    [edit for edit in ids if edit not in remainder], "equivalent", root_id
                ) is None:
                    return [group]
            # Every branch has separate disjoint original AST paths. The original
            # splitter already validated that applying all atoms reconstructs after.
            leaves = [leaf for child in children for leaf in partition(child, root_id)]
            if remainder:
                leaves.append(residual)
            return leaves

        substitutions = {}
        records = []
        for parent in parents:
            try:
                children = partition(parent, parent["id"])
            except ValueError:
                # An invalid partial query must not invalidate the accepted parent.
                continue
            if len(children) > 1:
                ordered = sorted(children, key=lambda g: parent["edit_ids"].index(g["edit_ids"][0]))
                substitutions[parent["id"]] = ordered
                records.append({"parent": parent, "children": [g["id"] for g in ordered]})
        if substitutions:
            groups = [child for parent in analysis["groups"] for child in substitutions.get(parent["id"], [parent])]
            owner = {edit: group["id"] for group in groups for edit in group["edit_ids"]}
            kept, retired = [], []
            for edge in analysis["dependency_edges"]:
                if edge["reason"] == "same_output_expression" and owner[edge["source"]] != owner[edge["target"]]:
                    retired.append(edge)
                else:
                    kept.append(edge)
            analysis["groups"] = groups
            analysis["dependency_edges"] = kept
            analysis["audit"]["structural_partition"] = {"replacements": records, "retired_projection_edges": retired}
        if comparisons:
            analysis["audit"]["partition_comparisons"] = comparisons
            analysis["audit"]["semantic_comparisons"] += comparisons
        analysis["audit"]["wall_ns"] = perf_counter_ns() - started
        return analysis
