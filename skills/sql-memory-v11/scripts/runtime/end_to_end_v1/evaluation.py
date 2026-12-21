"""Validate the supported SQL subset against the declared schema."""
import re

import sqlglot
from sqlglot import exp

TYPES = {'INTEGER', 'BIGINT', 'DOUBLE', 'BOOLEAN', 'VARCHAR'}


FUNCTIONS = {'COALESCE', 'CASE', 'IF', 'AND', 'OR', 'COUNT', 'SUM', 'MIN', 'MAX', 'AVG',
             'ABS', 'LENGTH', 'LOWER', 'UPPER', 'TRIM', 'ROUND', 'CAST', 'TRY_CAST'}


def _validate_schema(schema):
    if not isinstance(schema, dict) or not 1 <= len(schema) <= 8:
        raise ValueError('A bounded schema is required')
    for table, columns in schema.items():
        if not isinstance(table, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', table):
            raise ValueError('Invalid table identifier')
        if not isinstance(columns, dict) or not 1 <= len(columns) <= 32:
            raise ValueError('A bounded column schema is required')
        for column, kind in columns.items():
            if (not isinstance(column, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', column)
                    or kind not in TYPES):
                raise ValueError('Unsupported schema identifier/type')


def ensure_safe_sql(sql, schema):
    """Return a parsed supported SELECT; reject before any DuckDB execution.

This is deliberately a restricted SQL sandbox, not a proof for arbitrary SQL.
Unknown functions, joins, table functions and external namespaces are rejected.
"""
    _validate_schema(schema)
    if not isinstance(sql, str) or not sql.strip() or len(sql.encode()) > 32768:
        raise ValueError('Unavailable or oversized SQL')
    try:
        statements = sqlglot.parse(sql, read='duckdb')
    except Exception:
        raise ValueError('SQL parsing failed') from None
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError('Only one SELECT statement is supported')
    tree = statements[0]
    nodes = list(tree.walk())
    if len(nodes) > 1024 or len(list(tree.find_all(exp.Select))) > 8:
        raise ValueError('SQL structure bound exceeded')
    prohibited = {'Insert', 'Update', 'Delete', 'Create', 'Drop', 'Alter', 'Command',
                  'Copy', 'Merge', 'Transaction', 'Pragma', 'Use', 'Grant', 'Attach',
                  'Execute', 'Into', 'Parameter', 'Placeholder', 'Join', 'CTE',
                  'With', 'Union', 'Intersect', 'Except', 'Unnest', 'Lateral',
                  'GenerateSeries', 'TableSample', 'Pivot', 'Window'}
    for node in nodes:
        if type(node).__name__ in prohibited:
            raise ValueError('Unsupported or unsafe SQL construct')
        if isinstance(node, exp.Table):
            if (not isinstance(node.this, exp.Identifier) or node.name not in schema
                    or node.args.get('db') is not None or node.args.get('catalog') is not None):
                raise ValueError('Only declared in-memory tables may be read')
        if isinstance(node, exp.Func) and node.sql_name() not in FUNCTIONS:
            raise ValueError('Function is outside the SQL sandbox')
        if isinstance(node, exp.Limit):
            value = node.expression
            if not isinstance(value, exp.Literal) or value.is_string:
                raise ValueError('Nonliteral limit is unsupported')
            try:
                if not 0 <= int(value.this) <= 1000:
                    raise ValueError('Limit bound exceeded')
            except (TypeError, ValueError):
                raise ValueError('Limit bound exceeded') from None
    if len(list(tree.find_all(exp.Table))) > 8:
        raise ValueError('Table-reference bound exceeded')
    return tree
