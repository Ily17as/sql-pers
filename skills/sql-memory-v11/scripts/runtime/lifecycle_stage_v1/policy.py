"""Versioned lifecycle deltas over source-grounded memory; no inference.

The profile_scan control deliberately copies/scans the whole current profile.
It is a deterministic implementation control, not an LLM profile experiment.
"""
from collections import Counter, OrderedDict, defaultdict
from copy import deepcopy
from itertools import chain
from threading import RLock

from applicability_stage_v1.patterns import PatternEngine
from applicability_stage_v1.contract import validate_entry

from .contract import canonical, digest, qualified_source_id, validate_event

VERSION = 'sql-memory-lifecycle-policy-1'


def boundary_for(entry, task_instance_id=None, *, starts_at=0):
    scope = 'task' if entry['lifetime'] == 'current_task' else entry['scope']
    value = {'scope': scope, 'project': entry['project'], 'task_id': entry['task_id'],
             'starts_at': starts_at, 'expires_at': entry.get('expires_at')}
    if task_instance_id is not None:
        value['task_instance_id'] = task_instance_id
    return value


def boundary_matches(boundary, query, owner=None, closed_tasks=()):
    """Check concrete scope/time, preserving closed task-instance identity."""
    if owner is not None and query.get('user_id') != owner:
        return False
    scope = boundary.get('scope')
    if scope not in {'user', 'project', 'task'}:
        return False
    if query.get('time', 0) < boundary.get('starts_at', boundary.get('effective_from', 0)):
        return False
    expiry = boundary.get('expires_at')
    if expiry is not None and query.get('time', 0) >= expiry:
        return False
    if scope != 'user' and boundary.get('project') != query.get('project'):
        return False
    if scope == 'task':
        if boundary.get('task_id') != query.get('task_id'):
            return False
        instance = boundary.get('task_instance_id')
        if instance is not None and query.get('task_instance_id') != instance:
            return False
        for item in closed_tasks:
            if (item.get('user_id') == query.get('user_id')
                    and item.get('project') == boundary.get('project')
                    and item.get('task_id') == boundary.get('task_id')
                    and (instance is None or item.get('task_instance_id') == instance)
                    and query.get('time', 0) >= item.get('time', 0)):
                return False
    return True


def boundary_contains(outer, inner):
    """Prove containment for the finite supported concrete scope language."""
    ranks = {'user': 0, 'project': 1, 'task': 2}
    if outer.get('scope') not in ranks or inner.get('scope') not in ranks:
        return False
    if ranks[outer['scope']] > ranks[inner['scope']]:
        return False
    if outer['scope'] != 'user' and outer.get('project') != inner.get('project'):
        return False
    if outer['scope'] == 'task':
        if outer.get('task_id') != inner.get('task_id'):
            return False
        if (outer.get('task_instance_id') is not None
                and outer.get('task_instance_id') != inner.get('task_instance_id')):
            return False
    if outer.get('starts_at', 0) > inner.get('starts_at', 0):
        return False
    expiry, end = outer.get('expires_at'), inner.get('expires_at')
    return expiry is None or (end is not None and expiry >= end)


def _intersects(left, right):
    if left.get('scope') == 'unknown' or right.get('scope') == 'unknown':
        return False
    if left['scope'] != 'user' and right['scope'] != 'user' and left['project'] != right['project']:
        return False
    if left['scope'] == right['scope'] == 'task':
        if left['task_id'] != right['task_id']:
            return False
        if (left.get('task_instance_id') is not None and right.get('task_instance_id') is not None
                and left['task_instance_id'] != right['task_instance_id']):
            return False
    start = max(left.get('starts_at', 0), right.get('starts_at', 0))
    ends = [x['expires_at'] for x in (left, right) if x.get('expires_at') is not None]
    return not ends or start < min(ends)


def _pattern_signature(compiled):
    """Relation identity only; serving retains original literal/type guards.

    Explicit relations may connect witnessed literal variants. They may not
    connect unrelated observed columns, types, bindings, or joint structures.
    """
    holes, domains = {}, {}

    def norm(value):
        if isinstance(value, list):
            return [norm(item) for item in value]
        if not isinstance(value, dict):
            return value
        if value.get('t') == 'hole':
            if value.get('literal_only'):
                return {'literal': sorted(value['types'])}
            identity = holes.setdefault(value['id'], 'c' + str(len(holes)))
            domains[identity] = {'names': set(value.get('column_names', [])), 'types': set(value.get('types', []))}
            return {'column': identity, 'types': sorted(value.get('types', []))}
        if value.get('t') == 'expr':
            name, args = value.get('n'), value.get('a', {})
            if name == 'Literal':
                return {'literal': ['text' if args.get('is_string') else 'numeric']}
            if name in {'Boolean', 'Null'}:
                return {'literal': ['boolean' if name == 'Boolean' else 'null']}
            if name == 'Neg' and isinstance(args.get('this'), dict) and args['this'].get('n') == 'Literal':
                return {'literal': ['numeric']}
        return {key: norm(item) for key, item in value.items()}

    pairs, selected = [], []
    for pattern in compiled['patterns']:
        first, second = norm(pattern['selected']), norm(pattern['alternate'])
        selected.append(first)
        pairs.append(sorted([first, second], key=canonical))
    return {'family': canonical(pairs), 'choice': canonical(selected), 'columns': domains}


class LifecyclePolicy:
    def __init__(self, *, mode='incremental', max_records=4096, max_events=16384,
                 max_edges=32768, max_work=65536):
        if mode not in {'incremental', 'profile_scan'}:
            raise ValueError('Unknown lifecycle mode')
        for value, maximum in [(max_records, 10000), (max_events, 100000),
                               (max_edges, 100000), (max_work, 1000000)]:
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError('Invalid lifecycle capacity')
        self.mode, self.max_records, self.max_events = mode, max_records, max_events
        self.max_edges, self.max_work = max_edges, max_work
        self._records, self._edges, self._cold = {}, {}, {}
        self._sources, self._source_refs, self._source_alive = {}, {}, {}
        self._source_index, self._edge_source_index = defaultdict(set), defaultdict(set)
        self._owner_index, self._owner_edges, self._incoming = defaultdict(set), defaultdict(set), defaultdict(set)
        self._tasks, self._cursors, self._seen, self._journal = {}, {}, {}, []
        self._owner_times = {}
        self._revision, self._closed = 0, False
        self._budget_active, self._work = False, 0
        self._stats = Counter()
        self._engine = PatternEngine()
        self._domains = OrderedDict()
        self._lock = RLock()

    @property
    def revision(self):
        return self._revision

    @property
    def stats(self):
        return {**dict(self._stats), 'revision': self._revision, 'records': len(self._records),
                'edges': len(self._edges), 'events': len(self._journal),
                'model_api_calls': 0, 'cold_serialized_bytes': sum(len(v.encode()) for v in self._cold.values()),
                'engine': self._engine.stats}

    def _ensure_open(self):
        if self._closed:
            raise ValueError('Lifecycle policy is closed')

    def _charge(self, name, amount=1):
        """Bound graph operations before their copies/visits are performed.

        Input bytes and SQL parsing have separate bounded contracts. These
        units count graph records, edges, source checks and compilations;
        they are not a CPU deadline or a count of individual AST nodes.
        """
        self._stats[name] += amount
        if self._budget_active:
            if self._work + amount > self.max_work:
                self._stats['work_budget_exhaustions'] += 1
                raise ValueError('Lifecycle graph work capacity exceeded')
            self._work += amount
            self._stats['graph_work_units'] += amount

    @staticmethod
    def _key(owner, identity):
        return (owner, identity)

    def _materialize(self, key, record=None, *, account=True):
        import json
        record = self._records[key] if record is None else record
        if account:
            self._charge('records_copied')
        result = deepcopy(record)
        if result['entry'] is None:
            payload = self._cold[key]
            result['entry'] = json.loads(payload)
            if account:
                self._stats['cold_loads'] += 1
                self._stats['cold_bytes_loaded'] += len(payload.encode())
        if account:
            self._stats['record_copy_bytes'] += len(canonical(result).encode())
        return result

    def get_record(self, owner, rule_id):
        key = self._key(owner, rule_id)
        with self._lock:
            return self._materialize(key) if key in self._records else None

    @property
    def records(self):
        return {key: self._materialize(key) for key in sorted(self._records)}

    @property
    def edges(self):
        return [deepcopy(self._edges[key]) for key in sorted(self._edges)]

    def record_view(self):
        with self._lock:
            return [self._materialize(key) for key in sorted(self._records)]

    def _domain(self, entry):
        identity = digest({'sources': entry['sources'], 'joint': entry['joint']})
        if identity in self._domains:
            self._stats['domain_cache_hits'] += 1
            self._domains.move_to_end(identity)
            return self._domains[identity]
        self._charge('pattern_compilations')
        compiled = self._engine.compile(entry)
        value = _pattern_signature(compiled) if compiled['supported'] else None
        self._domains[identity] = value
        while len(self._domains) > 1024:
            self._domains.popitem(last=False)
        return value

    def _compatible(self, left, right, *, same_choice=False):
        if left['joint'] != right['joint']:
            return False
        a, b = self._domain(left), self._domain(right)
        if a is None or b is None or a['family'] != b['family']:
            return False
        if same_choice and (a['choice'] != b['choice'] or left['action'] != right['action']):
            return False
        return (set(a['columns']) == set(b['columns'])
                and all(a['columns'][key]['names'] & b['columns'][key]['names']
                        and a['columns'][key]['types'] & b['columns'][key]['types'] for key in a['columns']))

    def _target_keys(self, event, targets):
        wanted = {(event['user_id'], identity) for identity in targets}
        if self.mode == 'profile_scan':
            found = set()
            for key in self._records:
                self._charge('records_visited')
                if key in wanted:
                    found.add(key)
        else:
            self._charge('records_visited', len(wanted))
            found = wanted & self._records.keys()
        if found != wanted:
            raise ValueError('Unknown lifecycle target')
        return sorted(found)

    def _edge_live(self, edge, alive_changes=None):
        alive_changes = alive_changes or {}
        return edge.get('grounded', True) and bool(edge['support_source_ids']) and any(
            alive_changes.get(source, self._source_alive.get(source, False))
            for source in edge['support_source_ids'])

    def _admission(self, record, edge_changes=None, *, current_time=0, new_incoming=None):
        self._charge('admission_checks')
        boundary = boundary_for(record['entry'], record.get('task_instance_id'), starts_at=current_time)
        key = tuple(record['key'])
        seen = set()
        for identity in chain(sorted(self._incoming.get(key, ())), sorted((new_incoming or {}).get(key, ()))):
            self._charge('edges_visited')
            if identity in seen:
                continue
            seen.add(identity)
            edge = edge_changes[identity] if identity in (edge_changes or {}) else self._edges[identity]
            if (edge['kind'] == 'revoke' and edge['active'] and edge['boundary'].get('expires_at') is None
                    and boundary_contains(edge['boundary'], boundary)):
                return 'revoked'
        return 'eligible' if record['entry']['status'] == 'active' and record['entry']['sources'] else 'pending'

    def _revoked_region(self, key, requested):
        """A scoped cancellation can be reopened without global revocation.

        This proves containment by one explicit live cancellation. It does not
        guess that several unrelated/unknown regions cover the requested one.
        """
        for identity in sorted(self._incoming.get(key, ())):
            self._charge('edges_visited')
            edge = self._edges[identity]
            if (edge['kind'] == 'revoke' and edge['active']
                    and boundary_contains(edge['boundary'], requested)):
                return True
        return False

    def _version(self, record, event, reason):
        record['version'] += 1
        record['history'].append({'version': record['version'], 'event_id': event['id'],
                                  'stream_id': event['stream_id'], 'time': event['time'], 'reason': reason,
                                  'source_ids': [s['event_id'] for s in record['entry']['sources']]})

    def observe(self, event):
        with self._lock:
            self._ensure_open()
            self._stats['observe_calls'] += 1
            before = dict(self._stats)
            self._budget_active, self._work = False, 0
            try:
                event = validate_event(event)
                event_key = (event['user_id'], event['stream_id'], event['id'])
                fingerprint = digest(event)
                if event_key in self._seen:
                    if self._seen[event_key] != fingerprint:
                        raise ValueError('An original event cannot be redefined')
                    self._stats['duplicate_events'] += 1
                    return self._result(True, 'duplicate', [], before)
                stream = (event['user_id'], event['stream_id'])
                cursor, last_time = self._cursors.get(stream, (0, 0))
                if event['seq'] != cursor + 1 or event['time'] < last_time:
                    raise ValueError('Unordered lifecycle event')
                if len(self._journal) >= self.max_events:
                    raise ValueError('Lifecycle event capacity exceeded')
                self._stats['event_input_bytes'] += len(canonical(event).encode())
                self._budget_active = True

                # All mutations are staged. Full-profile copying is real work
                # inside the timed operation, not a cheap alias of delta mode.
                updates = ({key: self._materialize(key) for key in self._records}
                           if self.mode == 'profile_scan' else {})
                edge_updates = {}
                if self.mode == 'profile_scan':
                    self._charge('records_visited', len(self._records))
                    for identity, edge in self._edges.items():
                        self._charge('edges_visited')
                        self._charge('edges_copied')
                        edge_updates[identity] = deepcopy(edge)
                source_updates, ref_updates, alive_updates = {}, {}, {}
                affected, touched_edges, tasks = set(), set(), {}

                def edit(key):
                    if key not in updates:
                        updates[key] = self._materialize(key)
                    return updates[key]

                def source(source_id, core, ref):
                    self._charge('source_validations')
                    old = self._sources.get(source_id)
                    if old is not None and (old != core or self._source_refs[source_id] != ref):
                        raise ValueError('An original source cannot be redefined')
                    source_updates[source_id], ref_updates[source_id] = deepcopy(core), deepcopy(ref)
                    if source_id not in self._source_alive:
                        alive_updates[source_id] = True

                kind = event['type']
                if kind == 'assert' and event['entry'] is not None:
                    entry = deepcopy(event['entry'])
                    key = (event['user_id'], entry['id'])
                    relation = event['relation']
                    targets = self._target_keys(event, relation['targets'])
                    new_boundary = boundary_for(entry, event.get('task_instance_id'), starts_at=event['time'])
                    for item in entry['sources']:
                        core = {name: deepcopy(item[name]) for name in ('schema', 'messages', 'before_sql', 'after_sql')}
                        source(item['event_id'], core, event['source_refs'][item['event_id']])
                    # Previously withdrawn evidence cannot be revived by a new
                    # delivery wrapper. The immutable journal still retains it.
                    entry['sources'] = [s for s in entry['sources'] if alive_updates.get(
                        s['event_id'], self._source_alive.get(s['event_id'], False))]
                    refs = {s['event_id']: deepcopy(event['source_refs'][s['event_id']]) for s in entry['sources']}
                    if not entry['sources']:
                        entry['status'] = 'pending'
                        entry['reasons'] = sorted(set(entry['reasons'] + ['no_live_support']))
                    if relation['kind'] == 'confirm':
                        if targets != [key] or key not in self._records:
                            raise ValueError('Confirmation requires the same existing rule')
                        record = edit(key)
                        old = record['entry']
                        fields = ('scope', 'project', 'task_id', 'lifetime', 'action', 'joint', 'expires_at', 'conditions')
                        if (any(old.get(name) != entry.get(name) for name in fields)
                                or record.get('task_instance_id') != event.get('task_instance_id')
                                or not self._compatible(old if old['sources'] else record['definition'], entry, same_choice=True)):
                            raise ValueError('Confirmation changes rule meaning or boundary')
                        if old['status'] == 'active' and entry['status'] != 'active':
                            raise ValueError('Unverified evidence cannot confirm active memory')
                        # A new explicit confirmation can resolve an uncertain
                        # record, but its old weak examples are not promoted to
                        # strong structural support by that operation.
                        existing = ({s['event_id']: s for s in old['sources']}
                                    if old['status'] == entry['status'] else {})
                        for item in entry['sources']:
                            if item['event_id'] in existing and existing[item['event_id']] != item:
                                raise ValueError('A source does not become independent support')
                            existing[item['event_id']] = item
                        if len(existing) > 64:
                            raise ValueError('Source support capacity exceeded')
                        old['sources'] = [existing[identity] for identity in sorted(existing)]
                        record['source_refs'] = {identity: (refs.get(identity) or record['source_refs'][identity])
                                                 for identity in existing}
                        if entry['status'] == 'active':
                            old['status'], old['reasons'] = 'active', deepcopy(entry['reasons'])
                        self._version(record, event, 'confirmed')
                    else:
                        if key in self._records:
                            raise ValueError('A new assertion requires a new rule ID')
                        if relation['kind'] == 'declare' and targets:
                            raise ValueError('Declaration does not name targets')
                        if relation['kind'] != 'declare' and not targets:
                            raise ValueError('Grounded relation requires targets')
                        for target in targets:
                            old_record = updates.get(target) or self._materialize(target)
                            old = old_record['entry']
                            domain_entry = old if old['sources'] else old_record['definition']
                            if (not self._compatible(entry, domain_entry)
                                    or not _intersects(new_boundary, boundary_for(old, old_record.get('task_instance_id')))):
                                raise ValueError('Unverified relation domain')
                            if relation['kind'] in {'override', 'replace', 'add'} and (
                                    entry['action'] != 'choose' or old['action'] != 'choose'):
                                raise ValueError('A positive relation cannot cancel a prohibition')
                            if relation['kind'] == 'exception' and (entry['action'] != 'choose' or old['action'] != 'avoid'):
                                raise ValueError('Exception must identify a prohibition')
                            if relation['kind'] == 'exception' and self._domain(entry)['choice'] != self._domain(domain_entry)['choice']:
                                raise ValueError('Exception does not select the prohibited form')
                            if relation['kind'] == 'reopen' and (not self._revoked_region(target, new_boundary)
                                                              or not self._compatible(entry, domain_entry, same_choice=True)):
                                raise ValueError('Reopen requires fresh support for a revoked choice')
                        record = {'key': list(key), 'user_id': key[0], 'rule_id': key[1], 'entry': entry,
                                  'source_refs': refs, 'admission': 'pending', 'residency': 'hot', 'version': 0,
                                  'task_instance_id': event.get('task_instance_id'), 'created_time': event['time'],
                                  'created_event': list(event_key), 'definition': deepcopy(entry), 'history': []}
                        self._version(record, event, 'declared' if not targets else relation['kind'])
                        updates[key] = record
                        for target in targets:
                            edge_id = digest([list(event_key), relation['kind'], list(key), list(target)])
                            edge_updates[edge_id] = {
                                'id': edge_id, 'kind': relation['kind'], 'from_key': list(key), 'to_key': list(target),
                                'boundary': deepcopy(new_boundary), 'effective_from': event['time'],
                                'support_event': list(event_key),
                                'support_source_ids': [s['event_id'] for s in entry['sources']],
                                'grounded': entry['status'] == 'active' and bool(entry['sources']),
                                'active': entry['status'] == 'active' and bool(entry['sources'])}
                            touched_edges.add(edge_id)
                            affected.add(target)
                    affected.add(key)
                elif kind == 'retract_source':
                    source_id = qualified_source_id(event['user_id'], event.get('source_stream_id', event['stream_id']),
                                                    event['source_event_id'])
                    if source_id not in self._sources:
                        raise ValueError('Unknown source withdrawal reference')
                    if self._source_alive.get(source_id, False):
                        alive_updates[source_id] = False
                        if self.mode == 'profile_scan':
                            targets = []
                            for key, value in self._records.items():
                                self._charge('records_visited')
                                if source_id in value['source_refs']:
                                    targets.append(key)
                        else:
                            targets = sorted(self._source_index.get(source_id, ()))
                            self._charge('records_visited', len(targets))
                        for key in targets:
                            record = edit(key)
                            record['entry']['sources'] = [s for s in record['entry']['sources'] if s['event_id'] != source_id]
                            record['source_refs'].pop(source_id, None)
                            if not record['entry']['sources']:
                                record['entry']['status'] = 'pending'
                                record['entry']['reasons'] = sorted(set(record['entry']['reasons'] + ['source_withdrawn']))
                            self._version(record, event, 'source_withdrawn')
                            affected.add(key)
                        identities = (list(self._edges) if self.mode == 'profile_scan'
                                      else sorted(self._edge_source_index.get(source_id, ())))
                        for identity in identities:
                            self._charge('edges_visited')
                            old = self._edges[identity]
                            if source_id not in old['support_source_ids']:
                                continue
                            self._charge('edges_copied')
                            edge = deepcopy(old)
                            edge['active'] = self._edge_live(edge, alive_updates)
                            edge_updates[identity] = edge
                            touched_edges.add(identity)
                            affected.add(tuple(edge['to_key']))
                            if edge['from_key']:
                                affected.add(tuple(edge['from_key']))
                elif kind == 'revoke':
                    targets = self._target_keys(event, event['targets'])
                    control_source = qualified_source_id(event['user_id'], event['stream_id'], event['id'])
                    source(control_source, {'control': 'revoke', 'evidence': event['evidence']},
                           {'user_id': event['user_id'], 'stream_id': event['stream_id'], 'event_id': event['id']})
                    boundary = deepcopy(event['boundary']); boundary['starts_at'] = event['time']
                    for target in targets:
                        old = updates.get(target) or self._materialize(target)
                        if not _intersects(boundary, boundary_for(old['entry'], old.get('task_instance_id'))):
                            raise ValueError('Revocation boundary misses its target')
                        edge_id = digest([list(event_key), 'revoke', list(target)])
                        edge_updates[edge_id] = {'id': edge_id, 'kind': 'revoke', 'from_key': None,
                            'to_key': list(target), 'boundary': deepcopy(boundary), 'effective_from': event['time'],
                            'support_event': list(event_key), 'support_source_ids': [control_source],
                            'grounded': True, 'active': True}
                        touched_edges.add(edge_id); affected.add(target)
                elif kind == 'close_task':
                    task_key = (event['user_id'], event['project'], event['task_id'], event['task_instance_id'])
                    tasks[task_key] = {key: event[key] for key in ('user_id', 'project', 'task_id', 'task_instance_id', 'time')}
                elif kind == 'residency':
                    for key in self._target_keys(event, event['targets']):
                        record = edit(key)
                        if record['residency'] != event['residency']:
                            record['residency'] = event['residency']
                            self._version(record, event, 'residency_changed')
                        affected.add(key)
                elif kind not in {'tick', 'assert'}:
                    raise ValueError('Unknown lifecycle event')

                if len(self._records.keys() | updates.keys()) > self.max_records:
                    raise ValueError('Lifecycle record capacity exceeded')
                if len(self._edges.keys() | edge_updates.keys()) > self.max_edges:
                    raise ValueError('Lifecycle edge capacity exceeded')
                if len(affected) + len(touched_edges) > self.max_work:
                    raise ValueError('Lifecycle work capacity exceeded')
                new_incoming = defaultdict(set)
                for identity, edge in edge_updates.items():
                    self._charge('edge_index_visits')
                    new_incoming[tuple(edge['to_key'])].add(identity)
                recompute = set(updates) if self.mode == 'profile_scan' else affected
                for key in recompute:
                    if key not in updates and key not in self._records:
                        continue
                    record = edit(key)
                    prior = record['admission']
                    current_time = max(self._owner_times.get(key[0], 0), event['time'] if key[0] == event['user_id'] else 0)
                    record['admission'] = self._admission(record, edge_updates, current_time=current_time,
                                                          new_incoming=new_incoming)
                    if prior != record['admission']:
                        if not record['history'] or (record['history'][-1]['event_id'], record['history'][-1]['stream_id']) != (
                                event['id'], event['stream_id']):
                            self._version(record, event, 'admission_' + record['admission'])
                        affected.add(key)
                # Inputs are bounded separately, but merging individually
                # valid confirmations can exceed the frozen record contract.
                # Revalidate the complete staged entries before publication;
                # pending records with no remaining source are valid here.
                for record in updates.values():
                    self._charge('entry_contract_validations')
                    record['entry'] = validate_entry(record['entry'])
                commit_units = sum(len(self._records.get(key, {}).get('source_refs', {}))
                                   + len(record['source_refs']) + 1 for key, record in updates.items())
                commit_units += sum(len(edge['support_source_ids']) + 2 for edge in edge_updates.values())
                commit_units += len(source_updates) + len(alive_updates) + len(tasks)
                self._charge('commit_index_units', commit_units)
                journal_entry = deepcopy(event)
                cold_updates = {key: canonical(record['entry']) for key, record in updates.items()
                                if record['residency'] == 'cold'}
                # All fallible validation, bounded work and serialization are
                # completed before publishing the staged semantic delta.
                self._sources.update(source_updates); self._source_refs.update(ref_updates)
                self._source_alive.update(alive_updates)
                for key, record in updates.items():
                    previous = self._records.get(key)
                    if previous is not None:
                        for identity in previous['source_refs']:
                            self._source_index[identity].discard(key)
                    for identity in record['source_refs']:
                        self._source_index[identity].add(key)
                    self._owner_index[key[0]].add(key)
                    if record['residency'] == 'cold':
                        self._cold[key] = cold_updates[key]; record['entry'] = None
                    else:
                        self._cold.pop(key, None)
                    self._records[key] = record
                for identity, edge in edge_updates.items():
                    self._edges[identity] = edge
                    owner = edge['to_key'][0]
                    self._owner_edges[owner].add(identity)
                    self._incoming[tuple(edge['to_key'])].add(identity)
                    for source_id in edge['support_source_ids']:
                        self._edge_source_index[source_id].add(identity)
                self._tasks.update(tasks)
                self._owner_times[event['user_id']] = max(self._owner_times.get(event['user_id'], 0), event['time'])
                self._cursors[stream], self._seen[event_key] = (event['seq'], event['time']), fingerprint
                self._journal.append(journal_entry)
                self._revision += 1
                self._stats['accepted_events'] += 1
                self._stats['records_changed'] += len(affected)
                self._stats['edges_changed'] += len(touched_edges)
                return self._result(True, 'ignored' if kind == 'assert' and event['entry'] is None else 'applied', affected, before)
            except Exception as exc:
                self._stats['rejected_events'] += 1
                return self._result(False, 'rejected', [], before, type(exc).__name__)
            finally:
                self._budget_active = False

    def _result(self, available, status, affected, before, error=None):
        return {'available': available, 'error': error, 'status': status,
                'affected_ids': [list(key) for key in sorted(affected)],
                'audit': {key: value - before.get(key, 0) for key, value in self._stats.items()},
                'revision': self._revision}

    def candidate_records(self, query):
        with self._lock:
            self._ensure_open()
            owner = query['user_id']
            if self.mode == 'profile_scan':
                keys, edges = [], []
                for key in self._records:
                    self._stats['lookup_records_visited'] += 1
                    if key[0] == owner:
                        keys.append(key)
                for identity, edge in self._edges.items():
                    self._stats['lookup_edges_visited'] += 1
                    if edge['to_key'][0] == owner:
                        edges.append(identity)
            else:
                keys, edges = sorted(self._owner_index.get(owner, ())), sorted(self._owner_edges.get(owner, ()))
                self._stats['lookup_records_visited'] += len(keys)
                self._stats['lookup_edges_visited'] += len(edges)
            records = [self._materialize(key) for key in sorted(keys)]
            controls = [deepcopy(self._edges[key]) for key in sorted(edges)]
            closed = [deepcopy(value) for key, value in sorted(self._tasks.items()) if key[0] == owner]
            return {'records': records, 'edges': controls, 'closed_tasks': closed,
                    'revision': self._revision, 'audit': {'record_candidates': len(records), 'edge_candidates': len(controls)}}

    def snapshot(self):
        with self._lock:
            return {'version': VERSION,
                    'config': {'mode': self.mode, 'max_records': self.max_records, 'max_events': self.max_events,
                               'max_edges': self.max_edges, 'max_work': self.max_work},
                    'revision': self._revision, 'records': [self._materialize(key, account=False) for key in sorted(self._records)],
                    'edges': [deepcopy(self._edges[key]) for key in sorted(self._edges)],
                    'sources': {key: {'content': deepcopy(self._sources[key]), 'ref': deepcopy(self._source_refs[key]),
                                      'live': self._source_alive[key]} for key in sorted(self._sources)},
                    'tasks': [deepcopy(value) for _, value in sorted(self._tasks.items())],
                    'cursors': [{'user_id': key[0], 'stream_id': key[1], 'seq': value[0], 'time': value[1]}
                                for key, value in sorted(self._cursors.items())],
                    'journal': deepcopy(self._journal)}

    @classmethod
    def from_snapshot(cls, snapshot, *, mode=None):
        if not isinstance(snapshot, dict) or snapshot.get('version') != VERSION:
            raise ValueError('Unsupported lifecycle snapshot')
        config = deepcopy(snapshot['config'])
        if mode is not None:
            config['mode'] = mode
        obj = cls(**config)
        try:
            for event in snapshot['journal']:
                result = obj.observe(event)
                if not result['available'] or result['status'] == 'duplicate':
                    raise ValueError('Invalid lifecycle replay')
            expected = deepcopy(snapshot)
            expected['config'] = config
            if canonical(obj.snapshot()) != canonical(expected):
                raise ValueError('Altered lifecycle snapshot')
            return obj
        except Exception:
            obj.close()
            raise

    def close(self):
        if not self._closed:
            self._engine.close()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
