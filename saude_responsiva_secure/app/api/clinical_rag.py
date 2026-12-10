"""RAG clínico: perguntas sobre protocolo/literatura com citação obrigatória.

Atrás de ``CLINICAL_RAG_ENABLED`` (padrão: desligado → 404). Exige escopo
``admin`` enquanto não houver papel de clínico revisor no Core.

- Não recebe dado de paciente: pergunta com CPF, CNS, e-mail, telefone,
  identificador interno ou MAC é recusada (200 com ``status=refused`` e o
  motivo, para o painel mostrar a orientação).
- A pergunta não vai para log; só o hash, o status e a confiança.
- Toda resposta sai com ``requires_clinician_review=true``. O RAG não muda
  alerta nem escore: eles continuam na matriz determinística.
- Sem LLM: o gerador é extrativo (frases do corpus com a citação).
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.security.auth import require_scope

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/clinical-rag", tags=["clinical-rag"])


class RagQuery(BaseModel):
    question: str = Field(..., min_length=3, max_length=500)


@lru_cache(maxsize=4)
def _engine(corpus_dir: str):
    from src.clinical_rag import ClinicalRAG  # import tardio: só com a flag ligada

    if corpus_dir:
        return ClinicalRAG.from_corpus(corpus_dir)
    return ClinicalRAG.from_corpus()


def _require_enabled(settings: Settings) -> None:
    if not settings.clinical_rag_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


def _get_engine(settings: Settings):
    try:
        return _engine(settings.clinical_rag_corpus_dir or "")
    except (ImportError, FileNotFoundError, ValueError) as exc:
        logger.error("RAG clínico indisponível: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="RAG clínico indisponível nesta instância.")


@router.get("/status")
def rag_status(
    settings: Settings = Depends(get_settings),
    _api_key: str = Depends(require_scope("admin")),
):
    _require_enabled(settings)
    eng = _get_engine(settings)
    chunks = eng.retriever.index.chunks
    return {
        "enabled": True,
        "embedder": eng.retriever.embedder.name,
        "n_chunks": len(chunks),
        "n_docs": len({c.doc_id for c in chunks}),
        "confidence_threshold": eng.config.confidence_threshold,
        "generator": "extrativo",
    }


@router.post("/query")
def rag_query(
    body: RagQuery,
    settings: Settings = Depends(get_settings),
    _api_key: str = Depends(require_scope("admin")),
):
    _require_enabled(settings)
    eng = _get_engine(settings)
    result = eng.answer(body.question)
    logger.info(
        "clinical_rag q=%s status=%s conf=%.3f motivo=%s",
        result.question_hash,
        result.status,
        result.confidence,
        result.refusal_reason or "-",
    )
    return result.to_dict()


def reset_engine_cache(_: Optional[object] = None) -> None:
    """Para testes: força recarregar o corpus."""
    _engine.cache_clear()
