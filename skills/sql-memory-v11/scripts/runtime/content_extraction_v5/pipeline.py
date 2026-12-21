"""Scoped SQL proofs with bounded reuse of work within a single correction."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import sys

from sqlglot import exp

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
from content_extraction_v2.comparison_cache import _storage_size
from content_extraction_v4.pipeline import ContentPipeline as PreviousPipeline, WitnessChecked
from content_extraction_v5.properties import ScopedChecker
from semantic_effect import ALLOWED_FUNCTIONS, FORBIDDEN_NODES, PARSE_DEFAULTS, _parse


class EvaluationChecker(ScopedChecker):
    """Reuse only successfully validated trees and immutable fixed-fixture outputs."""

    def __init__(self, schema, fixtures, config=None):
        super().__init__(schema, fixtures, config)
        self.fixed_ids = {id(f) for f in self.fixtures}
        self.trees = self.outputs = None
        self.memo_hits = 0

    @contextmanager
    def correction(self, event):
        self.trees, self.outputs = {}, {}
        self.endpoints = (event.get("before_sql"), event.get("after_sql"))
        self.output_bytes = 0
        try:
            yield
        finally:
            self.trees = self.outputs = self.endpoints = None

    def _checked_parse(self, sql):
        if self.trees is not None and isinstance(sql, str) and sql in self.trees:
            return self.trees[sql].copy()
        # The frozen input gate has no extension hook. Keep its checks and
        # admit SQLGlot's deterministic binary AND in addition to its allowlist.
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

    def _execute(self, sql, fixture, audit):
        if self.outputs is None or sql not in self.endpoints or id(fixture) not in self.fixed_ids:
            return super()._execute(sql, fixture, audit)
        key = (sql, fixture["id"])
        if key in self.outputs:
            # Evidence retains the standalone work required to reproduce the pair.
            # Actual physical executions across calls are reported by EventCache.
            self.memo_hits += 1
            audit["query_executions"] += 1
            return deepcopy(self.outputs[key])
        result = super()._execute(sql, fixture, audit)
        if self.output_bytes < 256 * 1024 and len(result["rows"]) <= 64:
            size = _storage_size(result) + _storage_size(key)
            if self.output_bytes + size <= 256 * 1024:
                self.outputs[key] = deepcopy(result)
                self.output_bytes += size
        return result


class EventCache:
    def __init__(self, pairs, runtime):
        self.pairs = pairs
        self.runtime = runtime

    @property
    def stats(self):
        with self.pairs._lock:
            stats = self.pairs.stats
            stats["fixture_output_reuses"] = self.runtime.memo_hits
            stats["query_executions"] -= self.runtime.memo_hits
            return stats

    def compare(self, before_sql, after_sql, ordered=False):
        return self.pairs.compare(before_sql, after_sql, ordered)

    def close(self):
        self.pairs.close()


class ContentPipeline(PreviousPipeline):
    def __init__(self, schema, fixtures, *, properties=True, witnesses=True, cache_size=128,
                 reuse_within_event=True):
        if type(reuse_within_event) is not bool:
            raise ValueError("reuse_within_event must be Boolean")
        if type(properties) is not bool:
            raise ValueError("properties must be Boolean")
        fixtures = list(fixtures)
        super().__init__(schema, fixtures, properties=False, witnesses=witnesses, cache_size=cache_size)
        self.reuse_within_event = properties and reuse_within_event and cache_size > 0
        if properties:
            try:
                checker = EvaluationChecker(schema, fixtures)
            except Exception:
                self.close()
                raise
            self.checker._checker.close()
            self.checker._checker = WitnessChecked(checker) if witnesses else checker
            self.checker = EventCache(self.checker, checker)

    def analyze(self, event):
        if not self.reuse_within_event:
            return super().analyze(event)
        # Keep the checker's temporary memo isolated, including for concurrent callers.
        with self.checker.pairs._lock, self.checker.runtime.correction(event):
            return super().analyze(event)
