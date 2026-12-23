"""Explicit local knowledge retrieval. No model, outbound transport, or arbitrary paths."""

import os
import re
import sqlite3
import stat
from pathlib import Path
from typing import TypedDict

from flux.errors import Denied, InvalidCall
from flux.fs import no_symlinks
from flux.memory import Store
from flux.privacy import Redactor

_MAX_BYTES = 64 * 1024
_MAX_DOCUMENTS = 256
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_TERMS = re.compile(r"[^\W_]+")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_documents (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('draft', 'approved', 'retired'))
);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_search USING fts5(
    id UNINDEXED, title, body, tokenize='unicode61 remove_diacritics 2'
);
"""


class Hit(TypedDict):
    source: str
    title: str
    excerpt: str


def read_document(path: Path) -> str:
    if path.suffix.lower() not in (".txt", ".md"):
        raise InvalidCall("knowledge_utf8_text_required")
    path = no_symlinks(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
            raise InvalidCall("knowledge_regular_bounded_file_required")
        data = source.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise InvalidCall("knowledge_text_too_large")
    return data.decode("utf-8-sig")


class Knowledge:
    def __init__(self, store: Store, redact: Redactor):
        self.store = store
        self.db = store.db
        self.redact = redact
        # The tables are additive and created only when explicitly used.
        try:
            self.db.executescript(_SCHEMA)
        except sqlite3.OperationalError as exc:
            if "no such module: fts5" in str(exc).lower():
                raise Denied("knowledge_requires_sqlite_fts5") from exc
            raise

    def import_text(self, source_id: str, title: str, body: str) -> None:
        title = self.redact(title).strip()
        body = self.redact(body).strip()
        if (
            not _ID.fullmatch(source_id)
            or not title
            or len(title) > 120
            or any(not char.isprintable() for char in title)
            or not body
            or len(body.encode()) > _MAX_BYTES
            or any(not char.isprintable() and char not in "\n\r\t" for char in body)
        ):
            raise InvalidCall("invalid_knowledge_document")
        with self.db:
            # Acquire a write transaction before checking the limit to avoid concurrent races.
            self.db.execute("UPDATE knowledge_documents SET state=state WHERE 0")
            if self.db.execute("SELECT count(*) FROM knowledge_documents").fetchone()[0] >= (
                _MAX_DOCUMENTS
            ):
                raise Denied("knowledge_document_limit")
            try:
                self.db.execute(
                    "INSERT INTO knowledge_documents VALUES(?,?,?,'draft')",
                    (source_id, title, body),
                )
            except sqlite3.IntegrityError as exc:
                raise Denied("knowledge_document_exists") from exc
            self.store.audit("knowledge_draft_added")

    def list_documents(self) -> list[dict[str, str]]:
        return [
            {"source": source, "title": title, "state": state}
            for source, title, state in self.db.execute(
                "SELECT id, title, state FROM knowledge_documents ORDER BY id"
            )
        ]

    def show(self, source_id: str) -> dict[str, str]:
        row = self.db.execute(
            "SELECT title, body, state FROM knowledge_documents WHERE id=?", (source_id,)
        ).fetchone()
        if row is None:
            raise Denied("knowledge_document_not_found")
        return {
            "source": source_id,
            "title": self.redact(row[0]),
            "body": self.redact(row[1]),
            "state": row[2],
        }

    def transition(self, source_id: str, approve: bool) -> None:
        old, new = ("draft", "approved") if approve else ("approved", "retired")
        with self.db:
            changed = self.db.execute(
                "UPDATE knowledge_documents SET state=? WHERE id=? AND state=?",
                (new, source_id, old),
            ).rowcount
            if changed != 1:
                raise Denied("knowledge_transition_not_permitted")
            if approve:
                self.db.execute(
                    "INSERT INTO knowledge_search SELECT id, title, body "
                    "FROM knowledge_documents WHERE id=?",
                    (source_id,),
                )
            else:
                self.db.execute("DELETE FROM knowledge_search WHERE id=?", (source_id,))
            self.store.audit("knowledge_approved" if approve else "knowledge_retired")

    def search(self, query: str, *, body_only: bool = False) -> list[Hit]:
        query = self.redact(query).strip()
        if len(query) > 256:
            raise InvalidCall("knowledge_query_too_large")
        words = list(dict.fromkeys(_TERMS.findall(query.lower())))[:16]
        if not words:
            return []
        # Only literal terms, never user-supplied FTS syntax or SQL.
        match = " OR ".join(f'"{word}"' for word in words)
        if body_only:
            # Answering requires actual passage evidence, not a coincidental title match.
            match = f"body : ({match})"
        return [
            {
                "source": source,
                "title": self.redact(title),
                "excerpt": self.redact(" ".join(excerpt.split()))[:500],
            }
            for source, title, excerpt in self.db.execute(
                """
                SELECT doc.id, doc.title, snippet(knowledge_search, ?, '', '', '…', 24)
                FROM knowledge_search JOIN knowledge_documents AS doc
                    ON doc.id=knowledge_search.id
                WHERE knowledge_search MATCH ? AND doc.state='approved'
                ORDER BY bm25(knowledge_search, 0, 2, 1), doc.id LIMIT 5
                """,
                (2 if body_only else -1, match),
            )
        ]

    def render(self, query: str) -> str:
        hits = self.search(query)
        if not hits:
            return "No approved knowledge matched."
        return "\n\n".join(
            f"{hit['title']} [knowledge:{hit['source']}]\n{hit['excerpt']}" for hit in hits
        )
