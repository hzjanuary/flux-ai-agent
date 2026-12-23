# Local operator dashboard

The optional `operator status` command is an authenticated, one-shot FluxClaw
CLI command. It does not listen on a port, access the network, start the bot,
or change SQLite rows. It works with an offline profile and requires no Telegram
or model credentials.

Use a separate private profile if experimenting:

```sh
umask 077
demo="$(mktemp -d)"
flux --config "$demo/config.json" config init --data-dir "$demo/data"
flux --config "$demo/config.json" operator init
flux --config "$demo/config.json" operator status
```

`operator init` writes one random, 256-bit credential to
`<data_dir>/.operator-token`. It will not overwrite an existing credential
and does not print its value. The hidden prompt expects the stored value
without its trailing newline. Move the credential through an owner-controlled
password manager or other private mechanism, not chat, shell arguments, logs,
or version control. For local unattended reads, an explicit
`operator status --token-input-file /absolute/path/to/private-token-copy`
reads an owner-owned regular 0600 file containing the exact credential and its
newline; only the input file **path** is an argument. Refused prompts never
fall back to echoing the credential. Existing bot and model credentials cannot
authorize this command. Remove the local credential and private copies, then
rerun initialization to rotate it if needed.

The authenticated operator is the POSIX user who owns the profile, private
data directory and token file. An attacker with the same POSIX identity or an
administrator can already read the local state; this is not isolation from
them and is not a remote authentication protocol.

The dashboard reports configuration flags, the configured UTC-day provider
limit, and stored aggregate counts of messages, summaries, processing and done
updates, active approvals, completed tool receipts and reserved provider
calls. `--json` uses the same count-only fields. It never returns Telegram
identifiers, message or summary text, action arguments, tool tokens, model
names, credentials, or storage paths. Reported provider flags are configuration,
not health; reserved calls do not mean successful requests or billed cost.
A done update or action receipt does not demonstrate delivery to Telegram.
A missing database is shown as not initialized, not as measured zero traffic.

The read-only SQLite snapshot uses the existing schema and does not create or
migrate a database. Normal SQLite WAL coordination may require access to its
local sidecar files. Busy, damaged, unsupported, or unreadable state is refused
without returning private error details. The command has no stop, retry,
approve, delete, export, or configuration-edit action.

## Optional browser view

```sh
flux --config "$demo/config.json" operator serve
```

The command authenticates the local operator before binding an ephemeral IPv4
port on `127.0.0.1`. It prints the exact loopback URL. Open it in a private
browser window and use username `operator` with the same private token. Close
the private window when finished; don't store the credential in the browser.
Ctrl+C stops the foreground server. Nothing starts it by default.

The browser route authenticates every request. It accepts only the printed
authority and ignores cross-origin requests; framing, caching and mutation
endpoints are disabled. The server has no cookies, external resources, proxy
mode or listener setting. It uses ordinary HTTP Basic authentication on
loopback only: do not reverse proxy, tunnel, port-forward or otherwise expose
it. A local user or administrator with control of the OS/network namespace is
outside this privacy boundary.
