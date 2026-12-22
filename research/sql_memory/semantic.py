"""Shared project grammar and distinct switches for scope repair and evidence linking."""

from copy import deepcopy
import re

from end_to_end_v4.experiment import AttributedClient
from end_to_end_v8 import policy
from end_to_end_v9 import semantic as base
from end_to_end_v10 import semantic as prior
from end_to_end_v10.semantic import (
    _NEXT,
    _VALUE,
    fields,
    named_fields,
    refused,
    scope_evidence,
    term_evidence,
)


# An unquoted preposition begins the field qualifier. Quoted and hyphenated
# identifiers always refer to the project name, even if they start with "для".
_PROJECT = re.compile(
    r"\b(?:(?:in|for)\s+(?:project|workspace)|в\s+проекте|для\s+проекта)\s+"
    r'(?:"([^"]+)"|«([^»]+)»|\x27([^\x27]+)\x27|\x60([^\x60]+)\x60|([\w.-]*[\w-]))',
    re.I,
)
_QUALIFIERS = frozenset({"для", "по", "во", "при", "в", "у", "на", "for", "by", "in", "on"})
_RUN = {
    "task_instance_id": r"(?:for (?:the )?(?:run|instance)|в запуске|для запуска)",
    "task_id": r"(?:for (?:the )?task|для задачи)",
}


def current_project(text, event):
    """Distinguish a local qualifier, named bound, and foreign bound for both ledgers."""
    # Именованный чужой проект исключает запись в текущем.
    local = bool(prior._HERE.search(text))
    for match in _PROJECT.finditer(text):
        name = next(value for value in match.groups() if value is not None).casefold()
        qualifier = match[5] is not None and name in _QUALIFIERS
        if not qualifier and name != (event.get("project") or "").casefold():
            raise ValueError("foreign_project")
        local = True
    return local


def _grounded_scope(text, event):
    scope = scope_evidence(text)
    current_project(text, event)
    for key, prefix in _RUN.items():
        names = re.findall(r"\b" + prefix + r'\s+["«\x27]?([\w-]+)', text, re.I)
        if any(name.casefold() != (event.get(key) or "").casefold() for name in names):
            raise ValueError("foreign_" + key)
    return scope


def interpret(client, event, changes, related, clauses, schema):
    # All ablations use the identical public prompt and interpretation contract.
    return prior.interpret(AttributedClient(client, "graph_v11"), event, changes, related, clauses, schema)


def evidence_spans(event, clauses, schema, *, link_fragments=True):
    if not link_fragments:
        return {k: ([k], q) for k, q in clauses.items()}
    return prior.evidence_spans(event, clauses, schema)


def ground(
    raw, event, changes, prior, schema, mode, clauses, spans=None, *, recover_scope=True, link_fragments=True
):
    if not isinstance(raw, dict) or raw.get("kind") not in ("business", "style"):
        return base.ground(raw, event, changes, prior, schema, mode, clauses)
    row = deepcopy(raw)
    cid = row.get("clause_id")
    if cid is None:
        cid, _ = base.previous._evidence(row, event, clauses, changes, schema)
    if type(cid) is not int or cid not in clauses:
        raise ValueError("invalid_clause_id")
    if not link_fragments:
        ids, text = [cid], clauses[cid]
    else:
        ids, text = (spans or evidence_spans(event, clauses, schema))[cid]
    if row["kind"] == "style":
        joined = base.previous._joined_style(
            row, clauses, changes, schema, event["feedback"], row.get("quote"), cid
        )
        if joined:
            if not link_fragments:
                raise ValueError("fragment_linking_disabled")
            ids, text = [cid - 1, cid], joined[1]
    if row.get("quote") and (not isinstance(row["quote"], str) or row["quote"] not in text):
        raise ValueError("unbound_feedback")
    if refused(clauses, ids, schema):
        raise ValueError("refused_clause")
    # У явно заданной границы приоритет над предположением модели.
    stated = _grounded_scope(text, event)
    proposed = row.get("scope")
    if (stated or proposed) != "task":
        # "No new rules" can govern a whole message. A repair qualified by
        # such a ban leaves a separately declared preference independent.
        for k, q in clauses.items():
            if policy.no_durable(q) and not named_fields(q, schema) and not policy.form_evidence(q):
                local_style = re.search(r"\b(?:style|formatting|стил\w*|оформлен\w*)\b", q, re.I)
                linked_repair = policy.REPAIR.search(clauses.get(k - 1, "")) and k - 1 not in ids
                if k in ids or not (linked_repair or (local_style and row["kind"] != "style")):
                    raise ValueError("no_durable_permission")
    if proposed is not None and proposed not in ("task", "project", "user"):
        raise ValueError("invalid_scope")
    if stated and proposed != stated:
        if not recover_scope:
            raise ValueError("scope_recovery_disabled")
        if stated == "project" and proposed == "task" and not current_project(text, event):
            raise ValueError("unclear_project_scope")
        row["scope"] = stated
    local = dict(clauses)
    cid = ids[-1]
    if len(ids) > 1:
        local[ids[0]] = ""
        local[cid] = text
    row["clause_id"] = cid
    if row["kind"] == "business":
        term = term_evidence(text)
        if not link_fragments and len(clauses) > 1:
            # Neither a subjectless heading nor an anaphoric value supports a
            # complete named definition. SQL literals cannot supply missing anchors.
            if (
                term
                and not fields(text, schema, term)
                and not _VALUE.search(text)
                or not term
                and cid > 1
                and _NEXT.search(text)
            ):
                raise ValueError("fragment_linking_disabled")
        if (
            "term" in row
            and row["term"] is not None
            and (not isinstance(row["term"], str) or not row["term"].strip())
        ):
            raise ValueError("invalid_business_term")
        if term and row.get("term") is None:
            row["term"] = term
        if term and len(fields(text, schema, term)) > 1:
            raise ValueError("ambiguous_business_subject")
        if row.get("term") and term and str(row["term"]).casefold() != term.casefold():
            raise ValueError("invalid_business_term")
    if (
        mode == "application"
        and stated in ("user", "project")
        and policy.POSITIVE.search(text)
        and (policy.form_evidence(text) or policy.DEFINE.search(text))
        and not any(policy.denied(q) for q in clauses.values())
    ):
        mode = "allow"
    if row["kind"] == "business":
        if row.get("scope") is None:
            raise ValueError("missing_scope_evidence")
        term = row.pop("term", None) or term
        if term is not None and (not isinstance(term, str) or len(term) > 96 or term not in text):
            raise ValueError("invalid_business_term")
        subject = base._subject(row, text, event, schema, clauses, term)
        row.pop("subject_id", None)
        row.update(table=subject["table"], column=subject["column"], quote=text)
        item = base._validate_existing(row, event, changes, prior, schema, mode, local)
        if item["kind"] == "business":
            item.update(
                business_term=term.casefold() if term else None,
                term=term,
                term_text=term,
                subject_id=subject["subject_id"],
            )
    else:
        item = base.ground(row, event, changes, prior, schema, mode, local)
        if item.get("subject_clause_id") and item["subject_clause_id"] != cid:
            if not link_fragments:
                raise ValueError("fragment_linking_disabled")
            ids = [item["subject_clause_id"], cid]
            _grounded_scope(item["quote"], event)
    if not link_fragments and item.get("quote") and item["quote"] not in clauses[cid]:
        raise ValueError("fragment_linking_disabled")
    # Фиксируем, откуда взялась окончательная граница.
    item["scope_source"] = "validated_model_scope"
    item["evidence_clause_ids"] = ids
    item["model_scope"] = proposed
    if stated and proposed and proposed != stated:
        item["scope_source"] = "normalized_from_source"
    elif stated and not proposed:
        item["scope_source"] = "derived_from_clause"
    if len(ids) > 1:
        item["subject_clause_id"] = ids[0]
    return item
