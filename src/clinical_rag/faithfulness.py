"""Checagem de fidelidade (faithfulness) e alucinação de uma resposta citada.

Heurística determinística, sem LLM juiz:

- a resposta é dividida em frases; cada frase precisa citar ao menos um trecho
  ``[n]`` que esteja no contexto recuperado;
- a frase é "sustentada" se >= ``min_support`` dos seus termos de conteúdo
  aparecem no(s) trecho(s) citado(s) **e** todo número da frase aparece no trecho
  (número inventado é a alucinação mais perigosa em texto clínico).

Serve para avaliar o gerador extrativo padrão e, se um dia entrar um gerador por
LLM, para barrar a resposta dele antes de chegar ao clínico.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .text import content_terms, numbers_in, split_sentences

_CIT_RE = re.compile(r"\[(\d+)\]")


@dataclass
class SentenceCheck:
    sentence: str
    citations: list[int]
    support: float
    missing_numbers: list[str]
    invalid_citations: list[int]
    supported: bool


@dataclass
class FaithfulnessReport:
    sentences: list[SentenceCheck] = field(default_factory=list)

    @property
    def score(self) -> float:
        if not self.sentences:
            return 0.0
        return sum(s.supported for s in self.sentences) / len(self.sentences)

    @property
    def hallucinated(self) -> bool:
        return any(not s.supported for s in self.sentences)

    @property
    def cited_indices(self) -> set[int]:
        return {c for s in self.sentences for c in s.citations if c not in s.invalid_citations}

    def to_dict(self) -> dict:
        return {
            "score": round(self.score, 4),
            "hallucinated": self.hallucinated,
            "unsupported": [s.sentence for s in self.sentences if not s.supported],
        }


def check_faithfulness(answer: str, contexts: dict[int, str], min_support: float = 0.8) -> FaithfulnessReport:
    """``contexts``: número da citação → texto do trecho citado."""
    report = FaithfulnessReport()
    for sent in split_sentences(answer):
        cites = [int(c) for c in _CIT_RE.findall(sent)]
        clean = _CIT_RE.sub("", sent).strip()
        if not content_terms(clean):
            continue
        invalid = [c for c in cites if c not in contexts]
        valid = [c for c in cites if c in contexts]
        ctx_text = " ".join(contexts[c] for c in valid)
        ctx_terms = set(content_terms(ctx_text))
        terms = content_terms(clean)
        support = sum(1 for t in terms if t in ctx_terms) / len(terms) if terms else 0.0
        missing = sorted(numbers_in(clean) - numbers_in(ctx_text))
        ok = bool(valid) and not invalid and support >= min_support and not missing
        report.sentences.append(
            SentenceCheck(
                sentence=clean,
                citations=cites,
                support=round(support, 4),
                missing_numbers=missing,
                invalid_citations=invalid,
                supported=ok,
            )
        )
    return report
