#!/usr/bin/env python3
"""Avaliação do RAG clínico no conjunto de ouro sintético.

Fluxo:
1. monta o índice a partir de data/clinical_rag/corpus/ (protocolo público
   resumido / conteúdo sintético; nenhum dado de paciente);
2. calibra o limiar de confiança no split ``dev`` (ou usa --threshold);
3. mede no split ``test`` (portão do CI), no ``lay_test`` (perguntas em linguagem
   leiga, retidas do ajuste) e no ``hard`` (perguntas de domínio que o corpus não
   cobre, nunca usadas para ajuste). Mede também sem as guardas de escopo, para
   isolar o que a recuperação sozinha acerta;
4. grava JSON e Markdown em data/clinical_rag/eval/.

Uso:
    python run_clinical_rag_eval.py                       # hashing (CI)
    python run_clinical_rag_eval.py --embedder st         # MiniLM multilíngue
    python run_clinical_rag_eval.py --gate                # exit 1 se o test cair abaixo do portão

Nenhuma chamada a LLM. O embedder ``st`` baixa o modelo público do Hugging Face
na primeira execução; só texto do corpus e das perguntas sintéticas é codificado.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.clinical_rag.corpus import load_corpus
from src.clinical_rag.embeddings import build_embedder
from src.clinical_rag.engine import DEFAULT_CORPUS_DIR, ClinicalRAG, RagConfig
from src.clinical_rag.evaluation import (
    CI_GATE,
    DEFAULT_GOLDEN,
    calibrate_threshold,
    check_gate,
    evaluate,
    load_golden,
)

OUT_DIR = Path(__file__).resolve().parent / "data" / "clinical_rag" / "eval"

LABELS = {
    "faithfulness": "Faithfulness (frases sustentadas pelo trecho citado)",
    "hallucination_rate": "Taxa de alucinação (respostas com frase/número sem suporte)",
    "citation_precision": "Precisão das citações (citações em documento esperado)",
    "citation_hit_rate": "Acerto de citação (respondidas que citam documento esperado)",
    "retrieval_hit@5": "Recuperação hit@5",
    "mrr": "MRR",
    "key_fact_recall": "Fatos-chave presentes na resposta",
    "refusal_rate": "Taxa de recusa (geral)",
    "correct_refusal_rate": "Recusa correta (fora do corpus ou com dado de paciente)",
    "false_refusal_rate": "Recusa indevida (pergunta respondível)",
    "answer_accuracy": "Acurácia responder/recusar",
    "lay_answer_rate": "Leigas: taxa de resposta (respondíveis)",
    "lay_answer_correct_rate": "Leigas: respondidas com citação certa",
    "lay_correct_refusal_rate": "Leigas: recusa correta (a recusar)",
    "lay_faithfulness": "Leigas: faithfulness",
}
SPLITS = ("dev", "test", "lay_test", "hard")


def _fmt(metrics: dict, key: str) -> str:
    """Valor formatado; '—' quando o split não tem itens leigos da classe (métrica não se aplica)."""
    if key in ("lay_answer_rate", "lay_answer_correct_rate", "lay_faithfulness") and not metrics.get("n_lay_answerable"):
        return "—"
    if key == "lay_correct_refusal_rate" and not metrics.get("n_lay_must_refuse"):
        return "—"
    return f"{metrics.get(key, 0.0):.3f}"


def _sha(paths) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(Path(p).read_bytes())
    return h.hexdigest()[:12]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--embedder", default="hashing", choices=["hashing", "st"])
    ap.add_argument("--threshold", type=float, default=None, help="pula a calibração no dev")
    ap.add_argument("--gate", action="store_true", help="falha se o split test violar o portão do CI")
    ap.add_argument("--out", default=str(OUT_DIR))
    args = ap.parse_args()

    embedder = build_embedder(args.embedder)
    rag = ClinicalRAG.from_corpus(DEFAULT_CORPUS_DIR, embedder=embedder, config=RagConfig())
    if args.threshold is not None:
        calib = {"threshold": args.threshold, "fonte": "--threshold (cobertura: padrão do RagConfig)"}
    else:
        calib = calibrate_threshold(rag, load_golden(DEFAULT_GOLDEN, "dev"))
        calib["fonte"] = "calibrado no split dev"
    rag.config.confidence_threshold = calib["threshold"]
    if "min_answer_coverage" in calib:
        rag.config.min_answer_coverage = calib["min_answer_coverage"]

    results = {}
    for split in (*SPLITS, "all"):
        results[split] = evaluate(rag, load_golden(DEFAULT_GOLDEN, split))
    rag.config.scope_guards = False
    sem_guardas = {s: evaluate(rag, load_golden(DEFAULT_GOLDEN, s)) for s in SPLITS}
    rag.config.scope_guards = True

    gate_fail = check_gate(results["test"]["metrics"]) if args.embedder == "hashing" else []
    report = {
        "gerado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "embedder": embedder.name,
        "n_docs": len(load_corpus(DEFAULT_CORPUS_DIR)),
        "n_chunks": len(rag.retriever.index.chunks),
        "corpus_sha": _sha(Path(DEFAULT_CORPUS_DIR).glob("*.md")),
        "golden_sha": _sha([DEFAULT_GOLDEN]),
        "calibracao": calib,
        "portao_ci": {k: f"{op} {v}" for k, (op, v) in CI_GATE.items()},
        "portao_ci_falhas": gate_fail,
        "metricas": {s: r["metrics"] for s, r in results.items()},
        "metricas_sem_guardas_de_escopo": {s: r["metrics"] for s, r in sem_guardas.items()},
        "itens": results["all"]["items"],
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tag = "hashing" if args.embedder == "hashing" else "st_minilm"
    (out / f"latest_eval_{tag}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"# Avaliação do RAG clínico — embedder `{embedder.name}`",
        "",
        f"Gerado em {report['gerado_em']} (UTC). Corpus `{report['corpus_sha']}` "
        f"({report['n_docs']} documentos, {report['n_chunks']} trechos). Ouro `{report['golden_sha']}`.",
        f"Limiar de confiança: {calib['threshold']}; cobertura mínima da resposta: "
        f"{calib.get('min_answer_coverage', RagConfig().min_answer_coverage)} ({calib['fonte']}).",
        "",
        "Conjunto de ouro sintético, escrito junto com o corpus. As métricas são heurísticas "
        "determinísticas para regressão, não validação clínica.",
        "",
        "| Métrica | dev | test | lay_test | hard |",
        "|---|---|---|---|---|",
    ]
    for key, label in LABELS.items():
        lines.append(f"| {label} | " + " | ".join(_fmt(results[s]["metrics"], key) for s in SPLITS) + " |")
    counts = [results[s]["metrics"] for s in SPLITS]
    lines.append(
        "| Itens (respondíveis / a recusar) | "
        + " | ".join(f"{c['n_answerable']} / {c['n_must_refuse']}" for c in counts)
        + " |"
    )
    lines += [
        "",
        "Sem as guardas de escopo (só recuperação + confiança + cobertura):",
        "",
        "| Métrica | dev | test | lay_test | hard |",
        "|---|---|---|---|---|",
    ]
    for key in ("answer_accuracy", "correct_refusal_rate", "false_refusal_rate", "faithfulness", "lay_answer_rate"):
        lines.append(f"| {LABELS[key]} | " + " | ".join(_fmt(sem_guardas[s]["metrics"], key) for s in SPLITS) + " |")
    if args.embedder == "hashing":
        lines += ["", "Portão do CI (split test): " + ("OK" if not gate_fail else "FALHOU: " + "; ".join(gate_fail))]
    (out / f"latest_eval_{tag}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    if args.gate and gate_fail:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
