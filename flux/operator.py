"""Local operator authentication and an aggregate, read-only SQLite snapshot."""

import getpass
import os
import re
import secrets
import sqlite3
import stat
import time
import warnings
from contextlib import closing
from pathlib import Path
from typing import TypedDict

from flux.config import Settings
from flux.errors import Denied
from flux.fs import create_private, no_symlinks, private_dir, private_file

OPERATOR_FILENAME = ".operator-token"
_OPERATOR_PREFIX = "flux_operator_v1_"
_TOKEN = re.compile(re.escape(_OPERATOR_PREFIX.encode("ascii")) + rb"[0-9a-f]{64}\n")
_TOKEN_BYTES = len(_OPERATOR_PREFIX) + 65
_QUERY_SECONDS = 2.0


class ActivityCounts(TypedDict):
    stored_messages: int
    stored_summaries: int
    claimed_updates: int
    finished_updates: int
    active_approvals: int
    completed_receipts: int
    provider_calls_reserved_today: int


class Snapshot(TypedDict):
    telegram_owner_configured: bool
    provider_enabled: bool
    summary_enabled: bool
    web_enabled: bool
    daily_call_limit: int
    utc_day: str
    memory_initialized: bool
    counts: ActivityCounts | None


def _data_root(settings: Settings) -> Path:
    if not settings.data_dir or not Path(settings.data_dir).is_absolute():
        raise Denied("operator_data_directory_required")
    return no_symlinks(Path(settings.data_dir))


def init_operator(settings: Settings) -> None:
    root = private_dir(_data_root(settings))
    create_private(
        root / OPERATOR_FILENAME,
        (_OPERATOR_PREFIX + secrets.token_hex(32) + "\n").encode("ascii"),
    )


def _local_private_directory(root: Path) -> None:
    info = root.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Denied("operator_private_directory_required")


def _read_token_file(path: Path) -> bytes:
    path = no_symlinks(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size != _TOKEN_BYTES
        ):
            raise Denied("operator_private_token_required")
        value = stream.read(_TOKEN_BYTES + 1)
    if not _TOKEN.fullmatch(value):
        raise Denied("operator_private_token_required")
    return value


def _authenticate(root: Path, token_input_file: Path | None) -> None:
    _local_private_directory(root)
    expected = _read_token_file(root / OPERATOR_FILENAME)
    if token_input_file is not None:
        actual = _read_token_file(token_input_file)
    else:
        # An unavailable terminal must not fall back to reading with echo.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                actual = (getpass.getpass("Operator token: ") + "\n").encode("ascii")
            except (EOFError, UnicodeError, getpass.GetPassWarning) as exc:
                raise Denied("operator_token_input_required") from exc
    if not secrets.compare_digest(expected, actual):
        raise Denied("operator_authentication_failed")


def _scalar(db: sqlite3.Connection, sql: str, values: tuple[str | float, ...] = ()) -> int:
    row = db.execute(sql, values).fetchone()
    value = None if row is None else row[0]
    if type(value) is not int or value < 0:
        raise Denied("operator_unexpected_count")
    return value


def _counts(path: Path, utc_day: str, now: float) -> ActivityCounts | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    private_file(path)
    # URI options are fixed, and the path was checked to be private and nonsymlinked.
    # Do not use Store: its constructor creates or migrates SQLite state.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as db:
        deadline = time.monotonic() + _QUERY_SECONDS
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if _scalar(db, "PRAGMA user_version") != 1:
            raise Denied("operator_unsupported_store_version")
        return {
            "stored_messages": _scalar(db, "SELECT count(*) FROM messages"),
            "stored_summaries": _scalar(db, "SELECT count(*) FROM summaries"),
            "claimed_updates": _scalar(db, "SELECT count(*) FROM updates WHERE state='processing'"),
            "finished_updates": _scalar(db, "SELECT count(*) FROM updates WHERE state='done'"),
            "active_approvals": _scalar(
                db,
                "SELECT count(*) FROM approvals WHERE state='pending' AND created>?",
                (now - 600,),
            ),
            "completed_receipts": _scalar(db, "SELECT count(*) FROM receipts WHERE state='done'"),
            "provider_calls_reserved_today": _scalar(
                db, "SELECT coalesce(sum(calls),0) FROM usage WHERE day=?", (utc_day,)
            ),
        }


def snapshot(settings: Settings, token_input_file: Path | None = None) -> Snapshot:
    root = _data_root(settings)
    _authenticate(root, token_input_file)
    return _snapshot(settings, root)


def authorize_local_operator(settings: Settings, token_input_file: Path | None) -> None:
    """Require the local credential before starting an optional local adapter."""
    _authenticate(_data_root(settings), token_input_file)


class OperatorAuthenticationError(Denied):
    """An adapter supplied no valid local operator credential."""


def browser_snapshot(settings: Settings, credential: bytes) -> Snapshot:
    """Authenticate an adapter-supplied credential without exposing its value."""
    root = _data_root(settings)
    try:
        _local_private_directory(root)
        expected = _read_token_file(root / OPERATOR_FILENAME)
    except (Denied, OSError) as exc:
        raise OperatorAuthenticationError("operator_authentication_failed") from exc
    if not _TOKEN.fullmatch(credential) or not secrets.compare_digest(expected, credential):
        raise OperatorAuthenticationError("operator_authentication_failed")
    return _snapshot(settings, root)


def _snapshot(settings: Settings, root: Path) -> Snapshot:
    now = time.time()
    utc_day = time.strftime("%Y-%m-%d", time.gmtime(now))
    counts = _counts(root / "memory.sqlite3", utc_day, now)
    return {
        "telegram_owner_configured": settings.owner_id > 0,
        "provider_enabled": settings.provider_enabled,
        "summary_enabled": settings.summary_enabled,
        "web_enabled": settings.web_enabled,
        "daily_call_limit": settings.daily_calls,
        "utc_day": utc_day,
        "memory_initialized": counts is not None,
        "counts": counts,
    }


def format_snapshot(report: Snapshot) -> str:
    config_items = (
        ("Telegram owner configured", report["telegram_owner_configured"]),
        ("Provider enabled", report["provider_enabled"]),
        ("Summaries enabled", report["summary_enabled"]),
        ("Web search enabled", report["web_enabled"]),
    )
    lines = ["FluxClaw / Local operator", "Read-only snapshot; no external calls."]
    lines.extend(f"{name}: {'yes' if enabled else 'no'}" for name, enabled in config_items)
    lines.append(f"Configured daily provider call limit: {report['daily_call_limit']}")
    counts = report["counts"]
    if counts is None:
        lines.append("SQLite memory: not initialized; activity counts unavailable.")
    else:
        lines.extend(
            (
                f"Stored messages: {counts['stored_messages']}",
                f"Stored summaries: {counts['stored_summaries']}",
                f"Updates processing: {counts['claimed_updates']}",
                f"Updates marked done: {counts['finished_updates']}",
                f"Unexpired pending approvals: {counts['active_approvals']}",
                f"Completed tool receipts: {counts['completed_receipts']}",
                f"Provider calls reserved ({report['utc_day']} UTC): "
                f"{counts['provider_calls_reserved_today']}",
            )
        )
    lines.append("Counts do not verify delivery, live service readiness, or billed cost.")
    return "\n".join(lines)
