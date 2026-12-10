"""Codificadores de texto para a busca vetorial.

- ``HashingEmbedder``: determinístico, sem rede e sem modelo. Palavras com stem e
  n-gramas de caracteres, com hashing assinado. É o padrão no CI e o fallback.
- ``SentenceTransformerEmbedder``: modelo multilíngue (padrão
  ``paraphrase-multilingual-MiniLM-L12-v2``), carregado só se a lib existir.

Os dois devolvem vetores L2-normalizados (produto interno = cosseno).
Só texto do corpus público/sintético e perguntas passam por aqui. Nenhuma
chamada de rede é feita pelo HashingEmbedder.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Protocol, Sequence

import numpy as np

from .text import content_terms, fold

logger = logging.getLogger(__name__)


class Embedder(Protocol):
    name: str
    dim: int

    def encode(self, texts: Sequence[str]) -> np.ndarray: ...


def _h(feature: str) -> int:
    return int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "little")


class HashingEmbedder:
    """Hashing assinado de termos com stem + n-gramas de caracteres (3 a 5)."""

    def __init__(self, dim: int = 2048, ngram_range: tuple[int, int] = (3, 5)):
        self.dim = dim
        self.ngram_range = ngram_range
        self.name = f"hashing-{dim}"

    def _features(self, text: str) -> dict[int, float]:
        feats: dict[int, float] = {}
        terms = content_terms(text)
        for t in terms:
            feats[_h("w:" + t)] = feats.get(_h("w:" + t), 0.0) + 1.0
        for a, b in zip(terms, terms[1:]):
            key = _h(f"b:{a}_{b}")
            feats[key] = feats.get(key, 0.0) + 0.5
        lo, hi = self.ngram_range
        for word in fold(text).split():
            w = f"<{word}>"
            for n in range(lo, hi + 1):
                for i in range(0, max(len(w) - n + 1, 0)):
                    key = _h("c:" + w[i : i + n])
                    feats[key] = feats.get(key, 0.0) + 0.25
        return feats

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            for key, val in self._features(text).items():
                sign = 1.0 if (key >> 63) & 1 else -1.0
                out[row, key % self.dim] += sign * float(np.log1p(val))
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return out / norms


class SentenceTransformerEmbedder:
    def __init__(self, model_name: str = "paraphrase-multilingual-MiniLM-L12-v2"):
        from sentence_transformers import SentenceTransformer  # import tardio

        self._model = SentenceTransformer(model_name)
        dim_fn = getattr(self._model, "get_sentence_embedding_dimension", None)
        self.dim = int(dim_fn()) if dim_fn else int(self._model.encode(["x"]).shape[1])
        self.name = f"st:{model_name}"

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        vecs = self._model.encode(list(texts), normalize_embeddings=True, show_progress_bar=False)
        return np.asarray(vecs, dtype=np.float32)


def build_embedder(kind: str = "hashing", **kwargs) -> Embedder:
    """``hashing`` (padrão), ``st`` ou ``auto`` (ST se houver, senão hashing)."""
    if kind == "hashing":
        return HashingEmbedder(**kwargs)
    if kind in ("st", "auto"):
        try:
            return SentenceTransformerEmbedder(**kwargs)
        except Exception as exc:  # lib ausente, sem rede, etc.
            if kind == "st":
                raise
            logger.warning("SentenceTransformer indisponível (%s). Usando hashing.", exc)
            return HashingEmbedder()
    raise ValueError(f"embedder desconhecido: {kind}")
