"""Optional durable Telegram delivery. In-flight work never retries on uncertainty."""

import asyncio
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from flux.errors import InvalidCall
from flux.fs import no_symlinks, private_file

MAX_PENDING = 64
MAX_REPLY = 16_000
EXPIRY = 600
RETENTION = 7 * 24 * 3600
BACKOFF = (2, 8)
STATES = ("queued", "sending", "sent", "unknown", "failed", "expired")
SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_outbox_v1(
    bot INTEGER NOT NULL, chat INTEGER NOT NULL, update_id INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','sending','sent','unknown','failed','expired')),
    offset INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL, due REAL NOT NULL, touched REAL NOT NULL,
    PRIMARY KEY (bot,chat,update_id)
);
CREATE INDEX IF NOT EXISTS telegram_outbox_v1_scan
    ON telegram_outbox_v1(bot,chat,state,created,update_id);
"""


def chunk_end(text: str, start: int = 0) -> int:
    """Next exclusive offset at the existing 3,500 UTF-16-unit boundary."""
    units = 0
    for index in range(start, len(text)):
        units += 2 if ord(text[index]) > 0xFFFF else 1
        if units > 3500:
            return index
    return len(text)


@dataclass(frozen=True)
class Delivery:
    update_id: int
    start: int
    end: int
    final: bool
    text: str = field(repr=False)


def _exists(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_outbox_v1'"
        ).fetchone()
    )


def cancel_queued_chat(db: sqlite3.Connection, chat: int) -> None:
    """Called inside the same transaction as explicit chat reset."""
    if _exists(db):
        db.execute(
            "UPDATE telegram_outbox_v1 SET state='failed',touched=? WHERE chat=? AND state='queued'",
            (time.time(), chat),
        )


def disable_restored_deliveries(db: sqlite3.Connection) -> None:
    """A restored snapshot cannot prove a queued response was not sent later."""
    if not _exists(db):
        return
    with db:
        now = time.time()
        db.execute(
            "UPDATE telegram_outbox_v1 SET state='unknown',touched=? WHERE state='sending'", (now,)
        )
        db.execute(
            "UPDATE telegram_outbox_v1 SET state='failed',touched=? WHERE state='queued'", (now,)
        )
        if db.execute(
            "SELECT 1 FROM telegram_outbox_v1 WHERE state IN ('queued','sending') LIMIT 1"
        ).fetchone():
            raise InvalidCall("restore_delivery_state_unsafe")


def status(path: Path) -> dict[str, int]:
    """Local aggregate counts only, including while the single worker is active."""
    counts = dict.fromkeys((*STATES, "retry_wait"), 0)
    no_symlinks(path)
    if not path.exists():
        return counts
    private_file(path)
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        if _exists(db):
            for state, count in db.execute(
                "SELECT state,count(*) FROM telegram_outbox_v1 GROUP BY state"
            ):
                if state in counts:
                    counts[state] = count
            counts["retry_wait"] = db.execute(
                "SELECT count(*) FROM telegram_outbox_v1 WHERE state='queued' AND blocked>0"
            ).fetchone()[0]
        return counts
    finally:
        db.close()


class Outbox:
    """One identity-bound worker, protected by the runtime lock in the bot CLI."""

    def __init__(
        self,
        db: sqlite3.Connection,
        bot: int,
        owner: int,
        *,
        clock: Callable[[], float] = time.time,
    ):
        if not all(type(v) is int and 0 < v < 2**63 for v in (bot, owner)):
            raise InvalidCall("invalid_delivery_identity")
        self.db, self.bot, self.owner, self.clock = db, bot, owner, clock
        self.scope = (bot, owner)
        self.db.executescript(SCHEMA)

    def _prune(self, now: float) -> None:
        self.db.execute(
            "DELETE FROM telegram_outbox_v1 WHERE bot=? AND chat=? "
            "AND state NOT IN ('queued','sending') AND touched<?",
            (*self.scope, now - RETENTION),
        )

    def _expire(self, now: float) -> None:
        # Expire on backwards clock jumps too rather than silently extend the window.
        self.db.execute(
            "UPDATE telegram_outbox_v1 SET state='expired',touched=? "
            "WHERE bot=? AND chat=? AND state='queued' AND (created<=? OR created>?)",
            (now, *self.scope, now - EXPIRY, now + 5),
        )

    def recover(self) -> None:
        with self.db:
            now = self.clock()
            self.db.execute(
                "UPDATE telegram_outbox_v1 SET state='unknown',touched=? "
                "WHERE bot=? AND chat=? AND state='sending'",
                (now, *self.scope),
            )
            self._expire(now)
            self._prune(now)

    def _active(self) -> int:
        return int(
            self.db.execute(
                "SELECT count(*) FROM telegram_outbox_v1 WHERE bot=? AND chat=? "
                "AND state IN ('queued','sending')",
                self.scope,
            ).fetchone()[0]
        )

    def can_accept(self) -> bool:
        return self._active() < MAX_PENDING

    def finish(self, chat: int, update_id: int, reply: str) -> None:
        """Commit the existing replay receipt and its send intent together."""
        if chat != self.owner or type(update_id) is not int or not 0 < update_id < 2**63:
            raise InvalidCall("invalid_delivery_identity")
        marker = "\n[Reply shortened for delivery.]"
        if len(reply) > MAX_REPLY:
            reply = reply[: MAX_REPLY - len(marker)] + marker
        with self.db:
            now = self.clock()
            result = self.db.execute(
                "UPDATE updates SET state='done',reply=? "
                "WHERE chat=? AND update_id=? AND state='processing'",
                (reply, chat, update_id),
            )
            if result.rowcount != 1:
                raise InvalidCall("delivery_requires_claim")
            self._expire(now)
            self._prune(now)
            state = "queued" if reply and self.can_accept() else "failed"
            self.db.execute(
                "INSERT INTO telegram_outbox_v1(bot,chat,update_id,state,created,due,touched) "
                "VALUES(?,?,?,?,?,?,?)",
                (*self.scope, update_id, state, now, now, now),
            )

    def take(self, connected: bool) -> Delivery | None:
        """Defer only an observed pre-send outage; otherwise claim before sending."""
        with self.db:
            now = self.clock()
            self._expire(now)  # Starts SQLite's write transaction before selection.
            row = self.db.execute(
                "SELECT o.update_id,o.offset,o.due,o.blocked,u.reply "
                "FROM telegram_outbox_v1 o JOIN updates u ON u.chat=o.chat AND u.update_id=o.update_id "
                "WHERE o.bot=? AND o.chat=? AND o.state='queued' AND u.state='done' "
                "ORDER BY o.created,o.update_id LIMIT 1",
                self.scope,
            ).fetchone()
            if row is None:
                return None
            update_id, offset, due, blocked, reply = row
            if due > now:
                return None
            if not connected:
                state = "queued" if blocked < len(BACKOFF) else "failed"
                next_due = now + BACKOFF[blocked] if state == "queued" else now
                self.db.execute(
                    "UPDATE telegram_outbox_v1 SET state=?,blocked=blocked+1,due=?,touched=? "
                    "WHERE bot=? AND chat=? AND update_id=? AND state='queued'",
                    (state, next_due, now, *self.scope, update_id),
                )
                return None
            if not isinstance(reply, str) or not 0 <= offset < len(reply) <= MAX_REPLY:
                self.db.execute(
                    "UPDATE telegram_outbox_v1 SET state='failed',touched=? "
                    "WHERE bot=? AND chat=? AND update_id=? AND state='queued'",
                    (now, *self.scope, update_id),
                )
                return None
            end = chunk_end(reply, offset)
            self.db.execute(
                "UPDATE telegram_outbox_v1 SET state='sending',touched=? "
                "WHERE bot=? AND chat=? AND update_id=? AND state='queued'",
                (now, *self.scope, update_id),
            )
            return Delivery(update_id, offset, end, end == len(reply), reply[offset:end])

    def settle(self, job: Delivery, *, acknowledged: bool) -> None:
        with self.db:
            now = self.clock()
            state = ("sent" if job.final else "queued") if acknowledged else "unknown"
            result = self.db.execute(
                "UPDATE telegram_outbox_v1 SET state=?,offset=?,blocked=0,due=?,touched=? "
                "WHERE bot=? AND chat=? AND update_id=? AND state='sending' AND offset=?",
                (
                    state,
                    job.end if acknowledged else job.start,
                    now,
                    now,
                    *self.scope,
                    job.update_id,
                    job.start,
                ),
            )
            if result.rowcount != 1:
                raise InvalidCall("delivery_claim_lost")

    async def deliver_one(
        self, connected: bool, send: Callable[[int, str], Awaitable[None]], *, timeout: float
    ) -> bool:
        job = self.take(connected)
        if job is None:
            return False
        acknowledged = False
        try:
            async with asyncio.timeout(timeout):
                await send(job.update_id, job.text)
            acknowledged = True
        except Exception:
            # Even errors seemingly caused by the SDK may happen after delivery.
            # Never stringify an exception or retry any invoked send.
            acknowledged = False
        finally:
            self.settle(job, acknowledged=acknowledged)
        return True
