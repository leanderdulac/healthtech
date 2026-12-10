"""Gabarito R3 (Leandro, 12/10/2026) + 24 bases aceitas pelo Leandro em 10/12/2026:
alerta principal nos 75 casos-base com conflito (51 da R3 + 24 novas)."""
import json
from pathlib import Path

import pytest

from src.clinical_intelligence.alert_matrix_rules import AlertMatrixEngine, VitalSnapshot

CASES = json.loads((Path(__file__).parent / "fixtures" / "r3_principal_gabarito.json").read_text(encoding="utf-8"))

ACEITE_24 = "Aceita pelo Leandro em 10/12/2026"
BASES_ACEITAS_10_12 = [
    "n2u_028", "n2u_029", "n2u_044", "n2u_050", "n2u_065", "n2u_066", "n2u_080", "n2u_086",
    "n2u_093", "n2u_105", "n2u_107", "n2u_108", "n2u_112", "n2u_119", "n2u_129", "n2u_130",
    "n2u_133", "n2u_137", "n2u_149", "n2u_152", "n2u_155", "n2u_156", "n2u_157", "n2u_158",
]


@pytest.mark.parametrize("base_rule", sorted(CASES))
def test_principal_segue_gabarito_r3(base_rule):
    case = CASES[base_rule]
    res = AlertMatrixEngine().evaluate(VitalSnapshot(**case["vitals"]))
    hit_ids = [h.rule_id for h in res.hits]
    assert base_rule in hit_ids, "o alerta-base da R2 precisa continuar disparando"
    assert res.primary_rule_id == case["principal"]
    assert res.max_severity == case["gravidade"]


def test_gabarito_tem_75_casos():
    assert len(CASES) == 75


def test_24_bases_aceitas_em_10_12_2026_estao_no_gabarito():
    aceitas = sorted(k for k, v in CASES.items() if str(v.get("aceite", "")).startswith(ACEITE_24))
    assert aceitas == sorted(BASES_ACEITAS_10_12)
    assert len(CASES) - len(aceitas) == 51, "os 51 casos da R3 (12/10/2026) continuam no gabarito"
