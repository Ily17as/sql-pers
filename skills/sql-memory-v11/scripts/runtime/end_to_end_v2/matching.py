"""Bounded v2 applicability fixes without changing accepted stage sources.

Canonical normalization is an optional representation, not permission to erase
parameters.  Filter certificates prove a WHERE TRUE-set, not scalar equality.
"""
from copy import deepcopy
from itertools import product

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify

from applicability_stage_v1.contract import canonical, digest, validate_entry
from applicability_stage_v1.patterns import PatternEngine, _holes, _keys, _term
from content_extraction_v8.pipeline import ContentPipeline
from lifecycle_stage_v1.coverage import CoverageEngine
from lifecycle_stage_v1.serving import LifecycleSelector


FILTER_PROOF = 'bounded-where-true-set-v2'
MAX_ATOMS = 8
MAX_TRUTH_WORK = 32768


def _typed(sql, schema):
    tree = sqlglot.parse_one(sql, read='duckdb')
    if not isinstance(tree, exp.Select) or len(list(tree.walk())) > 1024:
        raise ValueError('A bounded SELECT is required')
    if len(list(tree.find_all(exp.Select))) != 1 or tree.args.get('with') is not None:
        raise ValueError('Nested predicate query is unsupported')
    tree = qualify(tree, dialect='duckdb', schema=schema,
                   validate_qualify_columns=True, identify=False)
    return annotate_types(tree, dialect='duckdb', schema=schema)


def _is_boolean(node):
    return isinstance(node, exp.Column) and node.type is not None and node.type.this == exp.DataType.Type.BOOLEAN


def _atom_term(node):
    # Type annotations/meta are excluded by the frozen structural term function.
    return canonical(_term(node))


def _simple_value(node):
    return isinstance(node, (exp.Column, exp.Literal, exp.Boolean, exp.Null)) or (
        isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal))


def _formula(node, atoms):
    if isinstance(node, exp.Paren):
        return _formula(node.this, atoms)
    if isinstance(node, exp.Boolean):
        return ('constant', bool(node.this))
    if isinstance(node, exp.Null):
        return ('constant', None)
    if isinstance(node, (exp.And, exp.Or)):
        return ('and' if isinstance(node, exp.And) else 'or',
                _formula(node.this, atoms), _formula(node.expression, atoms))
    if isinstance(node, exp.Not):
        return ('not', _formula(node.this, atoms))
    if isinstance(node, (exp.EQ, exp.Is)) and _is_boolean(node.this) and isinstance(node.expression, exp.Boolean):
        key = _atom_term(node.this)
        atoms.add(key)
        return ('eq' if isinstance(node, exp.EQ) else 'is', ('atom', key), bool(node.expression.this))
    if _is_boolean(node):
        key = _atom_term(node)
    elif isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Is)) and all(
            _simple_value(v) for v in (node.this, node.expression)):
        # Unchanged simple comparisons are arbitrary three-valued atoms.  We
        # assume no correlation between different comparisons, which is an
        # over-approximation and therefore cannot create a false equivalence.
        key = _atom_term(node)
    else:
        raise ValueError('Predicate is outside the bounded truth-table language')
    atoms.add(key)
    return ('atom', key)


def _evaluate(formula, env):
    kind = formula[0]
    if kind == 'constant':
        return formula[1]
    if kind == 'atom':
        return env[formula[1]]
    left = _evaluate(formula[1], env)
    if kind == 'not':
        return None if left is None else not left
    if kind == 'eq':
        return None if left is None else left == formula[2]
    if kind == 'is':
        return left is formula[2]
    right = _evaluate(formula[2], env)
    if kind == 'and':
        return False if left is False or right is False else None if left is None or right is None else True
    if kind == 'or':
        return True if left is True or right is True else None if left is None or right is None else False
    raise ValueError('Unsupported predicate formula')


def _formula_size(value):
    return 1 + sum(_formula_size(item) for item in value[1:] if isinstance(item, tuple))


def where_true_set_certificate(before_sql, after_sql, schema):
    """Prove equality of accepted rows for a small side-effect-free WHERE.

    The non-WHERE query must be structurally identical after binding.  All
    Boolean variables and unchanged simple predicates are exhaustively varied
    over TRUE/FALSE/NULL.  No samples or table data establish this certificate.
    """
    try:
        before, after = _typed(before_sql, schema), _typed(after_sql, schema)
        left_where, right_where = before.args.get('where'), after.args.get('where')
        if left_where is None or right_where is None:
            return None
        left_guard, right_guard = left_where.this.copy(), right_where.this.copy()
        before.set('where', None); after.set('where', None)
        if _term(before) != _term(after):
            return None
        atoms = set()
        left, right = _formula(left_guard, atoms), _formula(right_guard, atoms)
        if len(atoms) > MAX_ATOMS:
            return None
        names = sorted(atoms)
        if (3 ** len(names)) * (_formula_size(left) + _formula_size(right)) > MAX_TRUTH_WORK:
            return None
        for values in product((False, True, None), repeat=len(names)):
            env = dict(zip(names, values))
            if (_evaluate(left, env) is True) != (_evaluate(right, env) is True):
                return None
        return {'version': FILTER_PROOF, 'consumer': 'WHERE', 'atoms': len(names),
                'assignments': 3 ** len(names), 'before': before_sql, 'after': after_sql,
                'schema_hash': digest(schema), 'scalar_equality_claimed': False}
    except (ValueError, KeyError, TypeError, RecursionError, sqlglot.errors.SqlglotError):
        return None


def _filter_parent(node):
    current = node
    while isinstance(current, exp.Expression) and current.parent is not None:
        current = current.parent
        if isinstance(current, exp.Where):
            return True
        if isinstance(current, exp.Select):
            return False
    return False


def _source_group_certificate(source, group_id):
    pairs = [p for p in source['pairs'] if p['group_id'] == group_id]
    paths = [tuple(p.get('path', ())) for p in pairs]
    if not pairs or any(not p for p in paths) or any(
            a[:len(b)] == b or b[:len(a)] == a for i, a in enumerate(paths) for b in paths[i + 1:]):
        return False
    from applicability_stage_v1.patterns import _at
    try:
        for side, other in (('before', 'after'), ('after', 'before')):
            tree = sqlglot.parse_one(source[side + '_sql'], read='duckdb')
            changed = tree.copy()
            for pair in pairs:
                path = tuple(pair['path'])
                node = _at(changed, path)
                reference = sqlglot.parse_one(pair[side], read='duckdb')
                if _term(node) != _term(reference) or not _filter_parent(node):
                    return False
                node.replace(sqlglot.parse_one(pair[other], read='duckdb'))
            if where_true_set_certificate(tree.sql(dialect='duckdb'), changed.sql(dialect='duckdb'), source['schema']) is None:
                return False
    except (ValueError, KeyError, TypeError, RecursionError, sqlglot.errors.SqlglotError):
        return False
    return True


class ContextContentPipeline(ContentPipeline):
    """Frozen v8 plus an explicit consumer-scoped proof, with unchanged splits."""
    def __init__(self, schema, fixtures, **kwargs):
        self._context_schema = deepcopy(schema)
        super().__init__(schema, fixtures, **kwargs)

    def analyze(self, event):
        analysis = deepcopy(super().analyze(event))
        if analysis.get('status') != 'analyzed':
            return analysis
        upgraded = []
        for group in analysis.get('groups', []):
            if group['effect']['status'] != 'unresolved':
                continue
            first = where_true_set_certificate(group['isolated_before_sql'], group['isolated_after_sql'], self._context_schema)
            second = where_true_set_certificate(group['other_edits_before_sql'], event['after_sql'], self._context_schema)
            if first is None or second is None:
                continue
            evidence = {'version': FILTER_PROOF, 'contexts': [first, second], 'filter_only': True}
            effect = {'status': 'equivalent', 'reason': FILTER_PROOF, 'certificate': evidence,
                      'witness': None, 'audit': {'model_api_calls': 0}}
            group.update(candidate=True, effect=deepcopy(effect),
                         base_context_effect=deepcopy(effect), other_context_effect=deepcopy(effect))
            upgraded.append(group['id'])
        analysis.setdefault('audit', {})['contextual_filter_groups'] = upgraded
        return analysis


def prepare_entry(entry, request, assertion):
    """Carry the type of trusted proof into the new, separately versioned row."""
    result = deepcopy(entry)
    selected = set(assertion['group_ids'])
    groups = [g for g in request['groups'] if g['id'] in selected
              and g['effect'].get('reason') == FILTER_PROOF]
    if groups:
        diagnostics = result.setdefault('diagnostics', {})
        diagnostics['filter_only_groups'] = sorted(g['id'] for g in groups)
    return validate_entry(result)


class SafePatternEngine(PatternEngine):
    """Reject lossy canonical orientations and preserve typed WHERE scope."""
    def _scalar_difference(self, source, pair):
        """Detect the need for a consumer contract from actual typed sources.

        A merged confirmation may renumber group IDs, so diagnostics alone
        cannot determine whether a source's certificate was contextual.
        """
        try:
            atoms = set()
            left = _formula(self._source_node(source, pair, 'before'), atoms)
            right = _formula(self._source_node(source, pair, 'after'), atoms)
            names = sorted(atoms)
            if len(names) > MAX_ATOMS or (3 ** len(names)) * (
                    _formula_size(left) + _formula_size(right)) > MAX_TRUTH_WORK:
                return False
            for values in product((False, True, None), repeat=len(names)):
                env = dict(zip(names, values))
                if _evaluate(left, env) != _evaluate(right, env):
                    return True
        except (ValueError, KeyError, TypeError, RecursionError, sqlglot.errors.SqlglotError):
            return False
        return False

    def compile(self, entry):
        result = super().compile(entry)
        if not result.get('supported'):
            return result
        filter_groups = set(entry.get('diagnostics', {}).get('filter_only_groups', []))
        keys = set()
        for index, pattern in enumerate(result['patterns']):
            required = _holes(pattern['selected']) | _holes(pattern['alternate'])
            if _holes(pattern['canonical']) != required:
                pattern['canonical'] = {'t': 'disabled', 'reason': 'canonical_parameter_loss'}
                result.setdefault('disabled_canonical_orientations', []).append(index)
            hinted_filter = any(index < len(source['pairs']) and source['pairs'][index]['group_id'] in filter_groups
                                for source in entry['sources'])
            filter_only = hinted_filter or any(self._scalar_difference(source, source['pairs'][index])
                                              for source in entry['sources'])
            if filter_only:
                # Recheck source filter semantics rather than trusting a flag.
                if not all(_source_group_certificate(s, s['pairs'][index]['group_id']) for s in entry['sources']):
                    result.update(supported=False, diagnostics=['unverifiable_filter_only_source'])
                    return result
                # The scalar canonicalizer has no guarantee that a filter's
                # expression path still represents the same consumer boundary.
                pattern['canonical'] = {'t': 'disabled', 'reason': 'filter_only_has_no_scalar_canonical'}
                for branch in ('selected', 'alternate', 'canonical'):
                    if pattern[branch].get('t') != 'disabled':
                        pattern[branch]['_filter_only'] = True
            for branch in pattern.values():
                if isinstance(branch, dict) and branch.get('t') != 'disabled':
                    keys.update(_keys(branch))
        result['index_keys'] = [list(k) for k in sorted(keys, key=lambda x: (x[0], x[1] or ''))]
        result['topic_keys'] = sorted(root + ':' + (name or '*') for root, name in keys)
        return result

    def _match(self, pattern, value, bindings):
        if isinstance(pattern, dict):
            if pattern.get('t') == 'disabled':
                return False
            if pattern.get('_filter_only') and (not isinstance(value, exp.Expression) or not _filter_parent(value)):
                return False
        return super()._match(pattern, value, bindings)

    @staticmethod
    def _substitute(pattern, bindings):
        missing = _holes(pattern) - set(bindings)
        if missing:
            raise ValueError('incomplete_source_bindings:' + ','.join(sorted(missing)))
        return PatternEngine._substitute(pattern, bindings)

    def _proof(self, query, candidate):
        right_sql = candidate.sql(dialect='duckdb')
        key = digest(['where_true_set_v2', query['sql'], right_sql, query['schema']])
        if key in self._proofs:
            proof = self._proofs[key]
            self._proofs.move_to_end(key)
            self._stats['proof_cache_hits'] += 1
        else:
            proof = where_true_set_certificate(query['sql'], right_sql, query['schema'])
            self._put(self._proofs, key, proof)
        if proof is not None:
            self._stats['proof_calls'] += 1
            return {'equivalent': True, 'status': 'equivalent', 'reason': FILTER_PROOF,
                    'certificate': proof, 'proof_output_policy': 'consumer_scoped_where_true_set'}
        return super()._proof(query, candidate)


class SafeCoverageEngine(CoverageEngine):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.engine.close()
        self.engine = SafePatternEngine(max_candidates=self.engine.max_candidates,
                                        max_combinations=self.engine.max_combinations)

    def compile(self, entry):
        with self._lock:
            self._ensure_open()
            key = digest({'sources': entry['sources'], 'joint': entry['joint'],
                          'filter_only_groups': entry.get('diagnostics', {}).get('filter_only_groups', [])})
            if key in self._compiled:
                self._stats['compile_cache_hits'] += 1
                self._compiled.move_to_end(key)
                result = deepcopy(self._compiled[key])
            else:
                self._stats['compilations'] += 1
                result = self.engine.compile(entry)
                self._compiled[key] = deepcopy(result)
                self._compiled_bytes += len(canonical(result).encode())
                if len(self._compiled) > self.max_compiled:
                    _, expired = self._compiled.popitem(last=False)
                    self._compiled_bytes -= len(canonical(expired).encode())
                    self._stats['compile_cache_evictions'] += 1
            result['id'] = entry['id']
            return result


class _OwnedSelector(LifecycleSelector):
    def __init__(self, policy):
        super().__init__(policy, coverage=SafeCoverageEngine())
        self._owns_coverage = True


def make_selector(policy):
    return _OwnedSelector(policy)
