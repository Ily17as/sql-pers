"""v9 coordinator with the frozen v8 lifecycle and a business-contract adapter."""
from copy import deepcopy
from collections import defaultdict

from end_to_end_v1.baseline import raw_event
from end_to_end_v1.model import canonical, digest
from end_to_end_v5.graph import SPELLING, _boundary, _slot, style_only
from end_to_end_v5.transform import _INPUT_ERRORS
from end_to_end_v6.graph import _tokens
from end_to_end_v7.graph import GraphMemory as FrozenGraph, _words
from end_to_end_v7.semantic import named_fields
from end_to_end_v8.policy import TEMP, denied, instruction, permission, split_clauses
from .semantic import ground, interpret


class GraphMemory(FrozenGraph):
    def __init__(self, *args, generalize=True, apply_local=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.generalize = generalize
        self.apply_local = apply_local
        self._by_term = defaultdict(list)
        self._terms_by_slot = defaultdict(set)

    @staticmethod
    def _identity(rule):
        term = rule.get('business_term')
        return ('term', term) if term else ('column', rule['table'], rule['column'])

    def _superseded(self, rule):
        if rule['family'] != 'business':
            return super()._superseded(rule)
        ids = self._by_term.get((rule['bound'], self._identity(rule)), ())
        for rid in reversed(ids):
            if rid == rule['id']:
                return False
            newer = self.nodes[rid]
            if newer['action'] == 'replace' and newer['source'] not in self._withdrawn:
                return True
        return False

    def _term_choice(self, event, identity):
        for scope in ('task', 'project', 'user'):
            bound = _boundary(event, scope)
            if scope == 'task' and bound in self._closed_instances:
                continue
            live = []
            for rid in reversed(self._by_term.get((bound, identity), ())):
                rule = self.nodes[rid]
                if rule['source'] in self._withdrawn:
                    continue
                if self._live(rule):
                    live.append(rule)
                if rule['action'] == 'replace':
                    break
            groups = {}
            for rule in live:
                groups.setdefault((rule['table'], rule['column'], rule['text']), []).append(rule)
            if len(groups) > 1:
                return [], 'conflicting_business_definitions', bound
            if groups:
                support = next(iter(groups.values()))
                rule = {**support[0], 'state': 'verified' if len({r['support'] for r in support}) > 1 else 'active',
                        'optional': False}
                return [rule], None, bound
        return [], None, None

    def _effective(self, event, slot, *, exact_bound=None):
        if slot[0] != 'business':
            return super()._effective(event, slot, exact_bound=exact_bound)
        result = []
        for identity in sorted(self._terms_by_slot.get((event['user_id'], slot), ())):
            rules, conflict, bound = self._term_choice(event, identity)
            if exact_bound is not None and bound != exact_bound:
                continue
            if conflict:
                return [], conflict
            result.extend(r for r in rules if _slot(r) == slot)
        return result, None

    def _scope_rules(self, event, bound, slot):
        if slot[0] == 'business':
            return self._effective(event, slot, exact_bound=bound)
        return super()._scope_rules(event, bound, slot)

    def _commit(self, event, source, item, record):
        start = len(self.edges)
        self._commit_frozen(event, source, item, record)
        if item['action'] in ('revoke', 'revoke_subject', 'withdraw', 'end_task'):
            return
        rule = self.nodes[record['statements'][-1]]
        if rule['family'] != 'business':
            return
        identity = self._identity(rule)
        ids = self._by_term[rule['bound'], identity]
        # A physical column can support several independent definitions.
        self.edges[start:] = [edge for edge in self.edges[start:]
                              if edge['relation'] not in ('replaces', 'confirms', 'local_exception')
                              or self._identity(self.nodes[edge['to']]) == identity]
        if rule['action'] == 'replace':
            existing = {(e['from'], e['to']) for e in self.edges[start:] if e['relation'] == 'replaces'}
            for rid in ids:
                old = self.nodes[rid]
                if old['source'] not in self._withdrawn:
                    if (rule['id'], rid) not in existing:
                        self.edges.append({'from': rule['id'], 'to': rid, 'relation': 'replaces_definition'})
                    self._touch(old['bound'], old['table'])
        ids.append(rule['id'])
        self._terms_by_slot[event['user_id'], _slot(rule)].add(identity)

    def _generalize(self, task, bound, slot):
        if self.generalize:
            return super()._generalize(task, bound, slot)
        return None

    def _invalidate(self, bound, slot):
        """Retire dependent working evidence without touching other owners."""
        self._pending.pop((bound, slot), None)
        for key in list(self._repairs):
            task, subject = key
            if (task[:len(bound)] == bound and subject[:2] == slot[:2] and
                    (subject == slot or slot[2] == '*')):
                self._repairs.pop(key)
                self._touch(task, subject[1])
        for key in list(self._hints):
            project, subject = key
            if project[:len(bound)] == bound and subject == slot:
                self._hints.pop(key)
        self._touch(bound, slot[1])

    def _commit_frozen(self, event, source, item, record):
        action = item['action']
        if action == 'revoke_subject':
            super()._commit(event, source, item, record)
            self._invalidate(_boundary(event, item['scope']), tuple(self.edges[-1]['to']))
            return
        super()._commit(event, source, item, record)
        if action == 'revoke':
            node = self.nodes[item['target']]
            slot, bound = _slot(node), node['bound']
            self._invalidate(bound, slot)
            remaining, _ = self._scope_rules(event, bound, slot)
            if not remaining:
                self._retired[bound, slot].append(source)
        elif action == 'withdraw':
            for rid in self.sources[item['target']]['statements']:
                node = self.nodes[rid]
                self._invalidate(node['bound'], _slot(node))
        elif action == 'end_task':
            for key in list(self._repairs):
                if key[0] == _boundary(event, 'task'):
                    self._repairs.pop(key)
        else:
            node = self.nodes[record['statements'][-1]]
            if node['scope'] == 'task':
                self._repairs.pop((node['bound'], _slot(node)), None)

    def _repair(self, event, source, changes, previous, restrict):
        """A scoped veto permits a local repair but no durable hints or challenges."""
        if not previous or previous['sql'] != event['before_sql']:
            return
        if not changes:
            self._threshold_repair(event, source, previous)
            return
        if not restrict:
            self._diagnose(event, source, changes, previous)
            return
        bound = _boundary(event, 'task')
        if bound in self._closed_instances or not bound[-1]:
            return
        for edit in changes:
            slot = _slot(edit)
            old, conflict, _ = self.resolve(event, slot)
            active = [r for r in old if r['action'] in ('prefer', 'replace') and not r.get('optional')]
            if conflict or len(active) > 1:
                reason = 'conflict'
            elif not active:
                reason = 'missing_rule'
            elif active[0]['form'] != edit['after']:
                reason = 'contradicted_memory'
            elif (slot, active[0]['id']) not in previous['selected']:
                reason = 'missed_retrieval'
            else:
                reason = 'missed_application'
            diagnosis = {'from': source, 'to': list(slot), 'relation': 'diagnosis', 'reason': reason,
                         'rules': [r['id'] for r in old], 'before': edit['before'], 'after': edit['after']}
            self._diagnostics.append(diagnosis)
            self.edges.append(diagnosis)
            self._stats[reason] += 1
            if self.self_correct:
                self._working(bound, slot, {
                    **dict(zip(('family', 'table', 'column'), slot)), 'form': edit['after'],
                    'source': source, 'id': 'W' + source[1:] + '.' + str(edit['change']),
                    'change_id': edit['change'], 'action': 'prefer', 'scope': 'task',
                    'bound': bound, 'state': 'working'})

    def observe(self, event):
        if self._closed:
            raise ValueError('Memory closed')
        event = raw_event(event)
        if len(canonical(event).encode()) > 60000:
            raise ValueError('observation_budget')
        owner = event['user_id']
        stream = (owner, event['stream_id'])
        identity, fingerprint = (*stream, event['id']), digest(event)
        if identity in self._seen:
            if self._seen[identity] != fingerprint:
                raise ValueError('Conflicting event ID')
            return {'available': True, 'status': 'duplicate', 'accepted_atoms': 0, 'model_calls': 0}
        if event['seq'] <= self._cursor.get(stream, 0) or event['time'] < self._last.get(owner, float('-inf')):
            raise ValueError('Out of order observation')
        if len(self.sources) >= 4096:
            raise ValueError('Observation budget exhausted')
        self._seen[identity], self._cursor[stream], self._last[owner] = fingerprint, event['seq'], event['time']
        self._stats['observations'] += 1
        self._version[owner] += 1
        order = len(self.sources) + 1
        source = 'S' + str(order)
        record = self.sources[source] = {'order': order, 'status': 'candidate', 'statements': []}
        start = self.client.calls
        bound = _boundary(event, 'task')
        previous = self._answers.pop(bound, None)
        linked = bool(bound[-1] and previous and previous['sql'] == event['before_sql'])
        changes, related = [], []
        try:
            clauses = split_clauses(event['feedback'])
            decision = permission(clauses, linked)
            if decision != 'forbid':
                # Each candidate carries all paths of one unambiguous direction.
                for n, pair in enumerate(self.transform.extract(event['before_sql'], event['after_sql']), 1):
                    changes.append({'change': n, **{k: pair[k] for k in (
                        'family', 'table', 'column', 'before', 'after', 'paths')}})
            if decision in ('forbid', 'application'):
                result = {'learning': decision, 'intents': []}
            else:
                related = [r for r in self._related(event, changes)
                           if r['scope'] != 'task' or tuple(r['boundary']) == bound[1:]]
                result = interpret(self.client, event, changes, related, clauses, self.schema)
        except Exception as exc:
            record.update(status='failed', error=type(exc).__name__)
            self._stats['failed_updates'] += 1
            return {'available': False, 'status': 'failed', 'source': source, 'error': record['error'],
                    'model_calls': self.client.calls - start, 'accepted_atoms': 0, 'rejected_atoms': 0}
        mode = record['learning'] = result['learning']
        if mode == 'forbid':
            record['status'] = 'ignored'
            self.transform._inspect.cache_clear()
            self.transform._proof.cache_clear()
            return {'available': True, 'source': source, 'status': 'ignored', 'learning': mode,
                    'model_calls': self.client.calls - start, 'accepted_atoms': 0, 'rejected_atoms': 0}
        record['observed'] = {k: event.get(k) for k in (
            'id', 'time', 'user_id', 'project', 'task_id', 'task_instance_id')}
        record['path'] = 'local_repair' if decision == 'application' else 'model'
        errors, valid, seen = [], [], set()
        for index, row in enumerate(result['intents']):
            try:
                item = ground(row, event, changes, related, self.schema, mode, clauses)
                if item['kind'] in ('application', 'none'):
                    continue
                if item['scope'] == 'task' and (not bound[-1] or bound in self._closed_instances):
                    raise ValueError('missing_or_closed_instance')
                signature = digest({k: v for k, v in item.items() if k not in ('quote', 'clause_id')})
                if signature not in seen:
                    valid.append((index, item))
                    seen.add(signature)
            except (TypeError, KeyError, ValueError, AttributeError) as exc:
                errors.append({'index': index, 'reason': str(exc)[:96]})
                if (str(exc) == 'invalid_width' and mode == 'allow' and decision == 'interpret'
                        and not any(denied(q) for q in clauses.values()) and isinstance(row, dict)):
                    # Preserve a well-addressed conflicting replacement as a
                    # hold only. Invalid interpretations cannot become defaults.
                    pending = dict(row)
                    if type(pending.get('clause_id')) is int:
                        pending['quote'] = clauses.get(pending['clause_id'])
                    if 'change_id' in pending:
                        pending['change'] = pending['change_id']
                    self._pending_style(event, source, pending, changes, mode)
        covered = {(r['table'], r['column']) for _, r in valid if r['kind'] in ('style', 'business')}
        controls = [r for _, r in valid if r['kind'] == 'control']
        blocked = set()
        for ctrl in controls:
            if ctrl['action'] == 'revoke':
                target = self.nodes[ctrl['target']]
                blocked.add((target['table'], target['column'], target['family']))
            elif ctrl['action'] == 'revoke_subject':
                blocked.add((ctrl['table'], ctrl['column'], None))
        if linked and not controls and decision != 'mixed' and mode == 'application':
            unclaimed = [d for d in changes if (d['table'], d['column']) not in covered]
            if unclaimed or (not changes and not covered):
                self._repair(event, source, unclaimed, previous, any(denied(q) or TEMP.search(q)
                                                                    for q in clauses.values()))
        for index, item in sorted(valid, key=lambda pair: pair[1]['kind'] != 'control'):
            try:
                if item['kind'] != 'control' and any(
                        (item['table'], item['column'], family) in blocked for family in (None, item['family'])):
                    raise ValueError('withdrawn_subject')
                self._commit(event, source, item, record)
            except ValueError as exc:
                errors.append({'index': index, 'reason': str(exc)[:96]})
        record['status'] = ('partial' if record['statements'] else 'failed') if errors else 'updated'
        record['errors'] = errors
        self._stats['rejected_statements'] += len(errors)
        return {'available': not errors, 'status': record['status'], 'source': source, 'learning': mode,
                'accepted_atoms': len(record['statements']), 'rejected_atoms': len(errors),
                'errors': errors, 'model_calls': self.client.calls - start, 'path': record['path'],
                'changes': changes, 'statements': deepcopy(record['statements'])}

    def context(self, task):
        task = self._checked(task)
        try:
            tables, columns, sites = self._draft(task['draft_sql'])
        except _INPUT_ERRORS:
            return {'available': False, 'context': {'rules': []}, 'selected_ids': [],
                    'retrieval': {'available': False, 'error': 'unsupported_draft'}}
        key = (digest(task), self._stamp(task, tables))
        if key in self._cache:
            self._cache.move_to_end(key)
            self._stats['cache_hits'] += 1
            return deepcopy(self._cache[key])
        self._stats['retrievals'] += 1
        guard = instruction(task)
        words = _words(task['task'])
        draft_slots = {_slot(site) for site in sites if not guard.covers(_slot(site))}
        slots = draft_slots.copy()
        requested = named_fields(task['task'], self.schema)
        if not style_only(task):
            for table in tables:
                slots.update(self._business.get((task['user_id'], table), ()))
            # The requested field may be absent from an erroneous draft. Use an
            # indexed lookup per supported family instead of scanning the ledger.
            for table, field in requested:
                if table not in tables:
                    continue
                for family in ('null_form', 'boolean_form', 'count_case'):
                    slot = (family, table, field)
                    if guard.covers(slot):
                        continue
                    if ((task['user_id'], slot) in self._by_slot or
                            (task['user_id'], (family, table, '*')) in self._by_slot or
                            (_boundary(task, 'task'), slot) in self._repairs):
                        slots.add(slot)
            if self.adaptive:
                for (boundary, slot), terms in self._hints.items():
                    if (boundary == _boundary(task, 'project') and slot[1] in tables
                            and not guard.covers(slot) and (slot[2] in words or len(words & terms) >= 2)):
                        slots.add(slot)
        rules, conflicts, episodes, choices, links = [], [], [], [], []
        missing = 0
        for slot in sorted(slots, key=lambda s: (s[1:] not in requested, s)):
            if slot not in draft_slots and slot[0] != 'business':
                dtype = self.schema[slot[1]][slot[2]].upper()
                if ((slot[0] == 'boolean_form' and dtype not in ('BOOL', 'BOOLEAN')) or
                        (slot[0] == 'null_form' and dtype not in ('VARCHAR', 'TEXT', 'STRING'))):
                    continue
            active, conflict, held = self.resolve(task, slot)
            if conflict:
                conflicts.append({'subject': list(slot), 'reason': conflict})
                if held and len(episodes) < 3:
                    episodes.append({'source': held['source'], 'scope': held['scope'],
                                     'subject': slot[1] + '.' + slot[2], 'quote': held['quote'],
                                     'status': 'unconfirmed replacement, do not assume the previous default'})
                continue
            if not active and slot in draft_slots:
                missing += 1
            for rule in active:
                address = slot[1] + '.' + slot[2]
                if slot[0] == 'business':
                    terms = _words(rule['text'] + ' ' + rule['quote'])
                    if slot[2] not in columns and not words & terms and not (
                            _tokens(task['task']) & {'usual', 'definition', 'default', 'обычно', 'определению'}):
                        continue
                    entry = {'business_subject': address, 'scope': rule['scope'],
                             'default_only_if_unspecified': rule['quote']}
                else:
                    avoid = rule['action'] == 'avoid_before'
                    verb = 'avoid' if avoid else 'also allowed' if rule.get('optional') else 'prefer'
                    entry = {'subject': address, 'scope': rule['scope'], verb: SPELLING[rule['form']]}
                    if rule.get('state') == 'inferred':
                        entry['status'] = 'tentative, preserve supplied form if in doubt'
                    elif verb == 'prefer' and slot in draft_slots:
                        choices.append(dict(zip(('family', 'table', 'column'), slot)) | {'form': rule['form']})
                if len(rules) >= 24:
                    conflicts.append({'subject': list(slot), 'reason': 'context_limit'})
                    continue
                rules.append(entry)
                links.append({'slot': list(slot), 'id': rule['id'], 'state': rule['state']})
        payload, proof = {'rules': rules}, None
        if rules:
            payload['priority'] = 'Current task overrides defaults. Reuse notation only on its subject, never old literals.'
        if episodes:
            payload['historical_evidence'] = episodes
        if style_only(task) and choices and not conflicts:
            rendered = self.transform.instantiate(task['draft_sql'], choices)
            proof = {k: v for k, v in rendered.items() if k != 'sql'}
            if rendered['available'] and rendered['status'] == 'applied':
                payload['style_example_using_draft_arguments'] = rendered['sql']
        risk = sorted({f['reason'] for f in conflicts})
        if any(link['state'] == 'inferred' for link in links):
            risk.append('tentative_generalization')
        if missing:
            risk.append('uncovered_site')
        context = {'available': True, 'context': payload, 'links': links,
                   'selected_ids': [r['id'] for r in links], 'states': [r['state'] for r in links],
                   'retrieval': {'available': True, 'sites': sites, 'conflicts': conflicts,
                                 'complete': not risk and (proof is None or proof['available'])},
                   'adaptive': {'enabled': self.adaptive, 'risk_reasons': risk, 'risk': risk,
                                'episodes': len(episodes), 'missing_sites': missing,
                                'episode_bytes': len(canonical(episodes).encode()) if episodes else 0,
                                'episode_ids': [e['source'] for e in episodes]},
                   'render': proof}
        self._remember(self._cache, key, deepcopy(context), self._cache_size)
        return context

    def record_answer(self, task, sql, context=None):
        task = self._checked(task)
        context = self.context(task) if context is None else context
        links = {(tuple(row['slot']), row['id']) for row in context.get('links', [])}
        guard = instruction(task)
        self._remember(self._answers, _boundary(task, 'task'),
                       {'sql': sql, 'selected': links, 'terms': _words(task['task']),
                        'explicit': bool(guard.global_veto or guard.protected)}, 96)

    def finalize(self, task, sql):
        task = self._checked(task)
        if not isinstance(sql, str) or not sql.strip():
            return {'available': False, 'sql': None, 'status': 'unavailable'}
        try:
            _, _, sites = self._draft(sql)
        except _INPUT_ERRORS:
            return {'available': False, 'sql': None, 'status': 'unsafe'}
        def unchanged(reason):
            return {'available': True, 'sql': sql, 'status': reason}
        if not self.apply_local:
            return unchanged('local_application_disabled')
        guard = instruction(task)
        if guard.global_veto or (sites and all(guard.covers(_slot(s)) for s in sites)):
            return unchanged('current_instruction_veto')
        # General requests may change the metric or threshold. Only transform
        # the generated query itself, and only via an equivalence certificate.
        choices = []
        for slot in sorted({_slot(site) for site in sites}):
            if guard.covers(slot):
                continue
            rules, conflict, _ = self.resolve(task, slot)
            if conflict or len(rules) != 1:
                continue
            rule = rules[0]
            if (rule['action'] in ('prefer', 'replace') and not rule.get('optional')
                    and rule.get('state') != 'inferred'
                    and any(_slot(s) == slot and s['form'] != rule['form'] for s in sites)):
                choices.append(dict(zip(('family', 'table', 'column'), slot)) | {'form': rule['form']})
        if not choices:
            return unchanged('unchanged')
        rendered = self.transform.instantiate(sql, choices)
        return rendered if rendered['available'] else unchanged('proof_unavailable')
