"""Source-side coverage and provisional evidence, independent of the interpreter."""

from end_to_end_v7.semantic import mentions
from end_to_end_v8 import policy
from end_to_end_v10.coverage import MAX_BYTES, _REPAIR_ONLY, _UNCERTAIN, reconcile  # noqa: F401 — публичный импорт для graph.py
from .semantic import _VALUE, _grounded_scope, current_project, fields, refused, term_evidence


def candidates(event, changes, clauses, spans, schema):
    """One audit row per detected declaration, even when no model intent survived."""
    result = []
    # Для составной фразы используем последнее предложение как точку привязки.
    for cid, (ids, text) in spans.items():
        if cid != ids[-1]:
            continue
        if any(policy.control_word(text, op) for op in policy.CONTROL):
            continue
        forms = policy.form_evidence(text)
        try:
            term = term_evidence(text)
        except ValueError as exc:
            result.append({"kind": "business", "clause_ids": ids, "error": str(exc)})
            continue
        # Один комментарий может менять и определение, и форму SQL.
        business = bool(term or (policy.DEFINE.search(text) and _VALUE.search(text) and not forms))
        style = bool(forms and (policy.POSITIVE.search(text) or changes))
        for kind in (["business"] if business else []) + (["style"] if style else []):
            item = {"kind": kind, "clause_ids": ids, "quote": text}
            result.append(item)
            try:
                if refused(clauses, ids, schema):
                    raise ValueError("refused_clause")
                if (
                    any(policy.control_word(text, op) for op in policy.CONTROL)
                    or policy.HOLD.search(text)
                    or _UNCERTAIN.search(text)
                    or _REPAIR_ONLY.search(text)
                ):
                    raise ValueError("no_independent_declaration")
                if len(text.encode()) > MAX_BYTES:
                    raise ValueError("fragment_budget")
                # Сохраняем фрагмент только с проверяемой областью действия.
                scope = item["scope"] = _grounded_scope(text, event)
                if not scope:
                    raise ValueError("missing_scope_evidence")
                if scope == "project" and not current_project(text, event):
                    raise ValueError("unclear_project_scope")
                if scope != "task" and any(policy.no_durable(q) for q in clauses.values()):
                    raise ValueError("no_durable_permission")
                if business and style:
                    raise ValueError("mixed_fragment")
                if kind == "business":
                    if not term or len(term) > 96 or not _VALUE.search(text):
                        raise ValueError("incomplete_definition")
                    subjects = fields(text, schema, term)
                    if len(subjects) != 1:
                        raise ValueError("ambiguous_business_subject")
                    table, column = next(iter(subjects))
                    item.update(table=table, column=column, term=term.casefold(), family="business")
                else:
                    edits = [d for d in changes if mentions(text, d["column"]) and forms == {d["after"]}]
                    if (
                        len(edits) != 1
                        or policy.NEGATIVE_FORM.search(text)
                        or not policy.POSITIVE.search(text)
                    ):
                        raise ValueError("ambiguous_style_change")
                    item.update({k: edits[0][k] for k in ("table", "column", "family", "change")})
            except ValueError as exc:
                item["error"] = str(exc)
    return result
