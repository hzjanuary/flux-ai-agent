import json
import os
import secrets
import sqlite3
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from flux.cli import parser, run
from flux.config import Settings, init_profile
from flux.errors import Denied
from flux.fs import RuntimeLock
from flux.memory import Store
from flux.operator import OPERATOR_FILENAME, format_snapshot, init_operator, snapshot


@pytest.fixture
def configured(tmp_path: Path) -> tuple[Settings, Path]:
    # URI delimiters must be escaped when SQLite builds a file URI.
    root = tmp_path / "private ? data # preview"
    settings = Settings(data_dir=str(root), owner_id=75_221_452_315, daily_calls=12)
    init_operator(settings)
    return settings, root


def test_read_only_snapshot_of_empty_profile_does_not_create_database(
    configured: tuple[Settings, Path],
) -> None:
    settings, root = configured
    token = root / OPERATOR_FILENAME
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    original = token.read_bytes()
    assert original.startswith(b"flux_operator_v1_")
    with pytest.raises(FileExistsError):
        init_operator(settings)
    assert token.read_bytes() == original
    report = snapshot(settings, token)
    assert report["memory_initialized"] is False
    assert report["counts"] is None
    assert "activity counts unavailable" in format_snapshot(report)
    assert sorted(p.name for p in root.iterdir()) == [OPERATOR_FILENAME]


def test_snapshot_counts_real_live_store_activity_without_private_payloads(
    configured: tuple[Settings, Path],
) -> None:
    settings, root = configured
    token = root / OPERATOR_FILENAME
    table = root / "memory.sqlite3"
    lock = RuntimeLock(root)
    store = Store(table)
    chat = 75_221_452_315
    try:
        store.append(chat, "user", "private-message-sample")
        store.append(chat, "assistant", "private-answer-sample")
        with store.db:
            store.db.execute("INSERT INTO summaries VALUES(?,?)", (chat, "private-summary-sample"))
        assert store.claim(chat, 11)
        assert store.claim(chat, 12)
        store.finish(chat, 12, "private-reply-sample")
        store.request("private-approval-sample", chat, "write_note", {"title": "private title"})
        store.request("expired-approval-sample", chat, "write_note", {"title": "expired title"})
        with store.db:
            store.db.execute(
                "UPDATE approvals SET created=? WHERE token='expired-approval-sample'",
                (time.time() - 1000,),
            )
        store.receipt("private-receipt-sample", chat, "write_note")
        store.reserve_call(12)
        store.reserve_call(12)

        watch = (token, table, root / "memory.sqlite3-wal")
        before = [p.read_bytes() for p in watch]
        assert snapshot(settings, token)["counts"] == {
            "stored_messages": 2,
            "stored_summaries": 1,
            "claimed_updates": 1,
            "finished_updates": 1,
            "active_approvals": 1,
            "completed_receipts": 1,
            "provider_calls_reserved_today": 2,
        }
        # The runtime lock remains held and state still matches byte for byte.
        assert [p.read_bytes() for p in watch] == before

        report = snapshot(settings, token)
        for value in (json.dumps(report), format_snapshot(report)):
            for forbidden in (str(chat), "private-", "write_note", str(root), "flux_operator_v1_"):
                assert forbidden not in value
        assert "do not verify delivery" in format_snapshot(report)
    finally:
        store.close()
        lock.close()


def test_wrong_or_world_readable_input_refused_before_sqlite_access(
    configured: tuple[Settings, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, root = configured

    def inaccessible(*args: Any, **kwargs: Any) -> None:
        pytest.fail("SQLite accessed before authorization")

    monkeypatch.setattr(sqlite3, "connect", inaccessible)
    bad = root / "different-token"
    bad.write_text(f"flux_operator_v1_{secrets.token_hex(32)}\n")
    bad.chmod(0o600)
    with pytest.raises(Denied, match="operator_authentication_failed"):
        snapshot(settings, bad)
    token = root / OPERATOR_FILENAME
    token.chmod(0o644)
    with pytest.raises(Denied, match="operator_private_token_required"):
        snapshot(settings, token)


def test_symlinked_operator_credential_and_data_database_refused(
    configured: tuple[Settings, Path],
) -> None:
    settings, root = configured
    token = root / OPERATOR_FILENAME
    alternate = root / "owner-copy"
    token.rename(alternate)
    token.symlink_to(alternate)
    with pytest.raises(Denied, match="symlink_path"):
        snapshot(settings, alternate)
    token.unlink()
    alternate.rename(token)
    unrelated = root / "not-memory.db"
    unrelated.touch(mode=0o600)
    (root / "memory.sqlite3").symlink_to(unrelated)
    with pytest.raises(Denied, match="symlink_path"):
        snapshot(settings, token)


def test_non_tty_cannot_fall_back_to_echo(
    configured: tuple[Settings, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _ = configured
    import getpass
    import warnings

    def no_tty(prompt: str) -> str:
        warnings.warn("hidden input unavailable", getpass.GetPassWarning, stacklevel=2)
        pytest.fail("would read echoed token")

    monkeypatch.setattr(getpass, "getpass", no_tty)
    with pytest.raises(Denied, match="operator_token_input_required"):
        snapshot(settings)


def test_cli_prints_count_only_json_and_refuses_wrong_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "config.json"
    contents = tmp_path / "data"
    init_profile(profile, contents)
    common = ["--config", str(profile), "operator"]
    assert run(parser().parse_args([*common, "init"])) == 0
    initialized = capsys.readouterr().out
    assert "not printed" in initialized
    assert "flux_operator_v1_" not in initialized
    assert (
        run(
            parser().parse_args(
                [
                    *common,
                    "status",
                    "--token-input-file",
                    str(contents / OPERATOR_FILENAME),
                    "--json",
                ]
            )
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["counts"] is None
    assert result["telegram_owner_configured"] is False

    bad = tmp_path / "bad"
    bad.write_text(f"flux_operator_v1_{secrets.token_hex(32)}\n")
    bad.chmod(0o600)
    from flux.cli import main

    old_args = sys.argv
    old_umask = os.umask(0o077)
    try:
        sys.argv = ["flux", *common, "status", "--token-input-file", str(bad), "--json"]
        assert main() == 2
    finally:
        sys.argv = old_args
        os.umask(old_umask)
    output = capsys.readouterr()
    assert not output.out
    assert "refused" in output.err
    assert str(contents) not in output.err
    assert "flux_operator_v1_" not in output.err
