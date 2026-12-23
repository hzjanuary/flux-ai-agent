"""Optional, one-workspace client for a local RAG Engine search endpoint."""

import asyncio
import re
from typing import TypedDict
from urllib.parse import urlsplit

import httpx

from flux.config import Settings
from flux.errors import ConfigError, Denied, InvalidCall
from flux.http import bounded_json

_ID = re.compile(r"[a-f0-9]{32}")
_TOKEN = re.compile(r"[a-f0-9]{64}")
MAX_RESULTS = 5
TIMEOUT_SECONDS = 8


class RagHit(TypedDict):
    citation: str
    filename: str
    page: int | None
    excerpt: str


def validate_endpoint(origin: str, workspace: str, token: str) -> None:
    try:
        url = urlsplit(origin)
        if url.scheme not in {"http", "https"} or url.hostname not in {"127.0.0.1", "::1"}:
            raise ValueError
        host = "127.0.0.1" if url.hostname == "127.0.0.1" else "[::1]"
        # Reconstruct authority, rejecting credentials, encoding, empty port, and alternate forms.
        authority = host if url.port is None else f"{host}:{url.port}"
        if (
            url.netloc != authority
            or url.port == 0
            or origin not in (f"{url.scheme}://{authority}", f"{url.scheme}://{authority}/")
            or not _ID.fullmatch(workspace)
            or not _TOKEN.fullmatch(token)
        ):
            raise ValueError
    except ValueError:
        raise ConfigError("invalid_rag_workspace_configuration") from None


def _safe_filename(value: str) -> bool:
    return ".." not in value and bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,95}\.(txt|pdf|docx)", value)
    )


def parse_hits(payload: object, workspace: str) -> list[RagHit]:
    if not isinstance(payload, dict):
        raise ValueError
    status = payload.get("status")
    matches = payload.get("matches")
    if (
        status not in ("matched", "no_match")
        or not isinstance(matches, list)
        or len(matches) > MAX_RESULTS
        or bool(matches) != (status == "matched")
    ):
        raise ValueError
    result: list[RagHit] = []
    for row in matches:
        if not isinstance(row, dict):
            raise ValueError
        source, chunk = row.get("document"), row.get("id")
        filename, excerpt, page = row.get("filename"), row.get("excerpt"), row["page"]
        if (
            not isinstance(source, str)
            or not _ID.fullmatch(source)
            or not isinstance(chunk, str)
            or not _ID.fullmatch(chunk)
            or not isinstance(filename, str)
            or not _safe_filename(filename)
            or not isinstance(excerpt, str)
            or not 1 <= len(excerpt) <= 800
            or any(not ch.isprintable() and not ch.isspace() for ch in excerpt)
            or (page is not None and (type(page) is not int or page < 1))
        ):
            raise ValueError
        citation = f"{workspace}:{source}:{chunk}"
        if row.get("citation") != citation:
            raise ValueError
        result.append(
            {"citation": citation, "filename": filename, "page": page, "excerpt": excerpt}
        )
    return result


async def search(
    settings: Settings, query: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> list[RagHit]:
    if not settings.knowledge_rag_enabled:
        raise Denied("hybrid_knowledge_disabled")
    endpoint = settings.knowledge_rag_origin
    workspace = settings.knowledge_rag_workspace
    token = settings.knowledge_rag_token
    validate_endpoint(endpoint, workspace, token)
    redact = settings.redactor()
    query = redact(query).strip()
    if not 1 <= len(query) <= 1000:
        raise InvalidCall("invalid_hybrid_query")
    try:
        async with (
            asyncio.timeout(TIMEOUT_SECONDS),
            httpx.AsyncClient(
                base_url=endpoint,
                headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity"},
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(TIMEOUT_SECONDS, connect=2),
                transport=transport,
            ) as client,
            client.stream(
                "POST",
                f"/workspaces/{workspace}/search",
                json={"query": query, "limit": MAX_RESULTS, "rerank": True},
            ) as response,
        ):
            if response.status_code != 200:
                raise ValueError
            hits = parse_hits(await bounded_json(response), workspace)
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError):
        # Never expose upstream headers, bodies, credentials, queries, or redirected URLs.
        raise Denied("local_rag_search_unavailable") from None
    return [
        {
            "citation": hit["citation"],
            "filename": redact(hit["filename"]),
            "page": hit["page"],
            "excerpt": redact(" ".join(hit["excerpt"].split())),
        }
        for hit in hits
    ]


def render(hits: list[RagHit]) -> str:
    if not hits:
        return "No matching evidence in the configured RAG workspace."
    parts: list[str] = []
    for hit in hits:
        page = f" · page {hit['page']}" if hit["page"] is not None else ""
        parts.append(f"{hit['filename']}{page} [rag:{hit['citation']}]\n{hit['excerpt']}")
    return "\n\n".join(parts)
