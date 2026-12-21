"""Indexed evidence graph. All model output is local to the current user's edit."""
from collections import defaultdict, OrderedDict, Counter
from copy import deepcopy
import re

from sqlglot import exp

from end_to_end_v1.baseline import raw_event
from end_to_end_v1.evaluation import ensure_safe_sql
from end_to_end_v1.model import canonical, digest, public_task
from .semantic import ground, interpret, summarize_changes
from .transform import Transform


LEVEL = {'unknown': 0, 'user': 1, 'project': 2, 'task': 3}
SPELLING = {'case': 'CASE WHEN column IS NULL THEN fallback ELSE column END',
            'coalesce': 'COALESCE(column, fallback)', 'is_true': 'IS TRUE in the filter',
            'eq_true': '= TRUE in the filter', 'explicit_null': 'explicit ELSE NULL inside COUNT(CASE...)',
            'implicit_null': 'omit ELSE NULL inside COUNT(CASE...)'}


def style_only(task):
    return task['task'].startswith('STYLE ONLY: ')


def _boundary(event, scope):
    keys = ('user_id', 'project', 'task_id', 'task_instance_id')
    size = {'user': 1, 'project': 2, 'task': 4, 'unknown': 4}[scope]
    return tuple(event.get(k) for k in keys[:size])


def _slot(record):
    return tuple(record[k] for k in ('family', 'table', 'column'))


class GraphMemory:
    """Immutable sources -> grounded statements -> effective choices and exceptions."""
    def __init__(self, client, schema, fixtures, *, cache_size=96):
        self.client, self.schema = client, deepcopy(schema)
        self.transform = Transform(schema, fixtures)
        self.sources, self.nodes, self.edges = {}, {}, []
        self._by_slot, self._by_owner = defaultdict(list), defaultdict(list)
        self._seen, self._cursor, self._last = {}, {}, {}
        self._withdrawn, self._revoked, self._closed_instances = set(), set(), set()
        self._version = Counter()
        self._cache, self._cache_size = OrderedDict(), cache_size
        self._stats, self._closed = Counter(), False

    def close(self):
        self.transform.close()
        self._closed = True
        self._cache.clear()

    def _live(self, rule):
        return (rule['source'] not in self._withdrawn and rule['id'] not in self._revoked
                and rule['scope'] != 'unknown' and not (rule['scope'] == 'task' and
                tuple(rule['bound']) in self._closed_instances))

    def _related(self, event, changes):
        owner = event['user_id']
        slots = {_slot(item) for item in changes}
        slots.update((f, t, '*') for f, t, _ in list(slots))
        # Keep a bounded recent tail so a pure withdrawal needs no SQL subject.
        recent = self._by_owner[owner][-8:]
        related = [i for slot in sorted(slots) for i in self._by_slot[owner, slot][-8:]]
        prior = []
        for i in list(dict.fromkeys(related[::-1] + recent[::-1])):
            rule = self.nodes[i]
            if not self._live(rule):
                continue
            if rule['scope'] != 'user' and rule['bound'][1] != event['project']:
                continue
            prior.append({**{k: rule[k] for k in ('id', 'table', 'family', 'column', 'form', 'scope', 'action')},
                          'status': 'superseded' if self._superseded(rule) else 'supported',
                          'boundary': list(rule['bound'][1:]), 'sources': [rule['source']],
                          'note': rule['text'] if rule['family'] == 'business' else SPELLING[rule['form']]})
            if len(prior) == 16:
                break
        return prior

    def observe(self, event):
        if self._closed:
            raise ValueError('Memory closed')
        event = raw_event(event)
        owner = event['user_id']
        stream = (owner, event['stream_id'])
        identity = (*stream, event['id'])
        fingerprint = digest(event)
        if identity in self._seen:
            if self._seen[identity] != fingerprint:
                raise ValueError('Conflicting event ID')
            return {'available': True, 'status': 'duplicate', 'accepted_atoms': 0, 'model_calls': 0}
        if (event['seq'] <= self._cursor.get(stream, 0)
                or event['time'] < self._last.get(owner, float('-inf'))):
            raise ValueError('Out of order observation')
        if len(self.sources) >= 4096:
            raise ValueError('Observation budget exhausted')
        source = 'S' + str(len(self.sources) + 1)
        self._seen[identity], self._cursor[stream], self._last[owner] = fingerprint, event['seq'], event['time']
        record = self.sources[source] = {'observed': event, 'status': 'candidate', 'statements': []}
        self._stats['observations'] += 1
        self._version[owner] += 1
        start = self.client.calls
        try:
            changes = summarize_changes(self.transform, event)
            related = self._related(event, changes)
            record['changes'] = changes
            rows = interpret(self.client, event, changes, related)
        except Exception as exc:
            record['error'] = type(exc).__name__
            self._stats['failed_updates'] += 1
            return {'available': False, 'status': 'failed', 'source': source, 'error': record['error'],
                    'model_calls': self.client.calls - start, 'accepted_atoms': 0, 'rejected_atoms': 0}
        valid, errors, seen = [], [], set()
        for index, row in enumerate(rows):
            try:
                item = ground(row, event, changes, related, self.schema)
                signature = digest({k: v for k, v in item.items() if k not in ('text', 'quote')}
                                   if item.get('family') != 'business' else item)
                if signature not in seen:
                    valid.append(item)
                else:
                    self._stats['duplicate_statements'] += 1
                seen.add(signature)
            except (TypeError, ValueError, KeyError) as exc:
                errors.append({'index': index, 'reason': str(exc)[:96]})
        for item in valid:
            self._commit(event, source, item, record)
        record['errors'] = errors
        record['status'] = ('partial' if valid else 'failed') if errors else 'updated'
        self._stats['submitted_statements'] += len(rows)
        self._stats['rejected_statements'] += len(errors)
        return {'available': not errors, 'status': record['status'], 'source': source,
                'accepted_atoms': len(valid), 'rejected_atoms': len(errors), 'errors': errors,
                'model_calls': self.client.calls - start, 'changes': changes,
                'statements': deepcopy(record['statements'])}

    def _commit(self, event, source, item, record):
        action, owner = item['action'], event['user_id']
        if action in ('revoke', 'withdraw', 'end_task'):
            target = item['target']
            if action == 'revoke':
                # Revoke the choice, including equivalent confirmations in the same scope.
                old = self.nodes[target]
                for i in self._by_slot[owner, _slot(old)]:
                    r = self.nodes[i]
                    if (r['bound'] == old['bound'] and r['form'] == old['form']
                            and (old['family'] != 'business' or r['text'] == old['text'])
                            and (r['action'] == 'avoid_before') == (old['action'] == 'avoid_before')):
                        self._revoked.add(i)
            elif action == 'withdraw':
                self._withdrawn.add(target)
            else:
                target = _boundary(event, 'task')
                self._closed_instances.add(target)
            self.edges.append({'from': source, 'relation': action, 'to': target, 'quote': item['quote']})
            record['statements'].append(item)
            return
        bound = _boundary(event, item['scope'])
        rid = 'R' + str(len(self.nodes) + 1)
        rule = {**item, 'id': rid, 'bound': bound, 'source': source, 'time': event['time'],
                'support': digest([event['feedback'], event['before_sql'], event['after_sql']])}
        ids = self._by_slot[owner, _slot(rule)]
        self.edges.append({'from': source, 'relation': 'supports', 'to': rid})
        for i in ids:
            old = self.nodes[i]
            if not self._live(old):
                continue
            if old['bound'] == bound:
                if action == 'replace' and old['action'] != 'avoid_before':
                    self.edges.append({'from': rid, 'relation': 'replaces', 'to': i})
                elif old['form'] == rule['form'] and old['action'] == action:
                    self.edges.append({'from': rid, 'relation': 'confirms', 'to': i})
            elif bound[:len(old['bound'])] == old['bound']:
                self.edges.append({'from': rid, 'relation': 'local_exception', 'to': i})
        self.nodes[rid] = rule
        ids.append(rid)
        self._by_owner[owner].append(rid)
        record['statements'].append(rid)

    def _superseded(self, rule):
        if rule['action'] == 'avoid_before':
            return False
        ids = self._by_slot[rule['bound'][0], _slot(rule)]
        for rid in reversed(ids):
            if rid == rule['id']:
                return False
            newer = self.nodes[rid]
            if (newer['action'] == 'replace' and newer['source'] not in self._withdrawn
                    and newer['bound'] == rule['bound']):
                return True
        return False

    def _effective(self, event, slot, *, exact_bound=None):
        owner = event['user_id']
        ids = list(self._by_slot.get((owner, slot), ()))
        if exact_bound is None and slot[2] != '*':
            ids.extend(self._by_slot.get((owner, (*slot[:2], '*')), ()))
        valid = []
        barriers = set()
        for i in reversed(ids):
            rule = self.nodes[i]
            if (rule['source'] in self._withdrawn or rule['bound'] != _boundary(event, rule['scope'])
                    or (exact_bound is not None and rule['bound'] != exact_bound)):
                continue
            cell = (rule['bound'], rule['column'])
            if cell in barriers and rule['action'] != 'avoid_before':
                continue
            if rule['action'] == 'replace':
                barriers.add(cell)
            if self._live(rule):
                valid.append(rule)
        valid.reverse()
        if not valid:
            return [], None
        def rank(r):
            return LEVEL[r['scope']], r['column'] != '*'
        level = max(map(rank, valid))
        active = [r for r in valid if rank(r) == level]
        groups = defaultdict(list)
        for r in active:
            groups[r['action'] == 'avoid_before', r['form'] or r['text']].append(r)
        positive = {k for neg, k in groups if not neg}
        negatives = {k for neg, k in groups if neg}
        ambiguous = (len(positive) > 1 and not any(r['action'] == 'also' for r in active))
        if positive & negatives or ambiguous:
            return [rs[-1] for (neg, _), rs in groups.items() if neg], 'conflicting_choices'
        result = []
        for support in groups.values():
            state = 'verified' if len({r['support'] for r in support}) > 1 else 'active'
            result.append({**support[-1], 'state': state, 'optional': len(positive) > 1})
        return result, None

    def context(self, task):
        if self._closed:
            raise ValueError('Memory closed')
        task = public_task(task)
        owner, sql = task['user_id'], task['draft_sql']
        if task['schema'] != self.schema or task['time'] < self._last.get(owner, float('-inf')):
            raise ValueError('Schema mismatch or retrospective query')
        key = (owner, self._version[owner], digest(task))
        if key in self._cache:
            self._stats['cache_hits'] += 1
            self._cache.move_to_end(key)
            return deepcopy(self._cache[key])
        sites = self.transform.sites(sql)
        slots = {_slot(s) for s in sites}
        try:
            tree = ensure_safe_sql(sql, self.schema)
            if not style_only(task):
                tables = {t.name.casefold() for t in tree.find_all(exp.Table)}
                columns = {c.name.casefold() for c in tree.find_all(exp.Column)}
                columns.update(re.findall(r'[a-z_]\w*', task['task'].casefold()))
                for table, fields in self.schema.items():
                    if table.casefold() in tables:
                        slots.update(('business', table.casefold(), c.casefold())
                                     for c in fields if c.casefold() in columns)
        except ValueError:
            return {'available': False, 'context': {'rules': []}, 'selected_ids': [],
                    'retrieval': {'available': False, 'error': 'unsupported_draft'}}
        choices, text, selected, conflicts, states = [], [], [], [], []
        for slot in sorted(slots):
            active, conflict = self._effective(task, slot)
            if conflict:
                conflicts.append({'subject': slot, 'reason': conflict})
            for rule in active:
                selected.append(rule['id'])
                states.append(rule.get('state', 'active'))
                if rule['family'] == 'business':
                    text.append({'scope': rule['scope'], 'default_only_if_unspecified': rule['quote']})
                    continue
                avoid = rule['action'] == 'avoid_before'
                kind = 'avoid' if avoid else 'also allowed' if rule.get('optional') else 'prefer'
                text.append({'subject': rule['table'] + '.' + slot[2],
                             'scope': rule['scope'], kind: SPELLING[rule['form']]})
                if not avoid and not rule.get('optional'):
                    choices.append({'family': slot[0], 'table': slot[1], 'column': slot[2], 'form': rule['form']})
        payload = {'rules': text}
        proof = None
        if choices:
            rendered = self.transform.instantiate(sql, choices)
            proof = {k: v for k, v in rendered.items() if k != 'sql'}
            if rendered['available'] and rendered['status'] == 'applied':
                payload['style_example_using_draft_arguments'] = rendered['sql']
        if text:
            payload['priority'] = 'Current task requirements take precedence. Only reuse notation. Fix draft errors if asked.'
        output = {'context': payload, 'selected_ids': selected, 'states': states, 'render': proof,
                  'retrieval': {'available': True, 'conflicts': conflicts, 'sites': sites,
                                'complete': not conflicts and (proof is None or proof['available'])}}
        self._stats['retrievals'] += 1
        self._cache[key] = deepcopy(output)
        if len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return output

    def verified_style_sql(self, task):
        """Optional local-only rendering for trusted drafts. Excluded from the five measured arms."""
        if not style_only(task):
            return None
        result = self.context(task)
        if (not result['retrieval'].get('complete') or not result.get('render')
                or set(result['states']) != {'verified'}
                or not all('prefer' in row for row in result['context']['rules'])):
            return None
        return result['context'].get('style_example_using_draft_arguments', task['draft_sql'])

    def snapshot(self):
        states = {}
        for rid, node in self.nodes.items():
            if node['scope'] == 'unknown':
                state = 'candidate'
            elif node['source'] in self._withdrawn or rid in self._revoked:
                state = 'revoked'
            elif not self._live(node):
                state = 'expired'
            else:
                event = self.sources[node['source']]['observed']
                rules, conflict = self._effective(event, _slot(node), exact_bound=node['bound'])
                twin = next((r for r in rules if r['form'] == node['form'] and
                             r['bound'] == node['bound'] and
                             (r['action'] == 'avoid_before') == (node['action'] == 'avoid_before')), None)
                state = ('superseded' if self._superseded(node) else
                         'suspended' if conflict or not twin else twin.get('state', 'active'))
            states[rid] = state
        return deepcopy({'sources': self.sources, 'rules': self.nodes, 'edges': self.edges,
                         'states': states, 'stats': dict(self._stats), 'versions': dict(self._version)})
