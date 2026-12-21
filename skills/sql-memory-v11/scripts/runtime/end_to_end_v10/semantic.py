"""Link public evidence, validate individual atoms, keep justifications outside memory."""
from copy import deepcopy
import re

from end_to_end_v1.model import canonical
from end_to_end_v7.semantic import mentions, named_fields
from end_to_end_v8 import policy
from end_to_end_v9 import semantic as base
from end_to_end_v9.semantic import subject_candidates

PROMPT = base.PROMPT.replace('"intents":[...]}', '"intents":[...],"rationale":"..."}') + '''
Account for each explicit definition, override and reusable style, including when actual_changes is empty.
A new term or threshold is an agreement even if phrased as a correction. Link a named definition to its immediate continuation. Use repair only for applying existing agreements.
rationale is a short public decision summary (one sentence, <=160 chars) naming evidence clause IDs and scope or refusal. No private reasoning, SQL or invented evidence.'''

# These expressions identify evidence anchors. Only schema matches supply addresses.
_AS = re.compile(r'\b(?:счита[йюемть]+|называ[йюемть]+|treat|count|define)\s+'
                 r'["«\x27]?([^\W\d]\w*(?:-\w+)?)["»\x27]?\s+(?:как|если|as|when)\b', re.I)
_VALUE = re.compile(r'(?<!\w)[+-]?\d+(?:[.,]\d+)?(?!\w)|[\x27"][^"\x27]{1,48}[\x27"]|\b(?:true|false)\b', re.I)
_NEXT = re.compile(r'\b(?:теперь|сейчас это|нов\w* (?:порог\w*|услови\w*|определени\w*)|'
                   r'now|it (?:is|means)|the new|new (?:threshold|condition)|use instead|это)\b', re.I)
_LIMIT = re.compile(r'\b(?:unless|except|only if|excluding|кроме|за исключением|только если|'
                    r'за вычетом|не для всех|не во всех|not (?:for|in) all)\b', re.I)
_EXTERNAL = re.compile(r'\b(?:external example|external worked example|imported|hypothetical|sample only|'
                       r'внешн\w+ пример\w*|чуж\w+ пример\w*|гипотетическ\w*)\b', re.I)
_REFUSAL = re.compile(r'\b(?:(?:do not|don[’\x27]t|never) (?:retain|persist|memorise)|'
                      r'не (?:храни|фиксируй|сохрани|запомни)|without saving)\b', re.I)
_HERE = re.compile(r'\b(?:(?:this|current|our|the) (?:project|workspace)|'
                   r'(?:эт\w*|данн\w*|наш\w*) проект\w*|проекта|project default)\b', re.I)
_BOUND = re.compile(r'\b(?:only (?:in|for) (?:the )?(?:task|run|instance)|'
                    r'только (?:для |в )?(?:задач\w*|запуск\w*))\b', re.I)


def interpret(client, event, changes, related, clauses, schema):
    payload = {'correction': {k: event.get(k) for k in (
        'project', 'task_id', 'task_instance_id', 'task', 'before_sql', 'after_sql')},
        'clauses': [{'clause_id': k, 'text': q} for k, q in clauses.items()],
        'actual_changes': changes, 'related_rules': related,
        'schema': schema, 'subject_candidates': subject_candidates(event, schema, clauses),
        'required_fields': ['kind', 'op', 'scope', 'clause_id']}
    content = canonical(payload)
    if len(content.encode()) > 65536:
        raise ValueError('input_budget')
    reply = client.complete([{'role': 'system', 'content': PROMPT},
                             {'role': 'user', 'content': content}],
                            method='graph_v10', phase='interpretation', metadata={'event_id': event['id']})
    if (not isinstance(reply, dict) or set(reply) - {'learning', 'intents', 'rationale'}
            or reply.get('learning') not in ('allow', 'application', 'forbid')
            or not isinstance(reply.get('intents'), list) or len(reply['intents']) > 16):
        raise ValueError('invalid_intent_envelope')
    explanation = reply.get('rationale')
    return {'learning': reply['learning'], 'intents': reply['intents'],
            'rationale': explanation.strip()[:240] if isinstance(explanation, str) else None}


def term_evidence(text):
    alias = _AS.search(text)
    term = base.term_evidence(text)
    if alias and term and alias[1].casefold() != term.casefold():
        raise ValueError('ambiguous_definition_clause')
    # "It means ..." is a continuation, never a new named term.
    if term and term.casefold() in {'it', 'this', 'это', 'через', 'не', 'the', 'of', 'is'}:
        candidate = base._NAMED_TERM.search(text) or base._POST_TERM.search(text)
        term = candidate[1] if candidate and candidate[1].casefold() not in {'the','через','это','не','it','is'} else None
    return alias[1] if alias else term


def scope_evidence(text):
    if _LIMIT.search(text):
        raise ValueError('qualified_scope_not_supported')
    if re.search(r'\b(?:today|tonight|until|завтра|сегодня|до конца)\b', text, re.I):
        raise ValueError('unsupported_time_scope')
    task = base.temporary(text) or bool(_BOUND.search(text) or re.search(
        r'\b(?:(?:this|(?:the )?current) (?:query|request|task|report|run|export|instance)|'
        r'(?:эт\w+|текущ\w+|данн\w+) (?:запрос\w*|выборк\w*|задач\w*|отч[её]т\w*|выгрузк\w*|запуск\w*))\b',
        text, re.I))
    wide = bool(policy.WIDE.search(text))
    if wide and (task or _HERE.search(text)):
        raise ValueError('ambiguous_scope')
    if task:
        return 'task'
    if wide:
        return 'user'
    if policy.PROJECT.search(text):
        return 'project'
    return None


def refused(clauses, ids, schema):
    q = ' '.join(clauses[k] for k in ids)
    after = clauses.get(ids[-1] + 1, '')
    global_ban = any(_REFUSAL.search(t) and not named_fields(t, schema)
                     and re.search(r'\b(?:example|message|anything|anything here|пример\w*|сообщени\w*|ничего)\b', t, re.I)
                     for t in clauses.values())
    return bool(global_ban or policy.denied(q) or _REFUSAL.search(q) or _EXTERNAL.search(q)
                or policy.refused_by_followup(clauses, ids[-1], schema)
                or _REFUSAL.search(after) or any(policy.FULL_REFUSAL.search(t) for t in clauses.values()))


def fields(q, schema, term):
    return {(t, c) for t, c in named_fields(q, schema) if not term or term.casefold() != c.casefold()}


def _link(event, clauses, cid, schema):
    """A link needs a single address, one open term and a noncompeting value."""
    if cid <= 1:
        return None
    lead, q = clauses[cid - 1], clauses[cid]
    try:
        left, right = term_evidence(lead), term_evidence(q)
        a, b = scope_evidence(lead), scope_evidence(q)
    except ValueError:
        return None
    if (a and b and a != b or refused(clauses, [cid - 1, cid], schema)
            or policy.form_evidence(lead) or policy.form_evidence(q)
            or any(policy.control_word(lead + ' ' + q, k) for k in policy.CONTROL)):
        return None
    if left and right or _VALUE.search(lead) or fields(lead, schema, left):
        return None
    prefix = a and not left and len(lead.split()) <= 5 and not policy.DEFINE.search(lead)
    continuation = left and not right and _NEXT.search(q)
    if not (prefix and right or continuation):
        return None
    if len(fields(q, schema, left or right)) != 1 or not _VALUE.search(q):
        return None
    joined = re.search(re.escape(lead) + r'\s+' + re.escape(q), event['feedback'])
    return joined.group() if joined else None


def evidence_spans(event, clauses, schema):
    result = {}
    for cid, q in clauses.items():
        if cid in result:
            continue
        joined = _link(event, clauses, cid + 1, schema) if cid + 1 in clauses else None
        if joined:
            result[cid] = result[cid + 1] = ([cid, cid + 1], joined)
        else:
            result[cid] = ([cid], q)
    return result


def _grounded_scope(text, event):
    scope = scope_evidence(text)
    # Named boundaries are evidence only for the matching public event.
    patterns = {
        'task_instance_id': r'(?:for (?:the )?(?:run|instance)|в запуске|для запуска)',
        'task_id': r'(?:for (?:the )?task|для задачи)',
        'project': r'(?:(?:in|for) project|в проекте|для проекта)',
    }
    for key, prefix in patterns.items():
        names = re.findall(r'\b' + prefix + r'\s+["«\x27]?([\w-]+)', text, re.I)
        for name in names:
            if name.casefold() != (event.get(key) or '').casefold():
                raise ValueError('foreign_' + key)
    return scope


def ground(raw, event, changes, prior, schema, mode, clauses, spans=None):
    if not isinstance(raw, dict) or raw.get('kind') not in ('business', 'style'):
        return base.ground(raw, event, changes, prior, schema, mode, clauses)
    row = deepcopy(raw)
    cid = row.get('clause_id')
    if cid is None:
        cid, _ = base.previous._evidence(row, event, clauses, changes, schema)
    if type(cid) is not int or cid not in clauses:
        raise ValueError('invalid_clause_id')
    ids, text = (spans or evidence_spans(event, clauses, schema))[cid]
    if row.get('quote') and (not isinstance(row['quote'], str) or row['quote'] not in text):
        raise ValueError('unbound_feedback')
    if refused(clauses, ids, schema):
        raise ValueError('refused_clause')
    stated = _grounded_scope(text, event)
    proposed = row.get('scope')
    if (stated or proposed) != 'task':
        # "No new rules" can govern a whole message. A repair qualified by
        # such a ban leaves a separately declared preference independent.
        for k, q in clauses.items():
            if policy.no_durable(q) and not named_fields(q, schema) and not policy.form_evidence(q):
                local_style = re.search(r'\b(?:style|formatting|стил\w*|оформлен\w*)\b', q, re.I)
                linked_repair = policy.REPAIR.search(clauses.get(k - 1, '')) and k - 1 not in ids
                if k in ids or not (linked_repair or (local_style and row['kind'] != 'style')):
                    raise ValueError('no_durable_permission')
    if proposed is not None and proposed not in ('task', 'project', 'user'):
        raise ValueError('invalid_scope')
    if stated and proposed != stated:
        if stated == 'project' and proposed == 'task' and not _HERE.search(text):
            raise ValueError('unclear_project_scope')
        row['scope'] = stated
    local = dict(clauses)
    cid = ids[-1]
    if len(ids) > 1:
        local[ids[0]] = ''
        local[cid] = text
    row['clause_id'] = cid
    if row['kind'] == 'business':
        term = term_evidence(text)
        if 'term' in row and row['term'] is not None and (not isinstance(row['term'], str) or not row['term'].strip()):
            raise ValueError('invalid_business_term')
        if term and row.get('term') is None:
            row['term'] = term
        if term and len(fields(text, schema, term)) > 1:
            raise ValueError('ambiguous_business_subject')
        if row.get('term') and term and str(row['term']).casefold() != term.casefold():
            raise ValueError('invalid_business_term')
    if (mode == 'application' and stated in ('user', 'project') and policy.POSITIVE.search(text)
            and (policy.form_evidence(text) or policy.DEFINE.search(text))
            and not any(policy.denied(q) for q in clauses.values())):
        mode = 'allow'
    if row['kind'] == 'business':
        if row.get('scope') is None:
            raise ValueError('missing_scope_evidence')
        term = row.pop('term', None) or term
        if term is not None and (not isinstance(term, str) or len(term) > 96 or term not in text):
            raise ValueError('invalid_business_term')
        subject = base._subject(row, text, event, schema, clauses, term)
        row.pop('subject_id', None)
        row.update(table=subject['table'], column=subject['column'], quote=text)
        item = base._validate_existing(row, event, changes, prior, schema, mode, local)
        if item['kind'] == 'business':
            item.update(business_term=term.casefold() if term else None, term=term,
                        term_text=term, subject_id=subject['subject_id'])
    else:
        item = base.ground(row, event, changes, prior, schema, mode, local)
        if item.get('subject_clause_id') and item['subject_clause_id'] != cid:
            ids = [item['subject_clause_id'], cid]
    item['scope_source'] = 'validated_model_scope'
    item['evidence_clause_ids'] = ids
    item['model_scope'] = proposed
    if stated and proposed and proposed != stated:
        item['scope_source'] = 'normalized_from_source'
    elif stated and not proposed:
        item['scope_source'] = 'derived_from_clause'
    if len(ids) > 1:
        item['subject_clause_id'] = ids[0]
    return item
