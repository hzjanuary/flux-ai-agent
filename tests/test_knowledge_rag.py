import json
from dataclasses import replace

import httpx
import pytest

from flux.errors import ConfigError, Denied
from flux.knowledge_rag import render, search
from flux.telegram import Dispatcher, Update
from flux.tools import Registry

WORKSPACE = "a" * 32
DOCUMENT = "b" * 32
CHUNK = "c" * 32
REPORT = {
    "status": "matched",
    "matches": [
        {
            "citation": f"{WORKSPACE}:{DOCUMENT}:{CHUNK}",
            "document": DOCUMENT,
            "id": CHUNK,
            "filename": "orchard.pdf",
            "page": 3,
            "excerpt": "Two buckets of water each week.",
        }
    ],
}


@pytest.fixture
def config(settings):
    return replace(
        settings,
        knowledge_rag_enabled=True,
        knowledge_rag_origin="http://127.0.0.1:8000",
        knowledge_rag_workspace=WORKSPACE,
        knowledge_rag_token="d" * 64,
    )


async def test_exact_public_search_contract(config, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:81")

    def handler(req):
        assert req.url == f"http://127.0.0.1:8000/workspaces/{WORKSPACE}/search"
        assert req.method == "POST"
        assert req.headers["Authorization"] == f"Bearer {config.knowledge_rag_token}"
        assert req.headers["Accept-Encoding"] == "identity"
        assert json.loads(req.content) == {"query": "orchard", "limit": 5, "rerank": True}
        return httpx.Response(200, json=REPORT)

    hits = await search(config, " orchard ", transport=httpx.MockTransport(handler))
    assert hits[0]["page"] == 3
    assert "orchard.pdf · page 3" in render(hits)
    assert REPORT["matches"][0]["citation"] in render(hits)
    assert config.knowledge_rag_token not in repr(config)
    assert config.knowledge_rag_token not in config.redactor()(config.knowledge_rag_token)


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:8000",
        "http://127.0.0.1.example.org/",
        "http://127.0.0.1@192.0.2.10/",
        "http://127.0.0.1:8000/api",
        "http://127.0.0.1:8000/?",
        "http://127.0.0.1:8000/#",
        "http://127.0.0.1:0",
        "http://[::1]:99999/",
        "https://192.0.2.20",
    ],
)
async def test_origin_denial_before_transport(config, origin):
    def refuse(req):
        pytest.fail("Invalid destination invoked transport")

    with pytest.raises(ConfigError, match="invalid_rag_workspace_configuration"):
        await search(
            replace(config, knowledge_rag_origin=origin),
            "test",
            transport=httpx.MockTransport(refuse),
        )


async def test_disabled_and_bad_responses_do_not_expose_context(config):
    def refuse(req):
        pytest.fail("Disabled RAG invoked transport")

    with pytest.raises(Denied, match="hybrid_knowledge_disabled"):
        await search(
            replace(config, knowledge_rag_enabled=False), "x", transport=httpx.MockTransport(refuse)
        )
    wrong_citation = {**REPORT["matches"][0], "citation": "untrusted"}
    for status, options in (
        (302, {"headers": {"Location": "https://example.com/"}}),
        (401, {"text": config.knowledge_rag_token}),
        (200, {"headers": {"Content-Encoding": "gzip"}, "stream": httpx.ByteStream(b"not gzip")}),
        (200, {"headers": {"Content-Length": "1000001"}, "content": b""}),
        (200, {"json": {"status": "matched", "matches": [wrong_citation]}}),
    ):
        seen = []

        def handle(req, seen=seen, status=status, options=options):
            seen.append(str(req.url))
            return httpx.Response(status, request=req, **options)

        with pytest.raises(Denied, match=r"^local_rag_search_unavailable$"):
            await search(config, "private search", transport=httpx.MockTransport(handle))
        assert len(seen) == 1  # No redirect to another host and no retries.


async def test_only_explicit_owner_hybrid_command(config, store, monkeypatch):
    seen = []

    class NeverGenerate:
        async def turn(self, *args):
            raise AssertionError("Hybrid search never calls the agent")

    async def fixture_search(settings, query):
        seen.append(query)
        return await search(
            settings,
            query,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=REPORT)),
        )

    monkeypatch.setattr("flux.telegram.hybrid_search", fixture_search)
    enabled = replace(config, owner_id=30, knowledge_telegram_enabled=True)
    dispatcher = Dispatcher(enabled, store, NeverGenerate(), Registry(enabled, store))
    assert await dispatcher.handle(Update(31, 30, 1, "/knowledge --hybrid orchard")) is None
    assert (
        await dispatcher.handle(Update(30, 30, 2, "/knowledge --hybrid orchard", private=False))
        is None
    )
    assert "No approved knowledge" in (
        await dispatcher.handle(Update(30, 30, 3, "/knowledge orchard"))
    )
    assert not seen
    assert "orchard.pdf" in (
        await dispatcher.handle(Update(30, 30, 4, "/knowledge --hybrid orchard"))
    )
    assert seen == ["orchard"]
    assert store.history(30) == []
