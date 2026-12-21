"""Bounded structural SQL differences and conservative binding dependencies.

Paths use SQLGlot argument names and list indices, not serialized codec keys.
Groups describe syntactic/binding dependencies only. They neither establish
semantic equivalence nor interpret user intent. No model is called.
"""
from __future__ import annotations

from copy import deepcopy
from itertools import combinations
import json

from sqlglot import exp

from legacy_rewrite_memory import DEFAULTS, _parse
from typed_rewrite_memory import TypedRewriteMemory, _audit, _expression, _term

VERSION = "bounded-structural-edit-groups-1"
MAX_ATOMIC_EDITS = 8
MAX_BINDING_CHECKS = 64


def _is_expression(value):
    return isinstance(value, dict) and value.get("t") == "expr"


def _descend(value, part):
    if type(part) is int:
        if not isinstance(value, list) or not 0 <= part < len(value):
            raise ValueError("Invalid edit list index")
        return value[part]
    if not isinstance(part, str) or not _is_expression(value) or part not in value["a"]:
        raise ValueError("Invalid edit argument path")
    return value["a"][part]


def _at(value, path):
    for part in path:
        value = _descend(value, part)
    return value


def _replace(value, path, replacement):
    if not path:
        return deepcopy(replacement)
    parent = _at(value, path[:-1])
    last = path[-1]
    # Validate that the existing destination really exists.
    _descend(parent, last)
    if type(last) is int:
        parent[last] = deepcopy(replacement)
    else:
        parent["a"][last] = deepcopy(replacement)
    return value


def _bounded_parse(sql):
    try:
        tree = _parse(sql, DEFAULTS)
    except Exception as error:
        raise ValueError("Invalid or unsupported SQL: " + str(error)) from error
    if any(node.args.get("recursive") for node in tree.find_all(exp.With)):
        raise ValueError("Recursive WITH is outside the splitter contract")
    return tree


def _display(value):
    try:
        parsed = _expression(value)
        if isinstance(parsed, exp.Expression):
            return parsed.sql(dialect="duckdb")
        if isinstance(parsed, list) and all(isinstance(item, exp.Expression) for item in parsed):
            return ", ".join(item.sql(dialect="duckdb") for item in parsed)
    except Exception:
        pass
    return json.dumps(value, sort_keys=True)


def _diff(before, after, path, changes):
    if before == after:
        return
    if _is_expression(before) and _is_expression(after):
        # A changed operation or argument schema is one atomic replacement.
        compatible = before["n"] == after["n"] and before["a"].keys() == after["a"].keys()
        if compatible:
            # Scalar flags, identifier spellings and literal values belong to
            # their containing expression instead of creating scalar patches.
            scalar_change = any(
                before["a"][key] != after["a"][key]
                and not ((_is_expression(before["a"][key]) and _is_expression(after["a"][key]))
                         or (isinstance(before["a"][key], list) and isinstance(after["a"][key], list)))
                for key in before["a"]
            )
            if not scalar_change:
                for key in sorted(before["a"]):
                    _diff(before["a"][key], after["a"][key], path + [key], changes)
                return
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (left, right) in enumerate(zip(before, after)):
            _diff(left, right, path + [index], changes)
        return
    if len(changes) >= MAX_ATOMIC_EDITS:
        raise ValueError("Structural edit count exceeds the fixed bound")
    changes.append({"id": f"d{len(changes):03d}", "path": list(path),
                    "before": deepcopy(before), "after": deepcopy(after),
                    "before_fragment": _display(before), "after_fragment": _display(after)})


def _validate_changes(tree, changes):
    if not isinstance(changes, list) or len(changes) > MAX_ATOMIC_EDITS:
        raise ValueError("Invalid or oversized edit collection")
    ids, paths = set(), []
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("id"), str) or not change["id"]:
            raise ValueError("Each change requires an explicit ID")
        if change["id"] in ids:
            raise ValueError("Duplicate edit ID")
        ids.add(change["id"])
        path = change.get("path")
        if not isinstance(path, list) or any(type(part) not in {str, int} for part in path):
            raise ValueError("Invalid edit path")
        if _at(tree, path) != change.get("before"):
            raise ValueError("Edit does not match the supplied source SQL")
        if "after" not in change:
            raise ValueError("Edit lacks a target fragment")
        for previous in paths:
            if path[:len(previous)] == previous or previous[:len(path)] == path:
                raise ValueError("Overlapping edits are not independent patches")
        paths.append(path)
    return ids


def apply_edits(before_sql, changes, edit_ids):
    """Apply a chosen non-overlapping subset without executing the SQL.

All source paths are validated against the original tree, even when only a
subset is selected. Unsupported/malformed transformations raise ValueError.
Binding is intentionally handled by the splitter/checker, not this function.
"""
    tree = _term(_bounded_parse(before_sql))
    known = _validate_changes(tree, changes)
    requested = list(edit_ids)
    if not all(isinstance(item, str) for item in requested) or len(set(requested)) != len(requested):
        raise ValueError("Requested edit IDs must be unique strings")
    if not set(requested).issubset(known):
        raise ValueError("Unknown requested edit ID")
    selected = set(requested)
    for change in changes:
        if change["id"] in selected:
            tree = _replace(tree, change["path"], change["after"])
    try:
        expression = _expression(tree)
        if not isinstance(expression, exp.Query):
            raise ValueError("An edit must retain one query")
        result = expression.sql(dialect="duckdb")
        reparsed = _bounded_parse(result)
    except Exception as error:
        raise ValueError("Edited tree cannot be serialized as supported SQL") from error
    if _term(reparsed) != tree:
        raise ValueError("SQL serialization changed the edited tree")
    return result


def _projection_bucket(tree, path):
    """Return the first SELECT output expression containing a changed path."""
    value, traversed = tree, []
    for offset, part in enumerate(path):
        if (_is_expression(value) and value["n"] == "Select" and part == "expressions"
                and offset + 1 < len(path) and type(path[offset + 1]) is int):
            return tuple(traversed + [part, path[offset + 1]])
        value = _descend(value, part)
        traversed.append(part)
    return None


class EditSplitter:
    """Extract structural edits and bind-valid groups on an empty schema DB.

Grouping within one output expression is deliberately conservative. Binding
repair searches are bounded and may merge all remaining edits when needed.
Cross-fragment semantic interactions remain the checker's responsibility.
"""

    def __init__(self, schema):
        self.binder = TypedRewriteMemory(schema)
        self.closed = False

    def close(self):
        self.binder.close()
        self.closed = True

    def split(self, before_sql, after_sql):
        if self.closed:
            raise ValueError("Splitter is closed")
        before_tree, after_tree = _bounded_parse(before_sql), _bounded_parse(after_sql)
        before, after = _term(before_tree), _term(after_tree)
        changes = []
        _diff(before, after, [], changes)
        ids = [change["id"] for change in changes]
        if _term(_bounded_parse(apply_edits(before_sql, changes, ids))) != after:
            raise ValueError("The complete patch does not reconstruct the target query")
        audit = {"version": VERSION, "atomic_edits": len(changes), "binding_checks": 0,
                 "binding_failures": 0, "subset_cache_hits": 0,
                 "max_atomic_edits": MAX_ATOMIC_EDITS, "max_binding_checks": MAX_BINDING_CHECKS,
                 "conservative_bound_fallback": False, "model_api_calls": 0}
        binding_audit = _audit()
        cache = {}

        def bind_subset(selected):
            key = tuple(sorted(selected))
            if key in cache:
                audit["subset_cache_hits"] += 1
                return cache[key]
            if audit["binding_checks"] >= MAX_BINDING_CHECKS:
                raise OverflowError("Binding subset limit reached")
            audit["binding_checks"] += 1
            try:
                sql = apply_edits(before_sql, changes, key)
                self.binder._describe(sql, binding_audit)
                cache[key] = {"valid": True}
            except Exception as error:
                audit["binding_failures"] += 1
                cache[key] = {"valid": False, "error_type": type(error).__name__, "detail": str(error)}
            return cache[key]

        if not bind_subset([])["valid"] or not bind_subset(ids)["valid"]:
            raise ValueError("Both original and corrected queries must bind against the public schema")
        if not changes:
            audit["binder"] = binding_audit
            return {"changes": [], "groups": [], "dependency_edges": [], "audit": audit}
        parents = {identity: identity for identity in ids}
        edges = []

        def find(identity):
            while parents[identity] != identity:
                parents[identity] = parents[parents[identity]]
                identity = parents[identity]
            return identity

        def link(left, right, reason):
            a, b = find(left), find(right)
            if a != b:
                parents[max(a, b)] = min(a, b)
            edge = {"source": min(left, right), "target": max(left, right), "reason": reason}
            if left != right and edge not in edges:
                edges.append(edge)

        buckets = {}
        for change in changes:
            bucket = _projection_bucket(before, change["path"])
            if bucket is not None:
                buckets.setdefault(bucket, []).append(change["id"])
        for identities in buckets.values():
            for identity in identities[1:]:
                link(identities[0], identity, "same_output_expression")

        def components():
            found = {}
            for identity in ids:
                found.setdefault(find(identity), []).append(identity)
            return sorted(found.values(), key=lambda group: group[0])

        universe = set(ids)

        def valid_in_both_contexts(selected):
            return (bind_subset(selected)["valid"]
                    and bind_subset(universe - set(selected))["valid"])

        while True:
            groups = components()
            merged = False
            try:
                for group in groups:
                    if valid_in_both_contexts(group):
                        continue
                    others = [other for other in groups if other != group]
                    repair = None
                    for count in range(1, len(others) + 1):
                        for addition in combinations(others, count):
                            proposed = group + [identity for part in addition for identity in part]
                            if valid_in_both_contexts(proposed):
                                repair = proposed
                                break
                        if repair is not None:
                            break
                    if repair is None:
                        raise ValueError("No bind-valid dependency grouping found")
                    for identity in repair[1:]:
                        link(repair[0], identity, "binding_dependency")
                    merged = True
                    break
            except OverflowError:
                audit["conservative_bound_fallback"] = True
                # The complete patch and its empty complement were validated
                # before searching; preserving them is safe for binding.
                for identity in ids[1:]:
                    link(ids[0], identity, "binding_search_bound")
                break
            if not merged:
                break
        result_groups = []
        for index, group in enumerate(components()):
            related = [edge for edge in edges if edge["source"] in group and edge["target"] in group]
            result_groups.append({"id": f"g{index:03d}", "edit_ids": list(group),
                                  "reasons": sorted({edge["reason"] for edge in related}) or ["independent_structural_edit"]})
        audit["binder"] = binding_audit
        audit["groups"] = len(result_groups)
        audit["partial_binding_results"] = [{"edit_ids": list(key), **value} for key, value in sorted(cache.items())]
        return {"changes": changes, "groups": result_groups,
                "dependency_edges": sorted(edges, key=lambda edge: (edge["source"], edge["target"], edge["reason"])),
                "audit": audit}
