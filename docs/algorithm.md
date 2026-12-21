# How SQL Memory v11 works

The agent writes SQL and interprets what the user meant. The Python adapter stores evidence and checks where each preference can apply. It accepts one JSON request on stdin per process. The model weights never change.

Consider one correction. An analyst replaces a null-handling expression with `COALESCE` and also changes a report threshold from 2 to 18. The feedback asks for `COALESCE` on `depot` in the shipping project. A later report may need a threshold of 99. Learning the entire query would silently change that report.

## The four operations

### 1. Find candidate changes

The [extractor](../skills/sql-memory-v11/scripts/runtime/content_extraction_v8/pipeline.py) parses the two queries in the DuckDB dialect. It matches expression families, fields and occurrences, then checks each spelling change against the computation on its own side of the edit. A simultaneous threshold change can coexist with a reusable notation change. Unsupported or uncertain transformations can be left unresolved.

### 2. Interpret the feedback

[prepare](../skills/sql-memory-v11/scripts/memory.py) previews the correction. The host can receive numbered clauses, candidate edits, fields and existing rules. It selects a scope and a supported operation for each independent intention using the [intent contract](../skills/sql-memory-v11/references/intent.md). The [validator](../skills/sql-memory-v11/scripts/runtime/end_to_end_v11/semantic.py) checks those choices against the observed evidence. In this example, the reusable rule concerns `cargo.depot`. A value of 18 in one report does not establish a permanent business definition.

### 3. Retrieve context for a new draft

The [graph](../skills/sql-memory-v11/scripts/runtime/end_to_end_v11/graph.py) consults indexed subjects and named terms in the request and draft. A rule for the current run takes precedence over a project rule, which in turn precedes a user default. The selector checks term identity before spending the budget of 24 main rules. [Pending evidence](../skills/sql-memory-v11/scripts/runtime/end_to_end_v10/pending.py) has a separate allowance of three excerpts and 1,024 serialized bytes in total. The host can exclude individual terms for one explicit override.

The agent receives `memory_context` from `context`, writes the answer and returns it to `finish`. The [rewriter](../skills/sql-memory-v11/scripts/runtime/end_to_end_v5/transform.py) can check and apply supported notation changes. It preserves the new fallback and 99 in this example. The agent still has to verify the meaning of the calculation. An equivalence check cannot detect every mistake already present in generated SQL.

### 4. Update and retain evidence

On `learn` the graph links individual rules to their source and scope. A narrower exception leaves the broader default available elsewhere. Replacement, withdrawal and revocation update which records are live. Ambiguous fragments with sufficient evidence can remain provisional. A provisional excerpt cannot authorize an automatic rewrite. An explicit no-storage request skips the edit.

[Storage](../skills/sql-memory-v11/scripts/storage.py) serializes graph state as JSON, uses an exclusive lock per profile and schema space, and atomically replaces the file. A ticket binds a preview to the original input and state revision. If another write intervenes, repeat the preview. Unique edit identifiers protect against accidental retries. The revision and digest checks detect mismatches. They provide no authentication against another process with the same OS privileges.

## Order in a session

| Event | Calls | Persistent effect |
| --- | --- | --- |
| First use | `status`, then `init` with a known schema | Creates the selected store if needed |
| User correction | `prepare` → `learn` | Stages 1, 2 and 4 update relevant records |
| Next task | `context` → `finish` | Stage 3 selects evidence and records the delivered answer for future feedback |
| Explicit request to forget a rule | `prepare` → `learn` with a control intent | Retires the addressed rule and retains its history |
| Explicit request to erase a store | `status` → `erase` with current revision | Removes only the chosen profile and space |

See the [request examples](../skills/sql-memory-v11/references/requests.md) for individual fields. Repeated changes to one rule can produce many version links. The current snapshot is limited to 32 MiB and the graph accepts at most 4,096 sources. The CLI reloads state in each process, so timings from an in-process benchmark do not predict CLI latency.
