# Reviewed local knowledge

Flux can search an operator-curated collection of UTF-8 TXT/Markdown documents without
calling a provider. Every result has a source ID, title, and short exact-text excerpt
(with whitespace condensed). This is local lexical retrieval, not semantic retrieval
or generated answering. Search results are not included in prompts or chat history.

With a private profile already initialized:

```sh
flux knowledge import --id orchard-notes --title "Orchard notes" --source ./orchard.md
flux knowledge list
flux knowledge show --id orchard-notes
flux knowledge approve --id orchard-notes --confirm
flux knowledge search "pear pruning"
flux knowledge retire --id orchard-notes --confirm
```

Documents enter as drafts and appear in search only after explicit approval. Review
stored text with `show` before approving. Retirement removes a source from search, not
from the private database, its backups, or previously prepared replies. A reply
already queued for optional durable Telegram delivery can still be sent; retirement
does not recall that queued reply or any reply already delivered. IDs cannot
be overwritten or reinstated; import a revised document under a new ID. The index is
private to one Flux profile/database and uses SQLite FTS5. Imports are capped at 64 KiB
per document and 256 documents total. Only operators with local access can import,
inspect drafts or change review state.

Keep the bot stopped while running CLI knowledge operations: the CLI and bot use a
single runtime lock. The existing memory backup captures knowledge with the rest of
the private database; do not share either the original or backups.

## Optional Telegram search

Set `"knowledge_telegram_enabled": true` in the private profile if the configured
owner should be able to send `/knowledge pear pruning` in the private bot chat. It is
disabled by default, uses the same owner/private-chat checks as the other commands,
and sends matching excerpts through Telegram only after that explicit command.
Telegram and existing local reply-dedup storage can retain these replies, even though
they are not added to the agent's conversation history. Do not enable this feature for
documents you cannot send through Telegram. This setting does not relax any existing
requirements for starting the bot. Local CLI knowledge is available without configuring
either Telegram or a model provider.

## Optional hybrid search through local RAG Engine

For semantic plus lexical retrieval, run [RAG Engine](https://github.com/hzjanuary/multi-workspace-rag-engine)
with its local CPU model and Qdrant. In the private Flux profile, set
`knowledge_rag_enabled` to `true`, `knowledge_rag_origin` to a literal loopback origin
such as `http://127.0.0.1:8000`, and `knowledge_rag_workspace` to its workspace ID.
Inject the **workspace capability**, not the owner token, via a private process environment
variable named `FLUX_RAG_WORKSPACE_TOKEN`. Never paste the token into commands, public
configuration, or messages. Tokens share the same format, so Flux cannot identify an owner
token just from its bytes; the RAG server enforces actual workspace access.

Use `flux knowledge search --hybrid "pear pruning"`, or
`/knowledge --hybrid pear pruning` in the already-enabled private Telegram knowledge
command. The normal (no option) search remains lexical and provider-free. Only the explicit
hybrid command sends a query to the configured RAG instance. It sends no conversation
context, disables proxies and redirects, and invokes only that workspace's search endpoint,
not generated answers. It returns excerpts with citations and page numbers where available.
Use RAG Engine's document-review control if the workspace should expose approved sources only.
Flux's local draft/approval list does not apply to the separate RAG index. Retention/logging
at the RAG server and, if enabled, Telegram is handled by those systems.

Use a trusted local RAG process bound to loopback (these tools must share that loopback
namespace, e.g. run both on the host). Public, LAN, Docker service DNS and arbitrary hosts
are intentionally unsupported. For an offline deployment, keep RAG generation and hosted
embedding providers disabled.

## Optional model-assisted answer excerpts

For one-off evidence selection, set `knowledge_answer_enabled` to `true` in the
private profile, configure the normal provider, and explicitly authorize the individual
CLI operation:

```sh
flux knowledge ask --allow-remote "when do persimmons ripen?"
```

This sends the question and up to five matching **approved local** excerpts to the one
configured model. Charges may apply. If there are no approved matches, it does not call
the provider. The request uses the existing durable daily budget and allows no fallback,
tools, chat history, or automatic follow-up. Only verbatim selected quotes with matching
source IDs can be returned; unsupported quotes or citations fail closed. The model can
still choose an irrelevant passage, so inspect the cited source. This is evidence
selection, not free-form synthesis. Hybrid RAG results and Telegram are intentionally
unavailable for this command. Leave it disabled if excerpts cannot be sent to a provider;
local lexical and loopback hybrid retrieval do not require enabling it.
