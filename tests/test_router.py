"""The ambiguity router: the model is called only on ambiguous nodes (I5).

The OpenAI-compatible client is exercised against an httpx mock transport:
no network, the wire shape is still the real one.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from kyrx.economy.tokens import TokenUsage, count_tokens
from kyrx.errors import NotImplementedPhaseError
from kyrx.route.router import (
    SYSTEM_PROMPT,
    AmbiguityRouter,
    OpenAICompatibleClient,
    RouterStats,
)
from kyrx.store.blobstore import BlobStore
from kyrx.types import Node

INPUT_A = "blake3:" + "0" * 64
INPUT_B = "blake3:" + "1" * 64


def _node(kind: str = "ambiguous") -> Node:
    return Node(
        id="plan-x/the-step",
        dag_id="plan-x",
        kind=kind,
        deps=(),
        inputs=(),
        outputs=("the-step",),
        ambiguity_score=0.9 if kind == "ambiguous" else 0.0,
        ambiguity_reason="the reducer cannot decide" if kind == "ambiguous" else "",
        budget_tokens=100,
    )


class _MeasuredClient:
    """A client with the measured-usage interface, answering deterministically."""

    async def complete(self, *, system: str, prompt: str) -> str:  # noqa: ARG002
        return "the resolved result"

    async def complete_with_usage(
        self, *, system: str, prompt: str  # noqa: ARG002
    ) -> tuple[str, TokenUsage]:
        return "the resolved result", TokenUsage(
            prompt_tokens=11, completion_tokens=7, source="api-usage"
        )

    def last_latency_ms(self) -> float:
        return 12.0


class _PlainClient:
    """A client with the bare interface only: the usage is then estimated."""

    async def complete(self, *, system: str, prompt: str) -> str:  # noqa: ARG002
        return "the resolved result"


async def test_resolve_stores_the_hint_as_a_handle(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    router = AmbiguityRouter(_MeasuredClient(), store)

    handle = await router.resolve(_node(), inputs=())

    assert handle.startswith("blake3:")
    assert store.get(handle) == b"the resolved result"
    stats = router.stats()
    assert (stats.calls, stats.nodes_resolved) == (1, 1)
    assert (stats.prompt_tokens, stats.completion_tokens) == (11, 7)
    assert stats.latency_ms == 12.0
    assert stats.usage_source == "api-usage"


async def test_a_deterministic_node_never_reaches_the_router(tmp_path: Path) -> None:
    router = AmbiguityRouter(_MeasuredClient(), BlobStore(tmp_path))

    with pytest.raises(NotImplementedPhaseError, match="I5"):
        await router.resolve(_node(kind="deterministic"), inputs=())


async def test_a_node_call_budget_is_enforced(tmp_path: Path) -> None:
    router = AmbiguityRouter(_MeasuredClient(), BlobStore(tmp_path), max_calls_per_node=1)

    await router.resolve(_node(), inputs=())
    with pytest.raises(NotImplementedPhaseError, match="budget"):
        await router.resolve(_node(), inputs=())


async def test_a_bare_client_is_measured_by_estimate(tmp_path: Path) -> None:
    router = AmbiguityRouter(_PlainClient(), BlobStore(tmp_path))
    inputs = (INPUT_A, INPUT_B)

    await router.resolve(_node(), inputs=inputs)

    stats = router.stats()
    assert stats.usage_source == "estimate"
    expected_prompt = count_tokens(SYSTEM_PROMPT) + count_tokens(
        AmbiguityRouter._prompt(_node(), inputs)
    )
    assert stats.prompt_tokens == expected_prompt
    assert stats.completion_tokens == count_tokens("the resolved result")


def test_the_prompt_names_the_node_its_reason_and_its_inputs() -> None:
    prompt = AmbiguityRouter._prompt(_node(), (INPUT_A, INPUT_B))

    assert "plan-x/the-step" in prompt
    assert "the reducer cannot decide" in prompt
    assert INPUT_A in prompt
    assert INPUT_B in prompt


def test_the_prompt_mentions_when_there_is_no_input() -> None:
    assert "no input" in AmbiguityRouter._prompt(_node(), ())


def test_stats_to_dict_uses_the_wire_names() -> None:
    stats = RouterStats(calls=2, nodes_resolved=1, prompt_tokens=11, completion_tokens=7)
    payload = stats.to_dict()

    assert payload["nodesResolved"] == 1
    assert payload["totalTokens"] == 18
    assert payload["usageSource"] == "unavailable"


def _client(status: int = 200, body: dict[str, object] | None = None) -> OpenAICompatibleClient:
    def handler(_request: httpx.Request) -> httpx.Response:
        if status == 200:
            return httpx.Response(200, json=body or {})
        return httpx.Response(status)

    return OpenAICompatibleClient(
        base_url="http://llm.test/v1/",
        model="m",
        api_key="secret",
        transport=httpx.MockTransport(handler),
    )


async def test_the_openai_client_reads_the_real_usage() -> None:
    client = _client(
        body={
            "choices": [{"message": {"content": "the hint"}}],
            "usage": {"prompt_tokens": 21, "completion_tokens": 9},
        }
    )

    text, usage = await client.complete_with_usage(system="s", prompt="p")

    assert text == "the hint"
    assert (usage.prompt_tokens, usage.completion_tokens, usage.source) == (21, 9, "api-usage")
    assert client.last_latency_ms() > 0.0


async def test_the_openai_client_sends_the_bearer_header() -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})

    client = OpenAICompatibleClient(
        base_url="http://llm.test",
        model="m",
        api_key="secret",
        transport=httpx.MockTransport(handler),
    )
    await client.complete(system="s", prompt="p")

    assert seen[0]["Authorization"] == "Bearer secret"


async def test_the_openai_client_targets_the_chat_completions_path() -> None:
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})

    client = OpenAICompatibleClient(
        base_url="http://llm.test/v1/", model="m", transport=httpx.MockTransport(handler)
    )
    await client.complete(system="s", prompt="p")

    assert urls == ['http://llm.test/v1/chat/completions']


async def test_a_response_without_a_choice_is_rejected() -> None:
    with pytest.raises(NotImplementedPhaseError, match="no choice"):
        await _client(body={"choices": []}).complete(system="s", prompt="p")
    with pytest.raises(NotImplementedPhaseError, match="no choice"):
        await _client(body={"nope": True}).complete(system="s", prompt="p")


async def test_a_response_without_content_is_rejected() -> None:
    client = _client(body={"choices": [{"message": {}}]})

    with pytest.raises(NotImplementedPhaseError, match="no content"):
        await client.complete(system="s", prompt="p")


async def test_an_unusable_usage_block_is_marked_unavailable() -> None:
    client = _client(
        body={
            "choices": [{"message": {"content": "x"}}],
            "usage": {"prompt_tokens": "not-a-number"},
        }
    )

    _, usage = await client.complete_with_usage(system="s", prompt="p")

    assert usage.source == "unavailable"


async def test_a_server_error_propagates() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await _client(status=500).complete(system="s", prompt="p")
