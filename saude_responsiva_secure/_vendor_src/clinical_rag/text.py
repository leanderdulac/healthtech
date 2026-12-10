"""Normalização de texto em português para busca lexical e checagens de fidelidade.

Puro Python. Sem dependência de NLTK para rodar no CI e na imagem secure.
"""

from __future__ import annotations

import re
import unicodedata

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.,][0-9]+)?")
_SENT_RE = re.compile(r"(?<=[.!?;])\s+(?=[A-ZÁÉÍÓÚÂÊÔÃÕÇ0-9\"(\[])")
_NUMBER_RE = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)(?![\w])")

STOPWORDS = frozenset(
    """
    a o as os um uma uns umas de do da dos das no na nos nas em por para pra pelo pela pelos pelas
    com sem sob sobre entre ate apos ante e ou mas nem que se como quando onde qual quais quem cujo
    cuja este esta estes estas esse essa esses essas aquele aquela isto isso aquilo ele ela eles elas
    eu tu voce voces nos vos me te lhe lhes meu minha seu sua seus suas nosso nossa ao aos a as
    ser sao foi era sera seja sejam estar esta estao estava ter tem tinha havera ha deve devem pode podem
    nao sim muito mais menos tambem ja ainda so apenas cada todo toda todos todas outro outra outros
    outras mesmo mesma porque pois entao assim isso aqui la quanto quantos quanta quantas
    posso devo fazer faz serve funciona igual existe significa quero saber preciso considera considerado
    considerada consegue conseguem diz dizer vale
    """.split()
)

_SUFFIXES = (
    "amentos", "imentos", "amento", "imento", "amente", "mente", "acoes", "icoes", "acao", "icao",
    "ais", "eis", "oes", "aes", "res", "es", "as", "os", "s", "a", "o", "e",
)


def fold(text: str) -> str:
    """Minúsculas e sem acento."""
    nfkd = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def stem(token: str) -> str:
    """Stemmer leve (sufixos comuns). Números passam intactos."""
    if token[0].isdigit() or len(token) <= 4:
        return token
    for suf in _SUFFIXES:
        if token.endswith(suf) and len(token) - len(suf) >= 4:
            token = token[: -len(suf)]
            break
    # vogal temática final (oximetria/oximetro -> oximetr)
    if len(token) > 5 and token[-1] in "aeio":
        token = token[:-1]
    return token


def raw_tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(fold(text))


def content_terms(text: str) -> list[str]:
    """Termos de conteúdo: sem stopword, com stem. Mantém a ordem e repetições."""
    out = []
    for tok in raw_tokens(text):
        if tok in STOPWORDS or (len(tok) < 2 and not tok.isdigit()):
            continue
        out.append(stem(tok.replace(",", ".")))
    return out


def split_sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    parts = _SENT_RE.split(text)
    return [p.strip() for p in parts if p.strip()]


def numbers_in(text: str) -> set[str]:
    """Números citados no texto, normalizados (vírgula vira ponto)."""
    return {n.replace(",", ".") for n in _NUMBER_RE.findall(text)}
