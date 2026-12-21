"""Bounded exhaustive applicability over the immutable stage-3 matcher.

Unlike PatternEngine.match's first certified witness, this adapter enumerates
all certified complete tuples. Incomplete enumeration is an unavailable result,
never a claim that unmatched or unvisited sites are inapplicable.
"""
from collections import Counter, OrderedDict
from copy import deepcopy
from threading import RLock

from applicability_stage_v1.contract import canonical, digest, validate_query
from applicability_stage_v1.patterns import PatternEngine, _at, _term


VERSION = 'sql-lifecycle-coverage-1'


def public_query(value):
    value = deepcopy(value)
    value.pop('task_instance_id', None)
    return validate_query(value)


class CoverageLimit(ValueError):
    pass


class CoverageEngine:
    def __init__(self, *, max_compiled=1024, max_candidates=64, max_combinations=128):
        if type(max_compiled) is not int or not 1 <= max_compiled <= 10000:
            raise ValueError('Invalid compiled-selector limit')
        self.engine = PatternEngine(max_candidates=max_candidates, max_combinations=max_combinations)
        self.max_compiled = max_compiled
        self._compiled = OrderedDict()
        self._compiled_bytes = 0
        self._stats = Counter()
        self._lock = RLock()
        self._closed = False

    @property
    def stats(self):
        return {**dict(self._stats), 'compiled_cache_entries': len(self._compiled),
                'compiled_cache_json_bytes': self._compiled_bytes,
                **{'engine_' + k: v for k, v in self.engine.stats.items()}}

    def _ensure_open(self):
        if self._closed:
            raise ValueError('Coverage engine is closed')

    def compile(self, entry):
        with self._lock:
            self._ensure_open()
            # Owner/scope/residency/version changes do not change AST content.
            key = digest({'sources': entry['sources'], 'joint': entry['joint']})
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

    def query_keys(self, query):
        with self._lock:
            self._ensure_open()
            return set(self.engine.query_keys(public_query(query)))

    def match_all(self, compiled, query):
        with self._lock:
            self._ensure_open()
            before = self.stats
            self._stats['coverage_calls'] += 1
            result = {'version': VERSION, 'available': True, 'complete': True,
                      'applicable': False, 'error': None, 'units': [], 'sites': []}
            try:
                query = public_query(query)
                if not compiled.get('supported'):
                    raise ValueError('unsupported_source_pattern')
                prepared = self.engine._variants(query['sql'], query['schema'])
                direct_paths = set(prepared['variants'][0]['by_path'])
                found = {}
                join_steps = 0
                complete_tuples = 0
                join_limit = self.engine.max_candidates * self.engine.max_combinations
                for variant in prepared['variants']:
                    options = []
                    for pattern in compiled['patterns']:
                        candidates = []
                        candidate_keys = set()
                        for item in variant['nodes']:
                            self._stats['candidate_nodes'] += 1
                            for orientation in ('selected', 'alternate', 'canonical'):
                                bindings = {}
                                if self.engine._match(pattern[orientation], item['node'], bindings):
                                    choice_key = canonical([list(item['path']),
                                        {name: _term(value) for name, value in bindings.items()}])
                                    if choice_key in candidate_keys:
                                        continue
                                    candidate_keys.add(choice_key)
                                    candidates.append({'path': item['path'], 'orientation': orientation,
                                                       'bindings': bindings, 'pattern': pattern})
                                    if len(candidates) > self.engine.max_candidates:
                                        raise CoverageLimit('coverage_candidate_budget')
                        options.append(candidates)
                    if any(not choices for choices in options):
                        continue

                    def combinations(index, chosen, bindings):
                        nonlocal join_steps, complete_tuples
                        if index == len(options):
                            if complete_tuples >= self.engine.max_combinations:
                                raise CoverageLimit('coverage_combination_budget')
                            complete_tuples += 1
                            self._stats['complete_tuples'] += 1
                            yield chosen, bindings
                            return
                        for candidate in options[index]:
                            if join_steps >= join_limit:
                                raise CoverageLimit('coverage_join_budget')
                            join_steps += 1
                            self._stats['join_steps'] += 1
                            path = candidate['path']
                            if any(path[:len(c['path'])] == c['path'] or
                                   c['path'][:len(path)] == path for c in chosen):
                                continue
                            merged = dict(bindings)
                            if any(k in merged and _term(merged[k]) != _term(v)
                                   for k, v in candidate['bindings'].items()):
                                continue
                            merged.update(candidate['bindings'])
                            yield from combinations(index + 1, chosen + [candidate], merged)

                    for chosen, bindings in combinations(0, [], {}):
                        paths = sorted([list(c['path']) for c in chosen], key=canonical)
                        if any(tuple(path) not in direct_paths for path in paths):
                            raise CoverageLimit('canonical_path_mapping_unknown')
                        selected = []
                        for candidate in chosen:
                            expression = self.engine._substitute(candidate['pattern']['selected'], bindings)
                            selected.append({'path': list(candidate['path']),
                                             'term': _term(expression),
                                             'sql': expression.sql(dialect='duckdb')})
                        selected.sort(key=lambda item: canonical(item['path']))
                        identity = digest([paths, selected])
                        if identity in found:
                            continue
                        branches = ('selected', 'alternate') if any(
                            c['orientation'] == 'canonical' for c in chosen) else ('selected',)
                        proofs = []
                        for canonical_side in branches:
                            candidate_tree = variant['tree'].copy()
                            for candidate in chosen:
                                side = (canonical_side if candidate['orientation'] == 'canonical' else
                                        'alternate' if candidate['orientation'] == 'selected' else 'selected')
                                replacement = self.engine._substitute(candidate['pattern'][side], bindings)
                                if candidate['path']:
                                    _at(candidate_tree, candidate['path']).replace(replacement)
                                else:
                                    candidate_tree = replacement
                            proof = self.engine._proof(query, candidate_tree)
                            self._stats['proof_requests'] += 1
                            proofs.append(proof)
                        if all(proof['equivalent'] for proof in proofs):
                            found[identity] = {'id': identity, 'paths': paths, 'selected': selected,
                                               'query_variant': variant['variant'],
                                               'certificates': [digest(proof.get('certificate')) for proof in proofs]}
                            self._stats['certified_tuples'] += 1
                        elif any(proof.get('status') not in {'equivalent', 'different', 'not_equivalent'}
                                 for proof in proofs):
                            raise CoverageLimit('coverage_proof_unavailable')
                result['units'] = sorted(found.values(), key=lambda unit: canonical([unit['paths'], unit['selected']]))
                paths = {tuple(path) for unit in result['units'] for path in unit['paths']}
                result['sites'] = [list(path) for path in sorted(paths, key=canonical)]
                result['applicable'] = bool(paths)
            except Exception as exc:
                self._stats['unavailable'] += 1
                result.update(available=False, complete=False, applicable=False, units=[], sites=[],
                              error=str(exc) if isinstance(exc, CoverageLimit) else type(exc).__name__)
            after = self.stats
            result['audit'] = {key: value - before.get(key, 0) for key, value in after.items()
                               if type(value) is int and key not in {'compiled_cache_entries', 'compiled_cache_json_bytes'}}
            return result

    def clear_caches(self, *, include_compiled=False):
        with self._lock:
            self._ensure_open()
            self.engine.clear_caches()
            if include_compiled:
                self._compiled.clear()
                self._compiled_bytes = 0

    def close(self):
        with self._lock:
            if not self._closed:
                self.engine.close()
                self._compiled.clear()
                self._compiled_bytes = 0
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
