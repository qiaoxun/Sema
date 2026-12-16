from __future__ import annotations

import json
import math
from typing import Any

import httpx
import pytest

from semantic_layer.config import Settings
from semantic_layer.retrieval.embeddings import EmbeddingClient, EmbeddingError


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "meta_db_dsn": "postgresql://sl:sl@localhost:5432/sl_meta",
        "master_key": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_embed_query_posts_openai_payload_and_auth_header() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [1, 2.5, -0.5, 0.0]}]},
        )

    client = EmbeddingClient(
        base_url="http://embed.local/v1/",
        model="BAAI/bge-m3",
        api_key="super-secret-embed-key",
        expected_dim=4,
        transport=httpx.MockTransport(handler),
    )

    vec = await client.embed_query("valid gmv")

    assert vec == [1.0, 2.5, -0.5, 0.0]
    assert all(isinstance(v, float) for v in vec)
    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == "http://embed.local/v1/embeddings"
    assert req.headers["Authorization"] == "Bearer super-secret-embed-key"
    assert json.loads(req.content) == {"model": "BAAI/bge-m3", "input": "valid gmv"}


@pytest.mark.asyncio
async def test_embed_query_omits_auth_header_when_api_key_not_configured() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})

    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        api_key=None,
        expected_dim=2,
        transport=httpx.MockTransport(handler),
    )

    vec = await client.embed_query("hello")
    assert vec == [0.1, 0.2]
    assert "authorization" not in {k.lower() for k in captured[0].headers}


@pytest.mark.asyncio
async def test_embed_query_rejects_empty_text_without_http() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})

    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(EmbeddingError):
        await client.embed_query("   ")
    assert calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]}),
        lambda: httpx.Response(200, json={"data": []}),
        lambda: httpx.Response(200, json={"data": [{"embedding": [0.1, True, 0.3, 0.4]}]}),
        lambda: httpx.Response(200, json={"data": [{"embedding": [0.1, "bad", 0.3, 0.4]}]}),
        lambda: httpx.Response(200, text="not-json"),
        lambda: httpx.Response(503, json={"error": "unavailable"}),
    ],
)
async def test_embed_query_validates_response_and_status(response_factory: Any) -> None:
    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=4,
        transport=httpx.MockTransport(lambda _req: response_factory()),
    )

    with pytest.raises(EmbeddingError):
        await client.embed_query("revenue")


@pytest.mark.asyncio
async def test_embed_query_handles_non_finite_and_timeout() -> None:
    def nan_handler(_req: httpx.Request) -> httpx.Response:
        body = json.dumps({"data": [{"embedding": [0.1, 0.2]}]})
        assert math.isfinite(0.1)
        return httpx.Response(200, content=body.replace("0.2", "NaN"))

    nan_client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        transport=httpx.MockTransport(nan_handler),
    )
    with pytest.raises(EmbeddingError):
        await nan_client.embed_query("revenue")

    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    timeout_client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(EmbeddingError) as exc_info:
        await timeout_client.embed_query("revenue")
    assert exc_info.value.reason == "timeout"


@pytest.mark.asyncio
async def test_embed_query_lru_and_ttl_cache() -> None:
    clock = FakeClock(10.0)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        text = json.loads(request.content)["input"]
        calls.append(text)
        base = float(len(calls))
        return httpx.Response(200, json={"data": [{"embedding": [base, base + 0.5]}]})

    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        cache_maxsize=2,
        cache_ttl_sec=60,
        transport=httpx.MockTransport(handler),
        clock=clock,
    )

    v_a1 = await client.embed_query("alpha")
    v_a2 = await client.embed_query("alpha")
    assert v_a1 == v_a2 == [1.0, 1.5]
    assert calls == ["alpha"]

    v_b1 = await client.embed_query("beta")
    assert v_b1 == [2.0, 2.5]
    assert calls == ["alpha", "beta"]

    # Touch alpha so beta becomes least recently used
    clock.advance(10.0)
    assert await client.embed_query("alpha") == [1.0, 1.5]
    assert calls == ["alpha", "beta"]

    # Inserting gamma evicts beta
    await client.embed_query("gamma")
    assert calls == ["alpha", "beta", "gamma"]

    # alpha is still cached; beta was evicted
    assert await client.embed_query("alpha") == [1.0, 1.5]
    assert calls == ["alpha", "beta", "gamma"]
    await client.embed_query("beta")
    assert calls == ["alpha", "beta", "gamma", "beta"]

    # Advance past TTL -> gamma expires
    clock.advance(60.0)
    await client.embed_query("gamma")
    assert calls == ["alpha", "beta", "gamma", "beta", "gamma"]


@pytest.mark.asyncio
async def test_circuit_breaker_opens_half_opens_and_closes() -> None:
    clock = FakeClock(1000.0)
    calls = 0
    mode = "fail"

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if mode == "fail":
            return httpx.Response(502, json={"error": "bad gateway"})
        return httpx.Response(200, json={"data": [{"embedding": [0.5, 0.5]}]})

    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        circuit_fail_threshold=2,
        circuit_reset_sec=30,
        transport=httpx.MockTransport(handler),
        clock=clock,
    )

    with pytest.raises(EmbeddingError) as exc1:
        await client.embed_query("q1")
    assert exc1.value.status_code == 502
    assert calls == 1

    with pytest.raises(EmbeddingError):
        await client.embed_query("q2")
    assert calls == 2

    # Breaker is now open; calls before reset_sec must not hit HTTP
    with pytest.raises(EmbeddingError) as exc_open:
        await client.embed_query("q3")
    assert exc_open.value.reason == "circuit_open"
    assert calls == 2

    # Advance to reset boundary -> half-open probe fails -> re-opens for another 30s
    clock.advance(30.0)
    with pytest.raises(EmbeddingError):
        await client.embed_query("q3")
    assert calls == 3

    clock.advance(10.0)
    with pytest.raises(EmbeddingError) as exc_reopen:
        await client.embed_query("q3")
    assert exc_reopen.value.reason == "circuit_open"
    assert calls == 3

    # Advance remaining 20s -> half-open probe succeeds -> breaker closes
    clock.advance(20.0)
    mode = "ok"
    vec = await client.embed_query("q3")
    assert vec == [0.5, 0.5]
    assert calls == 4

    # Subsequent failure starts fresh threshold count (requires 2 failures, not 1)
    mode = "fail"
    with pytest.raises(EmbeddingError):
        await client.embed_query("q4")
    assert calls == 5
    mode = "ok"
    assert await client.embed_query("q5") == [0.5, 0.5]
    assert calls == 6


@pytest.mark.asyncio
async def test_embed_documents_strict_batch_ordering_and_validation() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if body["input"] == ["doc_a", "doc_b"]:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 1, "embedding": [2.0, 2.0]},
                        {"index": 0, "embedding": [1.0, 1.0]},
                    ]
                },
            )
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [9.0, 9.0]}]})

    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        transport=httpx.MockTransport(handler),
    )

    assert await client.embed_documents([]) == []
    assert calls == 0

    # Populate query cache for "doc_a"; embed_documents must bypass query cache
    assert await client.embed_query("doc_a") == [9.0, 9.0]
    assert calls == 1

    vecs = await client.embed_documents(["doc_a", "doc_b"])
    assert vecs == [[1.0, 1.0], [2.0, 2.0]]
    assert calls == 2


@pytest.mark.asyncio
async def test_embed_documents_rejects_mismatched_count_or_indices() -> None:
    def bad_count(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}]})

    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        transport=httpx.MockTransport(bad_count),
    )
    with pytest.raises(EmbeddingError):
        await client.embed_documents(["a", "b"])

    def duplicate_index(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 0, "embedding": [1.0, 2.0]},
                    {"index": 0, "embedding": [3.0, 4.0]},
                ]
            },
        )

    client_dup = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        transport=httpx.MockTransport(duplicate_index),
    )
    with pytest.raises(EmbeddingError):
        await client_dup.embed_documents(["a", "b"])


@pytest.mark.asyncio
async def test_from_settings_and_secret_redaction() -> None:
    secret_key = "sk-very-secret-token-value"
    cfg = _settings(
        embed_base_url="http://vllm.internal:8080/v1",
        embed_model="Qwen/Qwen3-Embedding",
        embed_api_key=secret_key,
        embed_dim=64,
        embed_timeout_ms=500,
        embed_circuit_fail_threshold=3,
        embed_circuit_reset_sec=15,
        embed_cache_maxsize=128,
        embed_cache_ttl_sec=120,
    )
    assert cfg.embed_dim == 64
    assert cfg.search_w_vec == 0.6
    assert cfg.search_w_bm25 == 0.4

    def fail_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == f"Bearer {secret_key}"
        return httpx.Response(401, json={"error": f"bad key {secret_key}"})

    client = EmbeddingClient.from_settings(cfg, transport=httpx.MockTransport(fail_handler))
    assert secret_key not in repr(client)

    with pytest.raises(EmbeddingError) as exc_info:
        await client.embed_query("metrics")
    assert secret_key not in str(exc_info.value)
    assert exc_info.value.status_code == 401
