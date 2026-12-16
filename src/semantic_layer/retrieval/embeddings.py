from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any, Literal, Self

import httpx

from semantic_layer.config import Settings

CircuitState = Literal["closed", "open", "half_open"]


class EmbeddingError(RuntimeError):
    """Error raised when embedding generation or validation fails without leaking secrets."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "embedding_error",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


class EmbeddingClient:
    """Async OpenAI-compatible embedding client with TTL/LRU query cache and circuit breaker."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        expected_dim: int = 1024,
        timeout_ms: int = 250,
        circuit_fail_threshold: int = 5,
        circuit_reset_sec: int = 30,
        cache_maxsize: int = 1024,
        cache_ttl_sec: int = 300,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url:
            raise ValueError("base_url must not be empty")
        if not model.strip():
            raise ValueError("model must not be empty")
        if expected_dim < 1:
            raise ValueError("expected_dim must be positive")
        if timeout_ms < 1:
            raise ValueError("timeout_ms must be positive")
        if circuit_fail_threshold < 1:
            raise ValueError("circuit_fail_threshold must be >= 1")
        if circuit_reset_sec < 1:
            raise ValueError("circuit_reset_sec must be >= 1")
        if cache_maxsize < 1:
            raise ValueError("cache_maxsize must be >= 1")
        if cache_ttl_sec < 1:
            raise ValueError("cache_ttl_sec must be >= 1")

        self._base_url = cleaned_url
        self._model = model.strip()
        stripped_key = api_key.strip() if api_key else None
        self._api_key = stripped_key or None
        self._expected_dim = expected_dim
        self._timeout_ms = timeout_ms
        self._circuit_fail_threshold = circuit_fail_threshold
        self._circuit_reset_sec = circuit_reset_sec
        self._cache_maxsize = cache_maxsize
        self._cache_ttl_sec = cache_ttl_sec
        self._transport = transport
        self._clock: Callable[[], float] = clock or time.monotonic

        self._cache: OrderedDict[str, tuple[float, list[float]]] = OrderedDict()
        self._state: CircuitState = "closed"
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._half_open_in_flight = False

    def __repr__(self) -> str:
        return (
            f"EmbeddingClient(base_url={self._base_url!r}, model={self._model!r}, "
            f"expected_dim={self._expected_dim}, has_api_key={self._api_key is not None})"
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> Self:
        """Build an EmbeddingClient from application Settings."""
        api_key = settings.embed_api_key.get_secret_value() if settings.embed_api_key else None
        return cls(
            base_url=settings.embed_base_url,
            model=settings.embed_model,
            api_key=api_key,
            expected_dim=settings.embed_dim,
            timeout_ms=settings.embed_timeout_ms,
            circuit_fail_threshold=settings.embed_circuit_fail_threshold,
            circuit_reset_sec=settings.embed_circuit_reset_sec,
            cache_maxsize=settings.embed_cache_maxsize,
            cache_ttl_sec=settings.embed_cache_ttl_sec,
            transport=transport,
            clock=clock,
        )

    async def embed_query(self, text: str) -> list[float]:
        """Embed a single search query with LRU+TTL caching and circuit-breaker protection."""
        if not text or not text.strip():
            raise EmbeddingError("Query text must not be empty", reason="invalid_input")

        cached = self._cache_get(text)
        if cached is not None:
            return cached

        is_probe = self._acquire_circuit_slot()
        try:
            vectors = await self._request_embeddings(text)
        except EmbeddingError:
            self._record_failure(is_probe=is_probe)
            raise
        finally:
            if is_probe:
                self._half_open_in_flight = False

        vector = vectors[0]
        self._record_success()
        self._cache_put(text, vector)
        return list(vector)

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Strictly embed a batch of documents for publish-time indexing without cache or fallback."""
        if not texts:
            return []
        payload_texts = list(texts)
        if any(not item or not item.strip() for item in payload_texts):
            raise EmbeddingError("Document text must not be empty", reason="invalid_input")
        return await self._request_embeddings(payload_texts)

    def _cache_get(self, key: str) -> list[float] | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, vector = entry
        if self._clock() >= expires_at:
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        return list(vector)

    def _cache_put(self, key: str, vector: list[float]) -> None:
        expires_at = self._clock() + self._cache_ttl_sec
        self._cache[key] = (expires_at, list(vector))
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_maxsize:
            self._cache.popitem(last=False)

    def _acquire_circuit_slot(self) -> bool:
        now = self._clock()
        if self._state == "open":
            if now < self._open_until:
                raise EmbeddingError("Embedding circuit breaker is open", reason="circuit_open")
            self._state = "half_open"
            self._half_open_in_flight = True
            return True
        if self._state == "half_open":
            if self._half_open_in_flight:
                raise EmbeddingError("Embedding circuit breaker is half-open", reason="circuit_open")
            self._half_open_in_flight = True
            return True
        return False

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._state = "closed"
        self._open_until = 0.0

    def _record_failure(self, *, is_probe: bool) -> None:
        if is_probe or self._state == "half_open":
            self._state = "open"
            self._open_until = self._clock() + self._circuit_reset_sec
            self._consecutive_failures = self._circuit_fail_threshold
            return
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._circuit_fail_threshold:
            self._state = "open"
            self._open_until = self._clock() + self._circuit_reset_sec

    async def _request_embeddings(self, input_payload: str | list[str]) -> list[list[float]]:
        expected_count = 1 if isinstance(input_payload, str) else len(input_payload)
        url = f"{self._base_url}/embeddings"
        headers: dict[str, str] = {}
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"

        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout_ms / 1000.0,
            ) as client:
                response = await client.post(
                    url,
                    json={"model": self._model, "input": input_payload},
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise EmbeddingError("Embedding request timed out", reason="timeout") from exc
        except httpx.HTTPError as exc:
            raise EmbeddingError("Embedding HTTP request failed", reason="transport_error") from exc

        if response.status_code >= 400:
            raise EmbeddingError(
                f"Embedding service returned HTTP {response.status_code}",
                reason="http_error",
                status_code=response.status_code,
            )

        try:
            body: Any = response.json()
        except (ValueError, TypeError) as exc:
            raise EmbeddingError("Embedding service returned invalid JSON", reason="invalid_response") from exc

        return self._parse_vectors(body, expected_count=expected_count)

    def _parse_vectors(self, body: Any, *, expected_count: int) -> list[list[float]]:
        if not isinstance(body, dict):
            raise EmbeddingError("Embedding response must be a JSON object", reason="invalid_response")
        data = body.get("data")
        if not isinstance(data, list) or len(data) != expected_count:
            raise EmbeddingError(
                f"Embedding response data count mismatch (expected {expected_count})",
                reason="invalid_response",
            )

        has_indices = any(isinstance(item, dict) and "index" in item for item in data)
        ordered: list[list[float] | None] = [None] * expected_count

        for pos, item in enumerate(data):
            if not isinstance(item, dict):
                raise EmbeddingError("Embedding item must be an object", reason="invalid_response")
            if has_indices:
                idx = item.get("index")
                if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < expected_count):
                    raise EmbeddingError("Embedding item has invalid index", reason="invalid_response")
                if ordered[idx] is not None:
                    raise EmbeddingError("Embedding response contains duplicate index", reason="invalid_response")
                target_idx = idx
            else:
                target_idx = pos

            raw_vec = item.get("embedding")
            ordered[target_idx] = self._validate_vector(raw_vec)

        return [vec for vec in ordered if vec is not None]

    def _validate_vector(self, raw_vec: Any) -> list[float]:
        if not isinstance(raw_vec, list) or len(raw_vec) != self._expected_dim:
            actual_len = len(raw_vec) if isinstance(raw_vec, list) else "invalid"
            raise EmbeddingError(
                f"Embedding dimension mismatch: expected {self._expected_dim}, got {actual_len}",
                reason="dimension_mismatch",
            )
        result: list[float] = []
        for value in raw_vec:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise EmbeddingError("Embedding vector contains non-numeric value", reason="invalid_response")
            fval = float(value)
            if not math.isfinite(fval):
                raise EmbeddingError("Embedding vector contains non-finite value", reason="invalid_response")
            result.append(fval)
        return result
