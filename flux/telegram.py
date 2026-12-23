"""One transport-neutral dispatcher and one thin, lazily imported Telethon adapter."""

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from flux.config import Settings
from flux.core import Agent
from flux.errors import FluxError
from flux.fs import no_symlinks, private_dir, private_file
from flux.knowledge import Knowledge
from flux.knowledge_rag import render as render_hybrid
from flux.knowledge_rag import search as hybrid_search
from flux.memory import Store
from flux.outbox import Outbox, chunk_end
from flux.tools import Registry


@dataclass(frozen=True)
class Update:
    sender: int
    chat: int
    id: int
    text: str
    private: bool = True
    bot: bool = False
    forwarded: bool = False
    outgoing: bool = False


def authorized(settings: Settings, event: Update) -> bool:
    return (
        settings.owner_id > 0
        and event.sender == settings.owner_id
        and event.chat == settings.owner_id
        and event.private
        and not event.bot
        and not event.forwarded
        and not event.outgoing
        and event.id > 0
    )


class Dispatcher:
    def __init__(self, settings: Settings, store: Store, agent: Agent, tools: Registry):
        self.settings, self.store, self.agent, self.tools = settings, store, agent, tools
        self.lock = asyncio.Lock()

    async def handle(self, event: Update, *, outbox: Outbox | None = None) -> str | None:
        # Every command, approval and regular message shares this exact gate.
        if not authorized(self.settings, event):
            return None
        if not event.text.strip() or len(event.text) > 8000:
            return None
        if self.lock.locked():
            return None if outbox else "Đang xử lý / Busy. Please retry after this turn."
        async with self.lock:
            if not self.store.claim(event.chat, event.id):
                return None  # No repeated calls, writes or replies after replay/restart.
            if outbox is not None and not outbox.can_accept():
                outbox.finish(event.chat, event.id, "")
                return None  # No new model/tool execution when an owner reply cannot queue.
            try:
                async with asyncio.timeout(
                    self.settings.timeout
                    * (self.settings.max_calls + self.settings.max_tool_calls + 1)
                ):
                    reply = await self._dispatch(event)
            except FluxError as exc:
                # Exception text can contain upstream data: report only static public codes/types.
                from flux.errors import BudgetExceeded, Denied, InvalidCall, ProviderError

                code = "request_failed"
                if isinstance(exc, ProviderError):
                    code = exc.code
                elif isinstance(exc, BudgetExceeded):
                    code = "budget_exhausted"
                elif isinstance(exc, Denied):
                    code = "action_denied"
                elif isinstance(exc, InvalidCall):
                    code = "invalid_request_or_model_output"
                reply = f"Không hoàn tất / Not completed: {code}."
            except Exception:
                reply = "Không hoàn tất / Not completed: internal_error. Check local doctor."
            reply = self.settings.redactor()(reply)
            if outbox is not None:
                outbox.finish(event.chat, event.id, reply)
            else:
                self.store.finish(event.chat, event.id, reply)
            return reply

    async def _dispatch(self, event: Update) -> str:
        text = event.text.strip()
        parts = text.split()
        if text.startswith("/"):
            command = parts[0]
            if command in ("/start", "/help") and len(parts) == 1:
                return (
                    "FluxClaw — trợ lý cá nhân / personal assistant.\n/help /status /status latency /reset /approve TOKEN\nTools: "
                    + self.tools.manifest()
                    + ("\n/knowledge QUERY" if self.settings.knowledge_telegram_enabled else "")
                )
            if command == "/status" and parts in (["/status"], ["/status", "latency"]):
                return json.dumps(
                    self.agent.metrics if len(parts) == 2 else self.store.stats(event.chat)
                )
            if parts == ["/reset"]:
                return "Xóa STM + LTM chat này / Clear this chat's messages + summary: /reset confirm. Notes and dedup receipts are kept."
            if parts == ["/reset", "confirm"]:
                self.store.reset(event.chat)
                return "Đã xóa STM + LTM / Messages and summary cleared for this chat."
            if command == "/knowledge" and self.settings.knowledge_telegram_enabled:
                if len(parts) < 2:
                    return "Use /knowledge QUERY to search approved local sources."
                query = text.split(maxsplit=1)[1]
                if query.split(maxsplit=1)[0] == "--hybrid":
                    if len(parts) < 3:
                        return "Use /knowledge --hybrid QUERY."
                    return render_hybrid(
                        await hybrid_search(self.settings, text.split(maxsplit=2)[2])
                    )
                return Knowledge(self.store, self.settings.redactor()).render(query)
            if command == "/approve" and len(parts) == 2:
                return await self.tools.approve(event.chat, parts[1])
            return "Lệnh không hợp lệ / Unknown command. Use /help."
        return await self.agent.turn(event.chat, text, str(event.id))


def chunks(text: str) -> list[str]:
    # Telegram limit is measured in UTF-16 code units, not Python code points.
    result, offset = [], 0
    while offset < len(text):
        end = chunk_end(text, offset)
        result.append(text[offset:end])
        offset = end
    return result


async def start(
    settings: Settings, store: Store, dispatcher: Dispatcher, *, durable_delivery: bool = False
) -> None:
    settings.validate("bot")  # Refuse before Telethon import/client/session/network.
    from telethon import TelegramClient, events

    root = private_dir(Path(settings.data_dir))
    session = no_symlinks(root / "telegram.session")
    if session.exists():
        private_file(session)
    os.umask(0o077)
    # Never enable Telethon/HTTP debug logging of transport state or credentials.
    client = TelegramClient(
        str(session),
        settings.telegram_api_id,
        settings.telegram_api_hash,
        request_retries=0 if durable_delivery else 1,
        connection_retries=0 if durable_delivery else 1,
        auto_reconnect=not durable_delivery,
        **({"flood_sleep_threshold": 0} if durable_delivery else {}),
    )

    outbox: Outbox | None = None
    ready = not durable_delivery

    async def send(update_id: int, text: str) -> None:
        result = await client.send_message(
            settings.owner_id, text, reply_to=update_id, parse_mode=None, link_preview=False
        )
        message_id = getattr(result, "id", None)
        if type(message_id) is not int or message_id <= 0:
            raise FluxError("delivery_ack_missing")

    async def delivery_worker(delivery: Outbox) -> None:
        while True:
            await delivery.deliver_one(
                client.is_connected(), send, timeout=float(min(settings.timeout, 30))
            )
            # Bound delivery bursts when many replies become eligible at once.
            await asyncio.sleep(0.5)

    async def on_message(event: object) -> None:  # Telethon is dynamically typed.
        from typing import Any, cast

        item = cast(Any, event)
        update = Update(
            item.sender_id or 0,
            item.chat_id or 0,
            item.id,
            item.raw_text or "",
            bool(item.is_private),
            forwarded=bool(item.message.fwd_from),
            outgoing=bool(item.out),
        )
        if not ready or not authorized(settings, update):
            return
        sender = await item.get_sender()
        if not ready or not sender or getattr(sender, "bot", True):
            return
        if outbox is not None:
            await dispatcher.handle(update, outbox=outbox)
            return
        reply = await dispatcher.handle(update)
        if reply is not None:
            for chunk in chunks(reply):
                # Plain text avoids model-controlled formatting/entities/preview fetches.
                await item.reply(chunk, parse_mode=None, link_preview=False)

    client.add_event_handler(on_message, events.NewMessage(incoming=True))
    try:
        await client.connect()
        if not await client.is_user_authorized():
            await client.sign_in(bot_token=settings.telegram_bot_token)
        me = await client.get_me()
        if not me or not me.bot or me.id != int(settings.telegram_bot_token.split(":", 1)[0]):
            raise FluxError("session_identity_mismatch")
        if not durable_delivery:
            await client.run_until_disconnected()
            return
        outbox = Outbox(store.db, me.id, settings.owner_id)
        outbox.recover()
        ready = True

        async def wait_transport() -> None:
            await client.run_until_disconnected()

        tasks = (
            asyncio.create_task(delivery_worker(outbox)),
            asyncio.create_task(wait_transport()),
        )
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            ready = False
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await client.disconnect()
