# Integrated owner workflows

These features are independent opt-ins for one trusted local operator. A new profile still
refuses Telegram startup until a positive owner ID and the existing required settings are
configured. The provider, Telegram knowledge command, loopback RAG search, provider-backed
evidence selection, durable delivery, the follow-up queue, and the operator CLI and browser are
not silently enabled. Do not reuse or mount another owner's state directory.

| Workflow | Entry point | Boundary |
| --- | --- | --- |
| Reviewed knowledge | `flux knowledge`; optional owner-only Telegram `/knowledge` | Only approved local text is searchable. Hybrid mode is a separate opt-in for one configured loopback RAG workspace; it has no provider fallback. The opt-in CLI evidence selector may send a question and matching body excerpts to the explicitly configured provider; it does not send chat history or synthesize new claims. |
| Durable replies | `flux bot start --durable-delivery`, `flux bot delivery-status` | Normal delivery is unchanged unless opted in. It queues replies for the authenticated owner, not new model calls or tool actions. A send invoked without a known acknowledgement is not retried. It cannot guarantee exactly-once network delivery. |
| Feedback and follow-up | `flux followup enable --confirm`, `flux followup summary` | Separate private owner-bound queue of coded markers. No transcripts, automatic handoff, recipients, or external messages. |
| Operator status | `flux operator status`; optional `flux operator serve` | Authenticated aggregate read-only state; the browser listener is fixed to local loopback. No evidence of network availability, final delivery, or provider charges. |

## Retirement and restore

Knowledge retirement blocks **future lookups**, including future hits in the local
Telegram knowledge command. This is **not retroactive recall**: a reply generated and
queued before retirement may still be delivered, and replies already sent cannot be
recalled. If a source should never leave the device, do not enable Telegram knowledge
or send it to the provider-assisted evidence selector. The same rule applies to a RAG
workspace: its own review and revocation policy controls future lookups through that loopback service.

The official memory backup includes local knowledge and any reply payload retained in
the private memory database. The official restore preserves reviewed knowledge but
retires pending deliveries; do not copy a raw SQLite file as a substitute for that
restore workflow. The owner follow-up database and local operator token are separate
and are not restored by the memory command. State and backups are private but not
encrypted at rest.

See [knowledge](knowledge.md), [durable delivery](durable-delivery.md),
[owner follow-up](owner-followup.md), and [local operator](operator.md) for exact setup.
