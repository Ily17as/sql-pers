"""Bounded shared memory/query inputs; evaluation truth is not a runtime field."""
from copy import deepcopy
from hashlib import sha256
import json
import math

from sqlglot import exp

VERSION = 'sql-memory-applicability-1'


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode('utf-8')).hexdigest()


def _text(value, label, limit=256, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError('Invalid ' + label)
    return value


def _object(value, required, optional=()):
    if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
        raise ValueError('Unexpected applicability object fields')


def _finite(value, label):
    if type(value) not in {int, float} or not math.isfinite(value):
        raise ValueError('Invalid ' + label)
    return value


def validate_schema(schema):
    if not isinstance(schema, dict) or not 1 <= len(schema) <= 16:
        raise ValueError('A bounded public relation schema is required')
    for table, columns in schema.items():
        _text(table, 'table name', 128)
        if not isinstance(columns, dict) or not 1 <= len(columns) <= 128:
            raise ValueError('Invalid public column schema')
        for column, dtype in columns.items():
            _text(column, 'column name', 128)
            _text(dtype, 'SQL type', 128)
            try:
                parsed = exp.DataType.build(dtype, dialect='duckdb')
                if parsed.this in {exp.DataType.Type.UNKNOWN, exp.DataType.Type.USERDEFINED}:
                    raise ValueError()
            except Exception:
                raise ValueError('Unsupported declared SQL type') from None
    return deepcopy(schema)


def validate_query(query):
    _object(query, {'id', 'user_id', 'project', 'task_id', 'sql', 'schema'}, {'time', 'task', 'ordered'})
    query = deepcopy(query)
    for key in ('id', 'user_id', 'project', 'task_id'):
        _text(query[key], key)
        if query[key] == '*':
            raise ValueError('Query identity and scope must be concrete')
    _text(query['sql'], 'SQL draft', 100000)
    validate_schema(query['schema'])
    query.setdefault('time', 0)
    query.setdefault('task', '')
    query.setdefault('ordered', False)
    _finite(query['time'], 'query time')
    _text(query['task'], 'task text', 100000, empty=True)
    if type(query['ordered']) is not bool:
        raise ValueError('ordered must be Boolean')
    if len(canonical(query).encode('utf-8')) > 1024 * 1024:
        raise ValueError('Query byte bound exceeded')
    return query


def validate_entry(entry):
    required = {'id', 'user_id', 'scope', 'project', 'task_id', 'lifetime', 'action', 'joint',
                'status', 'reasons', 'expires_at', 'sources'}
    _object(entry, required, {'conditions', 'source_track', 'diagnostics'})
    entry = deepcopy(entry)
    entry.setdefault('conditions', [])
    for key in ('id', 'user_id', 'project', 'task_id'):
        _text(entry[key], key)
    if entry['user_id'] == '*' or entry['project'] == '*':
        raise ValueError('Source owner/project anchors must be concrete')
    if entry['scope'] not in {'task', 'project', 'user', 'unknown'}:
        raise ValueError('Unknown memory scope')
    if entry['lifetime'] not in {'current_task', 'durable', 'unknown'}:
        raise ValueError('Unknown memory lifetime')
    if entry['action'] not in {'choose', 'avoid'} or entry['status'] not in {'active', 'pending'}:
        raise ValueError('Unknown memory action or status')
    if type(entry['joint']) is not bool:
        raise ValueError('joint must be Boolean')
    if (not isinstance(entry['reasons'], list) or len(entry['reasons']) > 64
            or any(not isinstance(x, str) for x in entry['reasons'])):
        raise ValueError('Invalid pending reasons')
    if not isinstance(entry['conditions'], list) or len(entry['conditions']) > 32:
        raise ValueError('Invalid quoted conditions')
    if entry['expires_at'] is not None:
        _finite(entry['expires_at'], 'supplied expiry')
    if (not isinstance(entry['sources'], list) or len(entry['sources']) > 64
            or (not entry['sources'] and entry['status'] == 'active')):
        raise ValueError('Active memory needs bounded supporting sources')
    identities = set()
    for source in entry['sources']:
        _object(source, {'event_id', 'schema', 'messages', 'evidence', 'pairs', 'before_sql', 'after_sql'},
                {'source_revision', 'source_hash'})
        _text(source['event_id'], 'source event')
        if source['event_id'] in identities:
            raise ValueError('Duplicate source event does not create support')
        identities.add(source['event_id'])
        validate_schema(source['schema'])
        _object(source['messages'], {'task', 'feedback'})
        for text in source['messages'].values():
            _text(text, 'source message', 100000, empty=True)
        for side in ('before_sql', 'after_sql'):
            _text(source[side], side, 100000)
        if (not isinstance(source['evidence'], list) or len(source['evidence']) > 64
                or (entry['status'] == 'active' and not source['evidence'])):
            raise ValueError('Invalid source evidence')
        for span in source['evidence']:
            if not isinstance(span, dict) or span.get('source') not in source['messages']:
                raise ValueError('Invalid source span')
            quote = _text(span.get('quote'), 'source quote', 100000)
            text = source['messages'][span['source']]
            if type(span.get('start')) is int and type(span.get('end')) is int:
                if not 0 <= span['start'] < span['end'] <= len(text) or text[span['start']:span['end']] != quote:
                    raise ValueError('Source range does not match quotation')
            elif text.count(quote) != 1:
                raise ValueError('Source quotation needs unambiguous exact evidence')
        if not isinstance(source['pairs'], list) or not 1 <= len(source['pairs']) <= 16:
            raise ValueError('Source needs bounded complete expression pairs')
        for pair in source['pairs']:
            _object(pair, {'group_id', 'edit_id', 'before', 'after', 'selected'}, {'path'})
            for key in ('group_id', 'edit_id'):
                _text(pair[key], key)
            for side in ('before', 'after'):
                _text(pair[side], 'SQL source fragment', 100000)
            if pair['selected'] not in {'before', 'after'}:
                raise ValueError('Unknown selected source representation')
            if 'path' in pair and (not isinstance(pair['path'], list)
                                   or any(type(x) not in {str, int} for x in pair['path'])):
                raise ValueError('Invalid source edit path')
    if len(canonical(entry).encode('utf-8')) > 4 * 1024 * 1024:
        raise ValueError('Memory byte bound exceeded')
    return entry
