"""Local command adapter for the unmodified SQL GraphMemory v11."""

import argparse
import json
import os
from pathlib import Path
import secrets
import sys

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "runtime")]
from storage import (
    FORMAT,
    canonical,
    digest,
    dump_graph,
    locked,
    read_state,
    restore_graph,
    write_state,
)
from end_to_end_v1.evaluation import ensure_safe_sql, _validate_schema
from end_to_end_v1.model import memory_payload
from end_to_end_v5.graph import _boundary
from end_to_end_v5.transform import _audit
from end_to_end_v7.semantic import mentions
from end_to_end_v11.graph import GraphMemory

ACTIONS = ("init", "status", "prepare", "learn", "context", "finish", "erase")
BOTH = {"project", "run", "task", "task_id"}
EDIT = BOTH | {"edit_id", "before_sql", "after_sql", "feedback"}
QUERY = BOTH | {"draft_sql", "override_terms"}
FIELDS = {
    "init": {"schema"},
    "status": set(),
    "erase": {"confirm"},
    "prepare": EDIT,
    "learn": EDIT | {"ticket", "intent"},
    "context": QUERY,
    "finish": QUERY | {"ticket", "sql"},
}


class InputError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise InputError(reason)


def field(obj, key, limit=160):
    value = obj.get(key)
    require(
        isinstance(value, str) and value.strip() and len(value.encode()) <= limit, "invalid_" + key
    )
    return value


class Agent:
    """Supply the intent decided by the host agent. There is no model transport."""

    def __init__(self, intent=None):
        self.intent = intent
        self.request = None
        self.calls = 0

    def complete(self, messages, *, method, phase, metadata=None):
        require(
            (method, phase) == ("graph_v11", "interpretation") and not self.calls,
            "unexpected_model_call",
        )
        self.calls += 1
        self.request = json.loads(messages[-1]["content"])
        if self.intent is None:
            # The frozen graph catches this in the disposable preview instance.
            raise InputError("awaiting_agent")
        return self.intent


def open_graph(state, client):
    schema = state["schema"]
    fixtures = [{"id": "empty", "tables": {name: [] for name in schema}}]
    graph = GraphMemory(client, schema, fixtures)
    restore_graph(graph, state["graph"])
    return graph


def checked_sql(graph, sql):
    # Bind only the restricted SELECT on empty tables. No connection to user data.
    try:
        tree = ensure_safe_sql(sql, graph.schema)
        from sqlglot import exp

        if len(list(tree.find_all(exp.Select))) != 1 or len(list(tree.find_all(exp.Table))) != 1:
            raise ValueError()
        graph.transform._engine().pipeline._identity_proof.checker.binder._describe(sql, _audit())
    except Exception:
        raise InputError("unsupported_or_unbound_select") from None
    return sql


def version(state):
    return digest([state["key"], state["generation"], state["n"]])


def visible_context(graph, task, terms):
    """Suppress only host-identified terms defined in this request, without a write."""
    ctx = graph.context(task)
    require(ctx.get("available"), "context_unavailable")
    require(
        type(terms) is list
        and len(terms) <= 24
        and all(
            type(t) is str and 0 < len(t.strip()) <= 100 and mentions(task["task"], t)
            for t in terms
        ),
        "override_must_name_current_term",
    )
    if not terms:
        return ctx
    names = {t.casefold() for t in terms}
    memory = ctx["context"]
    kept = []
    for link, rule in zip(ctx["links"], memory["rules"], strict=True):
        term = graph.nodes.get(link["id"], {}).get("business_term")
        if term and term.casefold() in names:
            continue
        kept.append((link, rule))
    ctx["links"] = [link for link, _ in kept]
    ctx["selected_ids"] = [link["id"] for link, _ in kept]
    ctx["states"] = [link["state"] for link, _ in kept]
    memory["rules"] = [rule for _, rule in kept]
    if not kept:
        memory.pop("priority", None)
    if memory.get("pending_evidence"):
        skip = {
            (p["table"] + "." + p["column"], p["quote"])
            for p in graph._evidence.values()
            if p["kind"] == "business" and (p.get("term") or "").casefold() in names
        }
        memory["pending_evidence"] = [
            p for p in memory["pending_evidence"] if (p["subject"], p["quote"]) not in skip
        ]
        if not memory["pending_evidence"]:
            memory.pop("pending_evidence")
            memory.pop("evidence_use", None)
    return ctx


def handle(action, d, state, project):
    """Return a public result and whether the caller should atomically commit it."""
    require(isinstance(d, dict) and set(d) <= FIELDS[action], "unexpected_fields")
    if action == "status":
        return dict(
            status="ready",
            schema=state["schema"],
            revision=version(state),
            observations=len(state["edits"]),
            **state["counts"],
        ), False
    edit = action in ("prepare", "learn")
    base = {k: v for k, v in d.items() if k not in ("ticket", "intent", "sql")}
    base.setdefault("project", project)
    base.setdefault("task_id", "sql")
    primary = dict(
        project=field(base, "project"),
        task_id=field(base, "task_id"),
        task_instance_id=field(base, "run"),
        user_id=state["key"]["profile"],
        task=field(base, "task", 8192),
        time=state["n"] + 1,
    )
    if edit:
        edit_id = field(base, "edit_id")
        if edit_id in state["edits"]:
            require(state["edits"][edit_id] == digest(base), "edit_id_conflict")
            return {"status": "duplicate", "saved": False}, False
    ticket = digest(["edit" if edit else "answer", version(state), base])
    if action in ("finish", "learn"):
        require(ticket == d.get("ticket"), "stale_or_mismatched_ticket")
    client = Agent(d.get("intent"))
    graph = open_graph(state, client)
    try:
        if edit:
            event = dict(
                primary,
                id=edit_id,
                stream_id="agent",
                seq=state["n"] + 1,
                feedback=field(d, "feedback", 16384),
                before_sql=checked_sql(graph, d.get("before_sql")),
                after_sql=checked_sql(graph, d.get("after_sql")),
            )
            previous = graph._answers.get(_boundary(event, "task"))
            if previous is not None:
                previous["sql"] = (
                    event["before_sql"]
                    if previous["answer_sha256"] == digest(event["before_sql"])
                    else None
                )
            result = graph.observe(event)
            if action == "prepare" and client.request is not None:
                request = client.request
                # SQL, schema and task are already present in the agent's request.
                return dict(
                    status="needs_intent",
                    ticket=ticket,
                    **{
                        k: request[k]
                        for k in (
                            "clauses",
                            "actual_changes",
                            "subject_candidates",
                            "related_rules",
                        )
                    },
                ), False
            if result["status"] == "ignored":
                return {"status": "ignored", "saved": False}, False
            if result["status"] == "failed":
                raise InputError(
                    "invalid_or_missing_intent"
                    if client.request is not None
                    else "observation_failed"
                )
            if action == "prepare":
                return dict(status="local", ticket=ticket, preview=result["status"]), False
            require(client.calls or "intent" not in d, "unexpected_intent")
            reply = {
                k: result[k]
                for k in (
                    "status",
                    "accepted_atoms",
                    "pending_atoms",
                    "errors",
                    "working_ids",
                    "coverage",
                    "admission_trace",
                )
                if k in result
            }
            if result["status"] == "rejected":
                return dict(reply, saved=False), False
            reply["source"] = result["source"]
            state["edits"][edit_id] = digest(base)
        else:
            task = dict(
                primary,
                id="answer-" + str(state["n"] + 1),
                schema=state["schema"],
                draft_sql=checked_sql(graph, d.get("draft_sql")),
            )
            ctx = visible_context(graph, task, d.get("override_terms", []))
            held = graph.preserved_draft(task, ctx)
            if action == "context":
                return dict(
                    status="ready",
                    ticket=ticket,
                    memory_context=memory_payload(ctx),
                    preserve_draft=held is not None,
                ), False
            sql = checked_sql(graph, d.get("sql"))
            reply = graph.finalize(task, sql)
            require(reply.get("available"), "cannot_finalize")
            checked_sql(graph, reply["sql"])
            graph.record_answer(task, reply["sql"], ctx)
        state["graph"] = dump_graph(graph)
        state["n"] += 1
        state["counts"] = dict(
            nodes=len(graph.nodes), edges=len(graph.edges), pending=len(graph._evidence)
        )
        return dict(reply, saved=True), True
    finally:
        graph.close()


def command(root, action, data, profile="local", space="default"):
    require(isinstance(data, dict) and set(data) <= FIELDS[action], "unexpected_fields")
    key = {"uid": os.getuid(), "profile": profile, "space": space}
    for k in ("profile", "space"):
        field(key, k)
    with locked(root, key) as path:
        state = read_state(path, key)
        if action == "init":
            schema = data.get("schema")
            try:
                _validate_schema(schema)
                for names in [schema, *schema.values()]:
                    if len({s.casefold() for s in names}) != len(names):
                        raise ValueError()
            except Exception:
                raise InputError("invalid_schema") from None
            if state is None:
                state = dict(
                    format=FORMAT,
                    key=key,
                    generation=secrets.token_hex(16),
                    schema=schema,
                    n=0,
                    graph=None,
                    edits={},
                    counts=dict(nodes=0, edges=0, pending=0),
                )
                write_state(path, state)
            require(schema == state["schema"], "schema_mismatch_use_new_space")
            return {"status": "ready", "schema": schema}
        if action == "status" and state is None:
            return dict(status="uninitialized")
        require(state is not None, "initialize_schema_first")
        if action == "erase":
            require(data.get("confirm") == version(state), "explicit_current_revision_required")
            path.unlink()
            return dict(status="erased")
        out, write = handle(action, data, state, root.name)
        if write:
            write_state(path, state)
        return out


def unique(entries):
    require(len(entries) == len(dict(entries)), "duplicate_json_keys")
    return dict(entries)


def main():
    parser = argparse.ArgumentParser(description="Read a single local JSON request from stdin.")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--profile", default="local")
    parser.add_argument("--space", default="default")
    args = parser.parse_args()
    try:
        raw = b"{}" if args.action == "status" else sys.stdin.buffer.read(131073)
        require(len(raw) <= 131072, "request_over_budget")
        data = json.loads(raw, object_pairs_hook=unique)
        canonical(data)
        result = command(Path.cwd().resolve(), args.action, data, args.profile, args.space)
        print(canonical(result))
    except Exception as exc:
        # Never echo SQL, model output or filesystem credentials on a failed operation.
        codes = {
            "storage_limit",
            "unsafe_state_file",
            "state_integrity_failure",
            "wrong_graph_version",
            "unsafe_storage_path",
            "storage_requires_private_directory",
            "invalid_storage_ignore",
        }
        code = str(exc) if isinstance(exc, InputError) or str(exc) in codes else type(exc).__name__
        print(canonical(dict(status="error", error=code)))
        raise SystemExit(2)


if __name__ == "__main__":
    main()
