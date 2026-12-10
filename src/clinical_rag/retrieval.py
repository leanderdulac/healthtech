"""Busca híbrida: vetorial + BM25, com RAG Fusion (variações de consulta + RRF).

As variações de consulta são determinísticas (siglas e sinônimos clínicos em
português). Um gerador de variações por LLM pode ser plugado em
``HybridRetriever(query_generator=...)``, mas fica desligado por padrão.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

import numpy as np

from .corpus import Chunk
from .embeddings import Embedder
from .lay import FILLERS, LAY_RULES, normalize_bp_notation
from .text import content_terms, fold

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- BM25


class BM25Index:
    def __init__(self, docs_terms: Sequence[Sequence[str]], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(t) for t in docs_terms]
        self.lens = np.array([len(t) for t in docs_terms], dtype=np.float32)
        self.avgdl = float(self.lens.mean()) if len(self.lens) else 0.0
        df: Counter = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        n = len(self.tfs)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def scores(self, query_terms: Sequence[str]) -> np.ndarray:
        out = np.zeros(len(self.tfs), dtype=np.float32)
        for term in set(query_terms):
            idf = self.idf.get(term)
            if idf is None:
                continue
            for i, tf in enumerate(self.tfs):
                f = tf.get(term)
                if not f:
                    continue
                denom = f + self.k1 * (1 - self.b + self.b * self.lens[i] / (self.avgdl or 1))
                out[i] += idf * f * (self.k1 + 1) / denom
        return out


# ------------------------------------------------------------------- vetor index


class VectorIndex:
    """Índice denso em memória (cosseno). Persistível em .npz + .jsonl."""

    def __init__(self, vectors: np.ndarray, chunks: Sequence[Chunk], embedder_name: str):
        self.vectors = vectors.astype(np.float32)
        self.chunks = list(chunks)
        self.embedder_name = embedder_name

    @classmethod
    def build(cls, chunks: Sequence[Chunk], embedder: Embedder) -> "VectorIndex":
        vecs = embedder.encode([c.index_text for c in chunks]) if chunks else np.zeros((0, embedder.dim))
        return cls(vecs, chunks, embedder.name)

    def scores(self, query_vec: np.ndarray) -> np.ndarray:
        if not len(self.chunks):
            return np.zeros(0, dtype=np.float32)
        return self.vectors @ query_vec.astype(np.float32)

    def save(self, directory: str | Path) -> None:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(d / "vectors.npz", vectors=self.vectors)
        with open(d / "chunks.jsonl", "w", encoding="utf-8") as fh:
            for c in self.chunks:
                fh.write(json.dumps(asdict(c), ensure_ascii=False) + "\n")
        (d / "meta.json").write_text(
            json.dumps({"embedder": self.embedder_name, "n_chunks": len(self.chunks)}, indent=2),
            encoding="utf-8",
        )

    @classmethod
    def load(cls, directory: str | Path) -> "VectorIndex":
        d = Path(directory)
        vecs = np.load(d / "vectors.npz")["vectors"]
        chunks = [Chunk(**json.loads(l)) for l in (d / "chunks.jsonl").read_text(encoding="utf-8").splitlines() if l]
        meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        return cls(vecs, chunks, meta["embedder"])


# ------------------------------------------------------------- variações (Fusion)

ABBREVIATIONS = {
    "pa": "pressão arterial",
    "pas": "pressão arterial sistólica",
    "pad": "pressão arterial diastólica",
    "fc": "frequência cardíaca",
    "fr": "frequência respiratória",
    "spo2": "saturação de oxigênio oximetria",
    "sato2": "saturação de oxigênio",
    "fa": "fibrilação atrial",
    "has": "hipertensão arterial sistêmica",
    "dm": "diabetes mellitus",
    "ecg": "eletrocardiograma",
    "ppg": "fotopletismografia",
    "mapa": "monitorização ambulatorial da pressão arterial",
    "mrpa": "monitorização residencial da pressão arterial",
    "news2": "national early warning score escore de alerta precoce",
    "ubs": "unidade básica de saúde",
    "acs": "agente comunitário de saúde",
    "bpm": "batimentos por minuto",
    "aps": "atenção primária à saúde",
    "hipo": "hipotensão",
}

SYNONYMS = {
    "pressao alta": "hipertensão arterial",
    "pressao baixa": "hipotensão",
    "batimento": "frequência cardíaca pulso",
    "batimentos": "frequência cardíaca pulso",
    "coracao acelerado": "taquicardia",
    "coracao lento": "bradicardia",
    "oxigenacao": "saturação de oxigênio oximetria",
    "oxigenio": "saturação oximetria spo2",
    "febre": "temperatura febre",
    "relogio": "wearable smartwatch relógio pulseira",
    "smartwatch": "wearable relógio pulseira",
    "pulseira": "wearable relógio smartwatch",
    "desmaio": "síncope",
    "tontura ao levantar": "hipotensão ortostática",
    "tonto ao levantar": "hipotensão ortostática tontura",
    "tonta ao levantar": "hipotensão ortostática tontura",
    "levantar": "ortostática posição em pé",
    "arritmia": "fibrilação atrial ritmo irregular",
    "ritmo irregular": "fibrilação atrial arritmia",
    "glicose": "glicemia",
    "acucar no sangue": "glicemia",
    "respiracao": "frequência respiratória",
    "gravidade": "escore de alerta precoce news2",
    "piora": "deterioração clínica escore de alerta",
}


def lay_expansions(folded: str) -> list[str]:
    """Termos técnicos das regras do dicionário leigo que casam com a pergunta."""
    out = []
    for pattern, expansion in LAY_RULES:
        if expansion and re.search(pattern, folded):
            out.append(expansion)
    return out


def deterministic_variants(question: str) -> list[str]:
    """Original, siglas expandidas, sinônimos e só palavras-chave."""
    q = question.strip()
    folded = fold(q)
    words = re.findall(r"[a-z0-9]+", folded)
    variants = [q]
    abbr = [ABBREVIATIONS[w] for w in words if w in ABBREVIATIONS]
    if abbr:
        variants.append(q + " " + " ".join(abbr))
    syn = [v for k, v in SYNONYMS.items() if re.search(rf"\b{re.escape(k)}\b", folded)]
    lay = lay_expansions(folded)
    if syn or lay:
        variants.append(" ".join(syn + lay + abbr))
    if lay:
        variants.append(q + " " + " ".join(lay))
    norm = normalize_bp_notation(q)
    if norm:
        variants.append(norm)
        variants.append(norm + " pressao arterial")
    kw = " ".join(dict.fromkeys(content_terms(q)))
    if kw and kw != folded:
        variants.append(kw)
    return list(dict.fromkeys(v for v in variants if v.strip()))


def concept_groups(question: str) -> list[set[str]]:
    """Conceitos-chave da pergunta: um grupo por termo de conteúdo.

    Cada grupo traz o termo (com stem) e seus equivalentes: a expansão de sigla,
    os sinônimos e as regras do dicionário leigo disparados por ele
    (``fc`` ~ frequência cardíaca, ``zonza`` ~ tontura). Número puro e palavra de
    conversa (``FILLERS``) não são conceito, a menos que uma regra do dicionário
    os transforme em conceito (``em casa`` ~ monitorização residencial).
    """
    folded = fold(question)
    words = re.findall(r"[a-z0-9]+", folded)
    groups: dict[str, set[str]] = {}
    for w in words:
        terms = content_terms(w)
        if not terms or terms[0][0].isdigit() or w in FILLERS:
            continue
        g = groups.setdefault(terms[0], {terms[0]})
        if w in ABBREVIATIONS:
            g.update(content_terms(ABBREVIATIONS[w]))
    rules = [(re.compile(rf"\b{re.escape(k)}\b"), v) for k, v in SYNONYMS.items()]
    rules += [(re.compile(p), v) for p, v in LAY_RULES]
    for rx, expansion in rules:
        extra = set(content_terms(expansion))
        for m in rx.finditer(folded):
            matched = {t for t in content_terms(m.group(0)) if not t[0].isdigit()}
            if not matched:
                continue
            hit = [t for t in matched if t in groups]
            if hit:
                for t in hit:
                    groups[t].update(extra)
            elif extra:
                key = sorted(matched)[0]
                groups.setdefault(key, set(matched)).update(extra)
    return list(groups.values())


# --------------------------------------------------------------------- híbrido


@dataclass
class Hit:
    chunk: Chunk
    fused: float
    vector: float
    bm25: float
    rank_vector: int
    rank_bm25: int


def reciprocal_rank_fusion(rankings: Sequence[Sequence[int]], k: int = 60, weights: Optional[Sequence[float]] = None) -> dict[int, float]:
    weights = weights or [1.0] * len(rankings)
    fused: dict[int, float] = defaultdict(float)
    for w, ranking in zip(weights, rankings):
        for rank, idx in enumerate(ranking):
            fused[idx] += w / (k + rank + 1)
    return dict(fused)


class HybridRetriever:
    def __init__(
        self,
        index: VectorIndex,
        embedder: Embedder,
        rrf_k: int = 60,
        per_list: int = 20,
        query_generator: Optional[Callable[[str], list[str]]] = None,
    ):
        if index.embedder_name != embedder.name:
            raise ValueError(f"índice feito com {index.embedder_name}, consulta com {embedder.name}")
        self.index = index
        self.embedder = embedder
        self.rrf_k = rrf_k
        self.per_list = per_list
        self.query_generator = query_generator
        self.bm25 = BM25Index([content_terms(c.index_text) for c in index.chunks])

    def variants(self, question: str, extra: bool = False) -> list[str]:
        vs = deterministic_variants(question)
        if self.query_generator is not None:
            try:
                vs.extend(self.query_generator(question))
            except Exception as exc:  # gerador externo nunca derruba a busca
                logger.warning("gerador de variações falhou (%s); seguindo sem ele", type(exc).__name__)
        if extra:
            # fallback: sinônimos isolados e termos individuais mais raros
            terms = sorted(set(content_terms(question)), key=lambda t: -self.bm25.idf.get(t, 0.0))
            vs.extend(terms[:3])
        return list(dict.fromkeys(vs))

    def search(self, question: str, top_k: int = 5, mode: str = "hybrid", extra_variants: bool = False) -> tuple[list[Hit], dict]:
        """mode: ``hybrid`` | ``vector`` | ``bm25``. Devolve hits e diagnóstico."""
        variants = self.variants(question, extra=extra_variants)
        qvecs = self.embedder.encode(variants)
        rankings, weights = [], []
        best_vec = np.full(len(self.index.chunks), -1.0, dtype=np.float32)
        best_bm = np.zeros(len(self.index.chunks), dtype=np.float32)
        top1_per_variant = []
        for i, v in enumerate(variants):
            w = 1.0 if i == 0 else 0.7
            vs = self.index.scores(qvecs[i])
            bs = self.bm25.scores(content_terms(v))
            best_vec = np.maximum(best_vec, vs)
            best_bm = np.maximum(best_bm, bs)
            local = []
            if mode in ("hybrid", "vector"):
                r = list(np.argsort(-vs)[: self.per_list])
                rankings.append(r)
                weights.append(w)
                local.append(r)
            if mode in ("hybrid", "bm25"):
                r = [int(j) for j in np.argsort(-bs)[: self.per_list] if bs[j] > 0]
                if r:
                    rankings.append(r)
                    weights.append(w)
                    local.append(r)
            if local:
                top1_per_variant.append(int(local[0][0]) if local[0] else None)
        fused = reciprocal_rank_fusion(rankings, k=self.rrf_k, weights=weights)
        order = sorted(fused, key=lambda j: -fused[j])[:top_k]
        rank_v = {int(j): r for r, j in enumerate(np.argsort(-best_vec))}
        rank_b = {int(j): r for r, j in enumerate(np.argsort(-best_bm))}
        hits = [
            Hit(
                chunk=self.index.chunks[j],
                fused=float(fused[j]),
                vector=float(best_vec[j]),
                bm25=float(best_bm[j]),
                rank_vector=rank_v[j],
                rank_bm25=rank_b[j],
            )
            for j in order
        ]
        top = order[0] if order else None
        consistency = (
            sum(1 for t in top1_per_variant if t == top) / len(top1_per_variant)
            if top1_per_variant and top is not None
            else 0.0
        )
        diag = {
            "variants": variants,
            "mode": mode,
            "n_rankings": len(rankings),
            "variant_consistency": consistency,
            "max_bm25": float(best_bm.max()) if len(best_bm) else 0.0,
        }
        return hits, diag
