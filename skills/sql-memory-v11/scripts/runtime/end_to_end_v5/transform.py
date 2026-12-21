"""Bounded SQL style transfer using only the public draft and schema.

No historical parameter value is stored in a style selector. A complete set of
edits is rendered on a copy of the user's AST and requires a whole-query proof.
A functional correction is permitted unless the caller explicitly marks this
as a style-only task with a trusted draft.
"""
from collections import defaultdict
from copy import deepcopy
from functools import lru_cache

import duckdb
from sqlglot import exp
from sqlglot.errors import SqlglotError

from end_to_end_v1.evaluation import ensure_safe_sql
from end_to_end_v4.splitting import (MAX_SITES, SourceViewBuilder, _binding_view,
                                     _nodes, _null_slots, _value)
from typed_rewrite_memory import _audit


FORMS = {'null_form': ('case', 'coalesce'),
         'boolean_form': ('eq_true', 'is_true'),
         'count_case': ('implicit_null', 'explicit_null')}
_INPUT_ERRORS = (ValueError, KeyError, TypeError, RecursionError, SqlglotError, IndexError, duckdb.Error)


def _key(row):
    if not all(isinstance(row[k], str) for k in ('family', 'table', 'column')):
        raise ValueError('Malformed style key')
    return row['family'], row['table'].casefold(), row['column'].casefold()


def _positive_filter(node):
    # UNKNOWN differs from FALSE in a projection, a negation and nested tests.
    parent = node.parent
    while isinstance(parent, (exp.And, exp.Or, exp.Paren)):
        parent = parent.parent
    return isinstance(parent, exp.Where)


def _single_count_target(case, path, bindings):
    # An additional Boolean guard is not the measured numeric column.
    if len(case.args.get('ifs', [])) != 1 or case.this is not None:
        return None
    predicate = case.args['ifs'][0].this
    columns = {bindings.get(path + ('ifs', 0, 'this') + p) for p, item in _nodes(predicate)
               if isinstance(item, exp.Column)}
    if None in columns:
        return None
    measured = {col for col in columns if col[3] != 'BOOLEAN'} or columns
    return next(iter(measured)) if len(measured) == 1 else None


def _sites(tree, bindings):
    for path, node in _nodes(tree):
        slots = _null_slots(node)
        if slots is not None:
            family = 'null_form'
            form = 'coalesce' if slots['constructor'] == 'coalesce' else 'case'
            bound = bindings.get(path + slots['columns'][0])
        elif (isinstance(node, exp.Case) and isinstance(node.parent, exp.Count)
              and node.parent.this is node
              and (node.args.get('default') is None or isinstance(node.args['default'], exp.Null))):
            family = 'count_case'
            form = 'explicit_null' if node.args.get('default') is not None else 'implicit_null'
            bound = _single_count_target(node, path, bindings)
        elif (isinstance(node, (exp.Is, exp.EQ)) and isinstance(node.this, exp.Column)
              and isinstance(node.expression, exp.Boolean) and node.expression.this is True
              and _positive_filter(node)):
            family = 'boolean_form'
            form = 'is_true' if isinstance(node, exp.Is) else 'eq_true'
            bound = bindings.get(path + ('this',))
            if not bound or bound[3] != 'BOOLEAN':
                continue
        else:
            continue
        if bound is not None and bound[0] == 'column':
            yield {'family': family, 'table': bound[1], 'column': bound[2],
                   'form': form, 'path': list(path), 'column_type': bound[3]}


def _render(node, family, form):
    if family == 'count_case':
        result = node.copy()
        result.set('default', exp.Null() if form == 'explicit_null' else None)
        return result
    if family == 'boolean_form':
        operator = exp.Is if form == 'is_true' else exp.EQ
        return operator(this=node.this.copy(), expression=exp.Boolean(this=True))
    slots = _null_slots(node)
    column, fallback = slots['column'].copy(), slots['fallback'].copy()
    if form == 'coalesce':
        return exp.Coalesce(this=column, expressions=[fallback])
    condition = exp.Is(this=column.copy(), expression=exp.Null())
    return exp.Case(ifs=[exp.If(this=condition, true=fallback)], default=column)


def _arguments(tree, bindings):
    """Match literal slots by AST address, binding type and semantic role.

    A CASE fallback and the second argument of COALESCE have one role, although
    their physical paths differ. Assignment never depends on traversal order.
    """
    roles = {}
    literals = {}
    for path, node in _nodes(tree):
        if isinstance(node, exp.Expression):
            null = _null_slots(node)
            if null:
                origin = bindings.get(path + null['columns'][0])
                roles[path + null['fallback_path']] = path + ('null_fallback', origin)
        if not isinstance(node, exp.Literal):
            continue
        dtype = bindings.get(path)
        if not dtype or dtype[-1] in (None, 'UNKNOWN'):
            raise ValueError('Unbound literal type')
        address = roles.get(path, path)
        literals[(address, dtype[-1], node.is_string)] = node
    return literals


class Transform:
    """One bounded parse and proof cache per schema. No model or oracle access."""

    def __init__(self, schema, fixtures):
        self.schema = deepcopy(schema)
        self.fixtures = deepcopy(fixtures)
        self._builder = None
        self._inspect = lru_cache(maxsize=64)(self._parse)
        self._proof = lru_cache(maxsize=128)(self._certify)

    def close(self):
        self._inspect.cache_clear()
        self._proof.cache_clear()
        if self._builder is not None:
            self._builder.close()
            self._builder = None

    def _parse(self, sql):
        tree = ensure_safe_sql(sql, self.schema)
        bindings = _binding_view(tree, self.schema)
        sites = list(_sites(tree, bindings))
        if len(sites) > MAX_SITES:
            raise ValueError('Style site budget exceeded')
        return tree, bindings, sites

    def sites(self, sql):
        try:
            return deepcopy(self._inspect(sql)[2])
        except _INPUT_ERRORS:
            return []

    def _engine(self):
        if self._builder is None:
            self._builder = SourceViewBuilder(self.schema, self.fixtures)
        return self._builder

    def _certify(self, original, candidate):
        compare = self._engine().compare_result
        result = compare(original, candidate)
        if result['status'] == 'equivalent':
            return (result['reason'],)
        # A filter proof establishes row membership, a constructor proof
        # establishes scalar identity. Compose them on complete SQL queries.
        a, b = (self._inspect(sql)[0] for sql in (original, candidate))
        if not a.args.get('where') or not b.args.get('where') or a.args['where'] == b.args['where']:
            return ()
        middle = a.copy()
        middle.set('where', b.args['where'].copy())
        bridge = middle.sql(dialect='duckdb')
        if bridge in (candidate, original):
            return ()
        first = compare(original, bridge)
        if first['status'] != 'equivalent':
            return ()
        second = compare(bridge, candidate)
        if second['status'] != 'equivalent':
            return ()
        return (first['reason'], second['reason'])

    def extract(self, before_sql, after_sql):
        """Return directed candidate changes. Durability is a separate decision."""
        left = self.sites(before_sql)
        right = self.sites(after_sql)
        old_at = {tuple(s['path']): s for s in left}
        by_target = defaultdict(list)
        for new in right:
            by_target[_key(new)].append(new)
        changes = []
        for key, group in by_target.items():
            peers = [old_at.get(tuple(s['path'])) for s in group]
            if any(not p or p['family'] != key[0] or p['table'] != key[1]
                   or p['column_type'] != s['column_type'] for p, s in zip(peers, group)):
                continue
            if len({_key(s) for s in peers}) != 1:
                continue
            # Reordering two columns is not a change of spelling for either.
            previous = _key(peers[0])
            if previous != key and (previous in by_target or any(_key(s) == key for s in left)):
                continue
            if len({s['form'] for s in group}) != 1 or len({s['form'] for s in peers}) != 1:
                continue
            a, b = peers[0]['form'], group[0]['form']
            if a == b:
                continue
            # Prove each style direction independently of both sets of
            # functional arguments. Never assert equivalence of a mixed edit.
            forward = self.instantiate(before_sql, [{**peers[0], 'form': b}])
            reverse = self.instantiate(after_sql, [{**group[0], 'form': a}])
            if not (forward['available'] and reverse['available']):
                continue
            changes.append({'family': key[0], 'table': key[1], 'column': key[2],
                            'before': a, 'after': b, 'paths': [s['path'] for s in group],
                            'proofs': [forward['proof'], reverse['proof']]})
        return changes

    def instantiate(self, sql, choices):
        """Apply complete typed selectors on the new AST or abstain atomically."""
        def reject(reason):
            return {'available': False, 'status': 'abstained', 'reason': reason,
                    'sql': sql, 'paths': [], 'proof': []}

        try:
            source, _, sites = self._inspect(sql)
            selected = {}
            for row in choices:
                key, form = _key(row), row['form']
                if form not in FORMS[key[0]] or selected.get(key, form) != form:
                    return reject('conflicting_or_unsupported_choice')
                selected[key] = form
            if not selected.keys() <= {_key(s) for s in sites}:
                return reject('missing_subject')
            tree = source.copy()
            paths = []
            for s in sorted(sites, key=lambda x: -len(x['path'])):
                form = selected.get(_key(s))
                if form is None or s['form'] == form:
                    continue
                node = _value(tree, s['path'])
                node.replace(_render(node, s['family'], form))
                paths.append(s['path'])
            output = tree.sql(dialect='duckdb') if paths else sql
            proof = self._proof(sql, output) if paths else ('identity',)
            if not proof:
                return reject('equivalence_not_established')
            return {'available': True, 'status': 'applied' if paths else 'unchanged',
                    'sql': output, 'paths': paths, 'proof': list(proof), 'reason': None}
        except _INPUT_ERRORS:
            return reject('unsupported_query_or_choice')

    def verify(self, draft_sql, answer_sql, *, trusted):
        """Verify an answer under an explicit public workflow, never a gold label."""
        def result(sql, status, reason=None, proof=()):
            return {'available': sql is not None, 'sql': sql, 'status': status,
                    'reason': reason, 'proof': list(proof)}

        def fallback(reason):
            # Parsing alone cannot detect an unresolved field or an invalid
            # grouped query. Validate any actual fallback against its schema.
            try:
                self._engine().pipeline._identity_proof.checker.binder._describe(draft_sql, _audit())
                return result(draft_sql, 'fallback_draft', reason)
            except _INPUT_ERRORS:
                return result(None, 'unsafe', 'invalid_anchor')

        if not isinstance(answer_sql, str) or not answer_sql.strip():
            return result(None, 'unavailable', 'missing_answer')
        if trusted is not True:
            try:
                ensure_safe_sql(answer_sql, self.schema)
                return result(answer_sql, 'general')
            except _INPUT_ERRORS:
                return result(None, 'unsafe', 'invalid_answer')
        try:
            ensure_safe_sql(draft_sql, self.schema)
        except _INPUT_ERRORS:
            return result(None, 'unsafe', 'invalid_anchor')
        try:
            ensure_safe_sql(answer_sql, self.schema)
            proof = self._proof(draft_sql, answer_sql)
            if proof:
                return result(answer_sql, 'equivalent', proof=proof)
            draft, left, _ = self._inspect(draft_sql)
            answer, right, _ = self._inspect(answer_sql)
            if {v for v in left.values() if v[0] == 'column'} != {v for v in right.values() if v[0] == 'column'}:
                return fallback('changed_column')
            candidate = answer.copy()
            required = _arguments(draft, left)
            actual = _arguments(candidate, right)
            if required.keys() != actual.keys():
                return fallback('incompatible_argument_roles')
            changed = 0
            for key, value in required.items():
                if value.this != actual[key].this:
                    actual[key].replace(value.copy())
                    changed += 1
            if changed:
                sql = candidate.sql(dialect='duckdb')
                proof = self._proof(draft_sql, sql)
                if proof:
                    return {**result(sql, 'rebound', proof=proof), 'rebound_slots': changed}
            return fallback('equivalence_not_established')
        except _INPUT_ERRORS:
            return fallback('invalid_or_unsupported_answer')
