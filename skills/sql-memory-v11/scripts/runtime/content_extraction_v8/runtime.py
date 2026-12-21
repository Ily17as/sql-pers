"""Bounded reuse of successful fixed-environment operations in the SQL extractor."""
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
import json
import sys
from threading import Condition, Lock, Thread
from time import monotonic

from sqlglot import exp

from content_extraction_v2.comparison_cache import _storage_size
from content_extraction_v5.pipeline import EventCache
from legacy_rewrite_memory import _key
from semantic_effect import _encoded
from typed_rewrite_memory import _term


EVENT_BYTES = 512 * 1024
SPLIT_BYTES = 1024 * 1024


class QueryDeadline:
    """One sleeping watchdog per active checker; the deadline is per statement."""

    def __init__(self):
        self.condition = Condition()
        self.executing = Lock()
        self.connection = self.thread = None
        self.closed = False

    def _watch(self):
        with self.condition:
            while not self.closed:
                if self.connection is None:
                    self.condition.wait()
                    continue
                remaining = self.deadline - monotonic()
                if remaining > 0:
                    self.condition.wait(remaining)
                else:
                    # expire and disarm atomically, before another statement can start
                    self.connection.interrupt()
                    self.connection = None

    @contextmanager
    def running(self, connection, timeout_ms):
        with self.executing:
            with self.condition:
                if self.closed:
                    raise ValueError("SQL deadline monitor is closed")
                if self.thread is None:
                    self.thread = Thread(target=self._watch, daemon=True)
                    self.thread.start()
                self.connection = connection
                self.deadline = monotonic() + timeout_ms / 1000
                self.condition.notify()
            try:
                yield
            finally:
                with self.condition:
                    self.connection = None
                    self.condition.notify()

    def close(self):
        with self.executing, self.condition:
            self.closed = True
            self.condition.notify()
        if self.thread is not None:
            self.thread.join()


class EventMemo:
    """One budget for fixture outputs, schema descriptions and resolved types."""

    def __init__(self):
        self.items = {}
        self.size_bytes = 0

    def put(self, key, value):
        # The type map's small category sets contain shared primitive names.
        size = _storage_size(key) + _storage_size(value) + 128
        if self.size_bytes + size <= EVENT_BYTES:
            self.items[key] = value
            self.size_bytes += size


class CachedBinder:
    """The splitter and checker bind to independent copies of the same schema."""

    def __init__(self, binder, runtime):
        self.binder = binder
        self.runtime = runtime
        self.physical_describes = 0
        self.physical_types = 0

    def __getattr__(self, name):
        return getattr(self.binder, name)

    def _describe(self, sql, audit):
        memo = self.runtime.event_memo
        key = ("describe", sql)
        if memo is not None and key in memo.items:
            audit["binder_checks"] += 1
            return deepcopy(memo.items[key])
        self.physical_describes += 1
        result = self.binder._describe(sql, audit)
        if memo is not None:
            memo.put(key, deepcopy(result))
        return result

    def _types(self, tree, audit):
        memo = self.runtime.event_memo
        if memo is None:
            self.physical_types += 1
            return self.binder._types(tree, audit)
        # Equality here is the typed memory's full tree representation. A node
        # can retain its object identity after a CASE normalization changes it.
        key = ("types", _key(_term(tree)))
        if key in memo.items:
            audit["type_resolution_checks"] += 1
            return deepcopy(memo.items[key])
        self.physical_types += 1
        result = self.binder._types(tree, audit)
        memo.put(key, deepcopy(result))
        return result


class CheckerRuntime:
    """Extend event-local reuse to validated partial queries as well as endpoints."""

    def __init__(self, *args, **kwargs):
        self.event_memo = None
        self.event_peak_bytes = 0
        self.deadlines = QueryDeadline()
        super().__init__(*args, **kwargs)
        self.binder = CachedBinder(self.binder, self)

    @contextmanager
    def correction(self, event):
        with super().correction(event):
            self.event_memo = EventMemo()
            try:
                yield
            finally:
                self.event_peak_bytes = max(self.event_peak_bytes, self.event_memo.size_bytes)
                self.event_memo = None

    def _execute(self, sql, fixture, audit):
        memo = self.event_memo
        if memo is None or id(fixture) not in self.fixed_ids:
            return self._run_query(sql, fixture, audit)
        key = ("output", fixture["id"], sql)
        if key in memo.items:
            self.memo_hits += 1
            audit["query_executions"] += 1
            return deepcopy(memo.items[key])
        result = self._run_query(sql, fixture, audit)
        if len(result["rows"]) <= 64:
            memo.put(key, deepcopy(result))
        return result

    def _run_query(self, sql, fixture, audit):
        connection = self._connection(fixture)
        with self.deadlines.running(connection, self.config["query_timeout_ms"]):
            audit["query_executions"] += 1
            cursor = connection.execute(sql)
            columns = [[col[0], str(col[1])] for col in cursor.description]
            rows = cursor.fetchmany(self.config["max_output_rows"] + 1)
            if len(rows) > self.config["max_output_rows"]:
                raise ValueError("Query output row bound exceeded")
            return {"columns": columns, "rows": [_encoded(row) for row in rows]}

    def _normalize(self, tree, audit):
        # All five frozen normalizations require at least one of these shapes:
        # Boolean IS, CASE null-fill, literal Boolean THEN, absent or NULL ELSE.
        for node in tree.walk():
            if isinstance(node, exp.Is) and isinstance(node.expression, exp.Boolean):
                break
            if isinstance(node, exp.Case):
                arms = node.args.get("ifs", ())
                if (node.args.get("default") is None or isinstance(node.args["default"], exp.Null)
                        or any(isinstance(arm.this, exp.Is) or isinstance(arm.args.get("true"), exp.Boolean)
                               for arm in arms)):
                    break
        else:
            # Retain exactly the original qualification/type-validation gate.
            self.binder._types(tree, audit["binding"])
            return tree.copy(), []
        return super()._normalize(tree, audit)

    def close(self):
        self.deadlines.close()
        super().close()


class SplitCache:
    """Keep JSON-shaped, successfully bound structural splits in an instance LRU."""

    def __init__(self, splitter, runtime, capacity):
        self.splitter = splitter
        self.binder = CachedBinder(splitter.binder, runtime)
        splitter.binder = self.binder
        self.capacity = capacity
        self.entries = OrderedDict()
        self.size_bytes = self.peak_bytes = self.hits = 0

    def split(self, before, after):
        if not self.capacity or type(before) is not str or type(after) is not str:
            return self.splitter.split(before, after)
        key = (before, after)
        found = self.entries.get(key)
        if found is not None:
            self.hits += 1
            self.entries.move_to_end(key)
            return json.loads(found[0])
        split = self.splitter.split(before, after)
        if split["audit"]["binding_failures"]:
            return split
        data = json.dumps(split, separators=(",", ":"), allow_nan=False).encode()
        # Charge strings, serialized data and per-entry container overhead.
        size = _storage_size(key) + sys.getsizeof(data) + 256
        if size <= SPLIT_BYTES:
            while len(self.entries) >= self.capacity or self.size_bytes + size > SPLIT_BYTES:
                _, (_, removed) = self.entries.popitem(last=False)
                self.size_bytes -= removed
            self.entries[key] = (data, size)
            self.size_bytes += size
            self.peak_bytes = max(self.peak_bytes, self.size_bytes)
        return split

    def close(self):
        self.entries.clear()
        self.size_bytes = 0
        self.splitter.close()


class RuntimeCache(EventCache):
    def __init__(self, pairs, runtime, splitter):
        super().__init__(pairs, runtime)
        self.splitter = splitter

    @property
    def stats(self):
        with self.pairs._lock:
            stats = super().stats
            physical = self.runtime.binder.physical_describes
            split_binds = self.splitter.binder.physical_describes
            stats.update(binder_checks=physical, splitter_binder_checks=split_binds,
                         total_binder_checks=physical + split_binds,
                         type_resolutions=self.runtime.binder.physical_types,
                         split_cache_hits=self.splitter.hits, split_cache_bytes=self.splitter.size_bytes,
                         split_cache_peak_bytes=self.splitter.peak_bytes,
                         event_memo_peak_bytes=self.runtime.event_peak_bytes)
            return stats
