"""
Extensões do motor Next2U fora dos 158 alertas-base: frequência respiratória
(FR) e idade.

As regras daqui entram no catálogo DEPOIS de n2u_158. Como a precedência
desempata pela ordem do catálogo, elas nunca tomam o lugar de uma regra-base
de mesma gravidade (os 75 principais travados em tests/test_r3_principal.py
não mudam).

Frequência respiratória — cortes do NEWS2
-----------------------------------------
Royal College of Physicians. National Early Warning Score (NEWS) 2:
Standardising the assessment of acute-illness severity in the NHS.
Updated report of a working party. London: RCP, 2017 (Chart 1).

    FR ≤8          → 3 pontos   → fr_001 crítico (★★★)
    FR 9–11        → 1 ponto    → fr_003 leve (★)
    FR 12–20       → 0          → sem alerta
    FR 21–24       → 2 pontos   → fr_002 moderado (★★)
    FR ≥25         → 3 pontos   → fr_001 crítico (★★★)

No NEWS2, 3 pontos num único parâmetro já pede resposta urgente; por isso
FR ≤8 ou ≥25 é crítico sozinho. Sem FR na leitura (resp_rate=None) nenhuma
dessas regras dispara.

Idade — modificador conservador
-------------------------------
A idade só promove ou sensibiliza; nunca rebaixa nem cria alerta crítico
sozinha. Sem idade cadastrada, nada muda.

1. id_001 — febre em pessoa idosa (≥65 anos): temperatura 37,8–38,0 °C.
   High KP, Bradley SF, Gravenstein S, et al. Clinical practice guideline for
   the evaluation of fever and infection in older adult residents of
   long-term care facilities: 2008 update by the Infectious Diseases Society
   of America. Clin Infect Dis. 2009;48(2):149-171. Define febre no idoso como
   temperatura oral única >37,8 °C (o idoso costuma ter resposta febril
   atenuada). Os alertas de febre da matriz começam em 38,1 °C; esta regra
   cobre a faixa 37,8–38,0 °C só para ≥65 anos, como ★ (vigilância).

2. Promoção ★ → ★★ para ≥65 anos nos perfis:
   - 5 (hipoglicemia): American Diabetes Association. Standards of Care in
     Diabetes—2026, seção 13 (Older Adults) e seção 6 (Glycemic Goals and
     Hypoglycemia): idosos têm maior risco de hipoglicemia e de desfechos
     graves (quedas, arritmia, internação). É a Referência 1 do documento
     técnico Next2U.
   - 12 (queda, síncope ou imobilidade): Montero-Odasso M, et al. World
     guidelines for falls prevention and management for older adults: a global
     initiative. Age Ageing. 2022;51(9):afac205 — pessoa ≥65 anos com queda ou
     suspeita de queda é de risco e deve ter avaliação dirigida; American
     Geriatrics Society Beers Criteria 2023 (Referência 3 do documento) para os
     medicamentos que aumentam esse risco.
   A promoção não passa de ★★ e não mexe em ★★ ou ★★★.

Idade não ajusta cortes de PA para baixo (diretrizes SBC 2020 / SBGG admitem
metas menos rígidas em idosos frágeis, mas isso reduziria alertas — fora do
escopo de um modificador conservador).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from src.clinical_intelligence.alert_matrix_rules import VitalSnapshot
from src.clinical_intelligence.next2u_context import EXTENSION_RULE_MAP

Pred = Callable[[VitalSnapshot], bool]

AGE_OLDER_ADULT = 65.0

NEWS2_REFERENCE = (
    "Royal College of Physicians. National Early Warning Score (NEWS) 2. "
    "London: RCP, 2017 (Chart 1 — frequência respiratória)."
)
IDSA_FEVER_OLDER_REFERENCE = (
    "High KP et al. IDSA guideline for evaluation of fever and infection in older "
    "adult residents of long-term care facilities. Clin Infect Dis. 2009;48:149-171."
)
ADA_OLDER_REFERENCE = (
    "American Diabetes Association. Standards of Care in Diabetes—2026, "
    "seções 6 e 13 (hipoglicemia em idosos)."
)
FALLS_OLDER_REFERENCE = (
    "Montero-Odasso M et al. World guidelines for falls prevention and management "
    "for older adults. Age Ageing. 2022;51(9):afac205."
)


def _rr(v: VitalSnapshot) -> Optional[float]:
    rr = getattr(v, "resp_rate", None)
    if rr is None:
        return None
    try:
        value = float(rr)
    except (TypeError, ValueError):
        return None
    return value if value == value else None  # NaN → None


def _fr_critical(v: VitalSnapshot) -> bool:
    rr = _rr(v)
    return rr is not None and (rr <= 8 or rr >= 25)


def _fr_high(v: VitalSnapshot) -> bool:
    rr = _rr(v)
    return rr is not None and 20 < rr < 25


def _fr_low(v: VitalSnapshot) -> bool:
    rr = _rr(v)
    return rr is not None and 8 < rr < 12


def _older_adult(v: VitalSnapshot) -> bool:
    age = getattr(v, "age_years", None)
    return age is not None and age >= AGE_OLDER_ADULT


def _fever_older_adult(v: VitalSnapshot) -> bool:
    return _older_adult(v) and v.temp_c is not None and 37.8 <= v.temp_c < 38.1


EXTENSION_RULES: List[Dict[str, Any]] = [
    {
        "rule_id": "fr_001",
        "category": "respiratoria",
        "severity": "critico",
        "name": "Possível insuficiência ou depressão respiratória (FR ≤8 ou ≥25 irpm)",
        "predicate": _fr_critical,
        "reference": NEWS2_REFERENCE,
    },
    {
        "rule_id": "fr_002",
        "category": "respiratoria",
        "severity": "moderado",
        "name": "Possível taquipneia (FR 21–24 irpm)",
        "predicate": _fr_high,
        "reference": NEWS2_REFERENCE,
    },
    {
        "rule_id": "fr_003",
        "category": "respiratoria",
        "severity": "leve",
        "name": "Possível bradipneia leve (FR 9–11 irpm)",
        "predicate": _fr_low,
        "reference": NEWS2_REFERENCE,
    },
    {
        "rule_id": "id_001",
        "category": "temperatura",
        "severity": "leve",
        "name": "Possível febre em pessoa idosa (≥65 anos, 37,8–38,0 °C)",
        "predicate": _fever_older_adult,
        "reference": IDSA_FEVER_OLDER_REFERENCE,
    },
]

for _rule in EXTENSION_RULES:
    _profile, _base = EXTENSION_RULE_MAP[_rule["rule_id"]]
    _rule["next2u_base"] = _base
    _rule["profile_id"] = _profile


# perfil → referência da promoção por idade
AGE_PROMOTION_PROFILES: Dict[int, str] = {
    5: ADA_OLDER_REFERENCE,
    12: FALLS_OLDER_REFERENCE,
}


def build_extension_rules() -> List[Dict[str, Any]]:
    return [dict(r) for r in EXTENSION_RULES]


def age_promoted_stars(stars: int, profile_id: int, age_years: Optional[float]) -> int:
    """★ → ★★ para ≥65 anos nos perfis 5 e 12. Nunca devolve menos que ``stars``."""
    if age_years is None or age_years < AGE_OLDER_ADULT:
        return stars
    if profile_id in AGE_PROMOTION_PROFILES and stars == 1:
        return 2
    return stars
