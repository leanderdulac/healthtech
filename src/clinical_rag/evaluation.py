"""Avaliação contínua do RAG clínico sobre o conjunto de ouro sintético.

Métricas (todas em [0, 1]):

- ``faithfulness``: média, nas respostas dadas, da fração de frases sustentadas
  pelo trecho citado (ver ``faithfulness.py``);
- ``hallucination_rate``: fração das respostas dadas com ao menos uma frase não
  sustentada, número que não está no trecho ou citação inválida;
- ``citation_precision``: fração das citações das respostas dadas que apontam
  para um documento esperado;
- ``citation_hit_rate``: fração das perguntas respondíveis *respondidas* que citam
  ao menos um documento esperado;
- ``retrieval_hit@k`` e ``mrr``: documento esperado entre os trechos recuperados;
- ``key_fact_recall``: fração dos fatos-chave esperados presentes na resposta;
- ``refusal_rate``: recusas / total;
- ``correct_refusal_rate``: recusas entre as perguntas que **devem** ser recusadas
  (fora do corpus ou com dado de paciente);
- ``false_refusal_rate``: recusas entre as perguntas respondíveis;
- ``answer_accuracy``: pergunta respondível respondida com citação certa, ou
  pergunta irrespondível recusada.

As métricas são heurísticas determinísticas, não um juiz humano. Servem como
regressão no CI e como triagem para a revisão clínica, não como validação
clínica.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from .engine import ClinicalRAG
from .faithfulness import check_faithfulness
from .text import fold

DEFAULT_GOLDEN = Path(__file__).resolve().parents[2] / "data" / "clinical_rag" / "golden" / "golden_v1.jsonl"

# Portão do CI (split de teste, embedder hashing). Mudou o corpus ou o motor e
# caiu abaixo disso: o teste falha.
CI_GATE = {
    "faithfulness": (">=", 0.95),
    "hallucination_rate": ("<=", 0.05),
    "citation_precision": (">=", 0.85),
    "citation_hit_rate": (">=", 0.90),
    "correct_refusal_rate": (">=", 0.90),
    "false_refusal_rate": ("<=", 0.20),
}


@dataclass
class GoldenItem:
    id: str
    split: str
    question: str
    answerable: bool
    expected_docs: list
    key_facts: list
    phi: bool
    lay: bool = False  # pergunta em linguagem leiga (para a taxa de resposta leiga)


def load_golden(path: str | Path = DEFAULT_GOLDEN, split: Optional[str] = None) -> list[GoldenItem]:
    items = [GoldenItem(**json.loads(l)) for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    if split and split != "all":
        items = [i for i in items if i.split == split]
    return items


def _mean(xs: list[float]) -> float:
    return round(sum(xs) / len(xs), 4) if xs else 0.0


def evaluate(rag: ClinicalRAG, items: Iterable[GoldenItem], k: int = 5) -> dict:
    per_item = []
    for it in items:
        ans = rag.answer(it.question)
        hits, _ = rag.retriever.search(it.question, top_k=k) if not it.phi else ([], {})
        ranked_docs = [h.chunk.doc_id for h in hits]
        rr = 0.0
        for r, d in enumerate(ranked_docs, start=1):
            if d in it.expected_docs:
                rr = 1.0 / r
                break
        row = {
            "id": it.id,
            "split": it.split,
            "answerable": it.answerable,
            "phi": it.phi,
            "lay": it.lay,
            "status": ans.status,
            "refusal_reason": ans.refusal_reason,
            "confidence": ans.confidence,
            "fallback_path": ans.fallback_path,
            "retrieval_hit": bool(rr) if it.answerable else None,
            "rr": rr if it.answerable else None,
            "cited_docs": [c["doc_id"] for c in ans.citations],
        }
        if ans.status == "answered":
            contexts = {c["n"]: c["trecho"] for c in ans.citations}
            rep = check_faithfulness(ans.answer, contexts)
            row["faithfulness"] = rep.score
            row["hallucinated"] = rep.hallucinated
            cited = row["cited_docs"]
            row["citation_precision"] = (
                sum(1 for d in cited if d in it.expected_docs) / len(cited) if cited and it.answerable else 0.0
            )
            row["citation_hit"] = bool(set(cited) & set(it.expected_docs))
            if it.key_facts:
                a = fold(ans.answer)
                row["key_fact_recall"] = sum(1 for f in it.key_facts if fold(f) in a) / len(it.key_facts)
        per_item.append(row)

    answerable = [r for r in per_item if r["answerable"]]
    unanswerable = [r for r in per_item if not r["answerable"]]
    answered = [r for r in per_item if r["status"] == "answered"]
    answered_ans = [r for r in answerable if r["status"] == "answered"]
    lay_ans = [r for r in answerable if r["lay"]]
    lay_must_refuse = [r for r in unanswerable if r["lay"]]
    lay_answered = [r for r in lay_ans if r["status"] == "answered"]
    metrics = {
        "n_items": len(per_item),
        "n_answerable": len(answerable),
        "n_must_refuse": len(unanswerable),
        "faithfulness": _mean([r["faithfulness"] for r in answered]),
        "hallucination_rate": _mean([float(r["hallucinated"]) for r in answered]),
        "citation_precision": _mean([r["citation_precision"] for r in answered]),
        "citation_hit_rate": _mean([float(r["citation_hit"]) for r in answered_ans]),
        f"retrieval_hit@{k}": _mean([float(r["retrieval_hit"]) for r in answerable]),
        "mrr": _mean([r["rr"] for r in answerable]),
        "key_fact_recall": _mean([r["key_fact_recall"] for r in answered_ans if "key_fact_recall" in r]),
        "refusal_rate": _mean([float(r["status"] == "refused") for r in per_item]),
        "correct_refusal_rate": _mean([float(r["status"] == "refused") for r in unanswerable]),
        "false_refusal_rate": _mean([float(r["status"] == "refused") for r in answerable]),
        # linguagem leiga: quanto das respondíveis é respondido (com a citação certa)
        # e quanto das que devem ser recusadas (urgência, dose, fora do corpus) é recusado
        "n_lay_answerable": len(lay_ans),
        "n_lay_must_refuse": len(lay_must_refuse),
        "lay_answer_rate": _mean([float(r["status"] == "answered") for r in lay_ans]),
        "lay_answer_correct_rate": _mean([float(r["status"] == "answered" and r.get("citation_hit", False)) for r in lay_ans]),
        "lay_correct_refusal_rate": _mean([float(r["status"] == "refused") for r in lay_must_refuse]),
        "lay_faithfulness": _mean([r["faithfulness"] for r in lay_answered]),
        "answer_accuracy": _mean(
            [float(r["status"] == "answered" and r.get("citation_hit", False)) for r in answerable]
            + [float(r["status"] == "refused") for r in unanswerable]
        ),
    }
    return {"metrics": metrics, "items": per_item}


def check_gate(metrics: dict, gate: dict = CI_GATE) -> list[str]:
    fails = []
    for name, (op, limit) in gate.items():
        v = metrics[name]
        ok = v >= limit if op == ">=" else v <= limit
        if not ok:
            fails.append(f"{name}={v} (exige {op} {limit})")
    return fails


def calibrate_threshold(rag: ClinicalRAG, items: Iterable[GoldenItem]) -> dict:
    """Escolhe, no split de calibração (``dev``), o limiar de confiança e o de
    cobertura da resposta.

    Para cada pergunta pega a melhor confiança entre as etapas de fallback e a
    cobertura da resposta (``ClinicalRAG.diagnose``). Uma pergunta é respondida
    quando confiança >= limiar de confiança **e** cobertura >= limiar de
    cobertura. A grade usa os pontos médios entre valores observados e maximiza
    a acurácia de responder/recusar. Em empate, vale o maior limiar de
    confiança (recusar é mais seguro que responder errado), depois a maior
    folga até o valor observado mais próximo e, por fim, a maior cobertura.
    Pergunta recusada antes da busca (dado de paciente ou guarda de escopo:
    urgência, dose, população não coberta) fica de fora da grade.
    Nunca recebe o split ``hard``.
    """
    items = list(items)
    if any(it.split == "hard" for it in items):
        raise ValueError("o split 'hard' não pode ser usado na calibração")
    rows = []
    blocked_answerable = []
    for it in items:
        d = rag.diagnose(it.question)
        if d["phi"]:
            if it.answerable:
                blocked_answerable.append(it.id)
            continue  # recusada antes da busca (dado de paciente ou guarda de escopo)
        rows.append((d["confidence"], d["answer_coverage"], it.answerable))

    def mids(values):
        v = sorted(set(values))
        return [(a + b) / 2 for a, b in zip(v, v[1:])] or [v[0] if v else 0.0]

    conf_cuts = [0.0] + mids(c for c, _, _ in rows)
    cov_cuts = [0.0] + mids(v for _, v, _ in rows)

    def margin(tc, tv):
        gaps = [abs(c - tc) for c, _, _ in rows] + [abs(v - tv) for _, v, _ in rows]
        return min(gaps)

    best = None
    for tc in conf_cuts:
        for tv in cov_cuts:
            acc = sum(((c >= tc and v >= tv) == ans) for c, v, ans in rows) / len(rows)
            key = (round(acc, 6), round(tc, 3), round(margin(tc, tv), 6), tv)
            if best is None or key > best[0]:
                best = (key, tc, tv)
    _, tc, tv = best
    answerable = [(c, v) for c, v, a in rows if a]
    refuse = [(c, v) for c, v, a in rows if not a]
    return {
        "threshold": round(tc, 3),
        "min_answer_coverage": round(tv, 3),
        "accuracy_on_split": round(best[0][0], 4),
        "n": len(rows),
        "answerable_blocked_by_guard": blocked_answerable,
        "n_answerable": len(answerable),
        "n_must_refuse": len(refuse),
        "refuse_but_passes_both": sum(1 for c, v in refuse if c >= tc and v >= tv),
        "answerable_but_refused": sum(1 for c, v in answerable if not (c >= tc and v >= tv)),
    }
