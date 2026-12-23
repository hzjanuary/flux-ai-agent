import json
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from flux import cli, followup
from flux.config import Settings, init_profile
from flux.errors import Denied


def opts(*args):
    return cli.parser().parse_args(["followup", *args])


def run(settings, *words):
    return followup.run_followup(settings, opts(*words))


@pytest.fixture
def profile(tmp_path):
    return Settings(owner_id=42, data_dir=str(tmp_path / "data"))


def test_explicit_enable_and_owner_binding(profile):
    with pytest.raises(Denied, match="not_enabled"):
        run(profile, "summary")
    assert not Path(profile.data_dir).exists()
    with pytest.raises(Denied, match="positive_owner"):
        run(replace(profile, owner_id=0), "enable", "--confirm")
    assert run(profile, "enable", "--confirm") == {
        "enabled": True,
        "retention_days": 30,
        "capacity": 250,
    }
    root = Path(profile.data_dir)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "followup.sqlite3").stat().st_mode) == 0o600
    for action in (("summary",), ("enable", "--confirm")):
        with pytest.raises(Denied, match="owner_mismatch"):
            run(replace(profile, owner_id=43), *action)
    assert not (root / "memory.sqlite3").exists()


def test_feedback_and_handoff_lifecycle_and_replay(profile):
    run(profile, "enable", "--confirm")
    request = str(uuid4())
    feedback = ("feedback", "--reason", "incorrect", "--request-id", request)
    record = run(profile, *feedback)
    assert record["state"] == "open"
    assert run(profile, *feedback) == record
    with pytest.raises(Denied, match="request_reused"):
        run(profile, "handoff", "--reason", "needs-human", "--request-id", request)
    handoff = run(profile, "handoff", "--reason", "needs-human", "--request-id", str(uuid4()))
    assert handoff["kind"] == "handoff"
    assert set(run(profile, "summary")["counts"]) == {"feedback", "handoff"}
    assert run(profile, "summary")["counts"]["handoff"] == {"open": 1, "resolved": 0}
    with pytest.raises(SystemExit):
        opts("resolve", record["id"])
    resolved = run(profile, "resolve", record["id"], "--confirm")
    assert run(profile, "resolve", record["id"], "--confirm") == resolved
    assert resolved["state"] == "resolved"
    assert run(profile, *feedback) == resolved
    assert run(profile, "list") == {"records": [handoff]}
    assert run(profile, "list", "--state", "resolved") == {"records": [resolved]}
    assert run(profile, "status", record["id"]) == resolved
    with pytest.raises(SystemExit):
        opts("delete", record["id"])
    assert run(profile, "delete", record["id"], "--confirm") == {"state": "deleted"}
    assert run(profile, *feedback) == {"state": "deleted"}
    with pytest.raises(Denied, match="not_found"):
        run(profile, "status", record["id"])
    assert run(profile, "summary")["counts"]["feedback"] == {"open": 0, "resolved": 0}
    with sqlite3.connect(Path(profile.data_dir) / "followup.sqlite3") as db:
        tombstone = db.execute(
            "SELECT request_digest, id, kind, reason FROM records WHERE state='deleted'"
        ).fetchone()
    assert len(tombstone[0]) == 64 and request not in tombstone[0]
    assert tombstone[1:] == (None, None, None)


def test_retention_capacity_and_input_redaction(profile, monkeypatch):
    clock = SimpleNamespace(time=lambda: 2_000_000_000)
    monkeypatch.setattr(followup, "time", clock)
    monkeypatch.setattr(followup, "_MAX_ROWS", 1)
    run(profile, "enable", "--confirm")
    with pytest.raises(Denied, match="invalid_followup_reason"):
        run(profile, "feedback", "--reason", "customer message", "--request-id", str(uuid4()))
    with pytest.raises(Denied, match="random_request_uuid_required"):
        run(profile, "feedback", "--reason", "helpful", "--request-id", "someone@example.org")
    request_id = str(uuid4())
    old = run(profile, "feedback", "--reason", "helpful", "--request-id", request_id)
    with pytest.raises(Denied, match="capacity_reached"):
        run(profile, "handoff", "--reason", "needs-human", "--request-id", str(uuid4()))
    assert run(profile, "delete", old["id"], "--confirm") == {"state": "deleted"}
    with pytest.raises(Denied, match="capacity_reached"):
        run(profile, "handoff", "--reason", "needs-human", "--request-id", str(uuid4()))
    clock.time = lambda: 2_000_000_000 + 30 * 86400
    assert run(profile, "summary")["counts"]["feedback"] == {"open": 0, "resolved": 0}
    fresh = run(profile, "feedback", "--reason", "helpful", "--request-id", request_id)
    assert fresh["state"] == "open" and fresh["id"] != old["id"]
    with pytest.raises(Denied, match="invalid_followup_filter"):
        run(profile, "list", "--limit", "101")


def test_refuses_exposed_permissions_and_symlinks(profile, tmp_path):
    run(profile, "enable", "--confirm")
    path = Path(profile.data_dir) / "followup.sqlite3"
    path.chmod(0o644)
    with pytest.raises(Denied, match="private_file_permissions"):
        run(profile, "summary")
    path.chmod(0o600)
    other = tmp_path / "link.db"
    path.rename(other)
    path.symlink_to(other)
    with pytest.raises(Denied, match="symlink_path"):
        run(profile, "summary")


def test_parallel_retries_create_one_handoff(profile):
    run(profile, "enable", "--confirm")
    request_id = str(uuid4())

    def submit(_):
        return run(profile, "handoff", "--reason", "needs-human", "--request-id", request_id)

    with ThreadPoolExecutor(max_workers=6) as pool:
        published = list(pool.map(submit, range(6)))
    assert all(record == published[0] for record in published)
    assert run(profile, "list") == {"records": [published[0]]}


def test_real_cli_does_not_open_bot_provider_or_memory(profile, tmp_path, capsys, monkeypatch):
    path = tmp_path / "profile" / "config.json"
    init_profile(path, Path(profile.data_dir))
    raw = json.loads(path.read_text())
    raw["owner_id"] = profile.owner_id
    path.write_text(json.dumps(raw))

    def no_external(*args, **kwargs):
        pytest.fail("The offline follow-up path reached an unrelated runtime")

    for name in ("open_store", "OpenRouter", "start"):
        monkeypatch.setattr(cli, name, no_external)
    args = cli.parser().parse_args(["--config", str(path), "followup", "enable", "--confirm"])
    assert cli.run(args) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    good = subprocess.run(
        [
            sys.executable,
            "-m",
            "flux",
            "--config",
            str(path),
            "followup",
            "handoff",
            "--reason",
            "needs-human",
            "--request-id",
            str(uuid4()),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert json.loads(good.stdout)["state"] == "open"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "flux",
            "--config",
            str(path),
            "followup",
            "feedback",
            "--reason",
            "private unaccepted payload",
            "--request-id",
            str(uuid4()),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 2
    assert "private unaccepted payload" not in proc.stdout + proc.stderr
