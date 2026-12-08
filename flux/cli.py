"""Explicit local operations. Only local chat --allow-remote and bot start can infer."""

import argparse
import asyncio
import json
import logging
import os
import secrets
import sys
from pathlib import Path

from flux.config import Settings, default_profile, init_profile, load
from flux.core import Agent
from flux.errors import FluxError
from flux.fs import RuntimeLock
from flux.memory import Store
from flux.provider import OpenRouter
from flux.telegram import Dispatcher, start
from flux.tools import Registry


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="flux",
        description="FluxClaw: a self-hosted Telegram assistant for one owner.",
        epilog="First run: flux doctor, then flux config init. Run flux COMMAND --help for details.",
    )
    root.add_argument(
        "--config",
        type=Path,
        default=default_profile(),
        metavar="PATH",
        help="private JSON profile (default: ~/.config/fluxclaw/config.json); set before the command",
    )
    subs = root.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        return subs.add_parser(name, help=help_text, description=help_text)

    config = command("config", "Create a private profile with remote access disabled.")
    init_text = "Create a new private profile. Never overwrite an existing profile."
    init = config.add_subparsers(dest="config_command", required=True, metavar="ACTION").add_parser(
        "init", help=init_text, description=init_text
    )
    init.add_argument("--data-dir", type=Path, help="private data directory for this profile")

    doctor = command("doctor", "Check local setup without connecting to Telegram or a provider.")
    doctor.add_argument(
        "--bot", action="store_true", help="require bot-ready settings without authenticating"
    )
    command("tool-list", "Print enabled tools and their input types as JSON.")

    local = command("local", "Chat in the terminal using the configured remote provider.")
    chat_text = "Use a separate local chat history. Requests can incur provider charges."
    chat = local.add_subparsers(dest="local_command", required=True, metavar="ACTION").add_parser(
        "chat", help=chat_text, description=chat_text
    )
    chat.add_argument(
        "--allow-remote",
        action="store_true",
        help="explicitly permit provider requests for this session",
    )

    bot = command("bot", "Run the private one-owner Telegram bot.")
    bot_text = "Connect to Telegram. Accepted requests can incur provider charges."
    bot.add_subparsers(dest="bot_command", required=True, metavar="ACTION").add_parser(
        "start", help=bot_text, description=bot_text
    )

    memory = command("memory", "Inspect, export or maintain local memory with the bot stopped.")
    actions = memory.add_subparsers(dest="memory_command", required=True, metavar="ACTION")
    descriptions = {
        "list": "List locally stored chat IDs as JSON.",
        "status": "Show counts for one chat as JSON.",
        "export": "Write one chat's private data to a new file.",
        "backup": "Create a private database backup at a new destination.",
        "reset": "Clear one chat's messages, summary and pending approvals.",
        "retain": "Keep only the newest messages for one chat.",
        "import": "Preview one legacy chat; importing also requires a new backup file.",
        "restore": "Restore a backup into a new database; never overwrite existing memory.",
    }
    for name, description in descriptions.items():
        action = actions.add_parser(name, help=description, description=description)
        if name in ("status", "export", "reset", "retain", "import"):
            action.add_argument("--chat", type=int, required=True, help="numeric chat ID")
        if name in ("export", "backup", "restore"):
            action.add_argument("--output", type=Path, required=True, help="new destination path")
        if name in ("import", "restore"):
            action.add_argument("--source", type=Path, required=True, help="file to read")
        if name in ("reset", "retain", "import", "restore"):
            action.add_argument(
                "--confirm",
                action="store_true",
                help=(
                    "apply the import; omit for preview only"
                    if name == "import"
                    else "required to apply this operation"
                ),
            )
        if name == "retain":
            action.add_argument(
                "--keep", type=int, required=True, help="number of most recent messages to keep"
            )
        if name == "import":
            action.add_argument("--backup", type=Path, help="required new source backup for import")
    return root


def open_store(settings: Settings) -> Store:
    if not settings.data_dir or not Path(settings.data_dir).is_absolute():
        raise FluxError("absolute_data_directory_required")
    return Store(Path(settings.data_dir) / "memory.sqlite3")


async def local_chat(settings: Settings, store: Store) -> None:
    tools = Registry(settings, store)
    agent = Agent(settings, store, OpenRouter(settings), tools)
    print("Remote provider session; costs unknown. /quit to exit. Local chat uses isolated chat 0.")
    while True:
        text = await asyncio.to_thread(input, "> ")
        if text == "/quit":
            return
        try:
            if text.startswith("/approve "):
                result = await tools.approve(0, text.split(maxsplit=1)[1])
            elif text.startswith("/"):
                result = "Use /approve TOKEN or /quit; memory commands are separate CLI operations."
            else:
                result = await agent.turn(0, text, secrets.token_hex(16))
            print(settings.redactor()(result))
        except Exception:
            print("Request not completed; details withheld. Check doctor and budgets.")


def run(args: argparse.Namespace) -> int:
    if args.command == "config":
        init_profile(args.config, args.data_dir)
        print(
            "Private configuration created; remote inference disabled. Edit it locally, then run flux doctor."
        )
        return 0
    if args.command == "doctor" and not args.config.exists():
        if args.bot:
            print("FAIL: private config missing; bot refused.")
            return 2
        print(
            "Offline core OK; no profile configured; remote inference disabled. Run flux config init."
        )
        return 0
    settings = load(args.config)
    if args.command == "doctor":
        settings.validate("bot" if args.bot else "offline")
        print("PASS: offline configuration valid; generation calls=0; Telegram connections=0.")
        if not args.bot:
            try:
                settings.validate("bot")
                print("Bot configuration structurally ready; no credentials authenticated.")
            except FluxError:
                print("Bot not configured; startup remains disabled.")
        return 0
    if args.command == "local":
        if not args.allow_remote:
            raise FluxError("local_chat_requires_allow_remote")
        settings.validate("local")
    if args.command == "bot":
        settings.validate("bot")
    if args.command == "memory" and args.memory_command == "restore":
        if not args.confirm:
            raise FluxError("restore_requires_confirm")
        Store.restore(args.source, args.output)
        print("Restored to a NEW destination; existing memory not overwritten.")
        return 0
    runtime_lock = RuntimeLock(Path(settings.data_dir))
    store: Store | None = None
    try:
        store = open_store(settings)
        if args.command == "tool-list":
            print(Registry(settings, store).manifest())
        elif args.command == "local":
            asyncio.run(local_chat(settings, store))
        elif args.command == "bot":
            tools = Registry(settings, store)
            agent = Agent(settings, store, OpenRouter(settings), tools)
            asyncio.run(start(settings, store, Dispatcher(settings, store, agent, tools)))
        elif args.command == "memory":
            command = args.memory_command
            if command == "list":
                print(json.dumps(store.chats()))
            elif command == "status":
                print(json.dumps(store.stats(args.chat)))
            elif command == "export":
                store.export(args.chat, args.output)
                print("Private export created; contains conversation data.")
            elif command == "backup":
                store.backup(args.output)
                print("Private database backup created.")
            elif command in ("reset", "retain"):
                if not args.confirm:
                    raise FluxError("memory_change_requires_confirm")
                if command == "reset":
                    store.reset(args.chat)
                else:
                    store.retain(args.chat, args.keep)
                print("Scoped memory operation committed.")
            elif command == "import":
                _, messages, summary = store.legacy_preview(args.source, args.chat)
                print(
                    json.dumps(
                        {
                            "messages": len(messages),
                            "has_summary": bool(summary),
                            "preview_only": not args.confirm,
                        }
                    )
                )
                if args.confirm:
                    if not args.backup:
                        raise FluxError("legacy_backup_required")
                    store.import_legacy(args.source, args.chat, args.backup)
                    print("Imported selected chat once; original source preserved.")
        return 0
    finally:
        if store is not None:
            store.close()
        runtime_lock.close()


def main() -> int:
    os.umask(0o077)
    logging.basicConfig(level=logging.CRITICAL)  # No prompt/raw transport diagnostics.
    args = parser().parse_args()
    try:
        return run(args)
    except (FluxError, OSError, ValueError, TypeError):
        print(
            "FAIL: operation refused or unavailable. Check private configuration, permissions and required confirmations.",
            file=sys.stderr,
        )
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Transport/SQLite/SDK exceptions may embed private payloads or request objects.
        print("FAIL: runtime operation failed; private details withheld.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
