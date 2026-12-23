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
from the private database, its backups, or previously delivered replies. IDs cannot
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
