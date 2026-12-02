"""Embedding-backed semantic similarity for requirement deduplication.

Two providers are supported:

- ``local`` (default once configured): runs a Chinese BGE model in-process via
  fastembed/ONNX. No API key, no data leaves the machine, works offline after
  the one-time model download.
- ``api``: any OpenAI-compatible ``/v1/embeddings`` endpoint.

The collector must stay functional when embedding is not configured or when a
remote endpoint is unavailable.  Failures return ``None`` so callers fall back
to keyword-based scoring instead of blocking message ingestion.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time

import httpx

from .config import Settings

logger = logging.getLogger(__name__)

# Long descriptions add latency without improving near-duplicate detection.
_MAX_EMBED_TEXT_CHARS = 1000


def content_hash(text: str, model: str) -> str:
    raw = f"{model}|{text[:_MAX_EMBED_TEXT_CHARS]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    if norm_left == 0.0 or norm_right == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_left * norm_right)))


_LOCAL_MODEL_CACHE: dict[str, "object"] = {}


class EmbeddingClient:
    """Embedding facade: local ONNX model or OpenAI-compatible remote API."""

    _disabled_until = 0.0

    def __init__(self, settings: Settings):
        self.settings = settings

    @property
    def provider(self) -> str:
        return self.settings.embedding_provider.strip().lower()

    @property
    def is_local(self) -> bool:
        return self.provider == "local"

    @property
    def enabled(self) -> bool:
        if self.is_local:
            return bool(self._model)
        return bool(self._model and self._base_url and time.monotonic() >= type(self)._disabled_until)

    def _local_embed(self, texts: list[str]) -> list[list[float]] | None:
        """Run the in-process Chinese BGE model; download once on first use."""
        global _LOCAL_MODEL_CACHE
        model = self._model
        try:
            from fastembed import TextEmbedding

            engine = _LOCAL_MODEL_CACHE.get(model)
            if engine is None:
                engine = TextEmbedding(
                    model_name=model,
                    cache_dir=".cache/fastembed",
                    providers=["CPUExecutionProvider"],
                )
                _LOCAL_MODEL_CACHE[model] = engine
            return [[float(value) for value in vector] for vector in engine.embed(texts)]
        except Exception as exc:
            logger.warning("local embedding model unavailable, fallback to keyword scoring: %s", exc)
            return None

    @property
    def _model(self) -> str:
        return self.settings.embedding_model.strip()

    @property
    def _base_url(self) -> str:
        url = (self.settings.embedding_base_url or self.settings.llm_base_url).strip().rstrip("/")
        if not url:
            return ""
        if url.endswith("/embeddings"):
            return url
        if url.endswith("/v1"):
            return f"{url}/embeddings"
        return f"{url}/v1/embeddings"

    def embed_texts(self, texts: list[str]) -> list[list[float]] | None:
        """Return one vector per input, or ``None`` to request keyword fallback."""
        cleaned = [str(item or "").strip()[:_MAX_EMBED_TEXT_CHARS] for item in texts]
        if not cleaned or not self.enabled:
            return None
        if self.is_local:
            return self._local_embed(cleaned)
        headers = {"Content-Type": "application/json"}
        api_key = self.settings.embedding_api_key or self.settings.llm_api_key
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {"model": self._model, "input": cleaned}
        try:
            with httpx.Client(timeout=self.settings.embedding_timeout_seconds) as client:
                response = client.post(self._base_url, json=payload, headers=headers)
                response.raise_for_status()
                body = response.json()
            data = body.get("data")
            if not isinstance(data, list) or len(data) != len(cleaned):
                raise ValueError("embedding response length mismatch")
            vectors: list[list[float]] = []
            for item in data:
                vector = item.get("embedding") if isinstance(item, dict) else None
                if not isinstance(vector, list) or not vector:
                    raise ValueError("embedding response missing vector")
                vectors.append([float(value) for value in vector])
            return vectors
        except Exception as exc:
            # Never let a slow/broken embedding endpoint block WeChat ingestion.
            type(self)._disabled_until = (
                time.monotonic() + self.settings.embedding_failure_cooldown_seconds
            )
            logger.warning("embedding service unavailable, fallback to keyword scoring: %s", exc)
            return None
