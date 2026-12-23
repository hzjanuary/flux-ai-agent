import asyncio
import json
import sqlite3
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import ModelFixture

from flux.cli import run
from flux.config import init_profile
from flux.core import Agent
from flux.errors import InvalidCall
from flux.fs import RuntimeLock
from flux.memory import Store
from flux.outbox import EXPIRY, MAX_PENDING, MAX_REPLY, Outbox, status
from flux.telegram import Dispatcher, Update, chunks, start
from flux.tools import Registry

BOT = 123456
OWNER = 42


@pytest.fixture
def clock():
    return [time.time()]


def enqueue(store, outbox, update_id, text="synthetic private reply"):
    assert store.claim(OWNER, update_id)
    outbox.finish(OWNER, update_id, text)


@pytest.fixture
def outbox(store, clock):
    return Outbox(store.db, BOT, OWNER, clock=lambda: clock[0])


def test_atomic_receipt_and_enqueue_roll_back_on_storage_failure(store, outbox):
    assert store.claim(OWNER, 1)
    store.db.executescript(
        "CREATE TRIGGER fail_delivery BEFORE INSERT ON telegram_outbox_v1 "
        "BEGIN SELECT RAISE(ABORT,'fixture'); END;"
    )
    with pytest.raises(sqlite3.IntegrityError):
        outbox.finish(OWNER, 1, "not committed")
    assert store.db.execute("SELECT state,reply FROM updates").fetchone() == ("processing", "")
    assert status(store.path)["queued"] == 0
    assert not store.claim(OWNER, 1)


def test_queue_is_owner_and_bot_bound_and_rejects_unclaimed(store, outbox):
    with pytest.raises(InvalidCall, match="invalid_delivery_identity"):
        outbox.finish(OWNER + 1, 1, "wrong owner")
    with pytest.raises(InvalidCall, match="delivery_requires_claim"):
        outbox.finish(OWNER, 1, "not claimed")
    enqueue(store, outbox, 1)
    assert Outbox(store.db, BOT + 1, OWNER, clock=outbox.clock).take(True) is None
    assert Outbox(store.db, BOT, OWNER + 1, clock=outbox.clock).take(True) is None
    assert status(store.path)["queued"] == 1


async def test_only_observed_before_send_disconnect_retries(store, outbox, clock):
    enqueue(store, outbox, 1)
    send = AsyncMock()
    assert not await outbox.deliver_one(False, send, timeout=1)
    assert status(store.path)["retry_wait"] == 1
    clock[0] += 1
    assert not await outbox.deliver_one(True, send, timeout=1)
    send.assert_not_awaited()
    clock[0] += 1
    assert not await outbox.deliver_one(False, send, timeout=1)
    clock[0] += 7
    assert not await outbox.deliver_one(True, send, timeout=1)
    clock[0] += 1
    assert await outbox.deliver_one(True, send, timeout=1)
    send.assert_awaited_once_with(1, "synthetic private reply")
    assert status(store.path)["sent"] == 1
    assert not await outbox.deliver_one(True, send, timeout=1)
    assert not store.claim(OWNER, 1)


async def test_pre_send_deferrals_are_bounded_and_deadline_expires(store, outbox, clock):
    enqueue(store, outbox, 1)
    send = AsyncMock()
    for seconds in (2, 8, 0):
        assert not await outbox.deliver_one(False, send, timeout=1)
        clock[0] += seconds
    assert status(store.path)["failed"] == 1
    enqueue(store, outbox, 2)
    clock[0] += EXPIRY + 1
    assert not await outbox.deliver_one(True, send, timeout=1)
    assert status(store.path)["expired"] == 1
    send.assert_not_awaited()


async def test_pending_work_and_partial_ack_resume_after_reopen(store, outbox, clock):
    text = "🛠" * 1800 + " tail"
    enqueue(store, outbox, 1, text)
    first = AsyncMock()
    assert await outbox.deliver_one(True, first, timeout=1)
    first.assert_awaited_once_with(1, chunks(text)[0])
    assert status(store.path)["queued"] == 1
    reopened = Store(store.path)
    try:
        after = Outbox(reopened.db, BOT, OWNER, clock=lambda: clock[0])
        after.recover()
        second = AsyncMock()
        assert await after.deliver_one(True, second, timeout=1)
        second.assert_awaited_once_with(1, chunks(text)[1])
        assert status(reopened.path)["sent"] == 1
        assert not await after.deliver_one(True, second, timeout=1)
    finally:
        reopened.close()


@pytest.mark.parametrize("how", ["transport_error", "timeout", "cancel"])
async def test_any_invoked_send_without_ack_is_never_retried(store, outbox, how):
    enqueue(store, outbox, 1, "x" * 4000)
    called = asyncio.Event()

    async def send(_update_id, _text):
        called.set()
        if how == "transport_error":
            raise OSError("private exception body must not be surfaced")
        await asyncio.sleep(10)

    if how == "cancel":
        task = asyncio.create_task(outbox.deliver_one(True, send, timeout=1))
        await called.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await outbox.deliver_one(True, send, timeout=0.01)
    assert called.is_set()
    assert status(store.path)["unknown"] == 1
    stop = AsyncMock()
    outbox.recover()
    assert not await outbox.deliver_one(True, stop, timeout=1)
    stop.assert_not_awaited()
    assert not store.claim(OWNER, 1)


async def test_unconfirmed_crash_and_restore_never_requeue(store, outbox, tmp_path):
    enqueue(store, outbox, 1)
    first = outbox.take(True)
    assert first is not None and first.update_id == 1
    enqueue(store, outbox, 2)
    copied = tmp_path / "restore" / "from-backup.sqlite3"
    backup = tmp_path / "backup" / "data.sqlite3"
    store.backup(backup)
    Store.restore(backup, copied)
    restored = Store(copied)
    try:
        restore_outbox = Outbox(restored.db, BOT, OWNER, clock=outbox.clock)
        restore_outbox.recover()
        assert restore_outbox.take(True) is None
        assert status(copied)["unknown"] == 1
        assert status(copied)["failed"] == 1
        assert not restored.claim(OWNER, 2)
    finally:
        restored.close()
    outbox.recover()
    next_job = outbox.take(True)
    assert next_job is not None and next_job.update_id == 2
    assert status(store.path)["unknown"] == 1


def test_bounded_queue_single_text_copy_and_reset(store, outbox):
    for update_id in range(1, MAX_PENDING + 2):
        enqueue(store, outbox, update_id, "x" * (MAX_REPLY + 1))
    counts = status(store.path)
    assert counts["queued"] == MAX_PENDING and counts["failed"] == 1
    assert len(store.db.execute("SELECT reply FROM updates LIMIT 1").fetchone()[0]) == MAX_REPLY
    assert "reply" not in {
        row[1] for row in store.db.execute("PRAGMA table_info(telegram_outbox_v1)")
    }
    store.reset(OWNER)
    assert status(store.path)["failed"] == MAX_PENDING + 1
    assert outbox.take(True) is None
    assert not store.claim(OWNER, 1)


def test_status_uses_only_local_counts_even_while_bot_lock_is_held(
    settings, store, outbox, tmp_path, capsys
):
    enqueue(store, outbox, 1)
    config = tmp_path / "config" / "profile.json"
    init_profile(config, store.path.parent)
    lock = RuntimeLock(store.path.parent)
    try:
        assert (
            run(SimpleNamespace(config=config, command="bot", bot_command="delivery-status")) == 0
        )
    finally:
        lock.close()
    result = capsys.readouterr().out
    assert json.loads(result)["queued"] == 1
    assert "synthetic private reply" not in result
    assert str(OWNER) not in result and str(BOT) not in result


@pytest.mark.parametrize("acknowledged", [True, False])
async def test_durable_adapter_checks_owner_and_never_uses_direct_reply(
    settings, store, monkeypatch, acknowledged
):
    config = replace(
        settings,
        provider_enabled=True,
        provider_key="synthetic-only",
        telegram_api_id=12345,
        telegram_api_hash=format(0, "032x"),  # Explicit invalid-on-server test value.
        telegram_bot_token="123456:" + "Aa1_-B" * 6,
    )
    sent = asyncio.Event()

    def event(sender):
        return SimpleNamespace(
            sender_id=sender,
            chat_id=OWNER,
            id=1,
            raw_text="/help",
            is_private=True,
            message=SimpleNamespace(fwd_from=None),
            out=False,
            get_sender=AsyncMock(return_value=SimpleNamespace(bot=False)),
            reply=AsyncMock(),
        )

    blocked, allowed = event(99), event(OWNER)

    class Client:
        def __init__(self, *args, **kwargs):
            assert kwargs["request_retries"] == kwargs["connection_retries"] == 0
            assert kwargs["auto_reconnect"] is False
            assert kwargs["flood_sleep_threshold"] == 0
            self.sent = []

        def add_event_handler(self, handler, _spec):
            self.handler = handler

        async def connect(self):
            await self.handler(allowed)  # No intake from an unverified session.

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(bot=True, id=BOT)

        def is_connected(self):
            return True

        async def send_message(self, chat, text, **kwargs):
            assert (chat, kwargs) == (
                OWNER,
                {"reply_to": 1, "parse_mode": None, "link_preview": False},
            )
            assert "FluxClaw" in text and not self.sent
            self.sent.append(text)
            assert status(store.path)["sending"] == 1
            sent.set()
            return SimpleNamespace(id=100) if acknowledged else None

        async def run_until_disconnected(self):
            await self.handler(blocked)
            await self.handler(allowed)
            await self.handler(allowed)
            await asyncio.wait_for(sent.wait(), 2)

        async def disconnect(self):
            pass

    monkeypatch.setitem(
        sys.modules,
        "telethon",
        SimpleNamespace(TelegramClient=Client, events=SimpleNamespace(NewMessage=lambda **kw: kw)),
    )
    model = ModelFixture()
    tools = Registry(config, store)
    agent = Agent(config, store, model, tools)
    await start(config, store, Dispatcher(config, store, agent, tools), durable_delivery=True)
    blocked.get_sender.assert_not_awaited()
    allowed.reply.assert_not_awaited()
    assert status(store.path)["sent" if acknowledged else "unknown"] == 1
    assert not model.calls and not store.history(OWNER)


async def test_durable_busy_path_never_dispatches_or_sends_untracked_reply(build, store, outbox):
    dispatcher, model, _, _ = build()
    async with dispatcher.lock:
        assert await dispatcher.handle(Update(OWNER, OWNER, 1, "/help"), outbox=outbox) is None
    assert status(store.path)["queued"] == 0
    assert store.claim(OWNER, 1)
    assert not model.calls


async def test_at_capacity_consumes_receipt_without_model_or_tool_call(build, store, outbox):
    for update_id in range(1, MAX_PENDING + 1):
        enqueue(store, outbox, update_id)
    dispatcher, model, _, _ = build()
    next_id = MAX_PENDING + 1
    assert await dispatcher.handle(Update(OWNER, OWNER, next_id, "new work"), outbox=outbox) is None
    assert not model.calls and not store.history(OWNER)
    assert not store.claim(OWNER, next_id)
    assert status(store.path)["failed"] == 1
