"""Conservative refinement of mixed edits within one SQL projection."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
from time import perf_counter_ns

BASELINE_SOURCE = Path(__file__).resolve().parents[1] / "SQL_Content_Graph_Experiment" / "source"
if str(BASELINE_SOURCE) not in sys.path:
    sys.path.insert(0, str(BASELINE_SOURCE))

from content_pipeline import ContentPipeline as OriginalContentPipeline, visible_event
from edit_splitter import EditSplitter, apply_edits

if __package__:
    from .comparison_cache import CachedSemanticChecker
else:
    from comparison_cache import CachedSemanticChecker


def _supported(effect, status):
    evidence = "certificate" if status == "equivalent" else "witness"
    return effect["status"] == status and bool(effect.get(evidence))


class ContentPipeline(OriginalContentPipeline):
    def __init__(self, schema, fixtures, *, refine=True, cache_size=128):
        if type(refine) is not bool:
            raise ValueError("refine must be Boolean")
        self.refine = refine
        self.checker = CachedSemanticChecker(schema, fixtures, capacity=cache_size)
        try:
            self.splitter = EditSplitter(schema)
        except Exception:
            self.checker.close()
            raise
        self._closed = False

    def analyze(self, event):
        started = perf_counter_ns()
        analysis = super().analyze(event)
        if not self.refine or analysis["status"] != "analyzed":
            return analysis
        if not _supported(analysis["whole_effect"], "result_changing"):
            return analysis

        individual = {item["edit_id"]: item for item in analysis["individual_checks"]}
        refined = []
        replaced = []
        extra_comparisons = 0

        def compare(before, after):
            nonlocal extra_comparisons
            extra_comparisons += 1
            return self.checker.compare(before, after, ordered=event.get("ordered", False))

        for group in analysis["groups"]:
            children = self._refine_group(event, analysis["changes"], individual, group, compare)
            if children is None:
                refined.append(group)
            else:
                refined.extend(children)
                replaced.append({"parent": group, "children": [child["id"] for child in children]})

        if replaced:
            membership = {edit: group["id"] for group in refined for edit in group["edit_ids"]}
            kept, retired = [], []
            for edge in analysis["dependency_edges"]:
                if (edge["reason"] == "same_output_expression"
                        and membership[edge["source"]] != membership[edge["target"]]):
                    retired.append(edge)
                else:
                    kept.append(edge)
            analysis["groups"] = refined
            analysis["dependency_edges"] = kept
            analysis["audit"]["refinement"] = {"replacements": replaced, "retired_projection_edges": retired}
        if extra_comparisons:
            analysis["audit"]["refinement_comparisons"] = extra_comparisons
            analysis["audit"]["semantic_comparisons"] += extra_comparisons
        analysis["audit"]["wall_ns"] = perf_counter_ns() - started
        return analysis

    def _refine_group(self, event, changes, individual, parent, compare):
        # A binding/budget merge, a pure style group or an ambiguous parent
        # always retains the baseline partition. The original splitter bounds
        # the total event to eight nonoverlapping edits and checks reconstruction.
        ids = parent["edit_ids"]
        if (len(ids) < 2 or parent["reasons"] != ["same_output_expression"]
                or not _supported(parent["base_context_effect"], "result_changing")
                or not _supported(parent["other_context_effect"], "result_changing")):
            return None

        style = [edit for edit in ids if _supported(individual[edit]["effect"], "equivalent")]
        residual = [edit for edit in ids if edit not in style]
        if not style or not residual:
            return None

        all_ids = [change["id"] for change in changes]
        before, after = event["before_sql"], event["after_sql"]

        def verify(part, status):
            # Keep full queries for checking binding/schema and for the downstream
            # learner. The second comparison includes every other event edit.
            if len(part) == 1:
                first = individual[part[0]]
                isolated, base = first["isolated_after_sql"], first["effect"]
            else:
                isolated = apply_edits(before, changes, part)
                base = compare(before, isolated)
            if not _supported(base, status):
                return None
            complement = apply_edits(before, changes, [edit for edit in all_ids if edit not in part])
            other = compare(complement, after)
            if not _supported(other, status):
                return None
            candidate = status == "equivalent"
            reason = "supported_equivalence_in_both_contexts" if candidate else "witness_in_both_contexts"
            return {"id": parent["id"] + "." + "-".join(part), "edit_ids": part,
                    "reasons": ["certified_projection_fragment" if candidate else "witnessed_projection_residual"],
                    "isolated_before_sql": before, "isolated_after_sql": isolated,
                    "other_edits_before_sql": complement, "base_context_effect": base, "other_context_effect": other,
                    "effect": {**deepcopy(base), "reason": reason}, "candidate": candidate}

        try:
            children = []
            for edit in style:
                child = verify([edit], "equivalent")
                if child is None:
                    return None
                children.append(child)
            # Each individual transformation and their union must preserve
            # observable behavior at both ends of the event. Functional or
            # mutually compensating edits in the residual stay together.
            if len(style) > 1 and verify(style, "equivalent") is None:
                return None
            remainder = verify(residual, "result_changing")
        except ValueError:
            # A syntactically invalid partial patch cannot justify a split.
            return None
        if remainder is None:
            return None
        children.append(remainder)
        return sorted(children, key=lambda group: ids.index(group["edit_ids"][0]))
