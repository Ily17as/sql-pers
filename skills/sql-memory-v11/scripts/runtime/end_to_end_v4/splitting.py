"""Bounded structural micro-edits and explicitly derived representation views.

Optional AST arguments are edited independently of aligned nested updates.
Only units certified in both surrounding contexts become derived views.  Their
SQL is algorithmic evidence, never presented as an observed user correction.
"""
from collections import OrderedDict
from copy import deepcopy
from threading import RLock
from time import perf_counter_ns, process_time_ns

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify

from applicability_stage_v1.contract import canonical, digest
from applicability_stage_v1.patterns import _expression, _term
from end_to_end_v1.evaluation import ensure_safe_sql
from end_to_end_v2.matching import ContextContentPipeline as FrozenContentPipeline, where_true_set_certificate
from content_extraction_v8.checker import FinalChecker
from typed_rewrite_memory import _audit

VERSION = 'unified-certified-source-transfer-4'
MAX_NODES = 1024
MAX_EDITS = 8
MAX_DEPTH = 64
MAX_VIEWS = 9
CACHE_BYTES = 4 * 1024 * 1024
MAX_MATCH_WORK = 65536
MAX_SITES = 64


class SplitAbstention(ValueError):
    pass


def _value(root, path):
    value = root
    for index, part in enumerate(path):
        if isinstance(part, int):
            if not isinstance(value, list) or not 0 <= part < len(value):
                raise SplitAbstention('Invalid list path')
            value = value[part]
        elif isinstance(value, exp.Expression):
            if part not in value.args:
                if index == len(path) - 1:
                    return None
                raise SplitAbstention('Missing intermediate AST argument')
            value = value.args[part]
        else:
            raise SplitAbstention('Invalid AST path')
    return value


def _set(root, path, value):
    value = _expression(deepcopy(value))
    if not path:
        if not isinstance(value, exp.Expression):
            raise SplitAbstention('Query root must remain an expression')
        return value.copy()
    parent, final = _value(root, path[:-1]), path[-1]
    if isinstance(final, int):
        if not isinstance(parent, list) or not 0 <= final < len(parent):
            raise SplitAbstention('Invalid list assignment')
        parent[final] = value
    elif isinstance(parent, exp.Expression):
        parent.set(final, value)
    else:
        raise SplitAbstention('Invalid argument assignment')
    return root


def _anchor(before, after, path):
    for length in range(len(path), -1, -1):
        parent = path[:length]
        try:
            left, right = _value(before, parent), _value(after, parent)
        except SplitAbstention:
            continue
        if isinstance(left, exp.Expression) and isinstance(right, exp.Expression):
            return list(parent)
    raise SplitAbstention('No common expression anchor')


def structural_edits(before, after, *, max_edits=MAX_EDITS):
    """Return disjoint patches; ambiguous sequence alignment is not guessed."""
    if type(max_edits) is not int or not 1 <= max_edits <= 32:
        raise ValueError('Invalid structural edit budget')
    if max(len(list(before.walk())), len(list(after.walk()))) > MAX_NODES:
        raise SplitAbstention('AST node budget exceeded')
    edits = []

    def add(left, right, path):
        if len(edits) >= max_edits:
            raise SplitAbstention('Structural edit budget exceeded')
        old, new = _term(left), _term(right)
        edits.append({'id': 'e' + str(len(edits)).zfill(3), 'path': list(path),
                      'before': old, 'after': new,
                      'operation': 'insert' if old is None else 'delete' if new is None else 'replace',
                      'anchor_path': _anchor(before, after, path)})

    def walk(left, right, path):
        if len(path) > MAX_DEPTH:
            raise SplitAbstention('AST depth budget exceeded')
        if _term(left) == _term(right):
            return
        if isinstance(left, exp.Expression) and type(left) is type(right):
            for name in sorted(set(left.args) | set(right.args)):
                walk(left.args.get(name), right.args.get(name), (*path, name))
            return
        if isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                raise SplitAbstention('Ambiguous changed sequence length')
            old = [canonical(_term(item)) for item in left]
            new = [canonical(_term(item)) for item in right]
            if len(set(old)) != len(old) or len(set(new)) != len(new):
                raise SplitAbstention('Ambiguous duplicate sequence members')
            if any(value in new and new.index(value) != index for index, value in enumerate(old)):
                raise SplitAbstention('Sequence reordering is not independently aligned')
            for index, (a, b) in enumerate(zip(left, right)):
                walk(a, b, (*path, index))
            return
        add(left, right, path)

    walk(before, after, ())
    # This also checks every patch's stale-value precondition and reverse map.
    if _term(apply_structural_edits(before, edits)) != _term(after):
        raise SplitAbstention('Forward reconstruction failed')
    if _term(apply_structural_edits(after, edits, forward=False)) != _term(before):
        raise SplitAbstention('Reverse reconstruction failed')
    return edits


def apply_structural_edits(tree, edits, *, forward=True):
    """Apply a checked set of nonoverlapping structural patches to a copy."""
    paths = [tuple(item['path']) for item in edits]
    if any(a[:len(b)] == b or b[:len(a)] == a for i, a in enumerate(paths) for b in paths[i + 1:]):
        raise SplitAbstention('Overlapping structural patches')
    result = tree.copy()
    for item in edits:
        old, new = ('before', 'after') if forward else ('after', 'before')
        if _term(_value(result, tuple(item['path']))) != item[old]:
            raise SplitAbstention('Stale structural patch')
        result = _set(result, tuple(item['path']), item[new])
    return result


def _proof(effect):
    if effect.get('status') != 'equivalent' or not effect.get('certificate'):
        return None
    return {key: deepcopy(effect.get(key)) for key in ('status', 'reason', 'certificate')}


def _nodes(root, path=()):
    yield path, root
    for name, value in root.args.items():
        if isinstance(value, exp.Expression):
            yield from _nodes(value, (*path, name))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, exp.Expression):
                    yield from _nodes(item, (*path, name, index))


def _binding_view(tree, schema):
    """Keep direct-tree paths while qualification resolves alias/column types."""
    if len(list(tree.find_all(exp.Select))) != 1:
        raise SplitAbstention('Nested relative matching is unsupported')
    marked = tree.copy()
    originals = {id(node): (path, node) for path, node in _nodes(marked)}
    projection_names = {node.alias.casefold() for node in marked.expressions if isinstance(node, exp.Alias)}
    typed = qualify(marked, dialect='duckdb', schema=schema,
                    validate_qualify_columns=True, identify=False)
    typed = annotate_types(typed, dialect='duckdb', schema=schema)
    tables = list(typed.find_all(exp.Table))
    aliases = {node.alias_or_name.casefold(): node.name.casefold() for node in tables}
    if len(aliases) != len(tables):
        raise SplitAbstention('Ambiguous relation bindings')
    result = {}
    # GROUP BY ordinal/alias expansion copies projection expressions. Those
    # copies have no direct original site; only surviving original objects may
    # contribute direct-path bindings. No copied metadata is treated as identity.
    for node in typed.walk():
        if id(node) not in originals:
            continue
        path, _ = originals[id(node)]
        if path in result:
            raise SplitAbstention('Ambiguous direct path mapping')
        if isinstance(node, exp.Column):
            table = aliases.get(node.table.casefold())
            if table is None:
                raise SplitAbstention('Unresolved column origin')
            result[path] = ('column', table, node.name.casefold(), node.type.sql(dialect='duckdb'))
        else:
            result[path] = ('type', node.type.sql(dialect='duckdb') if node.type else None)
    if any(isinstance(node, exp.Column) and path not in result and not (
            path and path[0] == 'group' and not node.table and node.name.casefold() in projection_names)
           for path, node in originals.values()):
        raise SplitAbstention('Original column binding was not preserved')
    return result


def _consumer(tree, path):
    """Preserve semantic consumers (COUNT/SUM/WHERE), ignoring display aliases."""
    result = []
    for length in range(len(path) - 1, -1, -1):
        node = _value(tree, path[:length])
        if not isinstance(node, exp.Expression) or isinstance(node, (exp.Alias, exp.Paren)):
            continue
        if isinstance(node, exp.Select):
            result.append(('Select', path[length] if length < len(path) else None))
            break
        result.append((type(node).__name__, path[length]))
    return result


def _relative_match(source, candidate, source_path, candidate_path, relative_path, fixed,
                    source_bindings, query_bindings, work):
    """Parameterize unchanged literal values; never substitute source SQL."""
    work[0] += 1
    if work[0] > MAX_MATCH_WORK:
        raise SplitAbstention('Relative match work budget exceeded')
    if not relative_path:
        return _term(source) == _term(candidate) == fixed
    if isinstance(source, exp.Column) and isinstance(candidate, exp.Column):
        return source_bindings.get(source_path) == query_bindings.get(candidate_path)
    if isinstance(source, exp.Literal) and isinstance(candidate, exp.Literal):
        return source.is_string == candidate.is_string and (
            source_bindings.get(source_path) == query_bindings.get(candidate_path))
    if isinstance(source, exp.Expression) and type(source) is type(candidate):
        for name in sorted(set(source.args) | set(candidate.args)):
            tail = relative_path[1:] if relative_path[0] == name else (None,)
            if not _relative_match(source.args.get(name), candidate.args.get(name),
                                   (*source_path, name), (*candidate_path, name), tail, fixed,
                                   source_bindings, query_bindings, work):
                return False
        return True
    if isinstance(source, list) and isinstance(candidate, list) and len(source) == len(candidate):
        return all(_relative_match(left, right, (*source_path, index), (*candidate_path, index),
                                   relative_path[1:] if relative_path[0] == index else (None,), fixed,
                                   source_bindings, query_bindings, work)
                   for index, (left, right) in enumerate(zip(source, candidate)))
    return _term(source) == _term(candidate)


def _null_slots(node):
    """Code-owned semantic roles for bounded, binary SQL null-filling forms."""
    if isinstance(node, exp.Coalesce) and isinstance(node.this, exp.Column) and len(node.expressions) == 1:
        return {'constructor': 'coalesce', 'column': node.this, 'fallback': node.expressions[0],
                'columns': [('this',)], 'fallback_path': ('expressions', 0)}
    if not isinstance(node, exp.Case) or node.this is not None or len(node.args.get('ifs', [])) != 1:
        return None
    branch = node.args['ifs'][0]
    if not isinstance(branch, exp.If) or branch.args.get('false') is not None:
        return None
    condition, truth, default = branch.this, branch.args.get('true'), node.args.get('default')
    if (isinstance(condition, exp.Is) and isinstance(condition.expression, exp.Null)
            and isinstance(condition.this, exp.Column) and isinstance(default, exp.Column)
            and _term(condition.this) == _term(default) and isinstance(truth, exp.Expression)):
        return {'constructor': 'case_null', 'column': default, 'fallback': truth,
                'columns': [('ifs', 0, 'this', 'this'), ('default',)], 'fallback_path': ('ifs', 0, 'true')}
    if (isinstance(condition, exp.Not) and isinstance(condition.this, exp.Is)
            and isinstance(condition.this.expression, exp.Null) and isinstance(condition.this.this, exp.Column)
            and isinstance(truth, exp.Column) and _term(condition.this.this) == _term(truth)
            and isinstance(default, exp.Expression)):
        return {'constructor': 'case_not_null', 'column': truth, 'fallback': default,
                'columns': [('ifs', 0, 'this', 'this', 'this'), ('ifs', 0, 'true')], 'fallback_path': ('default',)}
    return None


def _render_slots(template, column, fallback):
    roles = _null_slots(template)
    if roles is None:
        raise SplitAbstention('Unsupported null-fill constructor')
    result = template.copy()
    for path in roles['columns']:
        result = _set(result, path, _term(column))
    return _set(result, roles['fallback_path'], _term(fallback))


def _identity_normal_form(tree):
    """Only unconditional identities; unchanged predicates stay opaque data."""
    identities = []

    def visit(node):
        result = node.copy()
        for key, value in list(result.args.items()):
            if isinstance(value, exp.Expression):
                result.set(key, visit(value))
            elif isinstance(value, list):
                result.set(key, [visit(item) if isinstance(item, exp.Expression) else item for item in value])
        roles = _null_slots(result)
        if roles is not None and roles['constructor'] != 'coalesce':
            identities.append('binary_null_fill_constructor')
            return exp.Coalesce(this=roles['column'].copy(), expressions=[roles['fallback'].copy()])
        if isinstance(result, exp.Case) and isinstance(result.args.get('default'), exp.Null):
            identities.append('explicit_else_null')
            result.set('default', None)
        return result

    return visit(tree), identities


class _IdentityProof:
    """A per-instance safe, schema-bound normal-form proof extension.

    OR receives no Boolean simplification here. It is an unchanged opaque
    subtree on both sides of unconditional CASE identities. The old checker,
    globals, allowlists and comparator are not modified.
    """
    def __init__(self, schema, fixtures):
        self.schema = deepcopy(schema)
        self.checker = FinalChecker(schema, fixtures)

    def compare(self, before_sql, after_sql):
        try:
            before, after = ensure_safe_sql(before_sql, self.schema), ensure_safe_sql(after_sql, self.schema)
            _binding_view(before, self.schema); _binding_view(after, self.schema)
            left_raw, ids_left = _identity_normal_form(before)
            right_raw, ids_right = _identity_normal_form(after)
            # Compare bound identifiers, so a typed selector's `facts.label`
            # and the user's unqualified `label` share the same normal form.
            # Keep raw output labels for the independent DESCRIBE guard.
            left = qualify(left_raw.copy(), dialect='duckdb', schema=self.schema,
                           validate_qualify_columns=True, identify=False)
            right = qualify(right_raw.copy(), dialect='duckdb', schema=self.schema,
                            validate_qualify_columns=True, identify=False)
            if _term(left) != _term(right):
                return None
            names = sorted(set(ids_left + ids_right))
            if not names and _term(before) != _term(after):
                return None
            # DESCRIBE uses only the already-guarded in-memory SELECTs. Schema
            # equality is a guard; matching fixture outputs is never a proof.
            audit = _audit()
            outputs = [self.checker.binder._describe(sql, audit) for sql in
                       (before_sql, after_sql, left_raw.sql(dialect='duckdb'))]
            if outputs[0] != outputs[1] or outputs[0] != outputs[2]:
                return None
            return {'status': 'equivalent', 'reason': 'guarded_unconditional_normal_form_v4',
                    'certificate': {'checker_version': VERSION, 'kind': 'guarded_unconditional_identity',
                                    'identities': names or ['exact_structural_identity'],
                                    'normal_form_sha256': digest(_term(left)), 'schema_sha256': digest(self.schema),
                                    'unchanged_predicates_are_opaque': True,
                                    'same_output_names_and_types': True,
                                    'fixture_checks_are_not_equivalence_proof': True},
                    'audit': {'model_api_calls': 0, 'binding': audit}, 'witness': None}
        except Exception:
            return None

    def close(self):
        self.checker.close()


class ContextContentPipeline(FrozenContentPipeline):
    """Same edit/request schema, with the explicit v4 theorem extension."""
    def __init__(self, schema, fixtures, **kwargs):
        fixtures = list(fixtures)
        super().__init__(schema, fixtures, **kwargs)
        self._identity_proof = _IdentityProof(schema, fixtures)

    def certify(self, before, after):
        proof = self._identity_proof.compare(before, after)
        return proof if proof is not None else self.checker.compare(before, after, ordered=False)

    def analyze(self, event):
        analysis = super().analyze(event)
        if analysis.get('status') != 'analyzed':
            return analysis
        for group in analysis.get('groups', []):
            if group['candidate']:
                continue
            first = self._identity_proof.compare(group['isolated_before_sql'], group['isolated_after_sql'])
            second = (self._identity_proof.compare(group['other_edits_before_sql'], event['after_sql'])
                      if first is not None else None)
            if first is not None and second is not None:
                group.update(candidate=True, effect=deepcopy(first), base_context_effect=first, other_context_effect=second)
        return analysis

    def close(self):
        if hasattr(self, '_identity_proof'):
            self._identity_proof.close()
        super().close()


class _StructuralSourceViewBuilder:
    """Owns bounded proof/cache state for one declared schema environment."""
    def __init__(self, schema, fixtures, *, max_edits=MAX_EDITS, max_views=MAX_VIEWS, max_cache=128):
        if type(max_edits) is not int or not 1 <= max_edits <= 32:
            raise ValueError('Invalid structural edit budget')
        if type(max_views) is not int or not 1 <= max_views <= 33:
            raise ValueError('Invalid derived view budget')
        if type(max_cache) is not int or not 0 <= max_cache <= 512:
            raise ValueError('Invalid source view cache budget')
        self.schema, self.fixtures = deepcopy(schema), deepcopy(list(fixtures))
        self.max_edits, self.max_views, self.max_cache = max_edits, max_views, max_cache
        self.pipeline = ContextContentPipeline(self.schema, self.fixtures)
        self.cache, self.cache_bytes = OrderedDict(), 0
        self._instantiations, self._instantiation_bytes = OrderedDict(), 0
        self.last_diagnostics = {}
        self._closed, self._lock = False, RLock()
        self._stats = {'observations': 0, 'cache_hits': 0, 'micro_edits': 0, 'comparisons': 0,
                       'certified_views': 0, 'unsafe_sources': 0, 'abstentions': 0,
                       'relative_calls': 0, 'relative_cache_hits': 0, 'relative_sites': 0,
                       'wall_ms': 0.0, 'process_cpu_ms': 0.0, 'model_api_calls': 0}

    @property
    def stats(self):
        with self._lock:
            return {**deepcopy(self._stats), 'cache_entries': len(self.cache), 'cache_bytes': self.cache_bytes,
                    'relative_cache_entries': len(self._instantiations), 'relative_cache_bytes': self._instantiation_bytes}

    def _analyze(self, event):
        return self.pipeline.analyze({**deepcopy(event), 'task_specification': event['task'], 'ordered': False})

    def _compare(self, before, after):
        self._stats['comparisons'] += 1
        effect = self.pipeline.certify(before, after)
        found = _proof(effect)
        if found is not None:
            return found
        contextual = where_true_set_certificate(before, after, self.schema)
        if contextual is not None:
            return {'status': 'equivalent', 'reason': 'consumer_scoped_where_true_set', 'certificate': contextual}
        return None

    @staticmethod
    def _covered_non_candidates(analysis, path):
        changes = {c['id']: tuple(c['path']) for c in analysis.get('changes', [])}
        return [g['id'] for g in analysis.get('groups', []) if not g['candidate'] and any(
            (changes[e][:len(path)] == path or path[:len(changes[e])] == changes[e])
            for e in g['edit_ids'] if e in changes)]

    def prepare(self, raw):
        with self._lock:
            if self._closed:
                raise ValueError('Source-view builder is closed')
            started, cpu = perf_counter_ns(), process_time_ns()
            self._stats['observations'] += 1
            try:
                if not isinstance(raw, dict) or any(not isinstance(raw.get(k), str) or not raw[k].strip()
                                                   for k in ('id', 'user_id', 'stream_id', 'task')):
                    raise ValueError('Concrete raw source identity and task required')
                if len(canonical(raw).encode()) > 256 * 1024:
                    raise ValueError('Raw source byte bound exceeded')
                key = digest(raw)
                if key in self.cache:
                    self._stats['cache_hits'] += 1
                    self.cache.move_to_end(key)
                    views, diagnostics = self.cache[key]
                    self.last_diagnostics = deepcopy(diagnostics)
                    return deepcopy(views)
                identity = {k: raw[k] for k in ('user_id', 'stream_id', 'id')}
                parent = {'raw_identity': identity, 'raw_sha256': key,
                          'original_before_sql': raw.get('before_sql'), 'original_after_sql': raw.get('after_sql')}
                base = {'id': 'V0', 'event': deepcopy(raw), 'lineage': {'kind': 'observed', **parent},
                        'safe_sql': False, 'analysis_status': 'unavailable', 'allowed_group_ids': []}
                views, diagnostics = [base], {'version': VERSION, 'raw_sha256': key, 'edits': [], 'units': [], 'reason': None}
                try:
                    before = ensure_safe_sql(raw.get('before_sql'), self.schema)
                    after = ensure_safe_sql(raw.get('after_sql'), self.schema)
                except ValueError as exc:
                    self._stats['unsafe_sources'] += 1
                    diagnostics['reason'] = 'unsafe_or_unavailable_sql:' + str(exc)
                    return self._remember(key, views, diagnostics)
                base['safe_sql'] = True
                analysis = self._analyze(raw)
                base['analysis_status'] = analysis['status']
                base['allowed_group_ids'] = [g['id'] for g in analysis.get('groups', []) if g['candidate']]
                if analysis['status'] != 'analyzed':
                    diagnostics['reason'] = 'original_content_analysis_unavailable'
                    return self._remember(key, views, diagnostics)
                try:
                    edits = structural_edits(before, after, max_edits=self.max_edits)
                except SplitAbstention as exc:
                    self._stats['abstentions'] += 1
                    diagnostics['reason'] = str(exc)
                    return self._remember(key, views, diagnostics)
                diagnostics['edits'] = deepcopy(edits)
                diagnostics['reconstructed_after_sha256'] = digest(_term(apply_structural_edits(before, edits)))
                self._stats['micro_edits'] += len(edits)
                if len(edits) < 2:
                    diagnostics['reason'] = 'no_mixed_structural_units'
                    return self._remember(key, views, diagnostics)
                for edit in edits:
                    covered = self._covered_non_candidates(analysis, tuple(edit['path']))
                    if not covered:
                        continue
                    if len(views) >= self.max_views:
                        diagnostics['reason'] = 'derived_view_budget_exceeded'
                        break
                    isolated_after = apply_structural_edits(before, [edit])
                    after_without = apply_structural_edits(after, [edit], forward=False)
                    texts = {'before_context_before': raw['before_sql'],
                             'before_context_after': isolated_after.sql(dialect='duckdb'),
                             'after_context_before': after_without.sql(dialect='duckdb'),
                             'after_context_after': raw['after_sql']}
                    try:
                        for text in texts.values():
                            ensure_safe_sql(text, self.schema)
                        first = self._compare(texts['before_context_before'], texts['before_context_after'])
                        second = (self._compare(texts['after_context_before'], texts['after_context_after'])
                                  if first is not None else None)
                    except (ValueError, KeyError, TypeError, RecursionError, sqlglot.errors.SqlglotError):
                        first = second = None
                    unit = {'edit_id': edit['id'], 'anchor_path': edit['anchor_path'],
                            'covering_original_groups': covered, 'certified': first is not None and second is not None}
                    diagnostics['units'].append(unit)
                    if not unit['certified']:
                        continue
                    vid = 'V' + digest([key, edit])[:16]
                    event = {**deepcopy(raw), 'id': 'derived-' + digest([key, edit])[:40],
                             'before_sql': texts['after_context_before'], 'after_sql': texts['after_context_after']}
                    derived = self._analyze(event)
                    candidates = [g['id'] for g in derived.get('groups', []) if g['candidate']]
                    if derived['status'] != 'analyzed' or not candidates or len(candidates) != len(derived.get('groups', [])):
                        unit.update(certified=False, reason='derived_view_not_independently_admissible')
                        continue
                    lineage = {'kind': 'derived_isolated', 'version': VERSION, **parent,
                               'edit_script': deepcopy(edits), 'isolated_edit_id': edit['id'],
                               'anchor_path': edit['anchor_path'], 'contexts': texts,
                               'before_context_proof': first, 'after_context_proof': second,
                               'reconstruction_after_sha256': diagnostics['reconstructed_after_sha256'],
                               'is_observed_user_edit': False}
                    views.append({'id': vid, 'event': event, 'lineage': lineage, 'safe_sql': True,
                                  'analysis_status': derived['status'], 'allowed_group_ids': candidates})
                    self._stats['certified_views'] += 1
                return self._remember(key, views, diagnostics)
            finally:
                self._stats['wall_ms'] += (perf_counter_ns() - started) / 1e6
                self._stats['process_cpu_ms'] += (process_time_ns() - cpu) / 1e6

    def _remember(self, key, views, diagnostics):
        self.last_diagnostics = deepcopy(diagnostics)
        if self.max_cache:
            value = (deepcopy(views), deepcopy(diagnostics))
            size = len(canonical(value).encode())
            if size <= CACHE_BYTES:
                if key in self.cache:
                    self.cache_bytes -= len(canonical(self.cache[key]).encode())
                self.cache[key] = value
                self.cache_bytes += size
                while len(self.cache) > self.max_cache or self.cache_bytes > CACHE_BYTES:
                    _, expired = self.cache.popitem(last=False)
                    self.cache_bytes -= len(canonical(expired).encode())
        return deepcopy(views)

    def instantiate(self, view, query_sql, *, selected_side='after'):
        """Instantiate only a certified relative edit on current query sites.

        Every result contains current-query before/after/selected fragments and
        a fresh whole-query certificate. Historical literal values remain in
        immutable provenance, never in the returned executable fragments. The
        matcher keeps bound column origins, expression/function structure and
        semantic consumer roles; only unchanged typed literals are parameters.
        """
        with self._lock:
            if self._closed:
                raise ValueError('Source-view builder is closed')
            if selected_side not in ('before', 'after'):
                raise ValueError('Unknown selected source side')
            started, cpu = perf_counter_ns(), process_time_ns()
            self._stats['relative_calls'] += 1
            try:
                if not isinstance(query_sql, str) or len(query_sql.encode()) > 32768:
                    raise SplitAbstention('Unavailable or oversized relative query')
                if len(canonical(view).encode()) > 512 * 1024:
                    raise SplitAbstention('Relative source byte bound exceeded')
                key = digest([view, query_sql, selected_side, self.schema, VERSION])
                if key in self._instantiations:
                    self._stats['relative_cache_hits'] += 1
                    self._instantiations.move_to_end(key)
                    return deepcopy(self._instantiations[key])
                result = self._instantiate(view, query_sql, selected_side)
                if self.max_cache:
                    size = len(canonical(result).encode())
                    if size <= CACHE_BYTES:
                        self._instantiations[key] = deepcopy(result)
                        self._instantiation_bytes += size
                        while len(self._instantiations) > self.max_cache or self._instantiation_bytes > CACHE_BYTES:
                            _, expired = self._instantiations.popitem(last=False)
                            self._instantiation_bytes -= len(canonical(expired).encode())
                return result
            except (SplitAbstention, ValueError, KeyError, TypeError, RecursionError, sqlglot.errors.SqlglotError):
                self._stats['abstentions'] += 1
                return []
            finally:
                self._stats['wall_ms'] += (perf_counter_ns() - started) / 1e6
                self._stats['process_cpu_ms'] += (process_time_ns() - cpu) / 1e6

    def _instantiate(self, view, query_sql, selected_side):
        lineage = view['lineage']
        if lineage['kind'] != 'derived_isolated' or lineage['is_observed_user_edit'] is not False:
            raise SplitAbstention('Only explicitly derived views have relative contracts')
        for side in ('before', 'after'):
            if _proof(lineage[side + '_context_proof']) is None:
                raise SplitAbstention('Missing source context certificate')
        observed = {**view['event'], 'id': lineage['raw_identity']['id'],
                    'before_sql': lineage['original_before_sql'], 'after_sql': lineage['original_after_sql']}
        if digest(observed) != lineage['raw_sha256']:
            raise SplitAbstention('Source parent hash mismatch')
        source_before = ensure_safe_sql(view['event']['before_sql'], self.schema)
        source_after = ensure_safe_sql(view['event']['after_sql'], self.schema)
        original_before = ensure_safe_sql(lineage['original_before_sql'], self.schema)
        original_after = ensure_safe_sql(lineage['original_after_sql'], self.schema)
        script = structural_edits(original_before, original_after, max_edits=self.max_edits)
        if script != lineage['edit_script']:
            raise SplitAbstention('Source edit script mismatch')
        edits = [edit for edit in script if edit['id'] == lineage['isolated_edit_id']]
        if len(edits) != 1:
            raise SplitAbstention('Ambiguous isolated source edit')
        edit, anchor_path = edits[0], tuple(lineage['anchor_path'])
        if tuple(edit['anchor_path']) != anchor_path or tuple(edit['path'][:len(anchor_path)]) != anchor_path:
            raise SplitAbstention('Invalid relative source anchor')
        if (_term(apply_structural_edits(original_after, [edit], forward=False)) != _term(source_before)
                or _term(original_after) != _term(source_after)):
            raise SplitAbstention('Derived source pair mismatch')
        relative = tuple(edit['path'][len(anchor_path):])
        source_bindings = _binding_view(source_before, self.schema)
        # An entirely constant anchor has no user/domain binding and must not
        # turn into a rule for every unrelated constant in a new draft.
        if not any(path[:len(anchor_path)] == anchor_path and binding[0] == 'column'
                   for path, binding in source_bindings.items()):
            raise SplitAbstention('Unbound relative source anchor')
        query = ensure_safe_sql(query_sql, self.schema)
        bindings = _binding_view(query, self.schema)
        consumer = _consumer(source_before, anchor_path)
        result, work = [], [0]
        for path, node in _nodes(query):
            if type(node) is not type(_value(source_before, anchor_path)) or _consumer(query, path) != consumer:
                continue
            for orientation, source in (('before', source_before), ('after', source_after)):
                if not _relative_match(_value(source, anchor_path), node, anchor_path, path,
                                       relative, edit[orientation], source_bindings, bindings, work):
                    continue
                local = {**deepcopy(edit), 'path': list(path + relative), 'anchor_path': list(path)}
                if orientation == 'before':
                    before, after = query.copy(), apply_structural_edits(query, [local])
                else:
                    before, after = apply_structural_edits(query, [local], forward=False), query.copy()
                before_sql, after_sql = before.sql(dialect='duckdb'), after.sql(dialect='duckdb')
                ensure_safe_sql(before_sql, self.schema); ensure_safe_sql(after_sql, self.schema)
                proof = self._compare(before_sql, after_sql)
                if proof is None:
                    continue
                pair = {side: _value(tree, path).sql(dialect='duckdb')
                        for side, tree in (('before', before), ('after', after))}
                result.append({'path': list(path), **pair, 'selected': pair[selected_side],
                               'selected_side': selected_side, 'query_orientation': orientation,
                               'proof': proof, 'view_id': view['id'], 'raw_sha256': lineage['raw_sha256'],
                               'relative_operation': {**deepcopy(edit), 'path': list(relative), 'anchor_path': []},
                               'query_before_sql': before_sql, 'query_after_sql': after_sql,
                               'is_observed_user_edit': False})
                if len(result) > MAX_SITES:
                    raise SplitAbstention('Relative site budget exceeded')
                break
        self._stats['relative_sites'] += len(result)
        return result

    def close(self):
        with self._lock:
            if not self._closed:
                self.pipeline.close()
                self.cache.clear(); self.cache_bytes = 0
                self._instantiations.clear(); self._instantiation_bytes = 0
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def apply_factorization_steps(tree, steps, *, forward=True):
    """Apply an explicitly ordered reversible script, including shared anchors."""
    result = tree.copy()
    for step in (steps if forward else reversed(steps)):
        result = apply_structural_edits(result, [step], forward=forward)
    return result


class SourceViewBuilder(_StructuralSourceViewBuilder):
    """One v4 contract for structural units, semantic slots and query proofs."""
    def _compare(self, before, after):
        self._stats['comparisons'] += 1
        effect = self.pipeline.certify(before, after)
        proof = _proof(effect)
        if proof is not None:
            return proof
        contextual = where_true_set_certificate(before, after, self.schema)
        if contextual is not None:
            return {'status': 'equivalent', 'reason': 'consumer_scoped_where_true_set', 'certificate': contextual}
        if effect.get('status') not in ('result_changing', 'different', 'not_equivalent'):
            self._proof_unavailable = True
        return None

    def compare_result(self, before, after):
        """Public ordinary-transfer proof route, with explicit abstention."""
        with self._lock:
            if self._closed:
                raise ValueError('Source-view builder is closed')
            started, cpu = perf_counter_ns(), process_time_ns()
            try:
                ensure_safe_sql(before, self.schema); ensure_safe_sql(after, self.schema)
                self._proof_unavailable = False
                proof = self._compare(before, after)
                if proof is not None:
                    return {'available': True, 'complete': True, 'status': 'equivalent', 'proof': proof,
                            'reason': proof['reason'], 'error': None}
                if self._proof_unavailable:
                    return {'available': False, 'complete': False, 'status': 'unresolved', 'proof': None,
                            'reason': 'equivalence_not_established', 'error': 'proof_unavailable'}
                return {'available': True, 'complete': True, 'status': 'not_equivalent', 'proof': None,
                        'reason': 'certified_difference', 'error': None}
            except Exception as exc:
                return {'available': False, 'complete': False, 'status': 'unresolved', 'proof': None,
                        'reason': type(exc).__name__, 'error': 'unsupported_query_or_proof'}
            finally:
                self._stats['wall_ms'] += (perf_counter_ns() - started) / 1e6
                self._stats['process_cpu_ms'] += (process_time_ns() - cpu) / 1e6

    def prepare(self, raw):
        with self._lock:
            started, cpu = perf_counter_ns(), process_time_ns()
            old_wall, old_cpu = self._stats['wall_ms'], self._stats['process_cpu_ms']
            try:
                return self._prepare_v4(raw)
            finally:
                self._stats['wall_ms'] = old_wall + (perf_counter_ns() - started) / 1e6
                self._stats['process_cpu_ms'] = old_cpu + (process_time_ns() - cpu) / 1e6

    def _prepare_v4(self, raw):
        with self._lock:
            key = digest(raw)
            # The structural parent owns the same bounded cache and exact raw
            # validation. Its cached enriched result is already final.
            if key in self.cache:
                return super().prepare(raw)
            views = super().prepare(raw)
            if not views[0]['safe_sql'] or views[0]['analysis_status'] != 'analyzed':
                return views
            before, after = ensure_safe_sql(raw['before_sql'], self.schema), ensure_safe_sql(raw['after_sql'], self.schema)
            diagnostics = deepcopy(self.last_diagnostics)
            edits = diagnostics.get('edits', [])
            if not edits:
                return views
            analysis = self._analyze(raw)
            for edit in edits:
                if len(views) >= self.max_views:
                    break
                path = tuple(edit['path'])
                old, new = _value(before, path), _value(after, path)
                a, b = _null_slots(old), _null_slots(new)
                if a is None or b is None or a['constructor'] == b['constructor']:
                    continue
                if not self._covered_non_candidates(analysis, path):
                    continue
                # Align semantic roles independently of syntax constructors.
                # Column/fallback repairs retain the original constructor;
                # representation then changes constructor with new roles fixed.
                intermediate = _render_slots(old, b['column'], b['fallback'])
                if _term(intermediate) == _term(old):
                    continue  # An ordinary style group needs no mixed view.
                old_styled = _render_slots(new, a['column'], a['fallback'])
                isolated = _set(before.copy(), path, _term(old_styled))
                after_without = _set(after.copy(), path, _term(intermediate))
                first = self._compare(raw['before_sql'], isolated.sql(dialect='duckdb'))
                second = (self._compare(after_without.sql(dialect='duckdb'), raw['after_sql'])
                          if first is not None else None)
                if first is None or second is None:
                    continue
                style_id = edit['id'] + ':representation'
                event = {**deepcopy(raw), 'id': 'derived-' + digest([key, style_id, VERSION])[:40],
                         'before_sql': after_without.sql(dialect='duckdb')}
                derived = self._analyze(event)
                candidates = [g['id'] for g in derived.get('groups', []) if g['candidate']]
                if derived['status'] != 'analyzed' or not candidates or len(candidates) != len(derived.get('groups', [])):
                    continue
                steps = []
                for original in edits:
                    if original['id'] != edit['id']:
                        steps.append({**deepcopy(original), 'role': 'other_observed_edit'})
                    else:
                        steps.append({**deepcopy(original), 'id': original['id'] + ':roles',
                                      'after': _term(intermediate), 'role': 'functional_semantic_slots'})
                        steps.append({**deepcopy(original), 'id': style_id,
                                      'before': _term(intermediate), 'role': 'certified_representation'})
                if (_term(apply_factorization_steps(before, steps)) != _term(after)
                        or _term(apply_factorization_steps(after, steps, forward=False)) != _term(before)):
                    raise SplitAbstention('Semantic factorization reconstruction failed')
                lineage = {'kind': 'derived_isolated', 'version': VERSION,
                           'raw_identity': {k: raw[k] for k in ('user_id', 'stream_id', 'id')},
                           'raw_sha256': key, 'original_before_sql': raw['before_sql'],
                           'original_after_sql': raw['after_sql'], 'edit_script': deepcopy(edits),
                           'factorization_script': steps, 'isolated_edit_id': style_id, 'anchor_path': list(path),
                           'relative_contract': {'kind': 'binary_null_fill_slots', 'original_edit_id': edit['id'],
                                                 'before_template': _term(intermediate), 'after_template': _term(new)},
                           'contexts': {'before_context_before': raw['before_sql'],
                                        'before_context_after': isolated.sql(dialect='duckdb'),
                                        'after_context_before': event['before_sql'],
                                        'after_context_after': raw['after_sql']},
                           'before_context_proof': first, 'after_context_proof': second,
                           'reconstruction_after_sha256': digest(_term(after)), 'is_observed_user_edit': False}
                views.append({'id': 'V' + digest([key, style_id, VERSION])[:16], 'event': event,
                              'lineage': lineage, 'safe_sql': True, 'analysis_status': derived['status'],
                              'allowed_group_ids': candidates})
                diagnostics.setdefault('factorizations', []).append({'edit_id': edit['id'], 'style_id': style_id,
                                                                     'roles': ['column', 'fallback'], 'certified': True})
                self._stats['certified_views'] += 1
            return self._remember(key, views, diagnostics)

    def instantiate(self, view, query_sql, *, selected_side='after'):
        return self.instantiate_result(view, query_sql, selected_side=selected_side)['matches']

    def instantiate_result(self, view, query_sql, *, selected_side='after'):
        with self._lock:
            if self._closed:
                raise ValueError('Source-view builder is closed')
            if selected_side not in ('before', 'after'):
                raise ValueError('Unknown selected source side')
            started, cpu = perf_counter_ns(), process_time_ns()
            self._stats['relative_calls'] += 1
            try:
                if not isinstance(query_sql, str) or len(query_sql.encode()) > 32768:
                    raise SplitAbstention('Unavailable or oversized relative query')
                if len(canonical(view).encode()) > 512 * 1024:
                    raise SplitAbstention('Relative source byte bound exceeded')
                key = digest(['result-v4', view, query_sql, selected_side, self.schema])
                if key in self._instantiations:
                    self._stats['relative_cache_hits'] += 1
                    self._instantiations.move_to_end(key)
                    return deepcopy(self._instantiations[key])
                self._proof_unavailable = False
                matches = self._instantiate(view, query_sql, selected_side)
                if self._proof_unavailable:
                    result = {'available': False, 'complete': False, 'matches': [],
                              'error': 'proof_unavailable', 'reason': 'equivalence_not_established'}
                else:
                    result = {'available': True, 'complete': True, 'matches': matches, 'error': None,
                              'reason': 'certified_matches' if matches else 'complete_no_match'}
                if self.max_cache:
                    size = len(canonical(result).encode())
                    if size <= CACHE_BYTES:
                        self._instantiations[key] = deepcopy(result)
                        self._instantiation_bytes += size
                        while len(self._instantiations) > self.max_cache or self._instantiation_bytes > CACHE_BYTES:
                            _, expired = self._instantiations.popitem(last=False)
                            self._instantiation_bytes -= len(canonical(expired).encode())
                return result
            except Exception as exc:
                self._stats['abstentions'] += 1
                return {'available': False, 'complete': False, 'matches': [],
                        'error': 'relative_contract_unavailable', 'reason': str(exc)[:240]}
            finally:
                self._stats['wall_ms'] += (perf_counter_ns() - started) / 1e6
                self._stats['process_cpu_ms'] += (process_time_ns() - cpu) / 1e6

    def _instantiate(self, view, query_sql, selected_side):
        if 'relative_contract' not in view.get('lineage', {}):
            return super()._instantiate(view, query_sql, selected_side)
        lineage, event = view['lineage'], view['event']
        original = {**event, 'id': lineage['raw_identity']['id'], 'before_sql': lineage['original_before_sql'],
                    'after_sql': lineage['original_after_sql']}
        if digest(original) != lineage['raw_sha256'] or lineage['is_observed_user_edit'] is not False:
            raise SplitAbstention('Semantic source parent hash mismatch')
        if any(_proof(lineage[side + '_context_proof']) is None for side in ('before', 'after')):
            raise SplitAbstention('Missing semantic source context proof')
        before, after = ensure_safe_sql(original['before_sql'], self.schema), ensure_safe_sql(original['after_sql'], self.schema)
        edits = structural_edits(before, after, max_edits=self.max_edits)
        if edits != lineage['edit_script'] or (_term(apply_factorization_steps(before, lineage['factorization_script'])) != _term(after)
                or _term(apply_factorization_steps(after, lineage['factorization_script'], forward=False)) != _term(before)):
            raise SplitAbstention('Semantic source reconstruction mismatch')
        contract, anchor = lineage['relative_contract'], tuple(lineage['anchor_path'])
        if contract.get('kind') != 'binary_null_fill_slots':
            raise SplitAbstention('Unknown semantic slot contract')
        original_edit = next((edit for edit in edits if edit['id'] == contract['original_edit_id']), None)
        if original_edit is None or tuple(original_edit['path']) != anchor:
            raise SplitAbstention('Semantic contract has no original constructor edit')
        old_roles, new_roles = _null_slots(_value(before, anchor)), _null_slots(_value(after, anchor))
        if old_roles is None or new_roles is None or old_roles['constructor'] == new_roles['constructor']:
            raise SplitAbstention('Original semantic constructors are not distinct')
        expected_before = _render_slots(_value(before, anchor), new_roles['column'], new_roles['fallback'])
        expected_steps = []
        for edit in edits:
            if edit['id'] != original_edit['id']:
                expected_steps.append({**deepcopy(edit), 'role': 'other_observed_edit'})
            else:
                expected_steps.append({**deepcopy(edit), 'id': edit['id'] + ':roles',
                                       'after': _term(expected_before), 'role': 'functional_semantic_slots'})
                expected_steps.append({**deepcopy(edit), 'id': edit['id'] + ':representation',
                                       'before': _term(expected_before), 'role': 'certified_representation'})
        if lineage['factorization_script'] != expected_steps or lineage['isolated_edit_id'] != original_edit['id'] + ':representation':
            raise SplitAbstention('Semantic decomposition differs from code-owned slot correspondence')
        templates = {side: _expression(contract[side + '_template']) for side in ('before', 'after')}
        source = ensure_safe_sql(event['before_sql'], self.schema)
        if (_term(expected_before) != _term(templates['before'])
                or _term(_set(after.copy(), anchor, _term(expected_before))) != _term(source)
                or _term(ensure_safe_sql(event['after_sql'], self.schema)) != _term(after)
                or _term(_value(source, anchor)) != _term(templates['before'])
                or _term(_value(after, anchor)) != _term(templates['after'])):
            raise SplitAbstention('Semantic source templates differ from derived pair')
        source_roles = _null_slots(templates['before'])
        if source_roles is None or _null_slots(templates['after']) is None:
            raise SplitAbstention('Unsupported semantic constructor')
        source_bindings = _binding_view(source, self.schema)
        source_column = source_bindings.get(anchor + source_roles['columns'][0])
        if source_column is None or source_column[0] != 'column':
            raise SplitAbstention('Unbound semantic source column')
        query = ensure_safe_sql(query_sql, self.schema)
        bindings, consumer, work, result = _binding_view(query, self.schema), _consumer(source, anchor), [0], []
        for path, node in _nodes(query):
            roles = _null_slots(node)
            if roles is None or _consumer(query, path) != consumer:
                continue
            orientation = next((side for side, template in templates.items()
                                if roles['constructor'] == _null_slots(template)['constructor']), None)
            if orientation is None or bindings.get(path + roles['columns'][0]) != source_column:
                continue
            if not _relative_match(source_roles['fallback'], roles['fallback'],
                                   anchor + source_roles['fallback_path'], path + roles['fallback_path'], (None,), None,
                                   source_bindings, bindings, work):
                continue
            rendered = {side: _render_slots(template, roles['column'], roles['fallback'])
                        for side, template in templates.items()}
            trees = {side: _set(query.copy(), path, _term(value)) for side, value in rendered.items()}
            texts = {side: tree.sql(dialect='duckdb') for side, tree in trees.items()}
            proof = self._compare(texts['before'], texts['after'])
            if proof is None:
                continue
            pair = {side: value.sql(dialect='duckdb') for side, value in rendered.items()}
            result.append({'path': list(path), **pair, 'selected': pair[selected_side], 'selected_side': selected_side,
                           'query_orientation': orientation, 'proof': proof, 'view_id': view['id'],
                           'raw_sha256': lineage['raw_sha256'], 'relative_operation': {'kind': 'binary_null_fill_slots',
                           'copied_roles': ['current_column', 'current_fallback'], 'changed_role': 'constructor'},
                           'query_before_sql': texts['before'], 'query_after_sql': texts['after'],
                           'is_observed_user_edit': False})
            if len(result) > MAX_SITES:
                raise SplitAbstention('Relative site budget exceeded')
        self._stats['relative_sites'] += len(result)
        return result
