# Owner follow-up

`flux followup` is an optional local queue for structured feedback and reminders
to involve a human. It never creates records from conversations automatically,
calls a provider, sends messages, assigns a recipient, or hands data to a person.
Review a marker yourself and decide what to do outside FluxClaw.

Run these commands from the trusted OS account that owns your private FluxClaw
profile. Configure a positive `owner_id` and a private `data_dir` in that
profile, then explicitly enable the queue:

```sh
flux followup enable --confirm
feedback_request=$(python3 -c 'from uuid import uuid4; print(uuid4())')
flux followup feedback --reason missing-context --request-id "$feedback_request"
handoff_request=$(python3 -c 'from uuid import uuid4; print(uuid4())')
flux followup handoff --reason needs-human --request-id "$handoff_request"
flux followup summary
flux followup list
```

Use `helpful`, `incorrect`, or `missing-context` for feedback, and `needs-human`,
`sensitive`, or `out-of-scope` for a handoff marker. No free-text input or chat
association is accepted. Use a new random UUID for each intended record. Reuse
the same UUID only when retrying that record, not for another reason or type.
The local status and list show opaque record IDs and coded metadata; the summary
shows only open and resolved counts by type. UTC timestamps use Unix seconds.

```sh
flux followup list --state all --limit 25
flux followup status RECORD_ID
flux followup resolve RECORD_ID --confirm
flux followup delete RECORD_ID --confirm
```

The separate `followup.sqlite3` file uses private permissions and binds to the
configured owner. The owner ID is a profile binding, not a separate login:
trust the owning OS account; do not give another operator access to that account
or its volumes. Credentials, chat IDs, transcripts, and contacts are not stored.
The queue is not part of `flux memory backup` and does not touch Telegram updates
or the agent's memory.

The queue caps storage at 250 entries. Records expire 30 days after creation;
expired entries are pruned on the next successful local follow-up command, not
in a background job. Deleting a record clears its reportable fields; a digest
of its random request ID and its original time remain until expiry so that a
retry cannot recreate it. This is logical deletion, not a promise of forensic
erasure or deletion from external backups.
