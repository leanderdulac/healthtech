"""R2 "medida isolada" × predicado (revisão de 10/12/2026).

Trava a decisão documentada em next2u_bases.ISOLATED_READING_POLICY: as 23
regras "isoladas" disparam na 1ª leitura válida e continuam disparando quando
a leitura se repete (a persistência promove estrelas; não apaga o alerta).
"""
import json
from pathlib import Path

import pytest

from src.clinical_intelligence.alert_matrix_rules import AlertMatrixEngine, VitalSnapshot
from src.clinical_intelligence.next2u_bases import ISOLATED_READING_POLICY, PREDICATES
from src.clinical_intelligence.next2u_context import PatientContext

CATALOG = json.loads(
    (Path(__file__).resolve().parents[1] / "data" / "models" / "next2u_expanded_matrix.json").read_text(
        encoding="utf-8"
    )
)
ISOLATED_23 = [7, 8, 11, 12, 13, 14, 15, 22, 23, 26, 27, 30, 31, 42, 44, 52, 53, 57, 58, 59, 61, 70, 94]

BASE = dict(
    pas=120, pad=78, hr=72, spo2=98, temp_c=36.6, glucose_mgdl=100,
    pas_basal=120, pad_basal=78, spo2_basal=98, temp_basal=36.6,
    glucose_basal=100, glucose_prev=100,
)
VECTORS = {
    7: dict(pas=150, pad=95), 8: dict(pas=170, pad=105), 11: dict(pas=135, pad=78),
    12: dict(pas=150, pad=80), 13: dict(pas=130, pad=95), 14: dict(pas=170, pad=90),
    15: dict(pas=150, pad=105), 22: dict(pas=105), 23: dict(pas=95), 26: dict(pas=105),
    27: dict(pas=95), 30: dict(spo2=95.5), 31: dict(spo2=93.5), 42: dict(spo2=92),
    44: dict(spo2=94, spo2_basal=97, spo2_drop_points=3), 52: dict(temp_c=38.5),
    53: dict(temp_c=35.5), 57: dict(temp_c=38.5), 58: dict(temp_c=39.5), 59: dict(temp_c=35.5),
    61: dict(glucose_mgdl=61.5), 70: dict(glucose_mgdl=75), 94: dict(hr=100, rest=True),
}


def _snap(base_id, consecutive):
    return VitalSnapshot(**{**BASE, **VECTORS[base_id], "consecutive_valid": consecutive})


def test_politica_cobre_exatamente_as_23_regras_isoladas():
    assert sorted(ISOLATED_READING_POLICY) == ISOLATED_23
    assert all(len(txt) > 20 for txt in ISOLATED_READING_POLICY.values())


@pytest.mark.parametrize("base_id", ISOLATED_23)
def test_texto_r2_da_regra_diz_isolada(base_id):
    pattern = next(p["original_pattern"] for p in CATALOG["patterns"] if p["base_id"] == base_id)
    assert "isolad" in pattern.lower()


@pytest.mark.parametrize("base_id", ISOLATED_23)
@pytest.mark.parametrize("consecutive", [1, 2])
def test_regra_isolada_dispara_na_primeira_e_na_leitura_repetida(base_id, consecutive):
    snap = _snap(base_id, consecutive)
    assert PREDICATES[base_id](snap)
    hits = [h.rule_id for h in AlertMatrixEngine().evaluate(snap).hits]
    assert f"n2u_{base_id:03d}" in hits


@pytest.mark.parametrize("persistent, isolated, vec", [
    (43, 30, dict(spo2=95.5)),
    (69, 61, dict(glucose_mgdl=61.5)),
    (71, 70, dict(glucose_mgdl=75)),
])
def test_irma_persistente_so_dispara_com_duas_leituras_e_vence(persistent, isolated, vec):
    one = VitalSnapshot(**{**BASE, **vec, "consecutive_valid": 1})
    two = VitalSnapshot(**{**BASE, **vec, "consecutive_valid": 2})
    assert not PREDICATES[persistent](one)
    assert PREDICATES[persistent](two)
    res = AlertMatrixEngine().evaluate(two)
    assert f"n2u_{persistent:03d}" in [h.rule_id for h in res.hits]
    assert f"n2u_{isolated:03d}" in [h.rule_id for h in res.hits]


def test_n2u_007_persistencia_promove_e_nao_apaga():
    """'Persistente' no nome de n2u_007: a persistência sobe ★→★★ (variante R2 com confirmação)."""
    ctx = PatientContext(diseases=["hf", "ckd"], confirmation_or_persistence=True)  # escore 7 = moderado
    res = AlertMatrixEngine().evaluate(_snap(7, 2), context=ctx)
    assert res.primary_rule_id == "n2u_007"
    assert res.risk_band == "moderado"
    assert res.stars == 2
    sem_persistencia = AlertMatrixEngine().evaluate(
        _snap(7, 1), context=PatientContext(diseases=["hf", "ckd"])
    )
    assert sem_persistencia.primary_rule_id == "n2u_007"
    assert sem_persistencia.stars == 1


def test_nenhuma_regra_isolada_e_critica():
    from src.clinical_intelligence.alert_matrix_rules import ALERT_RULES

    sev = {r["rule_id"]: r["severity"] for r in ALERT_RULES}
    assert all(sev[f"n2u_{b:03d}"] != "critico" for b in ISOLATED_23)
