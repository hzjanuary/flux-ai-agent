# Optional durable Telegram replies

The existing direct reply path is unchanged unless an operator runs:

```sh
flux bot start --durable-delivery
flux bot delivery-status
```

Starting the bot still requires its existing owner, Telegram and provider
configuration and the private runtime lock. The status command is local and
read-only: it reports aggregate counts from the configured data directory,
including when the bot is running. It does not connect to Telegram or a model
provider, and emits no owner IDs, update IDs, message text, tokens or error bodies.

## What the outbox guarantees

- An admitted owner update is claimed once by the existing replay guard. Its
  redacted reply and queued intent are committed in one SQLite transaction.
  The outbox stores routing IDs, a cursor and delivery state, not another copy
  of reply text. It is restricted to that bot identity and its configured
  private owner chat.
- A local disconnected check can defer each unsent chunk by 2 seconds, then 8 seconds.
  No network send has started in this case. A third failed check stops work on
  that reply. Each reply lasts at most 10 minutes before its unsent remainder
  expires; at most 64 replies per identity can be queued or sending. Durable-mode
  replies are capped at 16,000 characters and use Telegram-safe UTF-16 chunking.
  New turns above capacity are consumed by the replay guard without running the
  model or tools.
- The worker records `sending` before invoking Telegram. Confirmed chunks are
  not sent again, and remaining unsent chunks can resume after a clean restart.
  Any missing acknowledgement, exception, timeout, cancellation or interrupted
  in-flight send is treated as `unknown`. The worker stops that reply and
  never retries it: the owner may already have received some or all of it.
  No provider inference, tool approval or side effect is repeated for delivery.
- Telegram client's automatic request retries, reconnection and flood-wait
  sleeps are disabled in durable mode. The operator can restart after a
  disconnected session ends; pending work that is still safe and fresh can
  resume. An update received during a busy turn produces no untracked reply
  in durable mode.
- Chat reset cancels queued replies for that chat; it cannot retract an
  already-started send. Restoring through `flux memory restore` retires queued
  work and treats saved in-flight work as unknown, since the original may have
  sent it after the snapshot. Do not start two instances on copied bot databases.
  Use a separate private data directory per bot and owner.

Counts: `queued` (safe to attempt or waiting for its timer), `sending` (the
worker started an attempt), `sent` (every chunk was acknowledged), `unknown`
(delivery may have occurred), `failed` (no new attempt will be made, e.g. queue
limit, earlier reset, or retry limit), and `expired` (the unsent portion is too
old). `retry_wait` counts queued replies waiting on a pre-send check for the
next chunk. For each identity, old terminal counts are pruned after seven days
during queue maintenance;
that does not remove the existing inbound replay guard or erase old replies
from private SQLite storage or backups.

This is not exactly-once Telegram delivery. A crash before the reply/outbox
transaction can leave an already-claimed update without a reply, and an expired
or unknown reply is not replayed automatically. Look at the original private
chat before asking again; a new request can have new costs or effects. No
requeue-unknown command or public delivery API is provided.

SDK options: [Telethon TelegramClient](https://docs.telethon.dev/en/stable/modules/client.html).
