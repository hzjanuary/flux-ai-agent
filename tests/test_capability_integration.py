"""End-to-end checks across reviewed knowledge, owner dispatch and local operations."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from flux.cli import parser
from flux.config import Settings
from flux.errors import Denied
from flux.followup import run_followup
from flux.knowledge import Knowledge
from flux.knowledge_answer import answer
from flux.memory import Store
from flux.operator import OPERATOR_FILENAME, format_snapshot, init_operator, snapshot
from flux.outbox import Outbox, status
from flux.telegram import Dispatcher, Update
from flux.tools import Registry

OWNER = 424_242
BOT = 515_151
SOURCE = "orchard-field-guide"
PASSAGE = "Prune pear branches only after the orchard has dried."
PENDING_PASSAGE = "Mulch plum saplings when the orchard soil is damp."


class NoModel:
    async def turn(self, *args):
        pytest.fail("Local knowledge must never invoke the model")


async def test_default_profile_does_not_enable_new_capabilities(tmp_path):
    settings = Settings(data_dir=str(tmp_path / "state"))
    assert not settings.knowledge_telegram_enabled
    assert not settings.knowledge_rag_enabled
    assert not settings.knowledge_answer_enabled
    assert not settings.provider_enabled
    assert not parser().parse_args(["bot", "start"]).durable_delivery
    with pytest.raises(Denied):
        run_followup(settings, parser().parse_args(["followup", "list"]))
    assert not Path(settings.data_dir).exists()
    init_operator(settings)
    token = Path(settings.data_dir) / OPERATOR_FILENAME
    assert snapshot(settings, token)["counts"] is None
    assert set(Path(settings.data_dir).iterdir()) == {token}

    # Compatibility: the normal owner guard and direct return path are unchanged.
    scoped = replace(settings, owner_id=OWNER)
    store = Store(Path(scoped.data_dir) / "memory.sqlite3")
    try:
        dispatcher = Dispatcher(scoped, store, NoModel(), Registry(scoped, store))
        assert await dispatcher.handle(Update(OWNER + 1, OWNER, 1, "/help")) is None
        reply = await dispatcher.handle(Update(OWNER, OWNER, 2, "/help"))
        assert reply and "/knowledge" not in reply
        reply = await dispatcher.handle(Update(OWNER, OWNER, 3, "/knowledge pear"))
        assert reply and "Unknown command" in reply
        new_tables = {
            row[0]
            for row in store.db.execute(
                "SELECT name FROM sqlite_schema WHERE name LIKE 'knowledge_%' "
                "OR name LIKE 'telegram_outbox_%'"
            )
        }
        assert new_tables == set()
    finally:
        store.close()


async def test_review_owner_delivery_restore_and_operator_isolation(tmp_path):
    private = tmp_path / "state"
    settings = Settings(data_dir=str(private), owner_id=OWNER, knowledge_telegram_enabled=True)
    store = Store(private / "memory.sqlite3")
    try:
        knowledge = Knowledge(store, settings.redactor())
        knowledge.import_text(SOURCE, "Field notes", PASSAGE)
        knowledge.import_text("plum-draft", "Plum notes", PENDING_PASSAGE)
        assert knowledge.search("pear") == []
        knowledge.transition(SOURCE, approve=True)
        assert knowledge.search("plum") == []
        outbox = Outbox(store.db, BOT, OWNER)
        dispatcher = Dispatcher(settings, store, NoModel(), Registry(settings, store))

        for bad in (
            Update(OWNER + 1, OWNER, 1, "/knowledge pear"),
            Update(OWNER, OWNER + 1, 2, "/knowledge pear"),
            Update(OWNER, OWNER, 3, "/knowledge pear", private=False),
            Update(OWNER, OWNER, 4, "/knowledge pear", forwarded=True),
        ):
            assert await dispatcher.handle(bad, outbox=outbox) is None
        assert status(store.path)["queued"] == 0

        event = Update(OWNER, OWNER, 5, "/knowledge pear")
        reply = await dispatcher.handle(event, outbox=outbox)
        assert reply and f"[knowledge:{SOURCE}]" in reply and PASSAGE in reply
        assert PENDING_PASSAGE not in reply
        assert await dispatcher.handle(event, outbox=outbox) is None
        assert status(store.path)["queued"] == 1
        assert store.history(OWNER) == []
        with pytest.raises(Denied, match="knowledge_answer_requires_explicit_opt_in"):
            await answer(settings, store, "pear", allow_remote=True)

        # Follow-up uses the separate store: it never copies knowledge or chat data.
        def followup(*args):
            return run_followup(settings, parser().parse_args(["followup", *args]))

        followup("enable", "--confirm")
        request = str(uuid4())
        marker = followup("handoff", "--reason", "needs-human", "--request-id", request)
        assert followup("handoff", "--reason", "needs-human", "--request-id", request) == marker
        assert followup("summary")["counts"]["handoff"]["open"] == 1
        assert followup("delete", marker["id"], "--confirm") == {"state": "deleted"}
        assert followup("handoff", "--reason", "needs-human", "--request-id", request) == {
            "state": "deleted"
        }

        init_operator(settings)
        token = private / OPERATOR_FILENAME
        report = snapshot(settings, token)
        assert report["counts"] is not None
        assert report["counts"]["finished_updates"] == 1
        assert report["counts"]["stored_messages"] == 0
        assert report["counts"]["provider_calls_reserved_today"] == 0
        rendered = json.dumps(report) + format_snapshot(report)
        for hidden in (str(OWNER), str(BOT), str(private), SOURCE, PASSAGE, marker["id"]):
            assert hidden not in rendered

        backup = tmp_path / "backup" / "memory.sqlite3"
        restored_path = tmp_path / "restored" / "memory.sqlite3"
        store.backup(backup)
        Store.restore(backup, restored_path)
        restored = Store(restored_path)
        try:
            tx = Outbox(restored.db, BOT, OWNER)
            tx.recover()
            deliver = AsyncMock()
            assert not await tx.deliver_one(True, deliver, timeout=1)
            deliver.assert_not_awaited()
            assert status(restored_path)["queued"] == 0
            assert status(restored_path)["failed"] == 1
            assert not restored.claim(OWNER, 5)
            copy = Knowledge(restored, settings.redactor())
            assert copy.search("pear")[0]["source"] == SOURCE
            assert copy.search("plum") == []
            assert not (restored_path.parent / "followup.sqlite3").exists()
            assert not (restored_path.parent / OPERATOR_FILENAME).exists()
        finally:
            restored.close()

        # Retirement removes future hits, not a previously prepared reply.
        knowledge.transition(SOURCE, approve=False)
        assert knowledge.search("pear") == []
        assert status(store.path)["queued"] == 1
    finally:
        store.close()
