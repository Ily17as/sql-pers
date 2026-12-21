# Local requests

Use the installed skill directory in the intended project. The launcher infers the root from its own path, even if the working directory is elsewhere. Only these project-local locations are supported.

| Host | Path from project root |
| --- | --- |
| Codex | `.agents/skills/sql-memory-v11` |
| Claude Code | `.claude/skills/sql-memory-v11` |

Run `sh "$S/scripts/run.sh" VERB`. Use an absolute `S` outside the project root. Supply one UTF-8 JSON object on stdin except for `status`, which takes no input. Serialize dynamic data and pipe it directly to the process. The quoted here-documents below contain fixed examples only.

## Select the store

Check permission before calling any command. Both hosts share the project's unencrypted `.sql-memory-v11` directory. Every command accepts `--profile local --space default` after the verb. Keep these options consistent. A profile identifies one user within a workspace and provides no authentication. Use separate workspaces and accounts for independent users.

- `project` defaults to the root directory name. Repeat an explicit project name consistently. Only user-scoped rules can span project labels within a store. A separate space or workspace has independent state.
- `task_id` defaults to `sql`. Generate a unique `run` for each independent request. Reuse it for follow-ups and corrections. Start fresh if the previous identity is lost.
- Keep the actual request, exceptions and term names in `task`. Limits are 8 KiB for the task, 16 KiB for feedback, 32 KiB per SQL string and 60,000 bytes for the complete observation.

## Example workflow

Use a disposable project for this synthetic example. From its root, choose the directory for the installed host.

```sh
S=".agents/skills/sql-memory-v11"  # Claude Code uses .claude/skills/sql-memory-v11
sh "$S/scripts/run.sh" status
```

Only when the result is `uninitialized` and writing is permitted, initialize the verified schema.

```sh
sh "$S/scripts/run.sh" init <<'JSON'
{"schema":{"cargo":{"depot":"VARCHAR","weight":"INTEGER"}}}
JSON
```

Declare 1–8 tables with 1–32 columns each. Use identifiers matching `[A-Za-z_][A-Za-z_0-9]*` and unique ignoring case at each level. Supported types are `INTEGER`, `BIGINT`, `DOUBLE`, `BOOLEAN` and `VARCHAR`. For a schema mismatch use a new `--space`.

Suppose the user supplied the [priority definition](intent.md). Run `prepare` and `learn` as shown there and verify that the graph accepted it. For the next request, supply the relevant columns in a working draft.

```sh
sh "$S/scripts/run.sh" context <<'JSON'
{"run":"report-02","task":"Show depots for priority cargo.","draft_sql":"SELECT depot FROM cargo WHERE weight >= 2"}
JSON
```

Read `memory_context.rules`. A style rule has `subject` and a preference such as `prefer`, `avoid` or `also allowed`. A definition has `business_subject` and `default_only_if_unspecified`. Treat tentative rules, `historical_evidence` and `pending_evidence` as uncertain. Never restore an old default from a conflicting example.

Use the threshold below only if the applicable definition confirms `cargo.weight >= 18`. Copy the actual `ticket` from `context` and keep every original request field unchanged. If `preserve_draft` is true, send the draft itself as `sql`.

```sh
sh "$S/scripts/run.sh" finish <<'JSON'
{"run":"report-02","task":"Show depots for priority cargo.","draft_sql":"SELECT depot FROM cargo WHERE weight >= 2","ticket":"<ticket from context>","sql":"SELECT depot FROM cargo WHERE weight >= 18"}
JSON
```

Check the returned `sql`, which can include a validated style rewrite. If the user instead says “For this answer priority means weight >= 7”, include that request in `task`, pass `"override_terms":["priority"]` to both commands and use 7. List only terms explicitly defined in the current request. Other relevant preferences remain available.

## Storage and removal

State may include schema, feedback excerpts, rule versions, links and answer digests. Keep the directory out of version control and distributions. Stop writes on integrity failures.

Only on an explicit request to delete the entire selected store, call `status` and send `{"confirm":"<current revision>"}` to `erase` with the same profile and space. This removes that store's state file, including all project labels inside it. For a single rule use [revocation](intent.md).
