"""Public component inputs, separate from sequence checkpoint truth."""
from copy import deepcopy
from hashlib import sha256
import math

from applicability_stage_v1.contract import canonical, digest, validate_entry
from applicability_stage_v1.contract import validate_query as _query

VERSION = 'sql-memory-lifecycle-1'
RELATIONS = {'declare', 'confirm', 'replace', 'override', 'add', 'exception', 'reopen'}


def text(value, label='identifier', limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError('Invalid ' + label)
    return value


def finite(value, label='time'):
    if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
        raise ValueError('Invalid ' + label)
    return value


def qualified_source_id(user_id, stream_id, event_id):
    for value in (user_id, stream_id, event_id):
        text(value)
    return 'source:' + sha256(canonical([user_id, stream_id, event_id]).encode()).hexdigest()


def validate_boundary(value):
    if not isinstance(value, dict) or set(value) - {'scope', 'project', 'task_id', 'task_instance_id', 'expires_at'}:
        raise ValueError('Unknown lifecycle boundary fields')
    if value.get('scope') not in {'user', 'project', 'task'}:
        raise ValueError('A known lifecycle boundary is required')
    for key in ('project', 'task_id'):
        if key in value:
            text(value[key], key)
    if value['scope'] in {'project', 'task'}:
        text(value.get('project'), 'boundary project')
    if value['scope'] == 'task':
        text(value.get('task_id'), 'boundary task')
    if 'task_instance_id' in value:
        text(value['task_instance_id'], 'task instance')
    if value.get('expires_at') is not None:
        finite(value['expires_at'], 'expiry')
    return deepcopy(value)


def _targets(value, *, empty=False):
    if (not isinstance(value, list) or len(value) > 32 or (not value and not empty)
            or any(not isinstance(x, str) or not x.strip() or len(x) > 256 for x in value)
            or len(value) != len(set(value))):
        raise ValueError('Invalid lifecycle target references')


def validate_event(value):
    if not isinstance(value, dict):
        raise ValueError('An event object is required')
    event = deepcopy(value)
    base = {'id', 'user_id', 'stream_id', 'seq', 'time', 'type'}
    kinds = {'assert': ({'entry', 'source_refs', 'relation'}, {'task_instance_id'}),
             'retract_source': ({'source_event_id'}, {'source_stream_id'}),
             'revoke': ({'targets', 'boundary', 'evidence'}, set()),
             'close_task': ({'project', 'task_id', 'task_instance_id'}, set()),
             'residency': ({'targets', 'residency'}, set()), 'tick': (set(), set())}
    if event.get('type') not in kinds:
        raise ValueError('Unknown lifecycle event type')
    required, optional = kinds[event['type']]
    if base - set(event) or required - set(event) or set(event) - base - required - optional:
        raise ValueError('Unexpected public event fields')
    for key in ('id', 'user_id', 'stream_id'):
        text(event[key], key)
    if event['user_id'] == '*':
        raise ValueError('A concrete event owner is required')
    if type(event['seq']) is not int or not 1 <= event['seq'] <= 10000000:
        raise ValueError('Invalid public stream sequence')
    finite(event['time'])
    if event['type'] == 'assert':
        relation = event['relation']
        if not isinstance(relation, dict) or set(relation) != {'kind', 'targets'} or relation['kind'] not in RELATIONS:
            raise ValueError('Invalid supplied lifecycle relation')
        _targets(relation['targets'], empty=relation['kind'] == 'declare')
        if relation['kind'] == 'declare' and relation['targets']:
            raise ValueError('Declare does not replace existing targets')
        if relation['kind'] == 'confirm' and len(relation['targets']) != 1:
            raise ValueError('Confirm names one logical rule')
        refs = event['source_refs']
        if not isinstance(refs, dict) or len(refs) > 64:
            raise ValueError('Invalid public source namespace map')
        for qualified, original in refs.items():
            if not isinstance(original, dict) or set(original) != {'user_id', 'stream_id', 'event_id'}:
                raise ValueError('Invalid original source reference')
            if original['user_id'] != event['user_id']:
                raise ValueError('A source belongs to another owner')
            if qualified != qualified_source_id(**original):
                raise ValueError('Source namespace identity mismatch')
        if event['entry'] is not None:
            entry = validate_entry(event['entry'])
            if entry['user_id'] != event['user_id']:
                raise ValueError('Another owner cannot supply this rule')
            if {s['event_id'] for s in entry['sources']} != set(refs):
                raise ValueError('Source namespace map must cover exactly the supplied evidence')
            event['entry'] = entry
        elif refs:
            raise ValueError('An ignored intention cannot invent source support')
        if 'task_instance_id' in event:
            text(event['task_instance_id'], 'task instance')
    elif event['type'] == 'retract_source':
        text(event['source_event_id'], 'source event')
        if 'source_stream_id' in event:
            text(event['source_stream_id'], 'source stream')
    elif event['type'] == 'revoke':
        _targets(event['targets'])
        event['boundary'] = validate_boundary(event['boundary'])
        evidence = event['evidence']
        if not isinstance(evidence, dict) or set(evidence) != {'text', 'quote'}:
            raise ValueError('Revocation needs its exact source evidence')
        text(evidence['text'], 'control source', 100000)
        text(evidence['quote'], 'control quote', 100000)
        if evidence['text'].count(evidence['quote']) != 1:
            raise ValueError('Control quotation is not exact and unambiguous')
    elif event['type'] == 'close_task':
        for key in ('project', 'task_id', 'task_instance_id'):
            text(event[key], key)
    elif event['type'] == 'residency':
        _targets(event['targets'])
        if event['residency'] not in {'hot', 'cold'}:
            raise ValueError('Unknown residency')
    if len(canonical(event).encode()) > 8 * 1024 * 1024:
        raise ValueError('Lifecycle event size bound exceeded')
    return event


def validate_query(value):
    if not isinstance(value, dict):
        raise ValueError('Public SQL query is required')
    value = deepcopy(value)
    instance = value.pop('task_instance_id', None)
    result = _query(value)
    if instance is not None:
        result['task_instance_id'] = text(instance, 'task instance')
    finite(result['time'])
    return result
