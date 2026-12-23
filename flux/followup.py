"""Offline, owner-scoped feedback and handoff markers; no message content."""

import argparse
import hashlib
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import RFC_4122, UUID, uuid4

from flux.config import Settings
from flux.errors import Denied
from flux.fs import create_private, no_symlinks, private_dir, private_file

_TTL = 30 * 24 * 60 * 60
_MAX_ROWS = 250
_REASONS = {
    "feedback": frozenset({"helpful", "incorrect", "missing-context"}),
    "handoff": frozenset({"needs-human", "sensitive", "out-of-scope"}),
}
_SCHEMA_VERSION = 1


def add_followup_parser(parent: argparse.ArgumentParser) -> None:
    subs = parent.add_subparsers(dest="followup_command", required=True)
    subs.add_parser("enable").add_argument("--confirm", action="store_true", required=True)
    for kind, reasons in _REASONS.items():
        command = subs.add_parser(kind)
        command.add_argument("--reason", required=True, help=" | ".join(sorted(reasons)))
        command.add_argument("--request-id", required=True, help="A fresh, random UUIDv4")
    listing = subs.add_parser("list")
    listing.add_argument("--state", default="open", help="open | resolved | all")
    listing.add_argument("--limit", default=20, type=int)
    subs.add_parser("summary")
    for action in ("status", "resolve", "delete"):
        command = subs.add_parser(action)
        command.add_argument("record_id")
        if action != "status":
            command.add_argument("--confirm", action="store_true", required=True)


def _request_digest(value: str) -> str:
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise Denied("random_request_uuid_required") from exc
    if parsed.version != 4 or parsed.variant != RFC_4122 or str(parsed) != value:
        raise Denied("random_request_uuid_required")
    return hashlib.sha256(parsed.bytes).hexdigest()


def _path(settings: Settings, *, enable: bool) -> Path:
    settings.validate()
    if not 1 <= settings.owner_id <= 2**63 - 1:
        raise Denied("positive_owner_required")
    root = Path(settings.data_dir)
    if not root.is_absolute():
        raise Denied("absolute_data_directory_required")
    root = no_symlinks(root)
    if not enable and not root.is_dir():
        raise Denied("followup_not_enabled")
    path = private_dir(root) / "followup.sqlite3"
    no_symlinks(path)
    if enable and not path.exists():
        try:
            create_private(path, b"")
        except FileExistsError:
            pass  # A simultaneous enable still validates permissions and the owner below.
    if not path.exists():
        raise Denied("followup_not_enabled")
    private_file(path)
    if path.stat().st_nlink != 1:
        raise Denied("followup_file_must_not_be_linked")
    return path


def _schema(db: sqlite3.Connection, owner: int, enable: bool) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 0 and enable:
        if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise Denied("unknown_followup_schema")
        db.execute(
            "CREATE TABLE owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), id INTEGER NOT NULL)"
        )
        db.execute("INSERT INTO owner VALUES (1, ?)", (owner,))
        db.execute(
            """CREATE TABLE records (
                request_digest TEXT PRIMARY KEY, id TEXT UNIQUE, kind TEXT, reason TEXT,
                state TEXT NOT NULL CHECK(state IN ('open', 'resolved', 'deleted')),
                created_at INTEGER NOT NULL, resolved_at INTEGER
            ) STRICT"""
        )
        db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
    elif version != _SCHEMA_VERSION:
        raise Denied("followup_not_enabled_or_incompatible")
    row = db.execute("SELECT id FROM owner WHERE singleton=1").fetchone()
    if row is None or row["id"] != owner:
        raise Denied("followup_owner_mismatch")


def _record(row: sqlite3.Row) -> dict[str, Any]:
    return {
        name: row[name] for name in ("id", "kind", "reason", "state", "created_at", "resolved_at")
    }


def _create(
    db: sqlite3.Connection, action: str, args: argparse.Namespace, now: int
) -> dict[str, Any]:
    if args.reason not in _REASONS[action]:
        raise Denied("invalid_followup_reason")
    digest = _request_digest(args.request_id)
    previous = db.execute("SELECT * FROM records WHERE request_digest=?", (digest,)).fetchone()
    if previous is not None:
        if previous["state"] == "deleted":
            return {"state": "deleted"}
        if previous["kind"] != action or previous["reason"] != args.reason:
            raise Denied("followup_request_reused")
        return _record(previous)
    if db.execute("SELECT COUNT(*) FROM records").fetchone()[0] >= _MAX_ROWS:
        raise Denied("followup_capacity_reached")
    record_id = uuid4().hex
    db.execute(
        "INSERT INTO records VALUES (?, ?, ?, ?, 'open', ?, NULL)",
        (digest, record_id, action, args.reason, now),
    )
    return {
        "id": record_id,
        "kind": action,
        "reason": args.reason,
        "state": "open",
        "created_at": now,
        "resolved_at": None,
    }


def _lookup(db: sqlite3.Connection, args: argparse.Namespace, now: int) -> dict[str, Any]:
    action = args.followup_command
    record_id = args.record_id
    if not re.fullmatch(r"[0-9a-f]{32}", record_id):
        raise Denied("invalid_followup_id")
    row = db.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
    if row is None:
        raise Denied("followup_not_found")
    if action == "status":
        return _record(row)
    if not args.confirm:
        raise Denied("followup_change_requires_confirm")
    if action == "delete":
        db.execute(
            "UPDATE records SET id=NULL, kind=NULL, reason=NULL, state='deleted', resolved_at=NULL WHERE id=?",
            (record_id,),
        )
        return {"state": "deleted"}
    if row["state"] == "resolved":
        return _record(row)
    db.execute("UPDATE records SET state='resolved', resolved_at=? WHERE id=?", (now, record_id))
    return {**_record(row), "state": "resolved", "resolved_at": now}


def _operate(db: sqlite3.Connection, args: argparse.Namespace, now: int) -> dict[str, Any]:
    action = args.followup_command
    if action == "enable":
        return {"enabled": True, "retention_days": _TTL // 86400, "capacity": _MAX_ROWS}
    if action in _REASONS:
        return _create(db, action, args, now)
    if action == "summary":
        counts = {kind: {"open": 0, "resolved": 0} for kind in _REASONS}
        for kind, state, count in db.execute(
            "SELECT kind, state, COUNT(*) FROM records WHERE state != 'deleted' GROUP BY kind, state"
        ):
            counts[kind][state] = count
        return {"counts": counts}
    if action == "list":
        if args.state not in ("open", "resolved", "all") or not 1 <= args.limit <= 100:
            raise Denied("invalid_followup_filter")
        rows = db.execute(
            """SELECT * FROM records WHERE state != 'deleted' AND (state=? OR ?='all')
               ORDER BY created_at DESC, id LIMIT ?""",
            (args.state, args.state, args.limit),
        )
        return {"records": [_record(row) for row in rows]}
    return _lookup(db, args, now)


def run_followup(settings: Settings, args: argparse.Namespace) -> dict[str, Any]:
    """Connect only to this private local database; never to the bot or a provider."""
    enable = args.followup_command == "enable"
    if enable and not args.confirm:
        raise Denied("followup_enable_requires_confirm")
    path = _path(settings, enable=enable)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA secure_delete=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            _schema(db, settings.owner_id, enable)
            now = int(time.time())
            db.execute("DELETE FROM records WHERE created_at <= ?", (now - _TTL,))
            return _operate(db, args, now)
