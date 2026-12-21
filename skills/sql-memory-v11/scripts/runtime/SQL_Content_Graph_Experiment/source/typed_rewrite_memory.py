"""Bounded, typed SQL tree transformations learned from confirmed edit pairs.

This generic extension adds an Enum codec, complete Column parameter bindings,
observed type domains, scope-aware annotation and a final output-schema guard.
DuckDB DESCRIBE binds empty declared relations; no query rows are evaluated.
Type and schema agreement do not establish unrestricted semantic equivalence.
"""
from __future__ import annotations

from copy import deepcopy
from enum import Enum
import math
import threading
from time import perf_counter_ns

import duckdb
from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify

from legacy_rewrite_memory import DEFAULTS as LEGACY_DEFAULTS
from legacy_rewrite_memory import _digest, _expiry, _focus, _key, _parse, _unstable

VERSION = "scope-aware-typed-sql-tree-memory-1"
DEFAULTS = {**LEGACY_DEFAULTS, "binder_timeout_ms": 2000,
            "max_schema_tables": 16, "max_schema_columns": 128}


def _enum_class(name):
    value = exp
    if not isinstance(name, str) or name.startswith("_"):
        raise ValueError("Invalid SQLGlot Enum name")
    for part in name.split("."):
        if not part or part.startswith("_"):
            raise ValueError("Invalid SQLGlot Enum path")
        value = getattr(value, part, None)
    if not isinstance(value, type) or not issubclass(value, Enum):
        raise ValueError("Unsupported SQLGlot Enum class")
    return value


def _term(value):
    if isinstance(value, exp.Expression):
        return {"t": "expr", "n": type(value).__name__,
                "a": {key: _term(item) for key, item in sorted(value.args.items())
                      if item is not None and item != []}}
    if isinstance(value, Enum):
        name = type(value).__qualname__
        if _enum_class(name) is not type(value):
            raise ValueError("Enum does not belong to the supported SQLGlot namespace")
        return {"t": "enum", "n": name, "v": value.value}
    if isinstance(value, list):
        return [_term(item) for item in value]
    if value is None or type(value) in {bool, str, int, float}:
        return value
    raise TypeError("Unsupported SQL AST argument type")


def _expression(value):
    if isinstance(value, dict):
        if value.get("t") == "enum":
            return _enum_class(value["n"])(value["v"])
        if value.get("t") != "expr":
            raise ValueError("Unbound hole or invalid executable tree")
        node = getattr(exp, value["n"], None)
        if not isinstance(node, type) or not issubclass(node, exp.Expression):
            raise ValueError("Unknown SQL expression type")
        return node(**{key: _expression(item) for key, item in value["a"].items()})
    if isinstance(value, list):
        return [_expression(item) for item in value]
    return value


def _kind(value):
    if isinstance(value, dict):
        return value.get("t")
    if isinstance(value, list):
        return "list"
    return type(value).__name__


def _holes(value):
    if isinstance(value, dict):
        if value.get("t") == "hole":
            return {value["id"]: value}
        return {key: hole for item in value.get("a", {}).values() for key, hole in _holes(item).items()}
    if isinstance(value, list):
        return {key: hole for item in value for key, hole in _holes(item).items()}
    return {}


def _anti_many(values, substitutions):
    if all(value == values[0] for value in values):
        return deepcopy(values[0])
    columns = all(isinstance(value, dict) and value.get("t") == "expr" and value.get("n") == "Column"
                  for value in values)
    if (not columns and all(isinstance(value, dict) and value.get("t") == "expr" for value in values)
            and len({value["n"] for value in values}) == 1
            and all(value["a"].keys() == values[0]["a"].keys() for value in values)):
        return {"t": "expr", "n": values[0]["n"],
                "a": {key: _anti_many([value["a"][key] for value in values], substitutions)
                      for key in values[0]["a"]}}
    if all(isinstance(value, list) for value in values) and len({len(value) for value in values}) == 1:
        return [_anti_many([value[index] for value in values], substitutions) for index in range(len(values[0]))]
    kinds = {_kind(value) for value in values}
    if len(kinds) != 1 or "enum" in kinds:
        raise ValueError("Incompatible AST argument types or varying Enum constants")
    signature = _key(values)
    if signature not in substitutions:
        substitutions[signature] = len(substitutions)
    hole = {"t": "hole", "id": substitutions[signature], "kind": next(iter(kinds))}
    if columns:
        hole["column_only"] = True
    return hole


def _generalize(examples):
    substitutions = {}
    before = _anti_many([item["before"] for item in examples], substitutions)
    after = _anti_many([item["after"] for item in examples], substitutions)
    if before.get("t") != "expr" or after.get("t") not in {"expr", "hole"}:
        raise ValueError("A concrete source root and a source-bound target are required")
    if set(_holes(before)) != set(_holes(after)):
        raise ValueError("Unbound or discarded varying parameter")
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
        if pattern.get("column_only") and value.get("n") != "Column":
            return False
        identity = str(pattern["id"])
        if identity in bindings:
            return bindings[identity] == value
        bindings[identity] = deepcopy(value)
        return True
    if isinstance(pattern, dict):
        if pattern.get("t") == "enum":
            return pattern == value
        return (isinstance(value, dict) and pattern.get("t") == value.get("t")
                and pattern.get("n") == value.get("n")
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
        if pattern.get("t") == "enum":
            return deepcopy(pattern)
        return {"t": "expr", "n": pattern["n"],
                "a": {key: _substitute(value, bindings) for key, value in pattern["a"].items()}}
    if isinstance(pattern, list):
        return [_substitute(value, bindings) for value in pattern]
    return pattern


def _category(datatype):
    if not isinstance(datatype, exp.DataType):
        return None
    kind = datatype.this
    if kind in {exp.DataType.Type.UNKNOWN, exp.DataType.Type.NULL, exp.DataType.Type.USERDEFINED}:
        return None
    if kind == exp.DataType.Type.BOOLEAN:
        return "boolean"
    if kind in exp.DataType.NUMERIC_TYPES:
        return "numeric"
    if kind in exp.DataType.TEXT_TYPES:
        return "text"
    return "type:" + datatype.sql(dialect="duckdb")


def _audit():
    return {"type_guard_checks": 0, "type_resolution_checks": 0, "binder_checks": 0,
            "guard_rejections": 0, "binder_failures": 0, "model_api_calls": 0}


class TypedRewriteMemory:
    """Reusable-style admission is supplied; all inference uses SQL and schema."""

    def __init__(self, schema, config=None, *, type_guards=True, learned_constraints=True):
        self.config = {**DEFAULTS, **dict(config or {})}
        if set(self.config) != set(DEFAULTS) or any(type(value) is not int or value < 1 for value in self.config.values()):
            raise ValueError("Invalid fixed rewrite-memory configuration")
        if self.config["min_support"] < 2 or type(type_guards) is not bool or type(learned_constraints) is not bool:
            raise ValueError("At least two examples and a Boolean guard mode are required")
        if not isinstance(schema, dict) or not schema or len(schema) > self.config["max_schema_tables"]:
            raise ValueError("A nonempty bounded relation schema is required")
        self.schema = {}
        for table, columns in sorted(schema.items()):
            if not isinstance(table, str) or not table or not isinstance(columns, dict) or not columns:
                raise ValueError("Schema needs concrete relation and column names")
            self.schema[table] = {}
            for column, datatype in sorted(columns.items()):
                if not isinstance(column, str) or not column or not isinstance(datatype, str):
                    raise ValueError("Schema column names and types must be nonempty strings")
                parsed = exp.DataType.build(datatype, dialect="duckdb")
                if _category(parsed) is None:
                    raise ValueError("Schema contains an unknown or unsupported SQL type")
                self.schema[table][column] = parsed.sql(dialect="duckdb")
        if sum(map(len, self.schema.values())) > self.config["max_schema_columns"]:
            raise ValueError("Schema column bound exceeded")
        self.type_guards = type_guards
        self.learned_constraints = learned_constraints
        self.rules, self.fit_audit = [], {}
        self._connection = None
        self._closed = False
        self.stage_observer = None

    def _run_stage(self, stage, operation, *args):
        """Observe an actual stage without changing its return value or errors.

        Observers are diagnostic-only callbacks. Their failures must not change
        training, SQL output, or the exception raised by the operation itself.
        The callback and timings are intentionally absent from serialization.
        """
        started = perf_counter_ns()
        record = {"stage": stage, "status": "ok"}
        try:
            return operation(*args)
        except Exception as error:
            record.update(status="error", error_type=type(error).__name__)
            raise
        finally:
            record["duration_ns"] = perf_counter_ns() - started
            if self.stage_observer is not None:
                try:
                    self.stage_observer(record)
                except Exception:
                    pass

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None
        self._closed = True

    def _db(self):
        if self._closed:
            raise ValueError("Memory is closed")
        if self._connection is None:
            self._connection = duckdb.connect(config={"enable_external_access": False, "threads": 1})
            quote = lambda name: '"' + name.replace('"', '""') + '"'
            for table, columns in self.schema.items():
                fields = ", ".join(quote(column) + " " + datatype for column, datatype in columns.items())
                self._connection.execute("CREATE TABLE " + quote(table) + " (" + fields + ")")
        return self._connection

    def _describe(self, sql, audit):
        audit["binder_checks"] += 1
        connection = self._db()
        timer = threading.Timer(self.config["binder_timeout_ms"] / 1000, connection.interrupt)
        timer.daemon = True
        timer.start()
        try:
            return [[row[0], row[1]] for row in connection.execute("DESCRIBE " + sql).fetchall()]
        except Exception:
            audit["binder_failures"] += 1
            raise
        finally:
            timer.cancel()

    def _types(self, tree, audit):
        """Resolve a copy while retaining original expression identities and SQL."""
        audit["type_resolution_checks"] += 1
        original = tree.copy()
        terms = {}
        for index, node in enumerate(original.walk()):
            node.meta["typed_memory_node"] = index
            terms[index] = _key(_term(node))
        resolved = qualify(original, dialect="duckdb", schema=self.schema, infer_schema=False,
                           validate_qualify_columns=True, quote_identifiers=False, identify=False)
        resolved = annotate_types(resolved, schema=self.schema, dialect="duckdb")
        types = {}
        for node in resolved.walk():
            identity = node.meta.get("typed_memory_node")
            if identity in terms:
                types.setdefault(terms[identity], set()).add(_category(node.type))
        return types

    def _constraints(self, before, after, examples):
        constraints = {}
        for example in examples:
            bindings = {}
            if not _match(before, example["before"], bindings) or not _match(after, example["after"], bindings):
                raise ValueError("Generalized pair does not reproduce its demonstration bindings")
            for identity, hole in _holes(before).items():
                if hole["kind"] != "expr":
                    continue
                value = bindings[str(identity)]
                for side in ("before_types", "after_types"):
                    observed = example[side].get(_key(value), set())
                    if len(observed) != 1 or None in observed:
                        raise ValueError("Unknown or ambiguous demonstrated parameter type")
                    constraints.setdefault(str(identity), set()).update(observed)
        return {identity: sorted(values) for identity, values in sorted(constraints.items())}

    def prepare_demonstrations(self, demos):
        if self._closed:
            raise ValueError("Memory is closed")
        demos = list(demos)
        if len(demos) > self.config["max_demos"]:
            raise ValueError("Too many demonstrations")
        groups, excluded, audit = {}, [], _audit()
        for index, demo in enumerate(demos):
            if demo.get("confirmed_style") is not True:
                excluded.append({"index": index, "reason": "not_admitted_reusable_style"})
                continue
            project = demo.get("project")
            if not isinstance(project, str) or not project or project == "*":
                raise ValueError("An admitted demonstration needs a concrete project")
            expiry = _expiry(demo.get("expires_at"))
            trees = [_parse(demo[key], self.config) for key in ("before_sql", "after_sql")]
            before, after = [_term(tree) for tree in trees]
            if before == after:
                excluded.append({"index": index, "reason": "no_structural_change"})
                continue
            type_maps = [{}, {}]
            if self.type_guards:
                try:
                    outputs = [self._describe(demo[key], audit) for key in ("before_sql", "after_sql")]
                    if outputs[0] != outputs[1]:
                        raise ValueError("Demonstration changes result names or SQL types")
                    if self.learned_constraints:
                        type_maps = [self._types(tree, audit) for tree in trees]
                except Exception as error:
                    excluded.append({"index": index, "reason": "demonstration_type_guard", "type": type(error).__name__, "detail": str(error)})
                    continue
            before, after = _focus(before, after)
            pair = {"before": before, "after": after, "indices": [index],
                    "before_types": type_maps[0], "after_types": type_maps[1]}
            group = groups.setdefault((project, expiry), {})
            signature = _key([before, after])
            if signature in group:
                group[signature]["indices"].append(index)
            else:
                group[signature] = pair
        return groups, excluded, audit, len(demos)

    def induce_rule_candidates(self, groups, excluded):
        """Generalize grouped pairs, retaining the original greedy merge policy."""
        rules, attempted_merges = [], 0
        for (project, expiry), examples in sorted(groups.items(), key=lambda item: _key(item[0])):
            clusters = [[value] for _, value in sorted(examples.items())]
            while True:
                options = []
                for i, left in enumerate(clusters):
                    for j in range(i + 1, len(clusters)):
                        attempted_merges += 1
                        try:
                            patterns = _generalize(left + clusters[j])
                            if self.type_guards and self.learned_constraints:
                                self._constraints(*patterns, left + clusters[j])
                        except ValueError:
                            continue
                        options.append((-sum(_specificity(pattern) for pattern in patterns), _key(patterns), i, j))
                if not options:
                    break
                _, _, i, j = min(options)
                clusters[i] += clusters[j]
                del clusters[j]
            for cluster in clusters:
                if len(cluster) < self.config["min_support"]:
                    excluded.append({"indices": [index for example in cluster for index in example["indices"]],
                                     "reason": "insufficient_distinct_demonstrations"})
                    continue
                before, after = _generalize(cluster)
                constraints = self._constraints(before, after, cluster) if self.type_guards and self.learned_constraints else {}
                rule = {"before": before, "after": after, "project": project, "expires_at": expiry,
                        "support": len(cluster), "demonstration_indices": sorted(index for example in cluster for index in example["indices"]),
                        "specificity": _specificity(before), "type_constraints": constraints}
                rule["id"] = "typed-rewrite:" + _digest(rule)[:16]
                rules.append(rule)
        return rules, attempted_merges

    def _commit_rule_bank(self, rules, fit_audit):
        """Publish a complete validated bank; capacity failure retains old state."""
        if len(rules) > self.config["max_rules"]:
            raise ValueError("Rule capacity exceeded; no truncation is performed")
        self.rules = sorted(rules, key=lambda rule: rule["id"])
        self.fit_audit = fit_audit

    def fit(self, demos):
        groups, excluded, audit, count = self._run_stage(
            "edit_analysis", self.prepare_demonstrations, demos)
        rules, attempted_merges = self._run_stage(
            "rule_induction", self.induce_rule_candidates, groups, excluded)
        fit_audit = {"demonstrations": count, "learned_rules": len(rules), "attempted_merges": attempted_merges,
                     "excluded": excluded, "type_guards": self.type_guards,
                     "learned_constraints": self.learned_constraints, "audit": audit,
                     "admission_contract": "confirmed_style/project/expires_at are supplied public metadata",
                     "profile_llm_calls": 0}
        self._run_stage("rule_bank_commit", self._commit_rule_bank, rules, fit_audit)
        return self

    def _parse_application(self, sql, project, time):
        if self._closed:
            raise ValueError("Memory is closed")
        if not isinstance(project, str) or not project or type(time) not in {int, float} or not math.isfinite(time):
            raise ValueError("A concrete project and finite event time are required")
        return _term(_parse(sql, self.config))

    def retrieve_rules(self, project, time):
        """Select supplied project scope and strict expiry; no semantic ranking."""
        return [rule for rule in self.rules if rule["project"] == project
                and (rule["expires_at"] is None or time < rule["expires_at"])]

    def propose_rewrites(self, tree, eligible, result):
        """Match, type-check, and resolve bounded tree rewrite proposals."""
        audit = result["audit"]
        seen, operations = {_digest(tree)}, []
        for round_index in range(self.config["max_rounds"]):
            types = self._types(_expression(tree), audit) if self.type_guards and self.learned_constraints else {}

            def visit(value, path):
                if isinstance(value, dict):
                    if value.get("t") != "expr":
                        return deepcopy(value)
                    matches = []
                    for rule in eligible:
                        bindings = {}
                        if not _match(rule["before"], value, bindings):
                            continue
                        result["matched_rules"].append(rule["id"])
                        if _unstable(value):
                            result["abstained"].append({"reason": "unstable_expression", "rule_id": rule["id"], "path": path})
                            continue
                        rejected = False
                        for identity, allowed in rule["type_constraints"].items() if self.type_guards and self.learned_constraints else ():
                            audit["type_guard_checks"] += 1
                            actual = types.get(_key(bindings[identity]), set())
                            if len(actual) != 1 or None in actual or not actual.issubset(allowed):
                                audit["guard_rejections"] += 1
                                result["abstained"].append({"reason": "parameter_type_guard", "rule_id": rule["id"], "path": path,
                                                           "hole": identity, "allowed": allowed,
                                                           "observed": sorted("unknown" if item is None else item for item in actual)})
                                rejected = True
                                break
                        if rejected:
                            continue
                        target = _substitute(rule["after"], bindings)
                        if target != value:
                            matches.append((rule, target, bindings))
                    if matches:
                        best = max(rule["specificity"] for rule, _, _ in matches)
                        matches = [match for match in matches if match[0]["specificity"] == best]
                        if len({_key(target) for _, target, _ in matches}) > 1:
                            raise ValueError("Conflicting equally specific rewrites")
                        rule, target, bindings = min(matches, key=lambda match: match[0]["id"])
                        operations.append({"rule_id": rule["id"], "path": path, "round": round_index,
                                           "bound_parameters": len(bindings)})
                        if len(operations) > self.config["max_edits"]:
                            raise ValueError("Rewrite edit bound exceeded")
                        return target
                    return {"t": "expr", "n": value["n"],
                            "a": {key: visit(item, path + [key]) for key, item in value["a"].items()}}
                if isinstance(value, list):
                    return [visit(item, path + [index]) for index, item in enumerate(value)]
                return value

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
        return tree, operations

    def verify_output(self, tree, expected_output, audit):
        """Bind the emitted SQL and preserve its declared output schema.

        This check is not a proof of semantic equivalence on all databases.
        """
        output = _expression(tree).sql(dialect="duckdb")
        _parse(output, self.config)
        if self.type_guards and self._describe(output, audit) != expected_output:
            audit["guard_rejections"] += 1
            raise ValueError("Rewritten query changes output column names or SQL types")
        return output

    def apply(self, sql, project, time):
        result = {"sql": sql, "changed": False, "matched_rules": [], "applied": [],
                  "abstained": [], "status": "unchanged", "profile_llm_calls": 0, "audit": _audit()}
        audit = result["audit"]
        try:
            tree = self._run_stage("query_parse", self._parse_application, sql, project, time)
            eligible = self._run_stage("rule_retrieval", self.retrieve_rules, project, time)
            if not eligible:
                return result
            expected_output = self._run_stage("query_binding", self._describe, sql, audit) if self.type_guards else None
            tree, operations = self._run_stage("rewrite_proposal", self.propose_rewrites, tree, eligible, result)
            if operations:
                output = self._run_stage("output_verification", self.verify_output, tree, expected_output, audit)
                result.update(sql=output, changed=True, applied=operations, status="rewritten")
        except Exception as error:
            result.update(sql=sql, changed=False, applied=[], status="abstained")
            result["abstained"].append({"reason": str(error), "type": type(error).__name__})
        result["matched_rules"] = sorted(set(result["matched_rules"]))
        return result

    def to_dict(self):
        return {"version": VERSION, "schema": deepcopy(self.schema), "config": dict(self.config),
                "type_guards": self.type_guards, "learned_constraints": self.learned_constraints,
                "rules": deepcopy(self.rules), "fit_audit": deepcopy(self.fit_audit)}

    @classmethod
    def from_dict(cls, payload):
        if payload.get("version") != VERSION:
            raise ValueError("Unsupported typed-memory format")
        memory = cls(payload["schema"], payload["config"], type_guards=payload["type_guards"],
                     learned_constraints=payload["learned_constraints"])
        rules = deepcopy(payload["rules"])
        if len(rules) > memory.config["max_rules"]:
            raise ValueError("Serialized rule bound exceeded")
        for rule in rules:
            if not isinstance(rule["project"], str) or not rule["project"] or rule["project"] == "*":
                raise ValueError("Invalid serialized project")
            _expiry(rule["expires_at"])
            holes = _holes(rule["before"])
            if set(holes) != set(_holes(rule["after"])) or rule["before"].get("t") != "expr":
                raise ValueError("Serialized parameter-binding contract violated")
            if any(identity not in {str(key) for key in holes} or not values
                   or not all(isinstance(value, str) for value in values)
                   for identity, values in rule["type_constraints"].items()):
                raise ValueError("Invalid serialized type constraints")
            if memory.type_guards and memory.learned_constraints and {str(key) for key, hole in holes.items() if hole["kind"] == "expr"} != set(rule["type_constraints"]):
                raise ValueError("A serialized expression parameter lacks its type guard")
        memory.rules, memory.fit_audit = rules, deepcopy(payload.get("fit_audit", {}))
        return memory

    def parameter_fingerprint(self):
        return _digest(self.to_dict())
