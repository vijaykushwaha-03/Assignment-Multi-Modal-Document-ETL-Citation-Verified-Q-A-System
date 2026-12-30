"""Local embeddings. No API quota is used."""

import logging
import threading
from functools import lru_cache

from ..config import get_settings

log = logging.getLogger(__name__)
_lock = threading.Lock()


@lru_cache
def _load():
    from fastembed import TextEmbedding

    s = get_settings()
    s.model_cache_dir.mkdir(parents=True, exist_ok=True)
    return TextEmbedding(s.embedding_model, cache_dir=str(s.model_cache_dir), threads=2)


def _model():
    with _lock:
        return _load()


def _literal(vector) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


def embed_passages(texts: list[str]) -> list[str]:
    """Vectors as pgvector text literals."""
    return [_literal(v) for v in _model().embed(texts, batch_size=8)]


def embed_query(text: str) -> str:
    return _literal(next(iter(_model().query_embed(text))))
