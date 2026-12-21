"""Conservative typed source selectors for new SQL drafts.

This module selects context, not executable output. Its hypothetical counterpart
queries are only inputs to the frozen V8 identity checker. Inferred/automatic
projection labels are canonicalized during that internal proof; no rewritten
SQL is returned to the caller.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from threading import RLock

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify

PROJECT = Path(__file__).resolve().parents[1]
LEGACY_SOURCE = PROJECT / "SQL_Content_Graph_Experiment/source"
for directory in (PROJECT, LEGACY_SOURCE):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from legacy_rewrite_memory import DEFAULTS as PARSE_DEFAULTS, _parse
from typed_rewrite_memory import _audit, _category, _expression, _term
from content_extraction_v8.checker import FinalChecker

VERSION = "typed-context-selector-1"
_MARK = "applicability_node_id"


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_json(value).encode("utf-8")).hexdigest()


def _path(node):
    result = []
    while node.parent is not None:
        parent = node.parent
        found = False
        for key, value in parent.args.items():
            if value is node:
                result.insert(0, key)
                found = True
                break
            if isinstance(value, list):
                for index, item in enumerate(value):
                    if item is node:
                        result[0:0] = [key, index]
                        found = True
                        break
                if found:
                    break
        if not found:
            raise ValueError("Detached SQL node")
        node = parent
    return tuple(result)


def _at(tree, path):
    value = tree
    for part in path:
        value = value[part] if isinstance(part, int) else value.args[part]
    if not isinstance(value, exp.Expression):
        raise ValueError("SQL reference does not identify an expression")
    return value


def _category_of(node):
    return _category(node.type) if isinstance(node, exp.Expression) else None


def _column_name(node):
    return node.name.casefold()


def _literal(node):
    return isinstance(node, (exp.Literal, exp.Boolean, exp.Null)) or (
        isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string)


def _args(node):
    return {key: value for key, value in sorted(node.args.items()) if value is not None and value != []}


def _holes(pattern):
    if isinstance(pattern, dict):
        if pattern.get("t") == "hole":
            return {pattern["id"]}
        return set().union(*(_holes(x) for x in pattern.get("a", {}).values()), set())
    if isinstance(pattern, list):
        return set().union(*(_holes(x) for x in pattern), set())
    return set()


def _pattern_columns(pattern):
    if isinstance(pattern, dict):
        own = set(pattern.get("column_names", []))
        return own | set().union(*(_pattern_columns(x) for x in pattern.get("a", {}).values()), set())
    if isinstance(pattern, list):
        return set().union(*(_pattern_columns(x) for x in pattern), set())
    return set()


def _root_classes(pattern):
    return pattern.get("node_classes", []) if pattern.get("t") == "hole" else [pattern["n"]]


def _keys(pattern):
    # Any required observed column is a safe anchor. Indexing the union of its
    # allowed names remains a superset; exact matching checks every parameter.
    columns = sorted(_pattern_columns(pattern))
    return {(root, name) for root in _root_classes(pattern) for name in columns} if columns else {
        (root, None) for root in _root_classes(pattern)}


def _canonical_labels(tree):
    result = tree.copy()
    for select in result.find_all(exp.Select):
        expressions = []
        for index, item in enumerate(select.expressions):
            if isinstance(item, (exp.Alias, exp.Column, exp.Star)):
                expressions.append(item)
            else:
                expressions.append(exp.Alias(this=item, alias=exp.to_identifier("__memory_out_" + str(index))))
        select.set("expressions", expressions)
    return result


def _normalized_schema(schema):
    if not isinstance(schema, dict) or not schema or len(schema) > 16:
        raise ValueError("A bounded public relation schema is required")
    if any(not isinstance(columns, dict) or not columns or len(columns) > 128
           for columns in schema.values()):
        raise ValueError("A bounded public column schema is required")
    return deepcopy(schema)


def _prepare_tree(tree, schema):
    original = tree.copy()
    originals = {}
    for index, node in enumerate(original.walk()):
        node.meta[_MARK] = index
        originals[index] = node
    typed = qualify(original.copy(), dialect="duckdb", schema=schema,
                    validate_qualify_columns=True, identify=False)
    typed = annotate_types(typed, dialect="duckdb", schema=schema)
    nodes, seen = [], set()
    for node in typed.walk():
        identity = node.meta.get(_MARK)
        if identity not in originals:
            continue
        path = _path(originals[identity])
        key = (path, _json(_term(node)))
        if key in seen:
            continue
        seen.add(key)
        nodes.append({"node": node, "path": path})
    return {"tree": original, "typed": typed, "nodes": nodes,
            "by_path": {item["path"]: item["node"] for item in nodes}}


class PatternEngine:
    """Event-derived selectors with bounded parsing, normalization and proofs."""

    def __init__(self, *, cache_size=128, schema_cache_size=4, max_candidates=64, max_combinations=128):
        for label, value, maximum in (("cache_size", cache_size, 4096),
                                      ("schema_cache_size", schema_cache_size, 32),
                                      ("max_candidates", max_candidates, 1024),
                                      ("max_combinations", max_combinations, 4096)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("Invalid " + label)
        self.cache_size = cache_size
        self.schema_cache_size = schema_cache_size
        self.max_candidates = max_candidates
        self.max_combinations = max_combinations
        self._prepared = OrderedDict()
        self._proofs = OrderedDict()
        self._checkers = OrderedDict()
        self._closed = False
        self._lock = RLock()
        self._stats = Counter({key: 0 for key in (
            "compile_calls", "match_calls", "parse_calls", "parse_cache_hits", "normalization_calls",
            "normalization_failures", "proof_calls", "proof_cache_hits", "candidate_nodes",
            "type_rejections", "column_rejections", "binding_rejections", "combinations",
            "join_steps", "join_budget_exhaustions", "matched_sites")})

    @property
    def stats(self):
        with self._lock:
            return dict(self._stats)

    def _ensure_open(self):
        if self._closed:
            raise ValueError("Pattern engine is closed")

    def _put(self, cache, key, value):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > self.cache_size:
            cache.popitem(last=False)

    def _checker(self, schema):
        key = _digest(schema)
        if key in self._checkers:
            self._checkers.move_to_end(key)
            return self._checkers[key]
        fixtures = [{"id": "empty-binding", "tables": {table: [] for table in schema}}]
        checker = FinalChecker(schema, fixtures)
        self._checkers[key] = checker
        while len(self._checkers) > self.schema_cache_size:
            _, expired = self._checkers.popitem(last=False)
            expired.close()
        return checker

    def _variants(self, sql, schema):
        self._ensure_open()
        schema = _normalized_schema(schema)
        key = _digest([sql, schema])
        if key in self._prepared:
            self._prepared.move_to_end(key)
            self._stats["parse_cache_hits"] += 1
            return self._prepared[key]
        self._stats["parse_calls"] += 1
        tree = _parse(sql, PARSE_DEFAULTS)
        direct = _prepare_tree(tree, schema)
        direct["variant"] = "original"
        variants = [direct]
        try:
            checker = self._checker(schema)
            checked = checker._checked_parse(sql)
            self._stats["normalization_calls"] += 1
            normalized, _ = checker._normalize(checked, {"binding": _audit()})
            if _term(normalized) != _term(tree):
                canonical = _prepare_tree(normalized, schema)
                canonical["variant"] = "canonical"
                variants.append(canonical)
        except Exception:
            # Canonical coverage is optional. The direct branch still needs a
            # successful restricted proof before publishing any applicability.
            self._stats["normalization_failures"] += 1
        result = {"variants": variants, "schema": schema, "original_sql": sql}
        self._put(self._prepared, key, result)
        return result

    def query_features(self, query):
        with self._lock:
            prepared = self._variants(query["sql"], query["schema"])
            keys, roots, columns = set(), set(), set()
            for variant in prepared["variants"]:
                for item in variant["nodes"]:
                    node = item["node"]
                    root = type(node).__name__
                    names = {_column_name(c) for c in node.find_all(exp.Column)}
                    if isinstance(node, exp.Column):
                        names.add(_column_name(node))
                    roots.add(root)
                    columns.update(names)
                    keys.add((root, None))
                    keys.update((root, name) for name in names)
            return {"index_keys": [list(k) for k in sorted(keys, key=lambda x: (x[0], x[1] or ""))],
                    "roots": sorted(roots), "columns": sorted(columns)}

    def query_keys(self, query):
        return [tuple(key) for key in self.query_features(query)["index_keys"]]

    @staticmethod
    def candidate_keys(compiled):
        return [tuple(key) for key in compiled.get("index_keys", [])]

    def _source_node(self, source, pair, side, *, canonical=False):
        sql = source.get(side + "_sql")
        fragment = pair[side]
        if not isinstance(sql, str):
            schema = source["schema"]
            if len(schema) != 1:
                raise ValueError("A source fragment with several relations needs its full query")
            table = next(iter(schema))
            parsed_fragment = sqlglot.parse_one(fragment, read="duckdb")
            qualifiers = {c.table for c in parsed_fragment.find_all(exp.Column) if c.table}
            if len(qualifiers) > 1:
                raise ValueError("Ambiguous source fragment binding")
            alias = next(iter(qualifiers), table)
            relation = exp.Table(this=exp.to_identifier(table))
            if alias != table:
                relation.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
            sql = exp.select(parsed_fragment).from_(relation).sql(dialect="duckdb")
        prepared = self._variants(sql, source["schema"])
        direct = prepared["variants"][0]
        fragment_tree = sqlglot.parse_one(fragment, read="duckdb")
        fragment_key = fragment_tree.sql(dialect="duckdb", normalize=True, comments=False)
        path = tuple(pair.get("path", ()))
        if path and path in direct["by_path"]:
            if _at(direct["tree"], path).sql(dialect="duckdb", normalize=True, comments=False) != fragment_key:
                raise ValueError("Source path and fragment disagree")
        if not path or path not in direct["by_path"]:
            candidates = [item["path"] for item in direct["nodes"]
                          if _at(direct["tree"], item["path"]).sql(dialect="duckdb", normalize=True, comments=False) == fragment_key]
            if len(candidates) != 1:
                raise ValueError("Source fragment is missing or ambiguous in its full query")
            path = candidates[0]
        variant = next((v for v in prepared["variants"] if v["variant"] == "canonical"), direct) if canonical else direct
        node = variant["by_path"].get(path)
        if node is None:
            raise ValueError("Canonical source path changed")
        return node

    @staticmethod
    def _shape(nodes):
        identities = {}
        def visit(value):
            if isinstance(value, exp.Column):
                key = _json(_term(value))
                if key not in identities:
                    identities[key] = len(identities)
                return {"column": _column_name(value), "binding": identities[key], "type": _category_of(value)}
            if isinstance(value, exp.Expression):
                return {"n": type(value).__name__, "a": {k: visit(v) for k, v in _args(value).items()}}
            if isinstance(value, list):
                return [visit(v) for v in value]
            return _term(value)
        return _json([visit(n) for n in nodes])

    def compile(self, entry):
        with self._lock:
            self._ensure_open()
            self._stats["compile_calls"] += 1
            compiled = {"id": entry["id"], "version": VERSION, "patterns": [], "index_keys": [],
                        "topic_keys": [], "diagnostics": [], "supported": False,
                        "proof_output_policy": "canonical_projection_labels"}
            try:
                sources, seen_events, seen_shapes = [], {}, set()
                for source in entry.get("sources", []):
                    identity = source["event_id"]
                    fingerprint = _digest(source)
                    if identity in seen_events:
                        if seen_events[identity] != fingerprint:
                            raise ValueError("Conflicting source revision under one event ID")
                        continue
                    seen_events[identity] = fingerprint
                    pairs = source.get("pairs", [])
                    if not pairs or len(pairs) > 8:
                        raise ValueError("A bounded complete source-pair set is required")
                    selected, alternate, normal = [], [], []
                    for pair in pairs:
                        side = pair["selected"]
                        if side not in {"before", "after"}:
                            raise ValueError("Unknown selected source representation")
                        selected.append(self._source_node(source, pair, side))
                        alternate.append(self._source_node(source, pair, "before" if side == "after" else "after"))
                        normal.append(self._source_node(source, pair, side, canonical=True))
                    if all(_term(left) == _term(right) for left, right in zip(selected, alternate)):
                        raise ValueError("No structural representation pair")
                    shape = self._shape(selected + alternate)
                    if shape in seen_shapes:
                        continue
                    seen_shapes.add(shape)
                    sources.append((selected, alternate, normal))
                if not sources:
                    raise ValueError("No valid source demonstrations")
                count = len(sources[0][0])
                if any(len(s[0]) != count for s in sources):
                    raise ValueError("Source edit-group shapes disagree")
                substitutions = {}
                def anti(values):
                    if all(isinstance(v, exp.Column) for v in values):
                        types = {_category_of(v) for v in values}
                        if None in types:
                            raise ValueError("Unresolved source column type")
                        signature = _json([_term(v) for v in values])
                        key = ("column", signature)
                        if key not in substitutions:
                            substitutions[key] = "h" + str(len(substitutions))
                        return {"t": "hole", "id": substitutions[key], "node_classes": ["Column"],
                                "column_names": sorted({_column_name(v) for v in values}), "types": sorted(types)}
                    if all(_literal(v) for v in values):
                        terms = [_term(v) for v in values]
                        if all(v == terms[0] for v in terms):
                            return deepcopy(terms[0])
                        types = {_category_of(v) for v in values}
                        if None in types:
                            raise ValueError("Unresolved varying literal type")
                        key = ("literal", _json(terms))
                        if key not in substitutions:
                            substitutions[key] = "h" + str(len(substitutions))
                        return {"t": "hole", "id": substitutions[key],
                                "node_classes": sorted({type(v).__name__ for v in values}),
                                "literal_only": True, "types": sorted(types)}
                    if all(isinstance(v, exp.Expression) for v in values):
                        if len({type(v) for v in values}) != 1 or any(_args(v).keys() != _args(values[0]).keys() for v in values):
                            raise ValueError("Incompatible source expression structures")
                        return {"t": "expr", "n": type(values[0]).__name__,
                                "a": {k: anti([_args(v)[k] for v in values]) for k in _args(values[0])}}
                    if all(isinstance(v, list) for v in values):
                        if len({len(v) for v in values}) != 1:
                            raise ValueError("Incompatible source argument multiplicity")
                        return [anti([v[i] for v in values]) for i in range(len(values[0]))]
                    terms = [_term(v) for v in values]
                    if not all(v == terms[0] for v in terms):
                        raise ValueError("Unjustified varying structural argument")
                    return deepcopy(terms[0])
                keys = set()
                for index in range(count):
                    selected = anti([s[0][index] for s in sources])
                    alternate = anti([s[1][index] for s in sources])
                    if _holes(selected) != _holes(alternate):
                        raise ValueError("Unbound or discarded source parameter")
                    canonical = anti([s[2][index] for s in sources])
                    pattern = {"selected": selected, "alternate": alternate, "canonical": canonical}
                    compiled["patterns"].append(pattern)
                    for branch in pattern.values():
                        keys.update(_keys(branch))
                compiled["index_keys"] = [list(k) for k in sorted(keys, key=lambda x: (x[0], x[1] or ""))]
                compiled["topic_keys"] = sorted({root + ":" + (name or "*") for root, name in keys})
                compiled["support_examples"] = len(sources)
                compiled["source_ids"] = list(seen_events)
                compiled["supported"] = True
            except (KeyError, ValueError, TypeError, sqlglot.errors.SqlglotError) as exc:
                compiled["diagnostics"] = ["unsupported_source_pattern", str(exc)[:200]]
            return compiled

    def _match(self, pattern, value, bindings):
        if isinstance(pattern, dict) and pattern.get("t") == "hole":
            if not isinstance(value, exp.Expression) or type(value).__name__ not in pattern["node_classes"]:
                return False
            if pattern.get("literal_only") and not _literal(value):
                return False
            if pattern.get("column_names") and _column_name(value) not in pattern["column_names"]:
                self._stats["column_rejections"] += 1
                return False
            if _category_of(value) not in pattern["types"]:
                self._stats["type_rejections"] += 1
                return False
            identity = pattern["id"]
            if identity in bindings:
                same = _term(bindings[identity]) == _term(value)
                if not same:
                    self._stats["binding_rejections"] += 1
                return same
            bindings[identity] = value.copy()
            return True
        if isinstance(pattern, dict) and pattern.get("t") == "expr":
            if not isinstance(value, exp.Expression) or type(value).__name__ != pattern["n"] or _args(value).keys() != pattern["a"].keys():
                return False
            return all(self._match(p, _args(value)[k], bindings) for k, p in pattern["a"].items())
        if isinstance(pattern, dict):
            return pattern == _term(value)
        if isinstance(pattern, list):
            return isinstance(value, list) and len(pattern) == len(value) and all(
                self._match(p, v, bindings) for p, v in zip(pattern, value))
        return type(pattern) is type(value) and pattern == value

    @staticmethod
    def _substitute(pattern, bindings):
        if isinstance(pattern, dict):
            if pattern.get("t") == "hole":
                return bindings[pattern["id"]].copy()
            if pattern.get("t") == "expr":
                kind = getattr(exp, pattern["n"])
                return kind(**{k: PatternEngine._substitute(v, bindings) for k, v in pattern["a"].items()})
            return _expression(pattern)
        if isinstance(pattern, list):
            return [PatternEngine._substitute(v, bindings) for v in pattern]
        return pattern

    def _proof(self, query, candidate):
        left_tree = _canonical_labels(_parse(query["sql"], PARSE_DEFAULTS))
        right_tree = _canonical_labels(candidate)
        left = qualify(left_tree, dialect="duckdb", schema=query["schema"],
                       validate_qualify_columns=True, identify=False).sql(dialect="duckdb")
        right = qualify(right_tree, dialect="duckdb", schema=query["schema"],
                        validate_qualify_columns=True, identify=False).sql(dialect="duckdb")
        ordered = query.get("ordered", False)
        key = _digest([left, right, query["schema"], ordered])
        if key in self._proofs:
            self._proofs.move_to_end(key)
            self._stats["proof_cache_hits"] += 1
            return self._proofs[key]
        self._stats["proof_calls"] += 1
        result = self._checker(query["schema"]).compare(left, right, ordered=ordered)
        value = {"equivalent": result.get("status") == "equivalent", "status": result.get("status"),
                 "reason": result.get("reason"), "certificate": result.get("certificate"),
                 "proof_output_policy": "canonical_projection_labels"}
        self._put(self._proofs, key, value)
        return value

    def match(self, compiled, query):
        with self._lock:
            self._ensure_open()
            before = self.stats
            self._stats["match_calls"] += 1
            result = {"applicable": False, "sites": [], "reasons": [], "audit": {},
                      "proof_output_policy": "canonical_projection_labels"}
            if not compiled.get("supported"):
                result["reasons"] = ["unsupported_source_pattern"]
                result["audit"] = {k: self._stats[k] - before.get(k, 0) for k in self._stats}
                return result
            try:
                prepared = self._variants(query["sql"], query["schema"])
                had_structure, had_proof, budget_hit = False, False, False
                # Count rejected prefixes too. Counting only completed joins
                # leaves an exponential search when the final binding fails.
                # Derive the work bound from the existing public limits so
                # snapshots need no separate hidden search configuration.
                join_limit = self.max_combinations * self.max_candidates
                join_steps, join_budget_hit = 0, False
                for variant in prepared["variants"]:
                    options = []
                    for pattern in compiled["patterns"]:
                        candidates = []
                        names = ("selected", "alternate", "canonical")
                        for item in variant["nodes"]:
                            self._stats["candidate_nodes"] += 1
                            for orientation in names:
                                bindings = {}
                                if self._match(pattern[orientation], item["node"], bindings):
                                    candidate = {"path": item["path"], "orientation": orientation,
                                                 "bindings": bindings, "pattern": pattern}
                                    if not any(c["path"] == candidate["path"] and c["orientation"] == orientation for c in candidates):
                                        candidates.append(candidate)
                            if len(candidates) >= self.max_candidates:
                                budget_hit = True
                                break
                        options.append(candidates)
                    if any(not choices for choices in options):
                        continue
                    had_structure = True
                    attempts = [0]
                    def combinations(index, chosen, bindings):
                        nonlocal join_steps, join_budget_hit, budget_hit
                        if join_budget_hit:
                            return
                        if attempts[0] >= self.max_combinations:
                            return
                        if index == len(options):
                            attempts[0] += 1
                            self._stats["combinations"] += 1
                            yield chosen, bindings
                            return
                        for candidate in options[index]:
                            if join_steps >= join_limit:
                                join_budget_hit = budget_hit = True
                                self._stats["join_budget_exhaustions"] += 1
                                return
                            join_steps += 1
                            self._stats["join_steps"] += 1
                            path = candidate["path"]
                            if any(path[:len(c["path"])] == c["path"] or c["path"][:len(path)] == path for c in chosen):
                                continue
                            merged = dict(bindings)
                            if any(k in merged and _term(merged[k]) != _term(v) for k, v in candidate["bindings"].items()):
                                continue
                            merged.update(candidate["bindings"])
                            yield from combinations(index + 1, chosen + [candidate], merged)
                            if join_budget_hit:
                                return
                    for chosen, bindings in combinations(0, [], {}):
                        try:
                            # A third-form match must be equivalent to BOTH
                            # source representations. Otherwise selected->same
                            # identity could conceal an unsafe counterpart.
                            branches = ("selected", "alternate") if any(c["orientation"] == "canonical" for c in chosen) else ("selected",)
                            proofs = []
                            for canonical_side in branches:
                                candidate_tree = variant["tree"].copy()
                                for candidate in chosen:
                                    side = (canonical_side if candidate["orientation"] == "canonical" else
                                            "alternate" if candidate["orientation"] == "selected" else "selected")
                                    replacement = self._substitute(candidate["pattern"][side], bindings)
                                    node = _at(candidate_tree, candidate["path"])
                                    if not candidate["path"]:
                                        candidate_tree = replacement
                                    else:
                                        node.replace(replacement)
                                proofs.append(self._proof(query, candidate_tree))
                            had_proof = True
                        except (KeyError, ValueError, TypeError):
                            continue
                        if all(proof["equivalent"] for proof in proofs):
                            self._stats["matched_sites"] += len(chosen)
                            result.update(applicable=True, sites=[{"path": list(c["path"]),
                                "representation": c["orientation"], "query_variant": variant["variant"]}
                                for c in chosen], certificate=proofs[-1]["certificate"],
                                verification_certificates=[proof["certificate"] for proof in proofs])
                            break
                    if result["applicable"]:
                        break
                    if join_budget_hit:
                        break
                    if attempts[0] >= self.max_combinations:
                        budget_hit = True
                if not result["applicable"]:
                    if budget_hit:
                        # Exhaustion is incomplete evidence, never a proof of
                        # mismatch or of an unbound counterpart parameter.
                        result["reasons"] = ["matching_budget_reached"]
                        result["search_complete"] = False
                    else:
                        result["reasons"] = (["unverified_equivalence"] if had_proof else ["structural_or_type_mismatch"])
                        if had_structure and not had_proof:
                            result["reasons"].append("unbound_counterpart_parameter")
            except Exception as exc:
                result["reasons"] = ["unsupported_query", type(exc).__name__]
            result["audit"] = {k: self._stats[k] - before.get(k, 0) for k in self._stats}
            return result

    def clear_caches(self):
        with self._lock:
            self._prepared.clear()
            self._proofs.clear()
            for checker in self._checkers.values():
                checker.close()
            self._checkers.clear()

    def close(self):
        with self._lock:
            if not self._closed:
                self.clear_caches()
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
