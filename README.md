# SQL Memory v11

Give Codex or Claude Code a project memory for SQL corrections. The agent interprets feedback and writes the next query. A local Python graph keeps the relevant rules, their scope and the changes that support them. No second model, server, database credentials or API key is required.

**Example.** You replace `CASE WHEN depot IS NULL THEN 'old' ELSE depot END` with `COALESCE(depot, 'old')` and ask to use that form for `depot` in this project. Tomorrow's draft uses a new fallback and a stricter filter. The assistant can reuse your convention while leaving the new values intact.

```sql
SELECT COALESCE(depot, 'new') AS d
FROM cargo WHERE weight >= 99
```

## Reproduce the thesis

[View all 11 experimental tables](research/expected/THESIS.md) · [Run the study](research/README.md) · [Инструкция на русском](research/README.ru.md)

Run this command from the repository root with Python 3.12.

```sh
python3.12 -B research/reproduce.py
```

The first run downloads the [versioned evidence](https://github.com/Ily17as/sql-pers/releases/tag/thesis-v11.0) (171 MiB), verifies it and rebuilds the results from recorded observations. No model key is needed. The [full replay](research/README.md#full-replay) also executes SQL checks and tests the public skill against the recorded histories. The agent installer skips this download.

## Install by sending a link

Open the **target project** in [Codex](https://developers.openai.com/codex/skills/) or [Claude Code](https://code.claude.com/docs/en/skills). Send this message to the agent.

> Install SQL Memory v11 from https://github.com/Ily17as/sql-pers in this project for the agent I am using. Follow INSTALL.md, run the included self-test and tell me how to invoke the skill. Keep my existing project settings and SQL data untouched.

The agent needs permission to read the repository, run local commands and write to the target project. Use a trusted project with Python 3.12 and `venv` on macOS or Linux. Windows users can run inside a Linux environment such as WSL. Native Windows and chat-only clients are outside this release's scope. Setup downloads pinned wheels from PyPI unless you provide an offline directory.

**Installing agent:** read [INSTALL.md](INSTALL.md). Copying the skill folder alone skips Python setup. Use the project installer even if you normally install skills globally.

## Try it

In the target project, start a fresh session if the host has not picked up the skill. Mention `$sql-memory-v11` in Codex or `/sql-memory-v11` in Claude Code. Try the following messages in a **disposable project**.

1. “Use SQL Memory v11. My DuckDB table is cargo(depot VARCHAR, weight INTEGER). List depots for cargo weighing at least 2.”
2. “In this project priority means weight >= 18.”
3. “Show depots for priority cargo.”
4. “For this answer only, use weight >= 7 for priority cargo.”
5. “Start a new report. Show depots for priority cargo using the usual definition.”

The last three answers should use thresholds 18, 7 and 18. The temporary override leaves the stored project definition in place. The host model decides how to interpret and apply these messages. The included automated example uses a fixed interpretation.

## Boundaries

| Topic | What to expect |
| --- | --- |
| SQL | One read-only DuckDB `SELECT` from one declared table. No joins, CTEs, windows or arbitrary dialect translation. |
| Notation | Eligible null substitutions, positive Boolean filters and null branches in conditional counts. |
| Definitions | Named terms attached to columns. The agent must still check the chosen field, operator and threshold. |
| State | A private, unencrypted `.sql-memory-v11/` directory under the project. Separate projects have separate stores. The two hosts can share one project's state. |
| Cost | The adapter has no model endpoint. Your host agent still uses its usual model and tools. |

Use synthetic or sanitized examples. State can contain schema names, feedback excerpts and SQL fragments. Keep it out of Git and cloud sync. The host model can see the data you send it and any retrieved context. A rule withdrawal keeps its history. [Storage and erasure](skills/sql-memory-v11/references/requests.md#storage-and-removal) explains how to remove a specific store.

## How it works

The [algorithm guide](docs/algorithm.md) walks through the four stages and links to the implementation. The [agent instructions](skills/sql-memory-v11/SKILL.md) cover the normal workflow. The [test guide](docs/testing.md) explains how to verify the adapter. The [research note](docs/research.md) separates the thesis measurements from these installation checks.

OpenSpec covers the [skill](openspec/specs/sql-memory-agent-skill/spec.md) and [research replay](openspec/specs/thesis-reproduction/spec.md). Maintainers with the OpenSpec CLI can run `openspec validate --all --strict` in this checkout.

## License

[MIT](LICENSE) © 2026 Ilyas Galiev.
