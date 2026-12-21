"""Instance-local LRU of evidence produced by the frozen semantic checker."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
import sys
from threading import RLock


_FROZEN_SOURCE = Path(__file__).resolve().parents[1] / "SQL_Content_Graph_Experiment" / "source"
if str(_FROZEN_SOURCE) not in sys.path:
    sys.path.insert(0, str(_FROZEN_SOURCE))
from semantic_effect import SemanticChecker


def _storage_size(value):
    """Conservative size of built-in evidence containers, counting shared parts repeatedly."""
    own = sys.getsizeof(value)
    if isinstance(value, dict):
        return own + sum(_storage_size(key) + _storage_size(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return own + sum(_storage_size(item) for item in value)
    return own


class CachedSemanticChecker:
    """Keep ordered SQL pairs within one privately owned checker environment.

    The returned audit describes how the evidence was established. Counters in
    stats report actual database work across calls, including cache misses.
    """

    def __init__(self, schema, fixtures, capacity=128, config=None, *, max_bytes=8 * 1024 * 1024):
        if type(capacity) is not int or capacity < 0:
            raise ValueError("capacity must be a nonnegative integer")
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError("max_bytes must be a nonnegative integer")
        # The frozen checker makes private copies of schema, fixtures and bounds.
        self._checker = SemanticChecker(schema, fixtures, config)
        self._capacity = capacity
        self._max_bytes = max_bytes
        self._entries = OrderedDict()
        self._size_bytes = 0
        self._counts = dict(hits=0, misses=0, evictions=0, query_executions=0,
                            fixtures_checked=0, binder_checks=0)
        self._lock = RLock()

    @property
    def stats(self):
        with self._lock:
            return dict(self._counts, size=len(self._entries), capacity=self._capacity,
                        size_bytes=self._size_bytes, max_bytes=self._max_bytes)

    def compare(self, before_sql, after_sql, ordered=False):
        # Avoid bool/int key aliasing; invalid inputs follow checker error handling.
        usable = (self._capacity > 0 and self._max_bytes > 0 and type(before_sql) is str
                  and type(after_sql) is str and type(ordered) is bool)
        key = (before_sql, after_sql, ordered)
        with self._lock:
            if usable and key in self._entries:
                self._counts["hits"] += 1
                self._entries.move_to_end(key)
                return deepcopy(self._entries[key][0])

            self._counts["misses"] += 1
            result = self._checker.compare(before_sql, after_sql, ordered=ordered)
            audit = result["audit"]
            self._counts["query_executions"] += audit["query_executions"]
            self._counts["fixtures_checked"] += audit["fixtures_checked"]
            self._counts["binder_checks"] += audit["binding"]["binder_checks"]

            # A completed finite comparison may have no equivalence certificate.
            # Timeouts, failed checks and exceptions must be retried on the next call.
            complete = result["status"] in {"equivalent", "result_changing"} or (
                result["status"] == "unresolved" and result["reason"] == "no_supported_equivalence_certificate")
            if usable and complete:
                size = _storage_size(key) + _storage_size(result)
                if size <= self._max_bytes:
                    while len(self._entries) >= self._capacity or self._size_bytes + size > self._max_bytes:
                        _, (_, removed_size) = self._entries.popitem(last=False)
                        self._size_bytes -= removed_size
                        self._counts["evictions"] += 1
                    self._entries[key] = (deepcopy(result), size)
                    self._size_bytes += size
            return result

    def close(self):
        with self._lock:
            self._entries.clear()
            self._size_bytes = 0
            self._checker.close()
