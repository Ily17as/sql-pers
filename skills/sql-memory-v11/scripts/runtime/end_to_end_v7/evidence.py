"""Scope-aware read model over the frozen graph's evidence ledger."""
from collections import Counter, OrderedDict, defaultdict, deque
from copy import deepcopy

from end_to_end_v1.model import digest
from end_to_end_v5.graph import GraphMemory as Ledger, SPELLING, _boundary, _slot
from .semantic import TEMP, mentions, subject


LEVELS = ('task', 'project', 'user')
MIN_COLUMNS = 3


class Evidence(Ledger):
    """No synthetic confirmation nodes. Inferred rules depend on live sources."""
    def __init__(self, client, schema, fixtures, *, adaptive=True, fast=False, cache_size=96,
                 self_correct=True):
        if not 1 <= cache_size <= 1024:
            raise ValueError('invalid_cache_size')
        super().__init__(client, schema, fixtures, cache_size=cache_size)
        self.adaptive, self.fast, self.self_correct = adaptive, fast, self_correct
        self._family_columns = defaultdict(set)
        self._business = defaultdict(set)
        self._revision = Counter()
        self._pending = defaultdict(lambda: deque(maxlen=4))
        self._retired = defaultdict(list)
        self._repairs = OrderedDict()
        self._answers = OrderedDict()
        self._derived = OrderedDict()
        self._diagnostics = deque(maxlen=256)
        self._hints = OrderedDict()
        self._challenges = OrderedDict()

    def close(self):
        for store in (self._repairs, self._answers, self._derived, self._hints, self._challenges):
            store.clear()
        super().close()

    @staticmethod
    def _remember(store, key, value, limit):
        store[key] = value
        store.move_to_end(key)
        if len(store) > limit:
            store.popitem(last=False)

    def _touch(self, bound, table):
        self._revision[bound, table] += 1

    def _stamp(self, task, tables):
        return tuple(self._revision[_boundary(task, scope), table]
                     for scope in LEVELS for table in sorted(tables))

    def _order(self, source):
        return self.sources[source]['order']

    def _pending_style(self, event, source, row, changes, mode):
        """Keep a conflicting, identifiable edit on hold, never promote a bad parse."""
        if not self.adaptive or mode != 'allow' or not isinstance(row, dict):
            return
        scope, quote = row.get('scope'), row.get('quote')
        if (scope not in LEVELS or row.get('kind') != 'style' or row.get('op') != 'replace'
                or not isinstance(quote, str) or not quote.strip() or len(quote) > 1024
                or quote not in event['feedback']):
            return
        try:
            change = subject(row, changes)
        except ValueError:
            return
        if not mentions(quote, change['column']):
            return
        bound, slot = _boundary(event, scope), _slot(change)
        if scope == 'task' and (not bound[-1] or bound in self._closed_instances):
            return
        self._pending[bound, slot].append({'source': source, 'quote': quote, 'scope': scope,
                                          'form': change['after']})
        self.sources[source].setdefault('pending_slots', []).append((bound, slot))
        self._touch(bound, slot[1])

    def _revoke_subject(self, event, source, item, record):
        bound = _boundary(event, item['scope'])
        table, column = item['table'], item['column']
        targets = set()
        for family in ('null_form', 'boolean_form', 'count_case', 'business'):
            slot = (family, table, column)
            if (self._pending.get((bound, slot)) or
                    any(self.nodes[i]['bound'] == bound for i in self._by_slot.get((bound[0], slot), ()))):
                targets.add((bound, slot))
        if len(targets) != 1:
            raise ValueError('no_unique_subject')
        _, slot = targets.pop()
        self._retired[bound, slot].append(source)
        self._touch(bound, table)
        self.edges.append({'from': source, 'relation': 'revoke_subject', 'to': list(slot),
                           'scope': item['scope']})
        record['statements'].append(item)

    def _commit(self, event, source, item, record):
        action = item['action']
        if action == 'revoke_subject':
            return self._revoke_subject(event, source, item, record)
        if action == 'withdraw':
            target = self.sources[item['target']]
            # Withdrawing an entire mixed message from a different task or
            # project could also discard evidence outside the visible boundary.
            for rid in target['statements']:
                if (not isinstance(rid, str) or
                        self.nodes[rid]['bound'] != _boundary(event, self.nodes[rid]['scope'])):
                    raise ValueError('mixed_source_boundary')
        super()._commit(event, source, item, record)
        if action == 'end_task':
            for table in self.schema:
                self._touch(_boundary(event, 'task'), table)
        elif action == 'withdraw':
            for rid in self.sources[item['target']]['statements']:
                r = self.nodes[rid]
                self._touch(r['bound'], r['table'])
            for key in target.get('pending_slots', ()):
                entries = self._pending.get(key, ())
                retained = [e for e in entries if e['source'] != item['target']]
                if len(retained) != len(entries):
                    self._pending[key] = deque(retained, maxlen=4)
                    self._touch(key[0], key[1][1])
        elif action == 'revoke':
            r = self.nodes[item['target']]
            # Revoke the addressed choice only. A different live alternative
            # in this slot does not share the revoked rule's support.
            self._pending.pop((r['bound'], _slot(r)), None)
            self._touch(r['bound'], r['table'])
        else:
            rid = record['statements'][-1]
            r = self.nodes[rid]
            self._touch(r['bound'], r['table'])
            if r['family'] == 'business':
                self._business[event['user_id'], r['table']].add(_slot(r))
            elif r['column'] != '*':
                self._family_columns[r['bound'], r['family'], r['table']].add(r['column'])

    def _live(self, rule):
        if not super()._live(rule):
            return False
        cutoff = self._retired.get((rule['bound'], _slot(rule)))
        return not cutoff or self._order(rule['source']) > self._order(cutoff[-1])

    def _scope_rules(self, task, bound, slot):
        """Resolve this single boundary. Preserve the ledger's replacement barriers."""
        return super()._effective(task, slot, exact_bound=bound)

    def _generalize(self, task, bound, slot):
        family, table, column = slot
        if len(bound) == 4 or family == 'business' or column == '*':
            return None
        fields = self._family_columns.get((bound, family, table), ())
        if len(fields) < MIN_COLUMNS:
            return None
        dtype = self.schema[table][column]
        key = (bound, family, table, dtype, self._revision[bound, table])
        if key in self._derived:
            return self._derived[key]
        evidence = []
        for field in sorted(fields):
            if self.schema[table][field] != dtype:
                continue
            other = (family, table, field)
            rules, conflict = self._scope_rules(task, bound, other)
            if conflict or len(rules) > 1 or self._held(bound, other, rules):
                return None
            if not rules:
                continue
            rule = rules[0]
            if rule['action'] not in ('prefer', 'replace') or rule.get('optional'):
                return None
            evidence.append(rule)
        result = None
        if (len({r['source'] for r in evidence}) >= MIN_COLUMNS
                and len({r['support'] for r in evidence}) >= MIN_COLUMNS
                and len({r['form'] for r in evidence}) == 1):
            supports = sorted(r['id'] for r in evidence)
            result = {**evidence[-1], 'id': 'D' + digest(supports)[:16], 'column': '*',
                      'state': 'inferred', 'derived_from': supports,
                      'quote': '', 'action': 'prefer'}
        self._remember(self._derived, key, result, self._cache_size)
        return result

    def _held(self, bound, slot, rules):
        cutoff = self._retired.get((bound, slot), ())
        order = self._order(cutoff[-1]) if cutoff else 0
        order = max([order] + [self._order(r['source']) for r in rules])
        return next((e for e in reversed(self._pending.get((bound, slot), ()))
                     if e['source'] not in self._withdrawn and self._order(e['source']) > order), None)

    def resolve(self, task, slot):
        """Return effective rules, ambiguity and an optional bounded evidence fragment."""
        rules, conflict, held = self._resolve(task, slot)
        if not conflict and len(rules) == 1 and rules[0]['scope'] != 'task':
            key = (_boundary(task, 'project'), slot, rules[0]['id'])
            if len(self._challenges.get(key, ())) >= 2:
                return [], 'repeated_contradiction', None
        return rules, conflict, held

    def _resolve(self, task, slot):
        family, table, column = slot
        inferred = None
        for scope in LEVELS:
            bound = _boundary(task, scope)
            if scope == 'task' and bound in self._closed_instances:
                continue
            rules, conflict = self._scope_rules(task, bound, slot)
            held = self._held(bound, slot, rules)
            repair = self._repairs.get((bound, slot))
            if repair and repair['source'] not in self._withdrawn:
                order = self._order(repair['source'])
                cutoff = self._retired.get((bound, slot))
                if (not cutoff or order > self._order(cutoff[-1])) and all(
                        self._order(r['source']) < order for r in rules):
                    return [repair], None, None
            if held:
                return [], 'pending_replacement', held
            if conflict or rules:
                return rules, conflict, None
            if family == 'business' or column == '*':
                continue
            broad, conflict = self._scope_rules(task, bound, (family, table, '*'))
            if conflict or broad:
                return broad, conflict, None
            if (bound, slot) not in self._retired and not inferred:
                inferred = self._generalize(task, bound, slot)
        if inferred:
            return [inferred], None, None
        return [], None, None

    def _diagnose(self, event, source, changes, previous):
        """Compare *only* proven edits of our own last answer, before any new writes."""
        bound = _boundary(event, 'task')
        if bound in self._closed_instances or not previous or previous['sql'] != event['before_sql']:
            return
        for change in changes:
            slot = _slot(change)
            old, conflict, _ = self.resolve(event, slot)
            active = [r for r in old if r['action'] in ('prefer', 'replace') and not r.get('optional')]
            if conflict or len(active) > 1:
                reason = 'conflict'
            elif not active:
                reason = 'missing_rule'
            elif active[0]['form'] != change['after']:
                reason = 'contradicted_memory'
            elif (slot, active[0]['id']) not in previous['selected']:
                reason = 'missed_retrieval'
            else:
                reason = 'missed_application'
            diagnosis = {'from': source, 'to': list(slot), 'relation': 'diagnosis',
                         'reason': reason, 'rules': [r['id'] for r in old],
                         'before': change['before'], 'after': change['after']}
            self._diagnostics.append(diagnosis)
            self.edges.append(diagnosis)
            self._stats[reason] += 1
            if not self.self_correct:
                continue
            if reason == 'missed_retrieval':
                if len(self._hints) == 128 and (bound[:2], slot) not in self._hints:
                    old_bound, old_slot = next(iter(self._hints))
                    self._touch(old_bound, old_slot[1])
                self._remember(self._hints, (bound[:2], slot), previous['terms'], 128)
                self._touch(bound[:2], slot[1])
            # A local repair is never a confirmation or a reusable literal.
            if not event.get('task_instance_id'):
                continue
            # Two independent contradictions can suspend a projection. They
            # never create a new default or rewrite sibling fields.
            if (reason == 'contradicted_memory' and active[0]['scope'] != 'task'
                    and not previous['explicit'] and not TEMP.search(event['feedback'])
                    and not TEMP.search(event['task'])):
                key = (bound[:2], slot, active[0]['id'])
                if len(self._challenges) == 256 and key not in self._challenges:
                    old_bound, old_slot, _ = next(iter(self._challenges))
                    self._touch(old_bound, old_slot[1])
                trials = self._challenges.get(key, {})
                if len(trials) < 2:
                    trials[bound] = source
                self._remember(self._challenges, key, trials, 256)
                self._touch(bound[:2], slot[1])
                if len(trials) >= 2:
                    self.edges.append({'from': source, 'relation': 'suspends_projection',
                                       'to': active[0]['id'], 'subject': list(slot)})
            fix = {'family': slot[0], 'table': slot[1], 'column': slot[2],
                   'form': change['after'], 'source': source, 'id': 'W' + source[1:] + '.' + str(change['change']),
                   'action': 'prefer', 'scope': 'task', 'bound': bound, 'state': 'working'}
            self._working(bound, slot, fix)

    def _working(self, bound, slot, fix):
        if len(self._repairs) == 256 and (bound, slot) not in self._repairs:
            old_bound, old_slot = next(iter(self._repairs))
            self._touch(old_bound, old_slot[1])
        self._remember(self._repairs, (bound, slot), fix, 256)
        self.edges.append({'from': fix['source'], 'relation': 'local_repair', 'to': fix['id']})
        self._touch(bound, slot[1])

    def snapshot(self):
        result = super().snapshot()
        for rid, node in self.nodes.items():
            cutoff = self._retired.get((node['bound'], _slot(node)))
            if cutoff and self._order(node['source']) <= self._order(cutoff[-1]):
                result['states'][rid] = 'revoked'
        result['working'] = [deepcopy(r) for (bound, slot), r in self._repairs.items()
                             if bound not in self._closed_instances and r['source'] not in self._withdrawn]
        result['diagnostics'] = deepcopy(list(self._diagnostics))
        result['challenges'] = [{'project_boundary': list(b), 'slot': list(s), 'rule_id': rid,
                                 'sources': list(values.values())}
                                for (b, s, rid), values in self._challenges.items()]
        result['retired'] = [{'boundary': list(b), 'slot': list(s), 'cutoffs': list(values)}
                             for (b, s), values in self._retired.items()]
        result['inferred'] = [deepcopy(r) for (bound, _, table, _, rev), r in self._derived.items()
                              if r and self._revision[bound, table] == rev]
        return result
