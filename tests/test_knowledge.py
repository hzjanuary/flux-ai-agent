import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from flux.errors import Denied, InvalidCall
from flux.knowledge import Knowledge, read_document
from flux.telegram import Dispatcher, Update
from flux.tools import Registry


def test_review_retrieval_and_retirement(store, settings):
    docs = Knowledge(store, settings.redactor())
    docs.import_text("orchard-guide", "Orchard guide", "Young pear trees require careful watering.")
    assert docs.list_documents() == [
        {"source": "orchard-guide", "title": "Orchard guide", "state": "draft"}
    ]
    assert docs.show("orchard-guide")["body"].startswith("Young pear")
    assert docs.search("pear watering") == []
    with pytest.raises(Denied):
        docs.import_text("orchard-guide", "Substitution", "Unauthorized new draft")
    docs.transition("orchard-guide", approve=True)
    assert docs.search("PÉAR")[0]["source"] == "orchard-guide"
    assert "Young pear" in docs.render("pear")
    assert "[knowledge:orchard-guide]" in docs.render("pear")
    assert docs.search('" : ( *') == []
    assert docs.search('pear" OR "*') != []
    with pytest.raises(InvalidCall):
        docs.search("o" * 257)
    docs.transition("orchard-guide", approve=False)
    assert docs.search("pear") == []
    assert docs.show("orchard-guide")["state"] == "retired"
    with pytest.raises(Denied):
        docs.transition("orchard-guide", approve=True)


def test_redaction_and_unsafe_import(store, settings, tmp_path):
    name = "local-demo-private-string"
    docs = Knowledge(store, replace(settings, provider_key=name).redactor())
    docs.import_text("safe", "Sample", f"Fresh pears {name} for the orchard.")
    assert name not in str(docs.show("safe"))
    docs.transition("safe", approve=True)
    assert name not in str(docs.search("orchard"))
    with pytest.raises(InvalidCall):
        docs.import_text("unsafe", "Sample", "bad\x1b[31m control")

    path = tmp_path / "source.txt"
    path.write_text("UTF-8 supports café.")
    assert "café" in read_document(path)
    link = tmp_path / "link.md"
    link.symlink_to(path)
    with pytest.raises(Denied):
        read_document(link)
    fifo = tmp_path / "pipe.txt"
    os.mkfifo(fifo)
    with pytest.raises(InvalidCall):
        read_document(fifo)
    path.write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(InvalidCall):
        read_document(path)
    path.write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        read_document(path)


class NeverGenerate:
    async def turn(self, *args):
        raise AssertionError("knowledge must not invoke the agent")


async def test_telegram_no_access_without_opt_in_or_owner(store, settings, no_network):
    docs = Knowledge(store, settings.redactor())
    docs.import_text("guide", "Public fixture", "Orchard pruning guide.")
    docs.transition("guide", approve=True)
    config = replace(settings, owner_id=30)
    disabled = Dispatcher(config, store, NeverGenerate(), Registry(config, store))
    assert "Unknown command" in (await disabled.handle(Update(30, 30, 1, "/knowledge orchard")))

    config = replace(config, knowledge_telegram_enabled=True)
    enabled = Dispatcher(config, store, NeverGenerate(), Registry(config, store))
    for update in (
        Update(31, 30, 2, "/knowledge orchard"),
        Update(30, 31, 3, "/knowledge orchard"),
        Update(30, 30, 4, "/knowledge orchard", private=False),
        Update(30, 30, 5, "/knowledge orchard", forwarded=True),
    ):
        assert await enabled.handle(update) is None
    assert "knowledge:guide" in (await enabled.handle(Update(30, 30, 6, "/knowledge orchard")))
    assert await enabled.handle(Update(30, 30, 6, "/knowledge orchard")) is None
    assert store.history(30) == []  # Not added to later provider context.


def test_knowledge_cli_persists_in_private_database(tmp_path):
    root = Path(__file__).resolve().parents[1]
    profile = tmp_path / "private" / "profile.json"
    platform = tmp_path / "state"
    sample = tmp_path / "fixture.md"
    sample.write_text("# Persimmons\n\nPick after the first autumn frost.")
    prefix = [sys.executable, "-m", "flux", "--config", str(profile)]

    def run(*args, check=True):
        return subprocess.run(
            [*prefix, *args],
            cwd=root,
            capture_output=True,
            text=True,
            check=check,
        )

    run("config", "init", "--data-dir", str(platform))
    run("knowledge", "import", "--id", "harvest", "--title", "Harvest", "--source", str(sample))
    assert json.loads(run("knowledge", "search", "persimmons").stdout) == []
    assert json.loads(run("knowledge", "show", "--id", "harvest").stdout)["state"] == "draft"
    assert run("knowledge", "approve", "--id", "harvest", check=False).returncode == 2
    run("knowledge", "approve", "--id", "harvest", "--confirm")
    assert json.loads(run("knowledge", "search", "persimmons").stdout)[0]["source"] == "harvest"
    assert (platform / "memory.sqlite3").stat().st_mode & 0o077 == 0
    run("knowledge", "retire", "--id", "harvest", "--confirm")
    assert json.loads(run("knowledge", "search", "persimmons").stdout) == []
