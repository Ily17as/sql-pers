"""Serialize public tasks, model decisions and selected context."""
from copy import deepcopy
from hashlib import sha256
import json
import math

PUBLIC_TASK_KEYS = frozenset({'id', 'user_id', 'project', 'task_id', 'task_instance_id',
                              'time', 'task', 'draft_sql', 'schema'})


TASK_REQUIRED = PUBLIC_TASK_KEYS - {'task_instance_id'}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def strict_json(value):
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError('Duplicate JSON object key')
            result[key] = item
        return result
    return json.loads(value, object_pairs_hook=pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))


def public_task(task):
    """Reject accidentally forwarded evaluation truth at the generator boundary."""
    if (not isinstance(task, dict) or set(task) - PUBLIC_TASK_KEYS
            or TASK_REQUIRED - set(task)):
        raise ValueError('Only the complete public task may reach generation')
    for key in ('id', 'user_id', 'project', 'task_id', 'task', 'draft_sql'):
        if not isinstance(task[key], str) or not task[key].strip():
            raise ValueError('Public task text is required')
    if (not isinstance(task['schema'], dict) or not task['schema']
            or type(task['time']) not in {int, float} or not math.isfinite(task['time'])):
        raise ValueError('Public schema and finite task time are required')
    if task.get('task_instance_id') is not None and (not isinstance(task['task_instance_id'], str)
                                                   or not task['task_instance_id'].strip()):
        raise ValueError('Task instance must be concrete if supplied')
    canonical(task)
    return deepcopy(task)


def memory_payload(context):
    """Use only the memory content, never selector diagnostics or timing fields."""
    if not isinstance(context, dict):
        raise ValueError('Context must be an object')
    if 'context' in context and ('context_bytes' in context or 'selected_ids' in context):
        value = context['context']
        if isinstance(value, str):
            value = strict_json(value)
    elif 'profile' in context and 'source_catalog' in context:
        value = {'profile': deepcopy(context['profile']),
                 'source_catalog': deepcopy(context['source_catalog'])}
    else:
        value = deepcopy(context)
    if not isinstance(value, dict):
        raise ValueError('Memory payload must be an object')
    canonical(value)
    return deepcopy(value)
