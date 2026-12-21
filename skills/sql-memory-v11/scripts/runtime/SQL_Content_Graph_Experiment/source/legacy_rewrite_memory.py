"""Learn bounded, parameter-preserving SQL tree rewrites from admitted examples.

This is a small anti-unification prototype inspired by REFAZER/Getafix, not a
reproduction of either system. Reusable-style admission, project and expiry are
explicit public inputs. No natural-language interpretation or LLM call occurs.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math

import sqlglot
from sqlglot import exp

VERSION = "paired-sql-tree-anti-unification-1"
DEFAULTS = {"min_support": 2, "max_demos": 128, "max_rules": 24,
            "max_sql_chars": 16000, "max_nodes": 2048, "max_rounds": 8,
            "max_edits": 32}


def _key(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_key(value).encode()).hexdigest()


def _term(value):
    if isinstance(value, exp.Expression):
        return {"t": "expr", "n": type(value).__name__,
                "a": {key: _term(item) for key, item in sorted(value.args.items())
                      if item is not None and item != []}}
    if isinstance(value, list):
        return [_term(item) for item in value]
    if value is None or type(value) in {bool, str, int, float}:
        return value
    raise TypeError("Unsupported SQL AST argument type")


def _expression(value):
    if isinstance(value, dict):
        if value.get("t") != "expr":
            raise ValueError("Unbound hole or invalid executable tree")
        node = getattr(exp, value["n"], None)
        if not isinstance(node, type) or not issubclass(node, exp.Expression):
            raise ValueError("Unknown SQL expression type")
        return node(**{key: _expression(item) for key, item in value["a"].items()})
    if isinstance(value, list):
        return [_expression(item) for item in value]
    return value


def _size(value):
    if isinstance(value, dict):
        return 1 + sum(_size(x) for x in value.get("a", {}).values())
    if isinstance(value, list):
        return sum(_size(x) for x in value)
    return 1


def _parse(sql, config):
    if not isinstance(sql, str) or not sql.strip() or len(sql) > config["max_sql_chars"]:
        raise ValueError("SQL must be nonempty and within the fixed text bound")
    trees = sqlglot.parse(sql, read="duckdb")
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        raise ValueError("A single read-only query is required")
    tree = trees[0]
    if sum(1 for _ in tree.walk()) > config["max_nodes"]:
        raise ValueError("SQL exceeds the fixed AST bound")
    # Table functions can access external resources; this bounded experiment
    # accepts named relations only. Parsing never executes the query.
    if any(not isinstance(table.this, exp.Identifier) for table in tree.find_all(exp.Table)):
        raise ValueError("External or functional table sources are unsupported")
    return tree


def canonical_sql(sql):
    return _parse(sql, DEFAULTS).sql(dialect="duckdb")


def _focus(before, after):
    """Find the lowest expression enclosing all changes in one demonstration."""
    if (isinstance(before, dict) and isinstance(after, dict)
            and before.get("t") == after.get("t") == "expr"
            and before["n"] == after["n"] and before["a"].keys() == after["a"].keys()):
        changed = [key for key in before["a"] if before["a"][key] != after["a"][key]]
        if len(changed) == 1:
            left, right = before["a"][changed[0]], after["a"][changed[0]]
            if isinstance(left, dict) and isinstance(right, dict):
                return _focus(left, right)
            if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
                indices = [i for i, pair in enumerate(zip(left, right)) if pair[0] != pair[1]]
                if len(indices) == 1 and isinstance(left[indices[0]], dict) and isinstance(right[indices[0]], dict):
                    return _focus(left[indices[0]], right[indices[0]])
    return before, after


def _kind(value):
    if isinstance(value, dict):
        return "expr"
    if isinstance(value, list):
        return "list"
    return type(value).__name__


def _holes(value):
    if isinstance(value, dict):
        if value.get("t") == "hole":
            return {value["id"]}
        return set().union(*(_holes(x) for x in value.get("a", {}).values()))
    if isinstance(value, list):
        return set().union(*(_holes(x) for x in value))
    return set()


def _anti_many(values, substitutions):
    """Least-general structural pattern; identical differences reuse a hole."""
    if all(value == values[0] for value in values):
        return deepcopy(values[0])
    if (all(isinstance(value, dict) and value.get("t") == "expr" for value in values)
            and len({value["n"] for value in values}) == 1
            and all(value["a"].keys() == values[0]["a"].keys() for value in values)):
        return {"t": "expr", "n": values[0]["n"],
                "a": {key: _anti_many([value["a"][key] for value in values], substitutions)
                      for key in values[0]["a"]}}
    if all(isinstance(value, list) for value in values) and len({len(v) for v in values}) == 1:
        return [_anti_many([value[i] for value in values], substitutions) for i in range(len(values[0]))]
    kinds = {_kind(value) for value in values}
    if len(kinds) != 1:
        raise ValueError("Incompatible AST argument types")
    signature = _key(values)
    if signature not in substitutions:
        substitutions[signature] = len(substitutions)
    return {"t": "hole", "id": substitutions[signature], "kind": next(iter(kinds))}


def _generalize(examples):
    substitutions = {}
    before = _anti_many([item["before"] for item in examples], substitutions)
    after = _anti_many([item["after"] for item in examples], substitutions)
    if before.get("t") != "expr" or after.get("t") != "expr":
        raise ValueError("Unconstrained root rewrite is unsupported")
    if _holes(after) - _holes(before):
        raise ValueError("A target hole is not bound by the source pattern")
    # This initial DSL deliberately supports parameter-preserving rewrites only.
    # It cannot infer arbitrary deletion of a varying user expression.
    if _holes(before) - _holes(after):
        raise ValueError("A varying source parameter is discarded")
    if before == after:
        raise ValueError("Identity rewrite is not useful")
    return before, after


def _specificity(pattern):
    if isinstance(pattern, dict):
        if pattern.get("t") == "hole":
            return 0
        return 1 + sum(_specificity(value) for value in pattern.get("a", {}).values())
    if isinstance(pattern, list):
        return sum(_specificity(value) for value in pattern)
    return 1


def _match(pattern, value, bindings):
    if isinstance(pattern, dict) and pattern.get("t") == "hole":
        if _kind(value) != pattern["kind"]:
            return False
        identity = str(pattern["id"])
        if identity in bindings:
            return bindings[identity] == value
        bindings[identity] = deepcopy(value)
        return True
    if isinstance(pattern, dict):
        return (isinstance(value, dict) and pattern.get("n") == value.get("n")
                and pattern.get("a", {}).keys() == value.get("a", {}).keys()
                and all(_match(item, value["a"][key], bindings) for key, item in pattern["a"].items()))
    if isinstance(pattern, list):
        return (isinstance(value, list) and len(pattern) == len(value)
                and all(_match(left, right, bindings) for left, right in zip(pattern, value)))
    return type(pattern) is type(value) and pattern == value


def _substitute(pattern, bindings):
    if isinstance(pattern, dict):
        if pattern.get("t") == "hole":
            return deepcopy(bindings[str(pattern["id"])])
        return {"t": "expr", "n": pattern["n"],
                "a": {key: _substitute(value, bindings) for key, value in pattern["a"].items()}}
    if isinstance(pattern, list):
        return [_substitute(value, bindings) for value in pattern]
    return pattern


def _expiry(value):
    if value is not None and (type(value) not in {int, float} or not math.isfinite(value)):
        raise ValueError("expires_at must be finite or null")
    return value


def _unstable(value):
    if isinstance(value, dict):
        if value.get("n") in {"Rand", "Uuid", "CurrentTimestamp", "CurrentDate", "CurrentTime"}:
            return True
        if value.get("n") == "Anonymous":
            return True
        return any(_unstable(item) for item in value.get("a", {}).values())
    return isinstance(value, list) and any(_unstable(item) for item in value)


class RewriteMemory:
    """Small executable memory with explicit admission, scope and expiry."""
    def __init__(self, config=None, *, generalize=True):
        self.config = {**DEFAULTS, **dict(config or {})}
        if set(self.config) != set(DEFAULTS) or any(type(v) is not int or v < 1 for v in self.config.values()):
            raise ValueError("Invalid fixed rewrite-memory configuration")
        if self.config["min_support"] < 2:
            raise ValueError("At least two distinct examples are required")
        if type(generalize) is not bool:
            raise ValueError("generalize must be Boolean")
        self.generalize = generalize
        self.rules = []
        self.fit_audit = {}

    def fit(self, demos):
        demos = list(demos)
        if len(demos) > self.config["max_demos"]:
            raise ValueError("Too many demonstrations for the bounded learner")
        groups, excluded = {}, []
        for index, demo in enumerate(demos):
            if demo.get("confirmed_style") is not True:
                excluded.append({"index": index, "reason": "not_admitted_reusable_style"})
                continue
            project = demo.get("project")
            if not isinstance(project, str) or not project or project == "*":
                raise ValueError("An admitted demonstration needs a concrete project")
            expiry = _expiry(demo.get("expires_at"))
            before = _term(_parse(demo["before_sql"], self.config))
            after = _term(_parse(demo["after_sql"], self.config))
            if before == after:
                excluded.append({"index": index, "reason": "no_structural_change"})
                continue
            before, after = _focus(before, after)
            pair = {"before": before, "after": after, "indices": [index]}
            group = groups.setdefault((project, expiry), {})
            signature = _key([before, after])
            if signature in group:
                group[signature]["indices"].append(index)
            else:
                group[signature] = pair
        rules, attempted_merges = [], 0
        for (project, expiry), examples in sorted(groups.items(), key=lambda x: _key(x[0])):
            clusters = [[value] for _, value in sorted(examples.items())]
            while self.generalize:
                options = []
                for i, left in enumerate(clusters):
                    for j in range(i + 1, len(clusters)):
                        attempted_merges += 1
                        try:
                            patterns = _generalize(left + clusters[j])
                        except ValueError:
                            continue
                        score = _specificity(patterns[0]) + _specificity(patterns[1])
                        options.append((-score, _key(patterns), i, j))
                if not options:
                    break
                _, _, i, j = min(options)
                clusters[i] += clusters[j]
                del clusters[j]
            for cluster in clusters:
                if self.generalize and len(cluster) < self.config["min_support"]:
                    excluded.append({"indices": [i for e in cluster for i in e["indices"]],
                                     "reason": "insufficient_distinct_demonstrations"})
                    continue
                before, after = (_generalize(cluster) if self.generalize else
                                 (deepcopy(cluster[0]["before"]), deepcopy(cluster[0]["after"])))
                rule = {"before": before, "after": after, "project": project,
                        "expires_at": expiry, "support": len(cluster),
                        "demonstration_indices": sorted(i for e in cluster for i in e["indices"]),
                        "specificity": _specificity(before)}
                rule["id"] = "rewrite:" + _digest(rule)[:16]
                rules.append(rule)
        if len(rules) > self.config["max_rules"]:
            raise ValueError("Rule capacity exceeded; no truncation is performed")
        self.rules = sorted(rules, key=lambda item: item["id"])
        self.fit_audit = {"demonstrations": len(demos), "learned_rules": len(rules),
                          "attempted_merges": attempted_merges, "excluded": excluded,
                          "generalization": self.generalize,
                          "admission_contract": "confirmed_style/project/expires_at are supplied public metadata",
                          "profile_llm_calls": 0}
        return self

    def apply(self, sql, project, time):
        result = {"sql": sql, "changed": False, "matched_rules": [], "applied": [],
                  "abstained": [], "status": "unchanged", "profile_llm_calls": 0}
        try:
            if not isinstance(project, str) or not project or type(time) not in {int, float} or not math.isfinite(time):
                raise ValueError("A concrete project and finite event time are required")
            tree = _term(_parse(sql, self.config))
            eligible = []
            for rule in self.rules:
                if rule["project"] != project:
                    continue
                if rule["expires_at"] is not None and time >= rule["expires_at"]:
                    result["abstained"].append({"rule_id": rule["id"], "reason": "expired"})
                else:
                    eligible.append(rule)
            seen = {_digest(tree)}
            operations = []
            def visit(value, path):
                if isinstance(value, dict):
                    matches = []
                    for rule in eligible:
                        bindings = {}
                        if _match(rule["before"], value, bindings):
                            result["matched_rules"].append(rule["id"])
                            if _unstable(value):
                                result["abstained"].append({"rule_id": rule["id"], "reason": "unstable_expression", "path": path})
                                continue
                            target = _substitute(rule["after"], bindings)
                            if target != value:
                                matches.append((rule, target, bindings))
                    if matches:
                        best = max(rule["specificity"] for rule, _, _ in matches)
                        matches = [(rule, target, bound) for rule, target, bound in matches if rule["specificity"] == best]
                        if len({_key(target) for _, target, _ in matches}) > 1:
                            raise ValueError("Conflicting equally specific rewrites")
                        rule, target, bindings = min(matches, key=lambda pair: pair[0]["id"])
                        operations.append({"rule_id": rule["id"], "path": path,
                                           "round": round_index, "bound_parameters": len(bindings)})
                        if len(operations) > self.config["max_edits"]:
                            raise ValueError("Rewrite edit bound exceeded")
                        return target
                    return {"t": "expr", "n": value["n"],
                            "a": {key: visit(item, path + [key]) for key, item in value["a"].items()}}
                if isinstance(value, list):
                    return [visit(item, path + [index]) for index, item in enumerate(value)]
                return value
            for round_index in range(self.config["max_rounds"]):
                candidate = visit(tree, [])
                if candidate == tree:
                    break
                identity = _digest(candidate)
                if identity in seen:
                    raise ValueError("Cyclic rewrite sequence")
                seen.add(identity)
                tree = candidate
            else:
                raise ValueError("Rewrite round bound exceeded")
            if operations:
                output = _expression(tree).sql(dialect="duckdb")
                _parse(output, self.config)
                result.update(sql=output, changed=True, applied=operations, status="rewritten")
        except Exception as error:
            result.update(sql=sql, changed=False, applied=[], status="abstained")
            result["abstained"].append({"reason": str(error), "type": type(error).__name__})
        result["matched_rules"] = sorted(set(result["matched_rules"]))
        return result

    def to_dict(self):
        return {"version": VERSION, "config": dict(self.config),
                "generalize": self.generalize,
                "rules": deepcopy(self.rules), "fit_audit": deepcopy(self.fit_audit)}

    @classmethod
    def from_dict(cls, payload):
        if payload.get("version") != VERSION:
            raise ValueError("Unsupported rewrite-memory version")
        model = cls(payload["config"], generalize=payload.get("generalize", True))
        rules = deepcopy(payload["rules"])
        if len(rules) > model.config["max_rules"]:
            raise ValueError("Serialized rule capacity exceeded")
        for rule in rules:
            if not isinstance(rule["project"], str) or not rule["project"]:
                raise ValueError("Invalid rule project")
            _expiry(rule["expires_at"])
            if _holes(rule["before"]) != _holes(rule["after"]):
                raise ValueError("Serialized rewrite has unbound or discarded parameters")
            if rule["before"].get("t") != "expr" or rule["after"].get("t") != "expr":
                raise ValueError("Invalid rewrite root")
        model.rules, model.fit_audit = rules, deepcopy(payload.get("fit_audit", {}))
        return model

    def parameter_fingerprint(self):
        return _digest(self.to_dict())


ExecutableMemory = RewriteMemory
