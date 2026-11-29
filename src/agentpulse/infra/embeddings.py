"""OpenAI 兼容的向量编码客户端：批量 embedding + 余弦相似度。

设计原则与 llm.py 保持一致：
- 429/5xx 指数退避+抖动重试，4xx 立即失败不重试
- 任何失败抛 EmbeddingError，由调用方降级为纯 BM25，不影响问答可用性
- 仅使用后端配置的 embedding_api_key，不复用聊天 key
"""

from __future__ import annotations

import asyncio
import math
import random
from typing import Sequence

import httpx

from agentpulse.core.config import Settings


class EmbeddingError(RuntimeError):
    pass


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """纯 Python 余弦相似度，避免引入 numpy 依赖。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


class EmbeddingClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.model = settings.embedding_model
        base = settings.effective_embedding_base_url.rstrip("/")
        self._url = f"{base}/embeddings"
        self._client = httpx.AsyncClient(
            timeout=settings.llm_timeout,
            headers={"Authorization": f"Bearer {settings.embedding_api_key}"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "EmbeddingClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """批量编码，返回与输入等长的向量列表；空输入返回空列表。"""
        clean = [t if isinstance(t, str) and t else " " for t in texts]
        if not clean:
            return []
        payload = {"model": self.model, "input": clean}

        last_exc: Exception | None = None
        for attempt in range(self.settings.http_retries):
            try:
                resp = await self._client.post(self._url, json=payload)
                if resp.status_code in {429, 500, 502, 503, 504}:
                    raise EmbeddingError(f"上游 {resp.status_code}: {resp.text[:200]}")
                if resp.status_code >= 400:
                    # 4xx 为请求构造问题，不重试
                    raise EmbeddingError(f"上游拒绝请求 {resp.status_code}: {resp.text[:300]}")
                data = resp.json()
                items = data.get("data") or []
                vectors = [item.get("embedding") or [] for item in items]
                if len(vectors) != len(clean):
                    raise EmbeddingError(
                        f"embedding 数量不匹配：期望 {len(clean)}，实际 {len(vectors)}"
                    )
                return vectors
            except (httpx.TimeoutException, httpx.TransportError, EmbeddingError) as exc:
                last_exc = exc
                if isinstance(exc, EmbeddingError) and "上游拒绝请求" in str(exc):
                    raise
                if attempt == self.settings.http_retries - 1:
                    break
                await asyncio.sleep((2 ** attempt) + random.uniform(0, 0.5))
        raise last_exc or EmbeddingError("向量编码失败")
