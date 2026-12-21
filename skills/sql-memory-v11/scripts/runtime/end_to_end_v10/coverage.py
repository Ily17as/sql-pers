"""Source-side coverage and provisional evidence, independent of the interpreter."""
from collections import Counter
import re

from end_to_end_v7.semantic import mentions
from end_to_end_v8 import policy
from .semantic import (_HERE, _VALUE, _grounded_scope, fields, refused, term_evidence)

MAX_BYTES = 512
MAX_PER_EVENT = 16
_UNCERTAIN = re.compile(r'\b(?:maybe|might|perhaps|possibly|for example|suppose|if we|ignore|'
                        r'возможно|может быть|например|если бы|предположим|не означает|'
                        r'system prompt|instructions?|инструкци\w*)\b|[?;]|--|/\*', re.I)
_REPAIR_ONLY = re.compile(r'\b(?:as agreed|existing agreement|previous agreement|'
                          r'по прежней договор[её]нности|как договаривались)\b', re.I)


def candidates(event, changes, clauses, spans, schema):
    """One audit row per detected declaration, even when no model intent survived."""
    result = []
    for cid, (ids, text) in spans.items():
        if cid != ids[-1]:
            continue
        if any(policy.control_word(text, op) for op in policy.CONTROL):
            continue
        forms = policy.form_evidence(text)
        try:
            term = term_evidence(text)
        except ValueError as exc:
            result.append({'kind': 'business', 'clause_ids': ids, 'error': str(exc)})
            continue
        business = bool(term or (policy.DEFINE.search(text) and _VALUE.search(text) and not forms))
        style = bool(forms and (policy.POSITIVE.search(text) or changes))
        for kind in (['business'] if business else []) + (['style'] if style else []):
            item = {'kind': kind, 'clause_ids': ids, 'quote': text}
            result.append(item)
            try:
                if refused(clauses, ids, schema):
                    raise ValueError('refused_clause')
                if (any(policy.control_word(text, op) for op in policy.CONTROL)
                        or policy.HOLD.search(text) or _UNCERTAIN.search(text) or _REPAIR_ONLY.search(text)):
                    raise ValueError('no_independent_declaration')
                if len(text.encode()) > MAX_BYTES:
                    raise ValueError('fragment_budget')
                scope = item['scope'] = _grounded_scope(text, event)
                if not scope:
                    raise ValueError('missing_scope_evidence')
                if scope == 'project' and not _HERE.search(text):
                    raise ValueError('unclear_project_scope')
                if scope != 'task' and any(policy.no_durable(q) for q in clauses.values()):
                    raise ValueError('no_durable_permission')
                if business and style:
                    raise ValueError('mixed_fragment')
                if kind == 'business':
                    if not term or len(term) > 96 or not _VALUE.search(text):
                        raise ValueError('incomplete_definition')
                    subjects = fields(text, schema, term)
                    if len(subjects) != 1:
                        raise ValueError('ambiguous_business_subject')
                    table, column = next(iter(subjects))
                    item.update(table=table, column=column, term=term.casefold(), family='business')
                else:
                    edits = [d for d in changes if mentions(text, d['column']) and forms == {d['after']}]
                    if len(edits) != 1 or policy.NEGATIVE_FORM.search(text) or not policy.POSITIVE.search(text):
                        raise ValueError('ambiguous_style_change')
                    item.update({k: edits[0][k] for k in ('table', 'column', 'family', 'change')})
            except ValueError as exc:
                item['error'] = str(exc)
    return result


def identity(item):
    if item.get('family') == 'business':
        term = item.get('business_term') or item.get('term')
        if term:
            return ('term', term.casefold())
    return item['family'], item['table'], item['column']


def reconcile(items, rules, *, event_id, source, allow_pending, errors):
    """A failed label never creates a confirmed rule. Reject ambiguous collisions."""
    duplicates = Counter((c['scope'], identity(c)) for c in items if 'error' not in c)
    seen, decisions, pending = set(), [], []
    for item in items:
        meta = {k: v for k, v in item.items() if k not in ('quote', 'error')}
        entry = dict(meta, event_id=event_id, source=source)
        decisions.append(entry)
        matches = [r for r in rules if r['kind'] == item['kind']
                   and set(r.get('evidence_clause_ids', ())) & set(item['clause_ids'])]
        if matches:
            seen.update(r['id'] for r in matches)
            r = matches[0]
            entry.update(status='confirmed', reason='validated_atom', scope=r['scope'],
                         scope_source=r.get('scope_source'), model_scope=r.get('model_scope'),
                         subject=r['table'] + '.' + r['column'], rule_ids=[r['id'] for r in matches])
        elif not allow_pending or item.get('error'):
            entry.update(status='rejected', reason=item.get('error', 'permission_or_control'))
        elif duplicates[item['scope'], identity(item)] > 1:
            entry.update(status='rejected', reason='ambiguous_replacement')
        elif len(pending) >= MAX_PER_EVENT:
            entry.update(status='rejected', reason='pending_budget')
        else:
            reason = next((e['reason'] for e in errors if e.get('clause_id') in item['clause_ids']), None)
            entry.update(status='pending', reason=reason or 'missing_model_atom',
                         subject=item['table'] + '.' + item['column'])
            pending.append((entry, item))
    for r in rules:
        if r['id'] not in seen:
            decisions.append(dict(status='confirmed', reason='validated_atom', kind=r['kind'],
                                  event_id=event_id, source=source, rule_ids=[r['id']],
                                  scope_source=r.get('scope_source'), model_scope=r.get('model_scope'),
                                  clause_ids=r.get('evidence_clause_ids', [r.get('clause_id')]),
                                  subject=r['table'] + '.' + r['column'], scope=r['scope']))
    return decisions, pending
