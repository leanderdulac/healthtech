"""Motor do RAG clínico: busca híbrida, fallback, confiança e resposta citada.

Regras fixas (não configuráveis por requisição):

- a pergunta não pode trazer dado de paciente (CPF, CNS, e-mail, telefone,
  identificador interno). Se trouxer, a resposta é recusada e a pergunta não é
  registrada nem enviada a nenhum modelo;
- toda resposta traz citação para o trecho do corpus e sai marcada para
  revisão do clínico. O RAG não decide alerta, escore nem conduta; isso continua
  na matriz determinística;
- abaixo do limiar de confiança a resposta é recusada.

Gerador: por padrão é **extrativo** (frases copiadas dos trechos, com a
citação). Um gerador externo (``generator``) pode ser plugado, mas a saída dele
passa pela checagem de fidelidade; se falhar, o motor volta ao extrativo.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from .corpus import Chunk, chunk_documents, load_corpus
from .embeddings import Embedder, build_embedder
from .faithfulness import check_faithfulness
from .lay import blood_pressure_values, normalize_bp_notation, scope_guard
from .retrieval import HybridRetriever, Hit, VectorIndex, concept_groups, deterministic_variants
from .text import content_terms, fold, split_sentences

logger = logging.getLogger(__name__)

DEFAULT_CORPUS_DIR = Path(__file__).resolve().parents[2] / "data" / "clinical_rag" / "corpus"

DISCLAIMER = (
    "Apoio à decisão baseado em literatura/protocolo do corpus. Não é diagnóstico nem "
    "conduta. Revisão do clínico obrigatória antes de qualquer uso."
)

_PHI_PATTERNS = {
    "cpf": re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b"),
    "cns": re.compile(r"\b[1-9]\d{2}\s?\d{4}\s?\d{4}\s?\d{4}\b"),
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    "telefone": re.compile(r"(?:\+?55\s?)?\(?\d{2}\)?\s?9?\d{4}-?\d{4}\b"),
    "id_interno": re.compile(r"\bPAT-[A-Z0-9-]+\b", re.I),
    "mac_aparelho": re.compile(r"\b(?:[0-9A-F]{2}:){5}[0-9A-F]{2}\b", re.I),
}

# Calibração por família de embedder: cosseno (lo, hi) mapeado para [0, 1].
VECTOR_CALIBRATION = {"hashing": (0.10, 0.50), "st": (0.20, 0.75)}


BP_SENTENCE_BONUS = 0.6
_RANGE_RE = re.compile(
    r"(abaixo de|menor que|menos de|a partir de|acima de|maior que|igual ou acima de|de)\s*(\d+)(?:\s*(?:a|e|ate)\s*(\d+))?",
    re.I,
)


def bp_sentence_fit(bp: tuple[int, int], sentence: str) -> float:
    """Quanto a frase descreve a faixa de pressão perguntada (0, 0,5 ou 1).

    Lê os limites numéricos da frase ("sistólica de 160 a 179", "diastólica a
    partir de 120", "abaixo de 120") e vê se a sistólica ou a diastólica da
    pergunta cai neles. Frase sem limite numérico vale 0. Determinístico e só
    usa números escritos no corpus.
    """
    text = fold(sentence)
    sys_v, dia_v = bp
    hits = 0
    for m in _RANGE_RE.finditer(text):
        kind, lo, hi = m.group(1).lower(), int(m.group(2)), m.group(3)
        tail = text[m.end() : m.end() + 16]
        if "mmhg" not in tail.split(".")[0]:
            continue  # número que não é pressão (ano, minutos...)
        # qual grandeza? olha as palavras antes do limite, até 60 caracteres
        before = text[max(0, m.start() - 60) : m.start()]
        # a grandeza pode vir antes ("sistólica de 160 a 179") ou depois ("120 a 129 mmHg de sistólica")
        # só o trecho logo depois do limite, antes do próximo limite numérico
        nxt = _RANGE_RE.search(text, m.end())
        seg = text[m.end() : nxt.start()] if nxt else text[m.end() :]
        seg = seg.split(".")[0]
        if ("sistolic" in seg or "diastolic" in seg) and before.rfind("sistolic") < 0 and before.rfind("diastolic") < 0:
            is_dia = "diastolic" in seg and ("sistolic" not in seg or seg.find("diastolic") < seg.find("sistolic"))
        else:
            is_dia = before.rfind("diastolic") > before.rfind("sistolic")
        value = dia_v if is_dia else sys_v
        after = text[m.end() : m.end() + 14]
        if hi is not None:
            ok = lo <= value <= int(hi)
        elif re.match(r"\s*(mmhg\s*)?ou menos\b", after):
            ok = value <= lo
        elif re.match(r"\s*(mmhg\s*)?ou mais\b", after):
            ok = value >= lo
        elif kind in ("abaixo de", "menor que", "menos de"):
            ok = value < lo
        elif kind in ("a partir de", "acima de", "maior que", "igual ou acima de"):
            ok = value >= lo
        else:
            ok = value == lo
        if ok and "pontua" in text:
            ok = False  # faixas de pontuação do escore (NEWS2) não classificam a pressão
        if ok:
            # "a partir de 120" para diastólica de crise: conta; limites de queda
            # ("queda ... de pelo menos 20") não são faixa de pressão
            if "queda" in before or "pelo menos" in text[max(0, m.start() - 12) : m.start()]:
                continue
            hits += 1
    return min(1.0, 0.5 * hits)


@dataclass
class RagConfig:
    top_k: int = 5
    context_k: int = 3
    max_answer_sentences: int = 3
    min_sentence_score: float = 0.25
    scope_guards: bool = True  # guardas determinísticas (urgência, dose, população, conduta)
    min_relative_fused: float = 0.85
    # Cobertura da pergunta pelos trechos citados (ver ClinicalRAG.answer_coverage).
    # Calibrada no split dev junto com o limiar de confiança.
    min_answer_coverage: float = 0.558
    confidence_threshold: float = 0.534  # calibrado no split dev (evaluation.calibrate_threshold)
    weights: tuple[float, float, float, float] = (0.50, 0.25, 0.15, 0.10)


@dataclass
class RagAnswer:
    question_hash: str
    status: str  # "answered" | "refused"
    answer: str
    citations: list[dict]
    confidence: float
    confidence_components: dict
    refusal_reason: Optional[str]
    fallback_path: list[str]
    generator: str
    requires_clinician_review: bool = True
    review_status: str = "pendente_revisao_clinica"
    disclaimer: str = DISCLAIMER
    faithfulness: dict = field(default_factory=dict)
    answer_coverage: Optional[float] = None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def detect_phi(question: str) -> list[str]:
    return [name for name, rx in _PHI_PATTERNS.items() if rx.search(question)]


def _qhash(question: str) -> str:
    import hashlib

    return hashlib.sha256(question.encode("utf-8")).hexdigest()[:16]


class ClinicalRAG:
    def __init__(
        self,
        retriever: HybridRetriever,
        config: Optional[RagConfig] = None,
        generator: Optional[Callable[[str, list[dict]], str]] = None,
        generator_name: str = "externo",
    ):
        self.retriever = retriever
        self.config = config or RagConfig()
        self.generator = generator
        self.generator_name = generator_name
        fam = "st" if retriever.embedder.name.startswith("st:") else "hashing"
        self._cal = VECTOR_CALIBRATION[fam]

    # ------------------------------------------------------------ construção
    @classmethod
    def from_corpus(
        cls,
        corpus_dir: str | Path = DEFAULT_CORPUS_DIR,
        embedder: Optional[Embedder] = None,
        config: Optional[RagConfig] = None,
        **kwargs,
    ) -> "ClinicalRAG":
        embedder = embedder or build_embedder("hashing")
        chunks = chunk_documents(load_corpus(corpus_dir), embedder)
        index = VectorIndex.build(chunks, embedder)
        return cls(HybridRetriever(index, embedder), config=config, **kwargs)

    # ------------------------------------------------------------- confiança
    def _coverage(self, question: str, hits: list[Hit]) -> float:
        """Cobertura (ponderada por IDF) dos termos da pergunta nos melhores trechos.

        Termo fora do vocabulário do corpus pesa como o termo mais raro: pergunta
        sobre assunto que o corpus não cobre derruba a cobertura.
        """
        idf = self.retriever.bm25.idf
        max_idf = max(idf.values()) if idf else 1.0
        ctx_terms = set()
        for h in hits[: self.config.context_k]:
            ctx_terms.update(content_terms(h.chunk.index_text))
        best = 0.0
        for v in deterministic_variants(question):
            terms = set(content_terms(v))
            if not terms:
                continue
            total = sum(idf.get(t, max_idf) for t in terms)
            got = sum(idf.get(t, max_idf) for t in terms if t in ctx_terms)
            best = max(best, got / total if total else 0.0)
        return best

    def confidence(self, question: str, hits: list[Hit], diag: dict) -> tuple[float, dict]:
        if not hits:
            return 0.0, {"coverage": 0.0, "vector": 0.0, "agreement": 0.0, "consistency": 0.0}
        lo, hi = self._cal
        top = hits[0]
        vec = float(np.clip((top.vector - lo) / (hi - lo), 0.0, 1.0))
        cov = self._coverage(question, hits)
        agreement = 0.5 * (top.rank_vector < 3) + 0.5 * (top.rank_bm25 < 3)
        cons = float(diag.get("variant_consistency", 0.0))
        w = self.config.weights
        conf = w[0] * cov + w[1] * vec + w[2] * agreement + w[3] * cons
        comps = {
            "coverage": round(cov, 4),
            "vector": round(vec, 4),
            "agreement": round(float(agreement), 4),
            "consistency": round(cons, 4),
        }
        return round(float(conf), 4), comps

    def answer_coverage(self, question: str, citations: list[dict]) -> float:
        """Fração (ponderada por IDF) dos conceitos da pergunta presentes nos trechos citados.

        Diferente da cobertura que entra na confiança (que olha os melhores
        trechos recuperados), esta olha só o que a resposta cita: se um conceito-
        chave da pergunta não aparece em nenhum trecho citado, a resposta não
        responde a ela. Conceito fora do vocabulário do corpus pesa como o termo
        mais raro.
        """
        groups = concept_groups(question)
        if not groups or not citations:
            return 0.0
        cited_terms: set[str] = set()
        for c in citations:
            cited_terms.update(content_terms(f"{c['titulo']}. {c['secao']}. {c['trecho']}"))
        return self._group_cov(groups, cited_terms)

    def _group_cov(self, groups: list[set[str]], terms: set[str]) -> float:
        """Fração, ponderada por IDF, dos conceitos com ao menos um termo em ``terms``."""
        if not groups:
            return 0.0
        idf = self.retriever.bm25.idf
        max_idf = max(idf.values()) if idf else 1.0
        total = got = 0.0
        for g in groups:
            w = max((idf.get(t, max_idf) for t in g), default=max_idf)
            total += w
            if g & terms:
                got += w
        return got / total if total else 0.0

    def diagnose(self, question: str) -> dict:
        """Confiança (melhor etapa de fallback) e cobertura da resposta, sem recusar.

        Usado pela calibração. Devolve ``phi=True`` sem buscar se a pergunta
        traz dado de paciente.
        """
        if detect_phi(question):
            return {"phi": True, "confidence": 0.0, "answer_coverage": 0.0}
        if self.config.scope_guards and scope_guard(fold(question)) is not None:
            return {"phi": True, "guard": True, "confidence": 0.0, "answer_coverage": 0.0}
        best = (-1.0, [])
        for name, extra in [("hybrid", False), ("hybrid", True), ("vector", False), ("bm25", False)]:
            hits, diag = self.retriever.search(question, top_k=self.config.top_k, mode=name, extra_variants=extra)
            conf, _ = self.confidence(question, hits, diag)
            if conf > best[0]:
                best = (conf, hits)
        conf, hits = best
        _text, cites = self._extractive(question, hits)
        return {"phi": False, "confidence": conf, "answer_coverage": self.answer_coverage(question, cites)}

    # --------------------------------------------------------------- resposta
    def _sentences(self, chunk: Chunk):
        """Frases do trecho e seus vetores, em cache (o corpus é imutável por instância)."""
        cache = self.__dict__.setdefault("_sent_cache", {})
        if chunk.chunk_id not in cache:
            sents = split_sentences(chunk.text)
            cache[chunk.chunk_id] = (sents, self.retriever.embedder.encode(sents) if sents else None)
        return cache[chunk.chunk_id]

    def _extractive(self, question: str, hits: list[Hit]) -> tuple[str, list[dict]]:
        groups = concept_groups(question)
        bp = blood_pressure_values(question)
        qtext = question
        if bp:
            qtext = normalize_bp_notation(question) or question
        qvec = self.retriever.embedder.encode([qtext])[0]
        top_fused = hits[0].fused if hits else 0.0
        candidates = []
        for ci, h in enumerate(hits[: self.config.context_k], start=1):
            if ci > 1 and h.fused < self.config.min_relative_fused * top_fused:
                continue
            sents, svecs = self._sentences(h.chunk)
            if not sents:
                continue
            head = set(content_terms(h.chunk.title + " " + h.chunk.section))
            for si, s in enumerate(sents):
                ctx = set(content_terms(s)) | head
                gcov = self._group_cov(groups, ctx)
                score = 0.7 * gcov + 0.3 * float(svecs[si] @ qvec) + (0.1 if ci == 1 else 0.0)
                fit = bp_sentence_fit(bp, s) if bp else 0.0
                if bp:
                    score += BP_SENTENCE_BONUS * fit
                candidates.append((score, ci, si, s, fit))
        # pergunta com valor de pressão: se alguma frase candidata descreve a faixa
        # desse valor, só essas frases podem compor a resposta
        if bp and any(c[4] > 0 for c in candidates):
            candidates = [c for c in candidates if c[4] > 0]
        candidates = [c[:4] for c in candidates]
        candidates.sort(key=lambda x: -x[0])
        chosen, per_chunk = [], {}
        for score, ci, si, s in candidates:
            if score < self.config.min_sentence_score or len(chosen) >= self.config.max_answer_sentences:
                break
            if per_chunk.get(ci, 0) >= 2:
                continue
            per_chunk[ci] = per_chunk.get(ci, 0) + 1
            chosen.append((ci, si, s))
        chosen.sort(key=lambda x: (x[0], x[1]))
        parts = []
        for ci, _si, s in chosen:
            body = s.rstrip().rstrip(".;")
            parts.append(f"{body} [{ci}].")
        used = sorted({ci for ci, _, _ in chosen})
        citations = [self._citation(ci, hits[ci - 1]) for ci in used]
        return " ".join(parts), citations

    @staticmethod
    def _citation(n: int, hit: Hit) -> dict:
        c: Chunk = hit.chunk
        return {
            "n": n,
            "chunk_id": c.chunk_id,
            "doc_id": c.doc_id,
            "titulo": c.title,
            "secao": c.section,
            "tipo_fonte": c.kind,
            "referencia_publica": c.public_reference,
            "url": c.url,
            "trecho": c.text,
        }

    def _refuse(self, qh, reason, conf, comps, path, msg) -> RagAnswer:
        return RagAnswer(
            question_hash=qh,
            status="refused",
            answer=msg,
            citations=[],
            confidence=conf,
            confidence_components=comps,
            refusal_reason=reason,
            fallback_path=path,
            generator="nenhum",
        )

    def answer(self, question: str) -> RagAnswer:
        qh = _qhash(question or "")
        if not question or not content_terms(question):
            return self._refuse(qh, "pergunta_vazia", 0.0, {}, [], "Pergunta vazia ou sem termos de conteúdo.")
        phi = detect_phi(question)
        if phi:
            return self._refuse(
                qh, "possivel_dado_paciente", 0.0, {"phi": phi}, [],
                "A pergunta parece conter dado de paciente. Reformule sem identificar ninguém.",
            )

        guard = scope_guard(fold(question)) if self.config.scope_guards else None
        if guard is not None:
            return self._refuse(qh, guard.reason, 0.0, {"guarda": guard.reason}, [], guard.message)

        stages = [("hybrid", False), ("hybrid+expansao", True), ("vector", False), ("bm25", False)]
        path: list[str] = []
        best = (-1.0, {}, [], {})
        for name, extra in stages:
            mode = name.split("+")[0]
            hits, diag = self.retriever.search(question, top_k=self.config.top_k, mode=mode, extra_variants=extra)
            conf, comps = self.confidence(question, hits, diag)
            path.append(f"{name}:{conf:.2f}")
            if conf > best[0]:
                best = (conf, comps, hits, diag)
        # usa a melhor etapa (como a calibração mede), não a primeira que passa:
        # assim confiança e cobertura da resposta vêm sempre do mesmo conjunto de trechos
        conf, comps, hits, _diag = best
        if conf < self.config.confidence_threshold:
            return self._refuse(
                qh, "confianca_baixa", conf, comps, path,
                "Não encontrei evidência suficiente no corpus para responder com segurança. "
                "Encaminhe a dúvida ao clínico responsável.",
            )

        contexts = {i: h.chunk.text for i, h in enumerate(hits[: self.config.context_k], start=1)}
        text, citations, gen_name = "", [], "extrativo"
        if self.generator is not None:
            try:
                payload = [self._citation(i, h) for i, h in enumerate(hits[: self.config.context_k], start=1)]
                text = self.generator(question, payload)
                rep = check_faithfulness(text, contexts)
                if rep.sentences and not rep.hallucinated:
                    citations = [p for p in payload if p["n"] in rep.cited_indices]
                    gen_name = self.generator_name
                    path.append(f"gerador:{self.generator_name}:ok")
                else:
                    path.append(f"gerador:{self.generator_name}:reprovado_fidelidade")
                    text = ""
            except Exception as exc:
                logger.warning("gerador externo falhou (%s); usando extrativo", type(exc).__name__)
                path.append(f"gerador:{self.generator_name}:erro")
                text = ""
        if not text:
            text, citations = self._extractive(question, hits)
        if not text or not citations:
            return self._refuse(
                qh, "sem_evidencia", conf, comps, path,
                "Os trechos recuperados não sustentam uma resposta. Encaminhe ao clínico responsável.",
            )
        coverage = self.answer_coverage(question, citations)
        if coverage < self.config.min_answer_coverage:
            refused = self._refuse(
                qh, "resposta_nao_cobre_pergunta", conf, comps, path,
                "Os trechos encontrados não tratam do que foi perguntado. "
                "Encaminhe a dúvida ao clínico responsável.",
            )
            refused.answer_coverage = round(coverage, 4)
            return refused
        rep = check_faithfulness(text, contexts)
        if rep.hallucinated:
            return self._refuse(
                qh, "falha_fidelidade", conf, comps, path,
                "A resposta montada não passou na checagem de fidelidade. Encaminhe ao clínico responsável.",
            )
        return RagAnswer(
            question_hash=qh,
            status="answered",
            answer=text,
            citations=citations,
            confidence=conf,
            confidence_components=comps,
            refusal_reason=None,
            fallback_path=path,
            generator=gen_name,
            faithfulness=rep.to_dict(),
            answer_coverage=round(coverage, 4),
        )
