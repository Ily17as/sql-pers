"""Scoped graph memory with separate, testable controls for admission and delivery."""

from copy import deepcopy
import re

from end_to_end_v1.baseline import raw_event
from end_to_end_v1.evaluation import ensure_safe_sql
from end_to_end_v1.model import canonical, digest
from end_to_end_v5.graph import _boundary, _slot, style_only
from end_to_end_v5.transform import _INPUT_ERRORS, _audit
from end_to_end_v7.semantic import mentions
from end_to_end_v8.policy import TEMP, denied, form_evidence, instruction, permission, split_clauses
from .semantic import evidence_spans, ground, interpret
from .coverage import candidates, reconcile
from end_to_end_v10.pending import EvidenceMemory


_TOKEN = re.compile(r"[^\W\d]\w*(?:-\w+)?")
_KEEP = re.compile(r"\b(?:keep|preserve|retain|leave|maintain|сохрани\w*|остав\w*|не меняй)\b", re.I)
_FORM = re.compile(
    r"\b(?:notation|form|spelling|style|format\w*|syntax|draft|as (?:is|written)|"
    r"оформлен\w*|форм\w*|написани\w*|запис\w*|стил\w*|черновик\w*)\b",
    re.I,
)
_CONDITIONAL = re.compile(
    r"\b(?:unless|otherwise|if (?:any|none|no|there|we|you|I)|"
    r"если|иначе|при отсутствии)\b",
    re.I,
)
_AGREEMENT = re.compile(
    r"\b(?:conventions?|rules?|preferences?|agreements?|defaults?|"
    r"specified|agreed|договор[её]нност\w*|предпочтен\w*|правил\w*|соглашени\w*)\b",
    re.I,
)
_CHANGE = re.compile(
    r"\b(?:change|rewrite|replace|convert|reformat|rename|remove|add|alter|instead|"
    r"upper(?:case)?|lower(?:case)?|casing|capitalize|indent\w*|switch|set|order|sort|filter|"
    r"force|write|print|do not|don[’\x27]t|never|not|without|omit|skip|also|but|however|"
    r"также|но|регистр\w*|отступ\w*|сортиру\w*|отсортир\w*|используй|напиши|"
    r"use (?!the (?:rule|agreement|convention)|my (?:preference|default|rule))|"
    r"не (?:сохраня\w*|оставля\w*)|преобраз\w*|перепиш\w*|замен\w*|измени\w*|добав\w*|удал\w*|вместо)\b",
    re.I,
)


def conditional_preserve(task):
    """Recognize only explicit requests to keep a style when no agreement applies."""
    if not style_only(task):
        return False
    text = task["task"].partition(":")[2].strip()
    if not text or len(text) > 512 or form_evidence(text) or _CHANGE.search(text):
        return False
    # Extra imperatives invalidate an otherwise eligible no-op. A second
    # sentence is allowed only as the explicit alternative to the first.
    parts = re.split(r"[.;!?]+\s*|\n+", text.rstrip(" .!?"))
    if len(parts) > 2 or (len(parts) == 2 and not re.match(r"^(?:otherwise|иначе)\b", parts[1], re.I)):
        return False
    if not all(pattern.search(text) for pattern in (_KEEP, _FORM, _CONDITIONAL, _AGREEMENT)):
        return False
    guard = instruction(task)
    return not guard.global_veto and not guard.protected


class GraphMemory(EvidenceMemory):
    def __init__(
        self,
        client,
        schema,
        fixtures,
        *,
        use_pending=True,
        recover_scope=True,
        link_fragments=True,
        preserve_style=True,
        **kwargs,
    ):
        if not all(
            type(flag) is bool for flag in (use_pending, recover_scope, link_fragments, preserve_style)
        ):
            raise ValueError("boolean_feature_flags_required")
        super().__init__(client, schema, fixtures, use_pending=use_pending, **kwargs)
        self.recover_scope = recover_scope
        self.link_fragments = link_fragments
        self.preserve_style = preserve_style
        self._compound_terms = {}

    def _commit(self, event, source, item, record):
        super()._commit(event, source, item, record)
        term = item.get("business_term")
        if term and not _TOKEN.fullmatch(term):
            key = event["user_id"], _slot(item)
            self._compound_terms.setdefault(key, set()).add(term)

    def _effective(self, event, slot, *, exact_bound=None):
        """Apply selectors before the inherited capacity limit, retaining ledger semantics."""
        if slot[0] != "business" or "draft_sql" not in event:
            return super()._effective(event, slot, exact_bound=exact_bound)
        key = event["user_id"], slot
        known = self._terms_by_slot.get(key)
        if not known:
            return [], None
        text = event["task"]
        # Ищем по термину до применения лимита числа правил.
        choices = {("term", token) for token in _TOKEN.findall(text.casefold())}
        choices.update(("term", term) for term in self._compound_terms.get(key, ()) if mentions(text, term))
        choices.add(("column", slot[1], slot[2]))
        result = []
        for identity in sorted(known.intersection(choices)):
            rules, conflict, bound = self._term_choice(event, identity)
            if exact_bound is not None and bound != exact_bound:
                continue
            if conflict:
                return [], conflict
            result.extend(r for r in rules if _slot(r) == slot)
        return result, None

    def preserved_draft(self, task, context):
        """Return a checked, unchanged anchor only for the explicit no-agreement branch."""
        if not self.preserve_style or not isinstance(context, dict) or not context.get("available"):
            return None
        task = self._checked(task)
        if not conditional_preserve(task) or context.get("context") != {"rules": []}:
            return None
        retrieval = context.get("retrieval") or {}
        if (
            not retrieval.get("available")
            or retrieval.get("conflicts")
            or not retrieval.get("sites")
            or context.get("selected_ids")
            or context.get("links")
            or any(d.get("status") != "empty" for d in context.get("retrieval_trace", []))
        ):
            return None
        # Reject stale/foreign projections. A cache hit reuses the bounded draft analysis.
        if self.context(task) != context:
            return None
        sql = task["draft_sql"]
        try:
            if not self.transform.sites(sql):
                return None
            # Schema resolution and type checking are required even for an identity
            # transform. DESCRIBE binds the checked SELECT without reading table rows.
            self.transform._engine().pipeline._identity_proof.checker.binder._describe(sql, _audit())
        except _INPUT_ERRORS:
            return None
        return sql

    def finalize(self, task, sql):
        task = self._checked(task)
        if self.preserve_style and conditional_preserve(task):
            try:
                ensure_safe_sql(sql, self.schema)
            except _INPUT_ERRORS:
                return super().finalize(task, sql)
            anchor = self.preserved_draft(task, self.context(task))
            if anchor is not None:
                return {
                    "available": True,
                    "status": "preserved_draft",
                    "sql": anchor,
                    "reason": "conditional_preserve_no_applicable_rule",
                }
        return super().finalize(task, sql)

    def observe(self, event):
        if self._closed:
            raise ValueError("Memory closed")
        event = raw_event(event)
        if len(canonical(event).encode()) > 60000:
            raise ValueError("observation_budget")
        owner = event["user_id"]
        stream = (owner, event["stream_id"])
        identity, fingerprint = (*stream, event["id"]), digest(event)
        # Повторная доставка правки не добавляет голос в пользу правила.
        if identity in self._seen:
            if self._seen[identity] != fingerprint:
                raise ValueError("Conflicting event ID")
            return {"available": True, "status": "duplicate", "accepted_atoms": 0, "model_calls": 0}
        if event["seq"] <= self._cursor.get(stream, 0) or event["time"] < self._last.get(
            owner, float("-inf")
        ):
            raise ValueError("Out of order observation")
        if len(self.sources) >= 4096:
            raise ValueError("Observation budget exhausted")
        self._seen[identity], self._cursor[stream], self._last[owner] = (
            fingerprint,
            event["seq"],
            event["time"],
        )
        self._stats["observations"] += 1
        self._version[owner] += 1
        order = len(self.sources) + 1
        source = "S" + str(order)
        record = self.sources[source] = {"order": order, "status": "candidate", "statements": []}
        start = self.client.calls
        bound = _boundary(event, "task")
        # Связываем обратную связь только с ответом из этого запуска.
        previous = self._answers.pop(bound, None)
        linked = bool(bound[-1] and previous and previous["sql"] == event["before_sql"])
        changes, related, trace = [], [], []
        items = []
        try:
            clauses = split_clauses(event["feedback"])
            decision = permission(clauses, linked)
            if decision != "forbid":
                # Each candidate carries all paths of one unambiguous direction.
                for n, pair in enumerate(self.transform.extract(event["before_sql"], event["after_sql"]), 1):
                    changes.append(
                        {
                            "change": n,
                            **{k: pair[k] for k in ("family", "table", "column", "before", "after", "paths")},
                        }
                    )
            # Строим независимый перечень заявлений до решения модели.
            spans = evidence_spans(event, clauses, self.schema, link_fragments=self.link_fragments)
            if decision != "forbid":
                items = candidates(event, changes, clauses, spans, self.schema)
            if decision in ("forbid", "application"):
                result = {"learning": decision, "intents": []}
            else:
                related = [
                    r
                    for r in self._related(event, changes)
                    if r["scope"] != "task" or tuple(r["boundary"]) == bound[1:]
                ]
                result = interpret(self.client, event, changes, related, clauses, self.schema)
        except Exception as exc:
            record.update(status="failed", error=type(exc).__name__)
            self._stats["failed_updates"] += 1
            coverage, _ = reconcile(
                items, [], event_id=event["id"], source=source, allow_pending=False, errors=[]
            )
            for item in coverage:
                item.update(status="rejected", reason="interpretation_unavailable")
            return {
                "available": False,
                "status": "failed",
                "source": source,
                "error": record["error"],
                "admission_trace": [{"status": "failed", "reason": type(exc).__name__}],
                "coverage": coverage,
                "model_rationale": None,
                "model_calls": self.client.calls - start,
                "accepted_atoms": 0,
                "rejected_atoms": 0,
            }
        mode = record["learning"] = result["learning"]
        trace.append({"status": "permission", "reason": decision, "model_learning": mode})
        detail = {
            "model_rationale": result.get("rationale"),
            "admission_trace": trace,
            "linked_definitions": 0,
            "working_ids": [],
        }
        if mode == "forbid":
            record["status"] = "ignored"
            self.transform._inspect.cache_clear()
            self.transform._proof.cache_clear()
            trace.append({"status": "ignored", "reason": "forbidden_source"})
            return {
                **detail,
                "coverage": [
                    {
                        "status": "rejected",
                        "reason": "forbidden_source",
                        "event_id": event["id"],
                        "clause_ids": [],
                        "refused_clause_ids": list(clauses),
                    }
                ],
                "available": True,
                "source": source,
                "status": "ignored",
                "learning": mode,
                "model_calls": self.client.calls - start,
                "accepted_atoms": 0,
                "rejected_atoms": 0,
            }
        record["observed"] = {
            k: event.get(k) for k in ("id", "time", "user_id", "project", "task_id", "task_instance_id")
        }
        record["path"] = "local_repair" if decision == "application" else "model"
        errors, valid, seen = [], [], set()
        # Валидируем каждое намерение отдельно, сохраняя независимые части.
        for index, row in enumerate(result["intents"]):
            try:
                item = ground(
                    row,
                    event,
                    changes,
                    related,
                    self.schema,
                    mode,
                    clauses,
                    spans,
                    recover_scope=self.recover_scope,
                    link_fragments=self.link_fragments,
                )
                if item["kind"] in ("application", "none"):
                    trace.append(
                        {
                            "index": index,
                            "status": "no_write",
                            "reason": item["kind"],
                            "clause_id": item.get("clause_id"),
                        }
                    )
                    continue
                if item["scope"] == "task" and (not bound[-1] or bound in self._closed_instances):
                    raise ValueError("missing_or_closed_instance")
                signature = digest({k: v for k, v in item.items() if k not in ("quote", "clause_id")})
                if signature not in seen:
                    valid.append((index, item))
                    seen.add(signature)
                else:
                    trace.append({"index": index, "status": "no_write", "reason": "duplicate_atom"})
            except (TypeError, KeyError, ValueError, AttributeError) as exc:
                errors.append(
                    {
                        "index": index,
                        "reason": str(exc)[:96],
                        "clause_id": row.get("clause_id") if isinstance(row, dict) else None,
                    }
                )
                if str(exc) in ("scope_recovery_disabled", "fragment_linking_disabled"):
                    # Do not silently restore the disabled mechanism through the provisional path.
                    for candidate in items:
                        if candidate["kind"] == row.get("kind") and (
                            row.get("clause_id") is None or row.get("clause_id") in candidate["clause_ids"]
                        ):
                            candidate["error"] = str(exc)
                if (
                    self.use_pending
                    and str(exc) == "invalid_width"
                    and mode == "allow"
                    and decision == "interpret"
                    and not any(denied(q) for q in clauses.values())
                    and isinstance(row, dict)
                    and not any(d.get("kind") == "style" for d in items)
                    and not any(d.get("error") for d in items)
                ):
                    # Preserve a well-addressed conflicting replacement as a
                    # hold only. Invalid interpretations cannot become defaults.
                    pending = dict(row)
                    if type(pending.get("clause_id")) is int:
                        pending["quote"] = clauses.get(pending["clause_id"])
                    if "change_id" in pending:
                        pending["change"] = pending["change_id"]
                    self._pending_style(event, source, pending, changes, mode)
        covered = {(r["table"], r["column"]) for _, r in valid if r["kind"] in ("style", "business")}
        controls = [r for _, r in valid if r["kind"] == "control"]
        blocked = set()
        for ctrl in controls:
            if ctrl["action"] == "revoke":
                if ctrl["target"] not in self.nodes:
                    continue
                target = self.nodes[ctrl["target"]]
                blocked.add((target["table"], target["column"], target["family"]))
            elif ctrl["action"] == "revoke_subject":
                blocked.add((ctrl["table"], ctrl["column"], None))
        if linked and not controls and decision != "mixed" and mode == "application":
            unclaimed = [d for d in changes if (d["table"], d["column"]) not in covered]
            if unclaimed or (not changes and not covered):
                edge_start = len(self.edges)
                self._repair(
                    event,
                    source,
                    unclaimed,
                    previous,
                    any(denied(q) or TEMP.search(q) for q in clauses.values()),
                )
                detail["working_ids"] = [
                    e["to"]
                    for e in self.edges[edge_start:]
                    if e["from"] == source and e["relation"] == "local_repair"
                ]
        for index, item in sorted(valid, key=lambda pair: pair[1]["kind"] != "control"):
            try:
                if item["kind"] != "control" and any(
                    (item["table"], item["column"], family) in blocked for family in (None, item["family"])
                ):
                    raise ValueError("withdrawn_subject")
                self._commit(event, source, item, record)
                trace.append(
                    {
                        "index": index,
                        "status": "committed",
                        "reason": item["action"],
                        "clause_id": item.get("clause_id"),
                        "scope": item["scope"],
                        "scope_source": item.get("scope_source"),
                    }
                )
            except ValueError as exc:
                errors.append({"index": index, "reason": str(exc)[:96]})
        trace.extend(dict(e, status="rejected") for e in errors)
        rules = [self.nodes[rid] for rid in record["statements"] if isinstance(rid, str)]
        # Проверяем, какие заявления остались без принятого правила.
        coverage, pending = reconcile(
            items,
            rules,
            event_id=event["id"],
            source=source,
            errors=errors,
            allow_pending=bool(
                self.use_pending
                and decision == "interpret"
                and not controls
                and not any(denied(q) for q in clauses.values())
            ),
        )
        for entry, fragment in pending:
            self._store(event, source, entry, fragment)
        stored = sum(d["status"] == "pending" for d in coverage)
        unresolved = any(d["status"] == "rejected" for d in coverage)
        if errors or unresolved:
            record["status"] = "partial" if record["statements"] or stored else "rejected"
        elif stored:
            record["status"] = "partial" if record["statements"] else "pending"
        elif record["statements"]:
            record["status"] = "updated"
        elif detail["working_ids"]:
            record["status"] = "working_only"
        else:
            record["status"] = "no_write"
        if not result["intents"] and not coverage:
            trace.append(
                {"status": record["status"], "reason": record["path"] if linked else "empty_interpretation"}
            )
        record["coverage"] = deepcopy(coverage)
        detail.update(
            coverage=coverage,
            pending_atoms=stored,
            linked_definitions=sum(
                r.get("family") == "business" and len(r.get("evidence_clause_ids", ())) > 1 for r in rules
            ),
        )
        record["errors"] = errors
        self._stats["rejected_statements"] += len(errors)
        return {
            **detail,
            "available": not errors,
            "status": record["status"],
            "source": source,
            "learning": mode,
            "accepted_atoms": len(record["statements"]),
            "rejected_atoms": len(errors),
            "errors": errors,
            "model_calls": self.client.calls - start,
            "path": record["path"],
            "changes": changes,
            "statements": deepcopy(record["statements"]),
        }
