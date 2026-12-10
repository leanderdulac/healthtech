"""Carga do corpus e chunking semântico.

Cada documento é um Markdown com cabeçalho simples ``chave: valor`` entre
linhas ``---``. Campos obrigatórios: ``id``, ``titulo``, ``tipo``
(``publico`` ou ``sintetico``), ``referencia_publica``. O loader recusa
documento sem esses campos e recusa ``tipo`` fora da lista: o corpus só aceita
protocolo/literatura pública ou conteúdo sintético. Dado de paciente não entra.

Chunking semântico: as frases de cada seção são codificadas; o corte acontece
onde a similaridade entre frases vizinhas cai abaixo do percentil configurado
(mudança de assunto), respeitando limites mínimo e máximo de tamanho. O título
e a seção vão junto do texto indexado para dar contexto ao vetor e ao BM25.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import numpy as np

from .embeddings import Embedder
from .text import split_sentences

REQUIRED_FIELDS = ("id", "titulo", "tipo", "referencia_publica")
ALLOWED_TYPES = ("publico", "sintetico")


@dataclass(frozen=True)
class Document:
    doc_id: str
    title: str
    kind: str
    public_reference: str
    url: str
    body: str
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    doc_id: str
    title: str
    section: str
    text: str
    public_reference: str
    url: str
    kind: str

    @property
    def index_text(self) -> str:
        return f"{self.title}. {self.section}. {self.text}"


def parse_document(raw: str, source: str = "<str>") -> Document:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, flags=re.S)
    if not m:
        raise ValueError(f"{source}: cabeçalho --- ausente")
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, val = line.partition(":")
        meta[key.strip()] = val.strip()
    missing = [f for f in REQUIRED_FIELDS if not meta.get(f)]
    if missing:
        raise ValueError(f"{source}: campos obrigatórios ausentes: {missing}")
    if meta["tipo"] not in ALLOWED_TYPES:
        raise ValueError(f"{source}: tipo '{meta['tipo']}' não permitido (use {ALLOWED_TYPES})")
    return Document(
        doc_id=meta["id"],
        title=meta["titulo"],
        kind=meta["tipo"],
        public_reference=meta["referencia_publica"],
        url=meta.get("url", ""),
        body=m.group(2).strip(),
        meta=meta,
    )


def load_corpus(directory: str | Path) -> list[Document]:
    docs = []
    for path in sorted(Path(directory).glob("*.md")):
        docs.append(parse_document(path.read_text(encoding="utf-8"), source=path.name))
    ids = [d.doc_id for d in docs]
    if len(ids) != len(set(ids)):
        raise ValueError("ids de documento repetidos no corpus")
    return docs


def _sections(body: str) -> list[tuple[str, str]]:
    """Divide pelo cabeçalho ``## ``. Texto antes do primeiro vira 'Introdução'."""
    out: list[tuple[str, str]] = []
    current, buf = "Introdução", []
    for line in body.splitlines():
        if line.startswith("## "):
            if "".join(buf).strip():
                out.append((current, "\n".join(buf)))
            current, buf = line[3:].strip(), []
        elif line.startswith("# "):
            continue
        else:
            buf.append(line)
    if "".join(buf).strip():
        out.append((current, "\n".join(buf)))
    return out


def _sentences(section_text: str) -> list[str]:
    sents: list[str] = []
    for para in re.split(r"\n\s*\n", section_text):
        lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
        # itens de lista viram frases próprias
        if lines and all(ln.startswith(("- ", "* ")) for ln in lines):
            sents.extend(ln[2:].strip() for ln in lines)
        else:
            sents.extend(split_sentences(" ".join(ln.lstrip("-* ") for ln in lines)))
    return [s for s in sents if s]


def semantic_split(
    sentences: list[str],
    embedder: Embedder,
    breakpoint_percentile: float = 75.0,
    min_chars: int = 180,
    max_chars: int = 900,
) -> list[str]:
    """Agrupa frases consecutivas; corta onde a distância semântica é alta."""
    if not sentences:
        return []
    if len(sentences) == 1:
        return [sentences[0]]
    vecs = embedder.encode(sentences)
    sims = np.sum(vecs[:-1] * vecs[1:], axis=1)
    dists = 1.0 - sims
    threshold = float(np.percentile(dists, breakpoint_percentile))
    groups: list[list[str]] = [[sentences[0]]]
    for i, sent in enumerate(sentences[1:]):
        cur_len = sum(len(s) + 1 for s in groups[-1])
        is_break = dists[i] >= threshold and dists[i] > 0
        if cur_len + len(sent) > max_chars or (is_break and cur_len >= min_chars):
            groups.append([sent])
        else:
            groups[-1].append(sent)
    # funde um último pedaço curto demais no anterior
    if len(groups) > 1 and sum(len(s) for s in groups[-1]) < min_chars // 2:
        tail = groups.pop()
        groups[-1].extend(tail)
    return [" ".join(g) for g in groups]


def chunk_documents(
    docs: Iterable[Document],
    embedder: Embedder,
    breakpoint_percentile: float = 75.0,
    min_chars: int = 180,
    max_chars: int = 900,
) -> list[Chunk]:
    chunks: list[Chunk] = []
    for doc in docs:
        n = 0
        for section, text in _sections(doc.body):
            for piece in semantic_split(
                _sentences(text), embedder, breakpoint_percentile, min_chars, max_chars
            ):
                n += 1
                chunks.append(
                    Chunk(
                        chunk_id=f"{doc.doc_id}#{n:02d}",
                        doc_id=doc.doc_id,
                        title=doc.title,
                        section=section,
                        text=piece,
                        public_reference=doc.public_reference,
                        url=doc.url,
                        kind=doc.kind,
                    )
                )
    return chunks
