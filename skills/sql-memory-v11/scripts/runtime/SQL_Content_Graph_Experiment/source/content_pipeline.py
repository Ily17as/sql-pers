"""Extract SQL edit groups and retain explicit semantic-effect evidence.

No natural-language intent or lifetime is inferred. A verified equivalent
group is a content candidate; permission to learn is supplied separately.
"""
from __future__ import annotations

from copy import deepcopy
from time import perf_counter_ns

from edit_splitter import EditSplitter, apply_edits
from semantic_effect import SemanticChecker

PUBLIC_FIELDS = ("id", "project", "task", "task_specification", "feedback", "before_sql", "after_sql",
                 "ordered", "style_learning_authorized")


def visible_event(record, *, authorize_style=False):
    """Keep public fields only; expected annotations and fixtures are excluded."""
    if type(authorize_style) is not bool:
        raise ValueError("Supplied style permission must be Boolean")
    result = {key: deepcopy(record[key]) for key in PUBLIC_FIELDS if key in record}
    result["style_learning_authorized"] = authorize_style
    result.setdefault("ordered", False)
    return result


def unresolved(reason, **details):
    return {"status": "unresolved", "reason": reason, "certificate": None, "witness": None,
            "audit": {"model_api_calls": 0}, **details}


class ContentPipeline:
    def __init__(self, schema, fixtures):
        self.splitter = EditSplitter(schema)
        self.checker = SemanticChecker(schema, fixtures)
        self._closed = False

    def analyze(self, event):
        if self._closed:
            raise ValueError("Content pipeline is closed")
        for key in ("id", "project", "task", "task_specification", "before_sql", "after_sql"):
            if not isinstance(event.get(key), str) or not event[key].strip():
                raise ValueError("A content event requires nonempty " + key)
        if not isinstance(event.get("feedback", ""), str) or type(event.get("ordered", False)) is not bool:
            raise ValueError("Invalid feedback or observable-order contract")
        if type(event.get("style_learning_authorized", False)) is not bool:
            raise ValueError("Style-learning permission must be an explicit Boolean")
        started = perf_counter_ns()
        comparisons, hits = 0, 0
        cache = {}

        def compare(before, after):
            nonlocal comparisons, hits
            key = (before, after, event.get("ordered", False))
            if key in cache:
                hits += 1
                return deepcopy(cache[key])
            comparisons += 1
            value = self.checker.compare(before, after, ordered=event.get("ordered", False))
            cache[key] = deepcopy(value)
            return value

        try:
            split = self.splitter.split(event["before_sql"], event["after_sql"])
        except Exception as error:
            return {"event_id": event["id"], "status": "rejected", "changes": [], "groups": [],
                    "dependency_edges": [], "whole_effect": unresolved("split_failed", error_type=type(error).__name__, detail=str(error)),
                    "audit": {"wall_ns": perf_counter_ns() - started, "model_api_calls": 0}}
        changes = split["changes"]
        all_ids = [change["id"] for change in changes]
        groups, individual = [], []
        for change in changes:
            try:
                isolated = apply_edits(event["before_sql"], changes, [change["id"]])
                effect = compare(event["before_sql"], isolated)
            except Exception as error:
                isolated = None
                effect = unresolved("invalid_partial_edit", error_type=type(error).__name__)
            individual.append({"edit_id": change["id"], "isolated_after_sql": isolated, "effect": effect})
        for group in split["groups"]:
            try:
                isolated = apply_edits(event["before_sql"], changes, group["edit_ids"])
                complement = apply_edits(event["before_sql"], changes,
                                         [identity for identity in all_ids if identity not in group["edit_ids"]])
                base_effect = compare(event["before_sql"], isolated)
                other_effect = compare(complement, event["after_sql"])
                statuses = (base_effect["status"], other_effect["status"])
                if statuses == ("equivalent", "equivalent"):
                    effect = deepcopy(base_effect)
                    effect["reason"] = "supported_equivalence_in_both_contexts"
                elif "equivalent" in statuses and "result_changing" in statuses:
                    effect = unresolved("context_dependent_or_inconsistent_effect")
                elif "result_changing" in statuses:
                    effect = deepcopy(base_effect if base_effect["status"] == "result_changing" else other_effect)
                    effect["reason"] = "counterexample_in_at_least_one_context"
                else:
                    effect = unresolved("equivalence_not_established_in_both_contexts")
            except Exception as error:
                isolated, complement = None, None
                base_effect = other_effect = unresolved("group_construction_failed", error_type=type(error).__name__, detail=str(error))
                effect = deepcopy(base_effect)
            groups.append({**deepcopy(group), "isolated_before_sql": event["before_sql"],
                           "isolated_after_sql": isolated, "other_edits_before_sql": complement,
                           "base_context_effect": base_effect, "other_context_effect": other_effect,
                           "effect": effect, "candidate": effect["status"] == "equivalent"})
        whole = compare(event["before_sql"], event["after_sql"])
        return {"event_id": event["id"], "status": "analyzed", "changes": deepcopy(changes),
                "groups": groups, "dependency_edges": deepcopy(split["dependency_edges"]),
                "individual_checks": individual, "whole_effect": whole,
                "audit": {"split": deepcopy(split["audit"]), "semantic_comparisons": comparisons,
                          "comparison_cache_hits": hits, "wall_ns": perf_counter_ns() - started,
                          "model_api_calls": 0},
                "scope_note": "Style authorization and lifetime are supplied; content extraction does not infer them."}

    def close(self):
        if not self._closed:
            self.splitter.close()
            self.checker.close()
            self._closed = True
