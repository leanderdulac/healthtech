"""Frequência respiratória (NEWS2) e idade como modificador conservador."""
from datetime import date

import pytest

from src.clinical_intelligence.alert_ingest import assess_ingest_alerts, vitals_from_ingest_context
from src.clinical_intelligence.alert_matrix_rules import ALERT_RULES, AlertMatrixEngine, VitalSnapshot
from src.clinical_intelligence.next2u_context import PatientContext, parse_age_years
from src.clinical_intelligence.next2u_extensions import (
    EXTENSION_RULES,
    NEWS2_REFERENCE,
    age_promoted_stars,
)

NORMAL = dict(pas=120, pad=78, hr=72, spo2=98, temp_c=36.6, glucose_mgdl=100)
FR_RULES = {"fr_001", "fr_002", "fr_003"}


def _eval(context=None, **kw):
    return AlertMatrixEngine().evaluate(VitalSnapshot(**{**NORMAL, **kw}), context=context)


def _ids(res):
    return [h.rule_id for h in res.hits]


# ---------------------------------------------------------------- catálogo
def test_extensoes_entram_depois_dos_158_alertas_base():
    ids = [r["rule_id"] for r in ALERT_RULES]
    assert ids[:158] == [f"n2u_{i:03d}" for i in range(1, 159)]
    assert ids[158:] == ["fr_001", "fr_002", "fr_003", "id_001"]


def test_regras_fr_citam_news2():
    for rule in EXTENSION_RULES:
        if rule["rule_id"] in FR_RULES:
            assert rule["reference"] == NEWS2_REFERENCE
            assert "NEWS" in rule["reference"]


# ---------------------------------------------------------------- FR
@pytest.mark.parametrize("rr, expected, severity", [
    (4, "fr_001", "critico"), (8, "fr_001", "critico"), (8.4, "fr_003", "leve"),
    (9, "fr_003", "leve"), (11, "fr_003", "leve"), (11.9, "fr_003", "leve"),
    (12, None, None), (16, None, None), (20, None, None),
    (20.5, "fr_002", "moderado"), (21, "fr_002", "moderado"), (24, "fr_002", "moderado"),
    (25, "fr_001", "critico"), (40, "fr_001", "critico"),
])
def test_cortes_news2(rr, expected, severity):
    res = _eval(resp_rate=rr)
    fr_hits = [h for h in res.hits if h.rule_id in FR_RULES]
    if expected is None:
        assert fr_hits == []
        assert not res.is_true_alert
    else:
        assert [h.rule_id for h in fr_hits] == [expected]
        assert res.primary_rule_id == expected
        assert res.max_severity == severity


@pytest.mark.parametrize("rr", [None, float("nan"), "abc"])
def test_sem_fr_nenhuma_regra_de_fr_dispara_nem_quebra(rr):
    res = _eval(resp_rate=rr)
    assert not set(_ids(res)) & FR_RULES
    assert not res.is_true_alert


def test_fr_critica_sozinha_vira_tres_estrelas_com_contexto():
    res = _eval(context=PatientContext(), resp_rate=30)
    assert res.primary_rule_id == "fr_001"
    assert res.stars == 3
    assert res.next2u_id == "201.x"  # fora do catálogo de 971: sem variante R2


def test_fr_nao_toma_desempate_de_regra_base():
    res = _eval(resp_rate=30, spo2=88)  # n2u_034 crítico + fr_001 crítico
    assert {"n2u_034", "fr_001"} <= set(_ids(res))
    assert res.primary_rule_id == "n2u_034"


def test_fr_moderada_promove_alerta_leve_isolado():
    res = _eval(resp_rate=22, spo2=95.5)  # n2u_030 leve + fr_002 moderado
    assert res.primary_rule_id == "fr_002"
    assert res.max_severity == "moderado"


def test_ingest_le_fr_do_payload():
    vitals, meta = vitals_from_ingest_context(
        heart_rate=80, spo2=97, skin_temp=36.5, raw_telemetry={"respiratory_rate": 26}
    )
    assert vitals.resp_rate == 26
    alerts = assess_ingest_alerts(
        heart_rate=80, spo2=97, skin_temp=36.5, phantom={},
        raw_telemetry={"respiratory_rate": 26, "ingest_source": "ble_hband"}, rules_only=True,
    )
    assert alerts["primary_rule_id"] == "fr_001"
    assert alerts["is_true_alert"] is True


def test_ingest_rejeita_fr_fora_de_faixa_e_nao_alerta():
    vitals, meta = vitals_from_ingest_context(
        heart_rate=80, spo2=97, skin_temp=36.5, raw_telemetry={"respiratory_rate": 75}
    )
    assert vitals.resp_rate is None
    assert any(r["field"] == "resp_rate" for r in meta["rejected"])


def test_ingest_sem_fr_fica_igual():
    vitals, _ = vitals_from_ingest_context(heart_rate=80, spo2=97, skin_temp=36.5, raw_telemetry={})
    assert vitals.resp_rate is None
    assert vitals.to_reading_dict()["resp_rate"] is None


def test_schema_aceita_fr_opcional():
    from saude_responsiva_secure.app.models.schemas import WearableTelemetryRequest
    from pydantic import ValidationError

    ok = WearableTelemetryRequest(patient_id="PAT-SYNTH-1", heart_rate=80, respiratory_rate=18)
    assert ok.respiratory_rate == 18
    assert WearableTelemetryRequest(patient_id="PAT-SYNTH-1", heart_rate=80).respiratory_rate is None
    with pytest.raises(ValidationError):
        WearableTelemetryRequest(patient_id="PAT-SYNTH-1", heart_rate=80, respiratory_rate=70)


# ---------------------------------------------------------------- idade
def test_parse_idade():
    today = date(2026, 12, 10)
    assert parse_age_years({"age_years": 70}) == 70
    assert parse_age_years({"idade": "81"}) == 81
    assert parse_age_years({"birth_date": "1950-12-11"}, today=today) == 75
    assert parse_age_years({"birth_date": "1950-12-10"}, today=today) == 76
    assert parse_age_years({"data_nascimento": "não sei"}) is None
    assert parse_age_years({"age_years": 150}) is None
    assert parse_age_years({"age_years": -1}) is None
    assert parse_age_years({}) is None
    assert parse_age_years({"age": 70}, allow_generic_keys=False) is None


def test_contexto_do_payload_traz_idade_so_em_chave_explicita():
    assert PatientContext.from_payload({"patient_context": {"age": 72}}).age_years == 72
    assert PatientContext.from_payload({"clinical_context": {"birth_date": "1940-01-01"}}).age_years >= 85
    assert PatientContext.from_payload({"age_years": 68}).age_years == 68
    # "age" solto no topo do payload de telemetria não é idade do paciente
    assert PatientContext.from_payload({"age": 300}).age_years is None
    assert PatientContext.from_payload({"age": 70}).age_years is None
    assert PatientContext.from_payload({}).age_years is None


@pytest.mark.parametrize("age, temp, fires", [
    (70, 37.9, True), (65, 37.8, True), (64, 37.9, False), (None, 37.9, False),
    (70, 37.7, False), (70, 38.1, False),
])
def test_febre_em_idoso_id_001(age, temp, fires):
    ctx = PatientContext(age_years=age)
    res = _eval(context=ctx, temp_c=temp)
    assert ("id_001" in _ids(res)) is fires
    if fires:
        assert res.primary_rule_id == "id_001"
        assert res.stars == 1


def test_febre_classica_continua_regra_base_em_idoso():
    res = _eval(context=PatientContext(age_years=80), temp_c=38.5)
    assert res.primary_rule_id == "n2u_052"
    assert "id_001" not in _ids(res)


def test_idade_promove_hipoglicemia_leve():
    sem = _eval(context=PatientContext(), glucose_mgdl=75)
    com = _eval(context=PatientContext(age_years=70), glucose_mgdl=75)
    assert sem.primary_rule_id == com.primary_rule_id == "n2u_070"
    assert sem.stars == 1
    assert com.stars == 2
    assert com.max_severity == "moderado"
    assert com.care_pathway["acs_hours"] == 48
    assert com.next2u_id == sem.next2u_id  # variante do catálogo não muda
    assert any("≥65" in n for n in com.clinical_notes)


def test_idade_promove_alerta_leve_de_queda():
    sem = _eval(context=PatientContext(), steps_drop_pct=45)
    com = _eval(context=PatientContext(age_years=78), steps_drop_pct=45)
    assert sem.primary_rule_id == com.primary_rule_id == "n2u_145"
    assert (sem.stars, com.stars) == (1, 2)


def test_idade_nunca_rebaixa_nem_mexe_em_critico():
    for age in (None, 30, 70, 95):
        res = _eval(context=PatientContext(age_years=age), glucose_mgdl=45)
        assert res.stars == 3
        assert res.max_severity == "critico"


def test_idade_nao_promove_fora_dos_perfis_5_e_12():
    res = _eval(context=PatientContext(age_years=85), pas=135)
    assert res.primary_rule_id == "n2u_011"
    assert res.stars == 1


@pytest.mark.parametrize("stars", [1, 2, 3])
@pytest.mark.parametrize("profile", range(1, 13))
@pytest.mark.parametrize("age", [None, 20, 64, 65, 90])
def test_promocao_por_idade_so_sobe(stars, profile, age):
    out = age_promoted_stars(stars, profile, age)
    assert out >= stars
    assert out <= max(stars, 2)


def test_sem_idade_nada_muda_nos_casos_base_r3():
    import json
    from pathlib import Path

    cases = json.loads((Path(__file__).parent / "fixtures" / "r3_principal_gabarito.json").read_text(encoding="utf-8"))
    for base, case in cases.items():
        a = AlertMatrixEngine().evaluate(VitalSnapshot(**case["vitals"]), context=PatientContext())
        b = AlertMatrixEngine().evaluate(VitalSnapshot(**case["vitals"]), context=PatientContext(age_years=None))
        assert (a.primary_rule_id, a.stars, a.next2u_id) == (b.primary_rule_id, b.stars, b.next2u_id)


def test_engine_nao_altera_snapshot_do_chamador():
    snap = VitalSnapshot(**{**NORMAL, "temp_c": 37.9})
    AlertMatrixEngine().evaluate(snap, context=PatientContext(age_years=70))
    assert snap.age_years is None


def test_frame_guarda_fr_medida_e_ignora_fora_de_faixa():
    from saude_responsiva_secure.app.services.signal_core import _measured_raw

    kw = dict(heart_rate=80, hrv_rmssd=None, hrv_score=None, skin_measured=None,
              spo2=None, activity=None, systolic=None, diastolic=None)
    assert _measured_raw({"respiratory_rate": 18}, **kw)["respiratory_rate"] == 18
    assert "respiratory_rate" not in _measured_raw({"respiratory_rate": 90}, **kw)
    assert "respiratory_rate" not in _measured_raw({}, **kw)
