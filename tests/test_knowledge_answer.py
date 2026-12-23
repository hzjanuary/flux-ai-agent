import json
from dataclasses import replace

import httpx
import pytest

from flux.cli import parser
from flux.errors import BudgetExceeded, Denied, ProviderError
from flux.knowledge import Knowledge
from flux.knowledge_answer import answer
from flux.provider import OpenRouter


@pytest.fixture
def config(settings):
    return replace(
        settings,
        knowledge_answer_enabled=True,
        provider_enabled=True,
        provider_key="private-fixture",
        model="operator/demo",
        fallback_enabled=True,
        fallback_models=("operator/unapproved-fallback",),
        daily_calls=1,
    )


@pytest.fixture
def evidence(store, config):
    docs = Knowledge(store, config.redactor())
    docs.import_text(
        "orchard", "Orchard report", "Orchard trees need two buckets of water per week."
    )
    docs.transition("orchard", approve=True)
    docs.import_text("draft", "Draft", "Orchard draft-only marker must stay private.")
    docs.import_text("retired", "Retired", "Orchard retired-only marker must stay private.")
    docs.transition("retired", approve=True)
    docs.transition("retired", approve=False)
    return docs


def fixture_provider(handler):
    return lambda config: OpenRouter(config, transport=httpx.MockTransport(handler))


async def test_double_consent_and_no_match_do_not_create_provider(store, config, evidence):
    def refuse(_):
        pytest.fail("provider must not be created")

    for enabled, allowed in [(True, False), (False, True), (False, False)]:
        with pytest.raises(Denied, match="knowledge_answer_requires_explicit_opt_in"):
            await answer(
                replace(config, knowledge_answer_enabled=enabled),
                store,
                "orchard",
                allow_remote=allowed,
                provider=refuse,
            )
    assert (
        await answer(
            store=store, settings=config, question="astronomy", allow_remote=True, provider=refuse
        )
        == []
    )
    assert (
        await answer(config, store, "report", allow_remote=True, provider=refuse) == []
    )  # Only the title matches.
    assert store.db.execute("SELECT count(*) FROM usage").fetchone()[0] == 0


async def test_answer_uses_only_approved_excerpts_and_checks_billing_budget(
    store, config, evidence
):
    seen = []

    def handle(req):
        data = json.loads(req.content)
        assert data["model"] == "operator/demo"
        assert data["provider"] == {"allow_fallbacks": False}
        assert "tools" not in data
        assert [message["role"] for message in data["messages"]] == ["system", "user"]
        prompt = json.loads(data["messages"][1]["content"])
        assert prompt["question"] == "orchard"
        assert [row["source"] for row in prompt["approved_excerpts"]] == ["orchard"]
        assert "draft-only" not in str(prompt) and "retired-only" not in str(prompt)
        seen.append(data)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "evidence": [
                                        {
                                            "source": "orchard",
                                            "quote": "two buckets of water per week",
                                        }
                                    ]
                                }
                            )
                        },
                    }
                ]
            },
        )

    store.append(0, "user", "Private conversation marker")
    call = fixture_provider(handle)
    sections = await answer(config, store, "orchard", allow_remote=True, provider=call)
    assert sections == [
        {
            "source": "orchard",
            "title": "Orchard report",
            "excerpt": "two buckets of water per week",
        }
    ]
    assert "Private conversation marker" not in str(seen)
    assert len(store.history(0)) == 1
    with pytest.raises(BudgetExceeded):
        await answer(config, store, "orchard", allow_remote=True, provider=call)
    assert len(seen) == 1


@pytest.mark.parametrize(
    "output",
    [
        '{"evidence":[{"source":"orchard","quote":"seventy buckets"}]}',
        '{"evidence":[{"source":"draft","quote":"two buckets"}]}',
        '{"evidence":[{"source":"retired","quote":"two buckets"}]}',
        '{"evidence":[],"evidence":[]}',
        '{"action":"TOOL_CALL","tool_name":"read_file","tool_args":{}}',
    ],
)
async def test_invalid_grounding_and_tool_outputs_fail_closed(store, config, evidence, output):
    seen = []

    def handle(req):
        seen.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": output}}]})

    with pytest.raises(ProviderError, match="invalid_grounded_evidence"):
        await answer(config, store, "orchard", allow_remote=True, provider=fixture_provider(handle))
    assert len(seen) == 1


async def test_retryable_failure_never_uses_model_fallback(store, config, evidence):
    seen = []

    def ref(req):
        seen.append(req)
        return httpx.Response(503)

    with pytest.raises(ProviderError):
        await answer(config, store, "orchard", allow_remote=True, provider=fixture_provider(ref))
    assert len(seen) == 1


def test_cli_requires_flag():
    with pytest.raises(SystemExit) as error:
        parser().parse_args(["knowledge", "ask", "orchard"])
    assert error.value.code == 2
    assert parser().parse_args(["knowledge", "ask", "--allow-remote", "orchard"]).allow_remote
