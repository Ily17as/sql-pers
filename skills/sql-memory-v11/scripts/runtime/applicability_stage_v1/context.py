"""One deterministic context format shared by indexed, scan and profile arms.

Messages and qualified evidence are never truncated. If any selected avoidance
cannot fit, this conservative formatter withholds all positive choices. This is
an explicit budget policy, not an assertion that all patterns overlap.
"""
from copy import deepcopy
import json


VERSION = "sql-applicability-context-1"
_PREFIX, _SUFFIX = '{"memories":[', ']}'
FIELDS = ("id", "user_id", "scope", "project", "task_id", "lifetime", "action", "joint",
          "status", "reasons", "expires_at", "conditions")
SOURCE_FIELDS = ("event_id", "schema", "before_sql", "after_sql", "messages", "evidence", "pairs")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def public_memory(entry):
    """Keep the shared memory language, not internal matcher or scoring fields."""
    result = {key: deepcopy(entry[key]) for key in FIELDS if key in entry}
    result["sources"] = []
    for source in entry.get("sources", []):
        item = {key: deepcopy(source[key]) for key in SOURCE_FIELDS if key in source}
        if "messages" in item:
            item["messages"] = {key: value for key, value in item["messages"].items()
                                if key in {"task", "feedback"}}
        if "evidence" in item:
            item["evidence"] = [{key: value for key, value in quote.items()
                                 if key in {"source", "quote", "start", "end"}}
                                for quote in item["evidence"]]
        if "pairs" in item:
            item["pairs"] = [{key: value for key, value in pair.items()
                              if key in {"group_id", "edit_id", "before", "after", "selected"}}
                             for pair in item["pairs"]]
        result["sources"].append(item)
    return result


def precedence(entry):
    return (entry.get("action") != "avoid",
            {"task": 0, "project": 1, "user": 2}.get(entry.get("scope"), 3), str(entry["id"]))


def build_context(entries, max_bytes=65536):
    """Serialize complete records with a linear byte budget and stable order."""
    if type(max_bytes) is not int or not len((_PREFIX + _SUFFIX).encode()) <= max_bytes <= 16 * 1024 * 1024:
        raise ValueError("Invalid memory context byte budget")
    ordered = sorted(entries, key=precedence)
    identities = [entry["id"] for entry in ordered]
    if len(identities) != len(set(identities)):
        raise ValueError("Context memory IDs must be unique")
    payloads, selected, omitted, missing_negative = [], [], [], []
    used = len((_PREFIX + _SUFFIX).encode("utf-8"))
    for entry in ordered:
        identity = entry["id"]
        if entry.get("action") != "avoid" and missing_negative:
            omitted.append({"id": identity, "reason": "withheld_without_constraint"})
            continue
        payload = canonical(public_memory(entry))
        size = len(payload.encode("utf-8")) + bool(payloads)
        if used + size > max_bytes:
            omitted.append({"id": identity, "reason": "context_budget"})
            if entry.get("action") == "avoid":
                missing_negative.append(identity)
            continue
        payloads.append(payload)
        selected.append(identity)
        used += size
    context = _PREFIX + ",".join(payloads) + _SUFFIX
    assert len(context.encode("utf-8")) == used
    return {"format_version": VERSION, "selected_ids": selected, "pre_budget_ids": identities,
            "context": context, "context_bytes": used, "omitted": omitted,
            "missing_negative_ids": missing_negative,
            "budget_policy": "whole records; negative first; any omitted negative suppresses all positive records"}
