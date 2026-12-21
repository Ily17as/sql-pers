"""v7 online coordinator. No evaluator, references or per-bank branches."""
from copy import deepcopy
import re

from sqlglot import exp

from end_to_end_v1.baseline import raw_event
from end_to_end_v1.evaluation import ensure_safe_sql
from end_to_end_v1.model import canonical, digest, public_task
from end_to_end_v5.graph import SPELLING, _boundary, _slot, style_only
from end_to_end_v5.transform import _INPUT_ERRORS
from end_to_end_v6.graph import STOP_WORDS, _tokens
from end_to_end_v6.semantic import changes_for, explicit_style_request
from .evidence import Evidence
from .semantic import ground, interpret


def current_style(task):
    text = task['task']
    return explicit_style_request(text) or bool(re.search(
        r'\b(?:supplied form|exact spelling|as written|verbatim|do not reformat|as supplied|'
        r'сохрани (?:форму|написание)|без переформатирования|не меняй (?:форму|стиль))\b', text, re.I))


def _words(text):
    return _tokens(text) - STOP_WORDS - {'next', 'each', 'current', 'return', 'every', 'including',
                                         'keep', 'definition', 'usual', 'из', 'или', 'только'}


class GraphMemory(Evidence):
    def _threshold_repair(self, event, source, previous):
        """A single numeric predicate edit can guide this run, never rewrite SQL."""
        bound = _boundary(event, 'task')
        if (not self.self_correct or not bound[-1] or bound in self._closed_instances or
                not previous or previous['sql'] != event['before_sql']):
            return
        try:
            before, after = [self.transform._inspect(event[k])[0] for k in ('before_sql', 'after_sql')]
        except _INPUT_ERRORS:
            return
        tables = list(after.find_all(exp.Table))
        if len(tables) != 1:
            return
        table = tables[0].name.casefold()
        def direct(tree):
            where = tree.args.get('where')
            if where is None:
                return None
            test = where.this
            if (isinstance(test, (exp.GT, exp.GTE, exp.LT, exp.LTE)) and
                    isinstance(test.this, exp.Column) and isinstance(test.expression, exp.Literal)
                    and not test.expression.is_string):
                return test
            return None
        left, right = direct(before), direct(after)
        if left is None or right is None or left == right or left.this != right.this:
            return
        check = before.copy()
        check.set('where', after.args['where'].copy())
        column = right.this.name.casefold()
        if check != after or column not in self.schema.get(table, {}):
            return
        slot = ('business', table, column)
        # Reconstruct only validated expression tokens. Never retain comments.
        text = right.sql(dialect='duckdb', comments=False)
        self._business[bound[0], table].add(slot)
        self._working(bound, slot, {'family': 'business', 'table': table, 'column': column,
                      'form': None, 'source': source, 'id': 'W' + source[1:] + '.value',
                      'action': 'prefer', 'scope': 'task', 'bound': bound, 'state': 'working',
                      'text': text, 'quote': text})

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
        changes = changes_for(self.transform, event)
        previous = self._answers.get(_boundary(event, 'task'))
        related = [r for r in self._related(event, changes)
                   if r['scope'] != 'task' or tuple(r['boundary']) == _boundary(event, 'task')[1:]]
        try:
            result = interpret(self.client, event, changes, related)
        except Exception as exc:
            record.update(status='failed', error=type(exc).__name__)
            self._stats['failed_updates'] += 1
            return {'available': False, 'status': 'failed', 'source': source, 'error': record['error'],
                    'model_calls': self.client.calls - start, 'accepted_atoms': 0, 'rejected_atoms': 0}
        mode = record['learning'] = result['learning']
        if mode == 'forbid':
            # No retained raw SQL or indexed evidence. The external experiment
            # trace is a separate, explicitly recorded evaluation artifact.
            record['status'] = 'ignored'
            self._answers.pop(_boundary(event, 'task'), None)
            self.transform._inspect.cache_clear()
            self.transform._proof.cache_clear()
            return {'available': True, 'source': source, 'status': 'ignored', 'learning': mode,
                    'model_calls': self.client.calls - start, 'accepted_atoms': 0, 'rejected_atoms': 0}
        record['observed'] = {k: event.get(k) for k in (
            'id', 'time', 'user_id', 'project', 'task_id', 'task_instance_id')}
        errors, valid, seen = [], [], set()
        for index, row in enumerate(result['intents']):
            try:
                item = ground(row, event, changes, related, self.schema, mode)
                if item['scope'] == 'task' and item['kind'] not in ('application', 'none') and (
                        not event.get('task_instance_id') or _boundary(event, 'task') in self._closed_instances):
                    raise ValueError('missing_or_closed_instance')
                signature = digest({k: v for k, v in item.items() if k != 'quote'})
                if signature not in seen:
                    valid.append((index, item))
                    seen.add(signature)
            except (TypeError, KeyError, ValueError) as exc:
                errors.append({'index': index, 'reason': str(exc)[:96]})
                if str(exc) in ('style_width_and_target_required', 'invalid_width', 'unexpected_fields'):
                    self._pending_style(event, source, row, changes, mode)
        if changes:
            self._diagnose(event, source, changes, previous)
        else:
            self._threshold_repair(event, source, previous)
        self._answers.pop(_boundary(event, 'task'), None)
        for index, item in valid:
            if item['kind'] in ('application', 'none'):
                continue
            try:
                self._commit(event, source, item, record)
            except ValueError as exc:
                errors.append({'index': index, 'reason': str(exc)[:96]})
        record['status'] = ('partial' if record['statements'] else 'failed') if errors else 'updated'
        record['errors'] = errors
        self._stats['rejected_statements'] += len(errors)
        return {'available': not errors, 'status': record['status'], 'source': source, 'learning': mode,
                'accepted_atoms': len(record['statements']), 'rejected_atoms': len(errors),
                'errors': errors, 'model_calls': self.client.calls - start,
                'changes': changes, 'statements': deepcopy(record['statements'])}

    def _checked(self, task):
        if self._closed:
            raise ValueError('Memory closed')
        task = public_task(task)
        if task['schema'] != self.schema or task['time'] < self._last.get(task['user_id'], float('-inf')):
            raise ValueError('Schema mismatch or retrospective query')
        return task

    def _draft(self, sql):
        # The frozen binder and proof code share this immutable analysis.
        try:
            tree, _, sites = self.transform._inspect(sql)
        except _INPUT_ERRORS:
            tree, sites = ensure_safe_sql(sql, self.schema), []
        tables = {t.name.casefold() for t in tree.find_all(exp.Table)}
        columns = {c.name.casefold() for c in tree.find_all(exp.Column)}
        return tables, columns, deepcopy(sites)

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
        explicit = current_style(task)
        words = _words(task['task'])
        slots = set() if explicit else {_slot(site) for site in sites}
        draft_slots = slots.copy()
        if not style_only(task):
            for table in tables:
                slots.update(self._business.get((task['user_id'], table), ()))
            if self.adaptive and not explicit:
                for (boundary, slot), terms in self._hints.items():
                    if boundary == _boundary(task, 'project') and slot[1] in tables and (
                            slot[2] in words or len(words & terms) >= 2):
                        slots.add(slot)
        rules, conflicts, episodes, choices, links = [], [], [], [], []
        missing = 0
        for slot in sorted(slots):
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
        self._remember(self._answers, _boundary(task, 'task'),
                       {'sql': sql, 'selected': links, 'terms': _words(task['task']),
                        'explicit': current_style(task)}, 96)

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
        if current_style(task):
            return unchanged('current_instruction_veto')
        # General requests may change the metric or threshold. Only transform
        # the generated query itself, and only via an equivalence certificate.
        choices = []
        for slot in sorted({_slot(site) for site in sites}):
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

    def fast_answer(self, task, context=None):
        if not self.fast:
            return {'available': False, 'sql': None, 'status': 'disabled'}
        from end_to_end_v6.graph import GraphMemory as Guard
        if current_style(task):
            return {'available': False, 'sql': None, 'status': 'current_instruction_veto'}
        return Guard.fast_answer(self, task, context)
