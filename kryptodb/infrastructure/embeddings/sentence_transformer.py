"""Sentence-transformers adapter for core.ports.Embedder.

Created once in kryptodb/bootstrap.py when KRYPTODB_USE_REAL_EMBEDDINGS=1 and shared by saving and
searching, so that both use the same model.
"""

from __future__ import annotations

import logging
from typing import List

from kryptodb.core.embeddings.versioning import DEFAULT_EMBEDDING_METADATA, EmbeddingMetadata

logger = logging.getLogger("kryptodb.infrastructure.embeddings.sentence_transformer")


class LocalSentenceEmbedder:
    """Embeds text by meaning. Errors are raised: a made-up vector would be stored as if it were real."""

    is_semantic = True

    def __init__(self, metadata: EmbeddingMetadata | None = None) -> None:
        self._meta = metadata or DEFAULT_EMBEDDING_METADATA
        try:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self._meta.model_name)
        except Exception as exc:
            raise RuntimeError(
                f"Cannot load embedding model '{self._meta.model_name}': {exc}. "
                "Run `uv sync --extra embeddings`, or set KRYPTODB_USE_REAL_EMBEDDINGS=0."
            ) from exc
        logger.info("Embedding model loaded: %s", self._meta.model_name)

    @property
    def dimension(self) -> int:
        return self._meta.dimension

    @property
    def model_name(self) -> str:
        return self._meta.model_name

    @property
    def model_version(self) -> str:
        return self._meta.model_version

    def embed(self, text: str) -> List[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return self._model.encode(texts, normalize_embeddings=True, show_progress_bar=False).tolist()
