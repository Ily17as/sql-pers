"""Validate the observed SQL correction before learning."""
from copy import deepcopy
import math

from .model import canonical

EVENT_KEYS = frozenset({'id', 'user_id', 'stream_id', 'seq', 'time', 'project', 'task_id',
                        'task_instance_id', 'task', 'feedback', 'before_sql', 'after_sql'})


EVENT_REQUIRED = EVENT_KEYS - {'task_instance_id'}


def raw_event(event):
    if (not isinstance(event, dict) or set(event) - EVENT_KEYS
            or EVENT_REQUIRED - set(event)):
        raise ValueError('Only public raw correction fields are allowed')
    for key in EVENT_REQUIRED - {'seq', 'time'}:
        if not isinstance(event[key], str) or len(event[key].encode()) > 200000:
            raise ValueError('Raw event fields must be bounded strings')
        if key not in {'before_sql', 'after_sql'} and not event[key].strip():
            raise ValueError('Raw event identity/messages must be concrete')
    if (type(event['seq']) is not int or event['seq'] < 1
            or type(event['time']) not in {int, float} or not math.isfinite(event['time'])):
        raise ValueError('Raw event ordering is invalid')
    if event.get('task_instance_id') is not None and (not isinstance(event['task_instance_id'], str)
                                                    or not event['task_instance_id'].strip()):
        raise ValueError('Task instance is invalid')
    if len(canonical(event).encode()) > 1024 * 1024:
        raise ValueError('Raw correction size bound exceeded')
    return deepcopy(event)
