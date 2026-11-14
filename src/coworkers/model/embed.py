"""Embeddings: text as a vector, so that things can be found by meaning.

Used for one thing: finding the right agent in the directory (see ``mesh.directory``). Like
the chat adapter, this speaks the OpenAI format that most providers and gateways accept.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from openai import AsyncOpenAI, omit


class Embedder(Protocol):
    name: str  # identifies the vector space: vectors are compared only under the same name

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class OpenAIEmbedder:
    def __init__(
        self,
        *,
        model: str,
        dimensions: int = 0,
        base_url: str | None = None,
        api_key: str | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self._model, self._dimensions = model, dimensions
        self.name = f"{model}:{dimensions}" if dimensions else model
        # Finding an agent must not hold a run up: a short timeout, one retry, and the
        # caller falls back to matching by words.
        self._client = client or AsyncOpenAI(
            base_url=base_url, api_key=api_key, max_retries=1, timeout=10.0
        )

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        response = await self._client.embeddings.create(
            model=self._model, input=list(texts), dimensions=self._dimensions or omit
        )
        return [item.embedding for item in sorted(response.data, key=lambda item: item.index)]
