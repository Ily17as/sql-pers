# Correction intent

## Decide what the user authorized

| Feedback | Action |
| --- | --- |
| “Do not save this example.” | Skip the event entirely, including initialization for this event. |
| “Fix this answer. No new permanent rules.” | If local persistence is allowed, try a repair of the matching answer in this run. |
| “For this run only, priority means weight >= 42.” | Use a task-scoped definition if permitted. Keep the project default intact. |
| “Revoke the depot rule.” | Identify the exact rule and use `learning=allow` with a `control` intent. Revocation keeps history. |

`learning=application` can persist pending evidence visible to later requests. Never use it to implement a refusal to store data. If a repair must leave no trace, apply it in the answer alone.

## Preview an edit

Use the same `project`, `run` and `task_id` as the original answer. Assign one unique `edit_id` per edit and reuse it for retries. Copy the delivered SQL exactly into `before_sql`. Use the user's corrected SQL or implement only their unambiguous change. For a verbal definition or revocation, the same relevant SQL can appear in both fields. If the user defines a term before the first answer, use a draft grounded in the verified schema and their request in both fields. Use their words as the only evidence for the definition.

This example uses the [cargo schema](requests.md) and a verbal definition. Send this object to `prepare` via stdin.

```json
{
  "run": "report-01",
  "task": "List depots for cargo weighing at least 2.",
  "edit_id": "review-01",
  "before_sql": "SELECT depot FROM cargo WHERE weight >= 2",
  "after_sql": "SELECT depot FROM cargo WHERE weight >= 2",
  "feedback": "In this project priority means weight >= 18."
}
```

`prepare` leaves graph state unchanged. Branch on its `status`.

- `ignored` or `duplicate` — stop. The event was excluded or already processed.
- `local` — submit the original object plus the returned `ticket` to `learn`. Omit `intent`.
- `needs_intent` — add `ticket` and `intent` to the original object and submit it to `learn`. Do not copy the other preview fields.

For the example, add these fields only if clause 1 contains the definition and subject 2 is `cargo.weight`. Substitute the actual ticket.

```json
{
  "ticket": "<ticket from prepare>",
  "intent": {
    "learning": "allow",
    "intents": [
      {"kind":"business","op":"replace","scope":"project","clause_id":1,"subject_id":2,"term":"priority"}
    ]
  }
}
```

## Encode the feedback

Use up to 16 independent intents. Each needs `kind`, `op`, `scope` and a numeric `clause_id` from the current `clauses`. Select `task` for one run, `project` for this project and `user` only for explicit cross-project preferences within the same store. Do not broaden ambiguous scope.

Use `learning=allow` for supported agreements and explicit controls. Split mixed feedback into separate intents in one array.

- **Style** — use `kind=style` and the numeric `change_id` from `actual_changes[].change`. Choose `prefer`, `replace` for a new default, `also` for an alternative or `avoid_before` for an explicit prohibition. Set `width=family` only when explicitly generalized. For explicit confirmation of an existing rule use `op=confirm` and its `target` instead of a change ID. Supported equivalents cover null fallback with `CASE` or `COALESCE`, `IS TRUE` or `= TRUE` in eligible filters, and explicit or implicit `ELSE NULL` in `COUNT(CASE … END)`.
- **Business** — use `kind=business`, `op=replace` and a `subject_id` from `subject_candidates` supported by the feedback. Copy the exact name into `term`, or use JSON `null` for an unnamed constraint. If the name and definition span adjacent clauses, select the clause with the definition. A changed SQL literal alone establishes no default.
- **Control** — use `kind=control` with `op=revoke` and a rule ID in `target`, or `op=withdraw` and a source ID in `source`. Use only the addressed IDs from `related_rules`. Use `op=end_task` with `scope=task` only for an explicit request to end that run.

For application of an existing agreement without a new rule, use `learning=application` and an intent such as `{"kind":"application","op":"repair","scope":"task","clause_id":1}` for the relevant clause. The contract also accepts `learning=forbid` with an empty array to ignore an event. It cannot revoke a rule.

## Verify the outcome

Inspect `coverage`, `accepted_atoms`, `pending_atoms` and `errors`. A `saved` value of `true` confirms a state update. For `partial`, distinguish accepted, pending and rejected parts. A `working_only` change applies only to the current run. A `pending` result remains unconfirmed. Never replay a rejected change under a broader scope.
