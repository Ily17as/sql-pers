"""Query-specific lifecycle frontier over frozen source-grounded selectors."""
from collections import Counter, OrderedDict, defaultdict, deque
from copy import deepcopy
from threading import RLock

from applicability_stage_v1.context import canonical, public_memory, precedence

from .coverage import CoverageEngine


VERSION = 'sql-memory-lifecycle-context-1'
_EMPTY = '{"memories":[]}'


def _key(value):
    return tuple(value)


def _overlap(left, right):
    left, right = tuple(left), tuple(right)
    return left == right or left[:len(right)] == right or right[:len(left)] == left


def _selected(unit):
    if '_selected_terms' not in unit:
        unit['_selected_terms'] = {tuple(item['path']): canonical(item['term']) for item in unit['selected']}
    return unit['_selected_terms']


def _unit_id(unit):
    return unit.get('id') or canonical([unit['paths'], unit['selected']])


class FrontierUnavailable(ValueError):
    pass


class LifecycleSelector:
    def __init__(self, policy, *, max_cache=128, coverage=None, max_frontier_work=100000):
        if type(max_cache) is not int or not 0 <= max_cache <= 4096:
            raise ValueError('Invalid lifecycle result-cache capacity')
        if type(max_frontier_work) is not int or not 1 <= max_frontier_work <= 1000000:
            raise ValueError('Invalid lifecycle frontier work budget')
        self.policy, self.max_cache = policy, max_cache
        self.max_frontier_work = max_frontier_work
        self.coverage = CoverageEngine() if coverage is None else coverage
        self._owns_coverage = coverage is None
        self._cache = OrderedDict()
        self._seen_revision = None
        self._stats = Counter()
        self._closed = False
        self._lock = RLock()

    @property
    def stats(self):
        return {**dict(self._stats), 'result_cache_entries': len(self._cache),
                **{'coverage_' + k: v for k, v in self.coverage.stats.items()}}

    def _ensure_open(self):
        if self._closed:
            raise ValueError('Lifecycle selector is closed')

    @staticmethod
    def _eligible(record, query, closed_tasks, *, ignore_admission=False):
        from .policy import boundary_matches
        entry = record['entry']
        if entry['user_id'] != query['user_id']:
            return False
        if not ignore_admission and record['admission'] != 'eligible':
            return False
        if entry.get('status') != 'active' or entry.get('conditions') or entry.get('reasons'):
            return False
        if query['time'] < record.get('created_time', 0):
            return False
        boundary = {'scope': entry['scope'], 'project': entry['project'], 'task_id': entry['task_id'],
                    'expires_at': entry.get('expires_at')}
        if entry['lifetime'] == 'current_task':
            boundary['scope'] = 'task'
        if record.get('task_instance_id') is not None:
            boundary['task_instance_id'] = record['task_instance_id']
        return boundary_matches(boundary, query, owner=entry['user_id'], closed_tasks=closed_tasks)

    @staticmethod
    def _edge_applies(edge, query, closed_tasks):
        from .policy import boundary_matches
        if not edge.get('active', True) or query['time'] < edge.get('effective_from', 0):
            return False
        target = edge.get('to_key') or edge.get('target_key')
        owner = target[0] if target else query['user_id']
        return boundary_matches(edge['boundary'], query, owner=owner, closed_tasks=closed_tasks)

    def _frontier(self, query):
        used = 0
        def work(amount=1):
            nonlocal used
            if used + amount > self.max_frontier_work:
                self._stats['frontier_budget_exhaustions'] += 1
                raise FrontierUnavailable('frontier_work_budget')
            used += amount
            self._stats['frontier_work_steps'] += amount

        state = self.policy.candidate_records(query)
        self._stats['candidate_state_reads'] += 1
        records = {_key(record.get('key', [record['entry']['user_id'], record['entry']['id']])): record
                   for record in state['records']}
        self._stats['candidate_records'] += len(records)
        work(len(records))
        closed = state.get('closed_tasks', [])
        eligible = {key for key, record in records.items() if self._eligible(record, query, closed)}
        aliases = {'supersedes': 'replace', 'overrides': 'override', 'revokes': 'revoke',
                   'exception_to_avoid': 'exception', 'add_acceptable': 'add'}
        edges = []
        anchors = set()
        for original in state.get('edges', []):
            work()
            self._stats['edges_examined'] += 1
            edge = deepcopy(original)
            edge['kind'] = aliases.get(edge['kind'], edge['kind'])
            if not self._edge_applies(edge, query, closed):
                continue
            source = edge.get('from_key')
            source = _key(source) if source is not None else None
            target = edge.get('to_key') or edge.get('target_key')
            target = _key(target) if target is not None else None
            if target not in records:
                continue
            if edge['kind'] in {'override', 'exception', 'add'} and source not in eligible:
                continue
            if edge['kind'] == 'replace':
                # A revocation of B does not revoke the historical evidence
                # that A was replaced by B. Source withdrawal does.
                if source not in records or not self._eligible(records[source], query, closed, ignore_admission=True):
                    continue
                anchors.add(source)
            edges.append({**edge, 'source': source, 'target': target})
        needed = eligible | anchors
        matched, decisions = {}, []
        query_keys = self.coverage.query_keys(query) if needed else set()
        for key in sorted(needed):
            work()
            record = records[key]
            if record.get('residency') == 'cold':
                self._stats['logical_cold_materializations'] += 1
                self._stats['logical_cold_payload_bytes'] += len(canonical(record['entry']).encode())
            compiled = self.coverage.compile(record['entry'])
            if not compiled.get('supported'):
                raise FrontierUnavailable('unsupported_source_pattern')
            coarse = {tuple(k) for k in compiled.get('index_keys', [])}
            if coarse and ('*', None) not in coarse and not coarse & query_keys:
                self._stats['coarse_rejections'] += 1
                matched[key] = []
                continue
            result = self.coverage.match_all(compiled, query)
            if not result['available'] or not result['complete']:
                raise FrontierUnavailable(result.get('error') or 'coverage_unavailable')
            matched[key] = result['units']
        remaining = {key: deepcopy(matched.get(key, [])) for key in eligible}
        additive = defaultdict(set)
        for edge in edges:
            source, target, kind = edge['source'], edge['target'], edge['kind']
            if kind == 'add':
                additive[source].add(target)
                additive[target].add(source)
                continue
            if target not in remaining:
                continue
            if kind == 'revoke':
                if remaining[target]:
                    decisions.append({'rule_id': target[1], 'decision': 'revoked_in_region'})
                remaining[target] = []
                continue
            if kind not in {'replace', 'override', 'exception'}:
                continue
            source_units = matched.get(source, [])
            source_paths = {tuple(path) for unit in source_units for path in unit['paths']}
            retained = []
            for unit in remaining[target]:
                work()
                paths = {tuple(path) for path in unit['paths']}
                touched = set()
                for path in paths:
                    for other in source_paths:
                        work()
                        if _overlap(path, other):
                            touched.add(path)
                            break
                if not touched:
                    retained.append(unit)
                    continue
                if touched != paths or not paths <= source_paths:
                    raise FrontierUnavailable('partial_joint_or_unknown_overlap')
                if kind == 'exception':
                    # Permission for a different positive spelling must not
                    # erase an unrelated ban at the same structural site.
                    old_terms = _selected(unit)
                    new_terms = {path: term for other in source_units for path, term in _selected(other).items()}
                    if any(new_terms.get(path) != old_terms[path] for path in paths):
                        raise FrontierUnavailable('exception_form_mismatch')
                decisions.append({'rule_id': target[1], 'by_rule_id': source[1],
                                  'decision': kind, 'paths': [list(p) for p in sorted(paths, key=canonical)]})
            remaining[target] = retained

        def add_connected(left, right):
            queue, seen = deque([left]), {left}
            while queue:
                work()
                current = queue.popleft()
                if current == right:
                    return True
                for other in additive.get(current, ()):
                    work()
                    self._stats['additive_edges_traversed'] += 1
                    if other not in seen:
                        seen.add(other); queue.append(other)
            return False

        removals = defaultdict(set)
        acceptance = defaultdict(set)
        keys = sorted(key for key, units in remaining.items() if units)
        for i, left in enumerate(keys):
            for right in keys[i + 1:]:
                work()
                for a in remaining[left]:
                    ta = _selected(a)
                    for b in remaining[right]:
                        work()
                        tb = _selected(b)
                        shared = set(ta) & set(tb)
                        if not shared:
                            continue
                        self._stats['frontier_pairs_examined'] += 1
                        action_a = records[left]['entry']['action']
                        action_b = records[right]['entry']['action']
                        same = all(ta[path] == tb[path] for path in shared)
                        if action_a == action_b == 'choose':
                            if add_connected(left, right):
                                acceptance[left].update(shared); acceptance[right].update(shared)
                            elif not same:
                                removals[left].add(_unit_id(a)); removals[right].add(_unit_id(b))
                                decisions.append({'rule_id': left[1], 'other_rule_id': right[1],
                                                  'decision': 'conflicting_choices'})
                        elif action_a != action_b and same:
                            positive, unit = (left, a) if action_a == 'choose' else (right, b)
                            removals[positive].add(_unit_id(unit))
                            decisions.append({'rule_id': positive[1], 'decision': 'blocked_by_constraint'})
        views = []
        for key in keys:
            units = [unit for unit in remaining[key] if _unit_id(unit) not in removals[key]]
            paths = {tuple(path) for unit in units for path in unit['paths']}
            if not paths:
                continue
            entry = public_memory(records[key]['entry'])
            entry['effective_sites'] = [{'path': list(path), 'acceptance':
                                        'acceptable_set' if path in acceptance[key] else 'default'}
                                       for path in sorted(paths, key=canonical)]
            modes = {site['acceptance'] for site in entry['effective_sites']}
            entry['acceptance'] = next(iter(modes)) if len(modes) == 1 else 'mixed'
            views.append(entry)
        return views, decisions, state.get('audit', {})

    @staticmethod
    def _context(entries, budget):
        if type(budget) is not int or not len(_EMPTY.encode()) <= budget <= 16 * 1024 * 1024:
            raise ValueError('Invalid lifecycle context byte budget')
        ordered = sorted(entries, key=precedence)
        payloads, selected, omitted, missing_negative = [], [], [], []
        used = len(_EMPTY.encode())
        for entry in ordered:
            if entry['action'] == 'choose' and missing_negative:
                omitted.append({'id': entry['id'], 'reason': 'withheld_without_constraint'})
                continue
            payload = canonical(entry)
            cost = len(payload.encode()) + bool(payloads)
            if used + cost > budget:
                omitted.append({'id': entry['id'], 'reason': 'context_budget'})
                if entry['action'] == 'avoid':
                    missing_negative.append(entry['id'])
                continue
            payloads.append(payload); selected.append(entry['id']); used += cost
        text = '{"memories":[' + ','.join(payloads) + ']}'
        assert len(text.encode()) == used
        return {'selected_ids': selected, 'pre_budget_ids': [entry['id'] for entry in ordered],
                'context': text, 'context_bytes': used, 'omitted': omitted,
                'missing_negative_ids': missing_negative}

    def select(self, query, *, context_budget=65536, use_cache=True):
        from .contract import validate_query
        with self._lock:
            self._ensure_open()
            self._stats['lookups'] += 1
            before = self.stats
            try:
                query = validate_query(query)
                revision = self.policy.revision
                if self._seen_revision != revision:
                    if self._seen_revision is not None:
                        self._stats['global_revision_invalidations'] += 1
                        self._stats['results_invalidated'] += len(self._cache)
                    self._cache.clear(); self._seen_revision = revision
                cache_key = canonical([query, revision, context_budget])
                if use_cache and cache_key in self._cache:
                    self._stats['cache_hits'] += 1
                    self._cache.move_to_end(cache_key)
                    result = deepcopy(self._cache[cache_key])
                    result['audit'] = {'cache_hit': True, 'revision': revision}
                    return result
                self._stats['cache_misses'] += 1
                entries, decisions, policy_audit = self._frontier(query)
                formatted = self._context(entries, context_budget)
                selected = set(formatted['selected_ids'])
                result = {'version': VERSION, 'available': True, 'error': None,
                          **formatted, 'decisions': decisions,
                          'effective_sites': {entry['id']: [site['path'] for site in entry['effective_sites']]
                                              for entry in entries if entry['id'] in selected}}
                result['audit'] = {'cache_hit': False, 'revision': revision,
                                   'policy_candidates': deepcopy(policy_audit),
                                   'work': {k: v - before.get(k, 0) for k, v in self.stats.items()
                                            if type(v) is int}}
                if use_cache and self.max_cache:
                    self._cache[cache_key] = deepcopy(result)
                    if len(self._cache) > self.max_cache:
                        self._cache.popitem(last=False); self._stats['cache_evictions'] += 1
                return result
            except Exception as exc:
                self._stats['lookup_errors'] += 1
                return {'version': VERSION, 'available': False,
                        'error': str(exc) if isinstance(exc, FrontierUnavailable) else type(exc).__name__,
                        'selected_ids': [], 'pre_budget_ids': [], 'context': _EMPTY,
                        'context_bytes': len(_EMPTY.encode()), 'omitted': [], 'missing_negative_ids': [],
                        'decisions': [], 'effective_sites': {},
                        'audit': {'cache_hit': False, 'revision': getattr(self.policy, 'revision', None)}}

    def clear_caches(self, *, include_compiled=False):
        with self._lock:
            self._ensure_open()
            self._cache.clear()
            self.coverage.clear_caches(include_compiled=include_compiled)

    def close(self):
        with self._lock:
            if not self._closed:
                self._cache.clear()
                if self._owns_coverage:
                    self.coverage.close()
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


LifecycleServer = LifecycleSelector
