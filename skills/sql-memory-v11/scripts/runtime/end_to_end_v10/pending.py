"""Indexed provisional evidence with the same ownership keys as confirmed rules."""
from collections import defaultdict
from copy import deepcopy
import re

from end_to_end_v1.model import canonical
from end_to_end_v5.graph import SPELLING, _boundary, _slot, style_only
from end_to_end_v7.evidence import LEVELS
from end_to_end_v7.semantic import mentions, named_fields
from end_to_end_v8.policy import control_word, instruction
from end_to_end_v9.graph import GraphMemory as FrozenGraph
from .coverage import identity

MAX_ACTIVE = 512
MAX_SELECTED = 3
MAX_CONTEXT_BYTES = 1024


class EvidenceMemory(FrozenGraph):
    def __init__(self, *args, use_pending=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.use_pending = use_pending
        self._evidence = {}
        self._by_source = defaultdict(set)
        self._by_bound = defaultdict(set)
        self._addresses = defaultdict(set)

    def _discard(self, key, reason, source):
        old = self._evidence.pop(key, None)
        if not old:
            return
        bound, _ = key
        if reason == 'revokes_evidence':
            if old['kind'] == 'business':
                for rid in self._by_term.get(key, ()):
                    self._revoked.add(rid)
                    self._touch(bound, self.nodes[rid]['table'])
            else:
                self._retired[bound, _slot(old)].append(source)
        for rid in self._by_term.get(key, ()):
            self._touch(bound, self.nodes[rid]['table'])
        self._by_source[old['source']].discard(key)
        self._by_bound[bound].discard(key)
        self._addresses[bound, old['table'], old['column']].discard(key)
        self._touch(bound, old['table'])
        self.edges.append({'from': source, 'to': old['id'], 'relation': reason})

    def _store(self, event, source, decision, item):
        scope = item['scope']
        bound = _boundary(event, scope)
        key = bound, identity(item)
        if not all(bound) or bound in self._closed_instances:
            decision.update(status='rejected', reason='missing_or_closed_instance')
            return
        if len(self._evidence) >= MAX_ACTIVE and key not in self._evidence:
            decision.update(status='rejected', reason='pending_capacity')
            return
        self._discard(key, 'supersedes_evidence', source)
        pid = 'P' + source[1:] + '.' + str(item['clause_ids'][-1]) + '.' + item['kind']
        row = {**item, 'bound': bound, 'id': pid, 'source': source, 'status': 'pending'}
        decision['pending_id'] = pid
        for rid in self._by_term.get(key, ()):
            self._touch(bound, self.nodes[rid]['table'])
        self._evidence[key] = row
        self._by_bound[bound].add(key)
        self._by_source[source].add(key)
        self._addresses[bound, row['table'], row['column']].add(key)
        self._touch(bound, row['table'])
        self.edges.append({'from': source, 'to': pid, 'relation': 'unconfirmed_evidence'})

    def _lookup(self, task, identity_key):
        for scope in LEVELS:
            bound = _boundary(task, scope)
            item = self._evidence.get((bound, identity_key))
            if item and bound not in self._closed_instances and item['source'] not in self._withdrawn:
                return item
        return None

    def _term_choice(self, event, key):
        rules, conflict, bound = super()._term_choice(event, key)
        pending = self._lookup(event, key)
        if pending and (not bound or len(pending['bound']) >= len(bound)):
            return [], None, None
        return rules, conflict, bound

    def resolve(self, task, slot):
        rules, conflict, held = super().resolve(task, slot)
        if slot[0] != 'business':
            pending = self._lookup(task, slot)
            if pending and not conflict and not any(
                    len(r['bound']) > len(pending['bound']) or r.get('state') == 'working' for r in rules):
                # A tentative change blocks automatic rewriting with an older style.
                return [], None, None
        return rules, conflict, held

    def _related(self, event, changes):
        prior = super()._related(event, changes)
        if not any(control_word(event['feedback'], action) for action in ('revoke', 'withdraw')):
            return prior
        # Addressable source IDs for controls. Never send pending quotations to the interpreter.
        for scope in LEVELS:
            bound = _boundary(event, scope)
            relevant = self._by_bound.get(bound, ())
            for key in sorted(relevant, key=lambda k: self._order(self._evidence[k]['source']), reverse=True):
                p = self._evidence[key]
                if len(prior) >= 24:
                    return prior
                prior.append({k: p[k] for k in ('id', 'table', 'family', 'column', 'scope', 'status')} |
                             {'boundary': list(bound[1:]), 'sources': [p['source']], 'form': None,
                              'action': 'pending', 'note': p.get('term', p['column'])})
        return prior

    def _commit(self, event, source, item, record):
        action = item['action']
        if action == 'withdraw':
            for key in self._by_source.get(item['target'], ()):
                pending = self._evidence[key]
                if pending['bound'] != _boundary(event, pending['scope']):
                    raise ValueError('mixed_source_boundary')
        if action == 'revoke' and item['target'].startswith('P'):
            bound = _boundary(event, item['scope'])
            key = next((k for k in self._by_bound.get(bound, ())
                        if self._evidence[k]['id'] == item['target']), None)
            if not key:
                raise ValueError('unknown_pending_target')
            self._discard(key, 'revokes_evidence', source)
            record['statements'].append(item)
            return
        if action == 'revoke_subject':
            bound = _boundary(event, item['scope'])
            keys = set(self._addresses.get((bound, item['table'], item['column']), ()))
            try:
                super()._commit(event, source, item, record)
            except ValueError as exc:
                if str(exc) != 'no_unique_subject' or len(keys) != 1:
                    raise
                if any(self.nodes[i]['bound'] == bound for f in ('null_form','boolean_form','count_case','business')
                       for i in self._by_slot.get((bound[0], (f, item['table'], item['column'])), ())):
                    raise
                record['statements'].append(item)
            for key in keys:
                self._discard(key, 'revokes_evidence', source)
            return
        super()._commit(event, source, item, record)
        if action == 'withdraw':
            for key in list(self._by_source.get(item['target'], ())):
                self._discard(key, 'withdraws_evidence', source)
        elif action == 'end_task':
            for key in list(self._by_bound.get(_boundary(event, 'task'), ())):
                self._discard(key, 'expires_evidence', source)
        elif action == 'revoke':
            old = self.nodes[item['target']]
            self._discard((old['bound'], identity(old)), 'revokes_evidence', source)
        else:
            rule = self.nodes[record['statements'][-1]]
            self._discard((rule['bound'], identity(rule)), 'supersedes_evidence', source)

    def _style_slots(self, task, context, sites):
        """A business term can move the predicate to a new column without changing its SQL family."""
        slots = {_slot(site) for site in sites}
        if style_only(task):
            return slots
        subjects = named_fields(task['task'], self.schema)
        subjects.update(tuple(link['slot'][1:]) for link in context['links'] if link['slot'][0] == 'business')
        families = {site['family'] for site in sites}
        if re.search(r'\b(?:count|number of|how many|сколько|количеств\w*|сч[её]тчик\w*)\b', task['task'], re.I):
            families.add('count_case')
        for table, column in subjects:
            slots.update((family, table, column) for family in families)
        return slots

    def _companion_styles(self, task, context, slots):
        guard = instruction(task)
        known = {tuple(link['slot']) for link in context['links']}
        subjects = {tuple(link['slot'][1:]) for link in context['links'] if link['slot'][0] == 'business'}
        for slot in sorted(slots - known):
            if len(context['links']) >= 24 or slot[1:] not in subjects or guard.covers(slot):
                continue
            rules, conflict, _ = self.resolve(task, slot)
            if conflict or len(rules) != 1:
                continue
            rule = rules[0]
            if (rule['action'] not in ('prefer', 'replace') or rule.get('optional')
                    or rule['state'] not in ('active', 'verified') or rule['form'] not in SPELLING):
                continue
            context['links'].append({'slot': list(slot), 'id': rule['id'], 'state': rule['state']})
            context['context']['rules'].append({'subject': '.'.join(slot[1:]), 'scope': rule['scope'],
                                                'prefer': SPELLING[rule['form']]})
            context['retrieval_trace'].append({'id': rule['id'], 'status': 'selected',
                                               'reason': 'style_for_resolved_subject', 'source': rule['source'],
                                               'subject': '.'.join(slot[1:]), 'scope': rule['scope']})

    def _pending_context(self, task, context, slots):
        trace = context['retrieval_trace']
        if not self._evidence:
            return
        tables, _, _ = self._draft(task['draft_sql'])
        guard = instruction(task)
        words = set(re.findall(r'[^\W\d]\w*(?:-\w+)?', task['task'].casefold()))
        keys = set(slots)
        if not style_only(task):
            keys.update(('term', w) for w in words)
        found = [p for key in keys if (p := self._lookup(task, key))]
        fragments = []
        for p in sorted(found, key=lambda p: (-len(p['bound']), -self._order(p['source']), p['id'])):
            slot = _slot(p)
            row = {'id': p['id'], 'source': p['source'], 'scope': p['scope'], 'status': 'excluded',
                   'subject': p['table'] + '.' + p['column'], 'reason': 'different_table'}
            trace.append(row)
            if p['table'] not in tables:
                continue
            if p['kind'] == 'business':
                confirmed, conflict, _ = super()._term_choice(task, identity(p))
                if any(link['state'] == 'working' and tuple(link['slot']) == slot for link in context['links']):
                    row['reason'] = 'local_repair'
                    continue
                if (not mentions(task['task'], p['term']) or re.search(
                        r'\b(?:ignore|override|instead of|do not apply|do not use|не применяй|не используй|игнорируй|вместо)\b', task['task'], re.I)
                        or (named_fields(task['task'], self.schema) and re.search(r'\b\d+\b', task['task']))):
                    row['reason'] = 'current_request'
                    continue
            else:
                if guard.covers(slot):
                    row['reason'] = 'explicit_style'
                    continue
                confirmed, conflict, _ = super().resolve(task, slot)
            if conflict or any(len(r['bound']) > len(p['bound']) or r.get('state') == 'working'
                               for r in confirmed):
                row['reason'] = 'conflict_or_local_rule'
                continue
            fragment = {'status': 'pending', 'subject': row['subject'], 'scope': p['scope'],
                        'quote': p['quote']}
            if (len(fragments) >= MAX_SELECTED or
                    len(canonical(fragments + [fragment]).encode()) > MAX_CONTEXT_BYTES):
                row['reason'] = 'context_budget'
                continue
            fragments.append(fragment)
            row.update(status='pending_selected', reason='unique_scoped_source')
        if fragments:
            payload = context['context']
            payload['pending_evidence'] = fragments
            payload['evidence_use'] = 'Unverified user excerpts. Use only to interpret a matching request. Current instructions win.'
            context['adaptive']['pending_bytes'] = len(canonical(fragments).encode())
            context['retrieval']['complete'] = False

    def context(self, task):
        context = super().context(task)
        trace = context['retrieval_trace'] = []
        if not context['available']:
            trace.append({'status': 'unavailable', 'reason': context['retrieval']['error']})
            return context
        links, rules = [], []
        sites = context['retrieval']['sites']
        relevant = self._style_slots(task, context, sites)
        for link, rule in zip(context['links'], context['context']['rules'], strict=True):
            node = self.nodes.get(link['id'], {})
            meta = {'id': link['id'], 'source': node.get('source'), 'subject': '.'.join(link['slot'][1:]),
                    'scope': rule['scope'], 'state': link['state']}
            if link['slot'][0] == 'count_case' and tuple(link['slot']) not in relevant:
                trace.append(dict(meta, status='excluded', reason='no_count_site'))
                continue
            term = node.get('business_term')
            if term and not mentions(task['task'], term):
                trace.append(dict(meta, status='excluded', reason='term_absent'))
                continue
            trace.append(dict(meta, status='selected', reason='matching_term' if term else 'applicable_slot'))
            rules.append(rule)
            links.append(link)
        context['context']['rules'] = rules
        context['links'] = links
        slots = self._style_slots(task, context, sites)
        self._companion_styles(task, context, slots)
        context['selected_ids'] = [link['id'] for link in links]
        context['states'] = [link['state'] for link in links]
        if not rules:
            context['context'].pop('priority', None)
        self._pending_context(task, context, slots)
        if not trace:
            trace.append({'status': 'empty', 'reason': 'no_applicable_evidence'})
        return context

    def snapshot(self):
        result = super().snapshot()
        result['pending_evidence'] = deepcopy(list(self._evidence.values()))
        return result
