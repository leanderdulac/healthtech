"""Onda 2: motor oficial de risco de internação e elegibilidade (migração 019).

Dados 100% fictícios. Vetores conforme RISK_ELIGIBILITY_BACKEND_CONTRACT.md.
"""

from __future__ import annotations

import base64
import itertools
import os
from pathlib import Path

import pytest
from app.security import field_crypto
from sqlalchemy import text

from src.acs import store
from src.acs.risk import RISK_BOOLEAN_FIELDS, calculate_hospitalization_risk
from src.ops import operational_patients as op
from tests.test_acs_api import _h
from tests.test_acs_registry_consent import TERR

pytest_plugins = ("tests.test_acs_api",)  # fixture acs_env

MIG019 = (
    Path(__file__).resolve().parents[1] / "saude_responsiva_secure" / "migrations" / "019_acs_risk_eligibility.sql"
)

BOOLS = tuple(RISK_BOOLEAN_FIELDS)


def facts(**over):
    base = {"active_disease_count": 0, "continuous_medication_count": 0, **{f: False for f in BOOLS}}
    base.update(over)
    return base


def _statements(path: Path):
    sql = "\n".join(ln.split("--", 1)[0] for ln in path.read_text(encoding="utf-8").splitlines())
    return [s.strip() for s in sql.split(";") if s.strip()]


def _apply_018(engine):
    with engine.begin() as conn:
        for col in ("caregiver_name", "medications"):
            conn.execute(text(f"ALTER TABLE enrollments ADD COLUMN {col} TEXT"))
    store._ENROLLMENT_HAS_CARE.clear()
    op._ENROLLMENT_HAS_CARE.clear()


@pytest.fixture
def risk_env(acs_env):
    client, engine = acs_env
    _apply_018(engine)
    with engine.begin() as conn:
        for stmt in _statements(MIG019):
            conn.execute(text(stmt.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")))
            conn.execute(text(stmt.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")))  # idempotente
    store._RISK_TABLE_EXISTS.clear()
    yield client, engine
    store._RISK_TABLE_EXISTS.clear()
    store._ENROLLMENT_HAS_CARE.clear()
    op._ENROLLMENT_HAS_CARE.clear()


@pytest.fixture
def encryption_on(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY_ID", "v1")
    monkeypatch.setenv("FIELD_BLIND_INDEX_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.delenv("FIELD_ENCRYPTION_KEYS", raising=False)
    monkeypatch.delenv("FIELD_ENCRYPTION_KMS_KEY", raising=False)
    field_crypto.reset_cache()
    yield
    field_crypto.reset_cache()


def _create(client, idem, **body):
    return client.post("/api/v1/acs/patients", json={"display_name": "Paciente Fictício Risco", **TERR, **body},
                       headers=_h(idem=idem))


# ------------------------------------------------------------------ motor puro

def test_contract_example():
    r = calculate_hospitalization_risk(facts(active_disease_count=3, heart_failure=True, continuous_medication_count=6))
    assert r["risk_score"] == 11 and r["risk_level"] == "HIGH" and r["eligibility_status"] == "ELIGIBLE"
    assert r["eligibility_reason"] == "HIGH_OR_CRITICAL_HOSPITALIZATION_RISK"
    assert [d["code"] for d in r["risk_drivers"]] == ["MULTIMORBIDITY", "HEART_OR_HEPATIC_FAILURE", "POLYPHARMACY"]
    assert r["rule_version"] == "next2u-hospitalization-risk-v1"


def test_all_1024_combinations_match_contract():
    points = {
        "MULTIMORBIDITY": 5, "COGNITIVE_OR_MENTAL_DISORDER": 4, "HEART_OR_HEPATIC_FAILURE": 4,
        "ACTIVE_OR_TREATED_NEOPLASM": 3, "COPD_OR_CHRONIC_KIDNEY_DISEASE": 3,
        "UNCONTROLLED_DIABETES_OR_CORONARY_DISEASE": 2, "REDUCED_MOBILITY": 1, "POLYPHARMACY": 2,
        "RECENT_HOSPITALIZATION": 3, "SOCIAL_VULNERABILITY": 3,
    }
    groups = [
        ("MULTIMORBIDITY", None), ("COGNITIVE_OR_MENTAL_DISORDER", ("cognitive_disorder", "mental_disorder")),
        ("HEART_OR_HEPATIC_FAILURE", ("heart_failure", "hepatic_failure")),
        ("ACTIVE_OR_TREATED_NEOPLASM", ("active_neoplasm", "neoplasm_under_treatment")),
        ("COPD_OR_CHRONIC_KIDNEY_DISEASE", ("copd", "chronic_kidney_disease")),
        ("UNCONTROLLED_DIABETES_OR_CORONARY_DISEASE", ("uncontrolled_diabetes", "coronary_artery_disease")),
        ("REDUCED_MOBILITY", ("reduced_mobility",)), ("POLYPHARMACY", None),
        ("RECENT_HOSPITALIZATION", ("hospitalization_last_6_months",)),
        ("SOCIAL_VULNERABILITY", ("social_isolation", "lives_alone", "no_capable_caregiver")),
    ]
    for combo in itertools.product((False, True), repeat=10):
        data = facts()
        expected = 0
        codes = []
        for on, (code, fields) in zip(combo, groups):
            if not on:
                continue
            expected += points[code]
            codes.append(code)
            if code == "MULTIMORBIDITY":
                data["active_disease_count"] = 3
            elif code == "POLYPHARMACY":
                data["continuous_medication_count"] = 6
            else:
                for f in fields:
                    data[f] = True
        r = calculate_hospitalization_risk(data)
        assert r["risk_score"] == expected
        assert [d["code"] for d in r["risk_drivers"]] == codes
        assert sum(d["points"] for d in r["risk_drivers"]) == expected
        level = "LOW" if expected <= 5 else "MODERATE" if expected <= 10 else "HIGH" if expected <= 15 else "CRITICAL"
        assert r["risk_level"] == level
        eligible = expected >= 11
        assert r["eligibility_status"] == ("ELIGIBLE" if eligible else "NOT_ELIGIBLE")
        assert r["eligibility_reason"] == (
            "HIGH_OR_CRITICAL_HOSPITALIZATION_RISK" if eligible else "RISK_BELOW_ELIGIBILITY_THRESHOLD")
    assert calculate_hospitalization_risk(facts(**{f: True for f in BOOLS}, active_disease_count=9,
                                               continuous_medication_count=9))["risk_score"] == 30


# ------------------------------------------------------------------ API

def test_create_with_risk_input_returns_official_assessment_everywhere(risk_env):
    client, _ = risk_env
    r = _create(client, "RISK-CREATE-0001", risk_input=facts(active_disease_count=3, heart_failure=True,
                                                           continuous_medication_count=6))
    assert r.status_code == 201, r.text
    a = r.json()["risk_assessment"]
    pid = r.json()["patient_id"]
    assert a["risk_score"] == 11 and a["risk_level"] == "HIGH" and a["eligibility_status"] == "ELIGIBLE"
    assert a["risk_rule_version"] == "next2u-hospitalization-risk-v1" and a["registry_version"] == 1
    assert a["evaluated_at"].endswith("Z") and a["facts_source"] == "ACS_TABLET"
    assert client.get(f"/api/v1/acs/patients/{pid}", headers=_h()).json()["risk_assessment"] == a
    listed = next(p for p in client.get("/api/v1/acs/patients", headers=_h()).json()["items"] if p["patient_id"] == pid)
    assert listed["risk_assessment"] == a
    assert op.get_patient(pid)["risk_assessment"] == a
    from fastapi.testclient import TestClient

    from src.api_server import app

    res = TestClient(app).get(f"/api/v1/patients/{pid}", headers={"X-API-Key": "ht_read_test_key_32chars_long_token"})
    assert res.status_code == 200, res.text
    assert res.json()["risk_assessment"] == a


def test_bands_via_api(risk_env):
    client, _ = risk_env
    cases = [
        (facts(), 0, "LOW", "NOT_ELIGIBLE"),
        (facts(reduced_mobility=True, heart_failure=True), 5, "LOW", "NOT_ELIGIBLE"),
        (facts(active_disease_count=3, reduced_mobility=True), 6, "MODERATE", "NOT_ELIGIBLE"),
        (facts(active_disease_count=3, heart_failure=True, reduced_mobility=True), 10, "MODERATE", "NOT_ELIGIBLE"),
        (facts(active_disease_count=3, heart_failure=True, continuous_medication_count=6), 11, "HIGH", "ELIGIBLE"),
        (facts(active_disease_count=3, cognitive_disorder=True, heart_failure=True, continuous_medication_count=6), 15,
         "HIGH", "ELIGIBLE"),
        (facts(active_disease_count=3, cognitive_disorder=True, heart_failure=True, active_neoplasm=True), 16,
         "CRITICAL", "ELIGIBLE"),
    ]
    for i, (ri, score, level, elig) in enumerate(cases):
        r = _create(client, f"RISK-BAND-000{i}", risk_input=ri)
        assert r.status_code == 201, r.text
        a = r.json()["risk_assessment"]
        assert (a["risk_score"], a["risk_level"], a["eligibility_status"]) == (score, level, elig), (i, a)


def test_patch_recalculates_and_keeps_history(risk_env):
    client, engine = risk_env
    pid = _create(client, "RISK-PATCH-0001", risk_input=facts()).json()["patient_id"]
    r = client.patch(f"/api/v1/acs/patients/{pid}",
                     json={"risk_input": facts(active_disease_count=3, heart_failure=True, active_neoplasm=True,
                                              copd=True)},
                     headers=_h(idem="RISK-PATCH-0002", **{"If-Match": '"1"'}))
    assert r.status_code == 200, r.text
    a = r.json()["risk_assessment"]
    assert a["risk_score"] == 15 and a["risk_level"] == "HIGH" and a["registry_version"] == 2
    # PATCH sem risk_input mantém a última avaliação oficial.
    r = client.patch(f"/api/v1/acs/patients/{pid}", json={"display_name": "Paciente Fictício Risco 2"},
                     headers=_h(idem="RISK-PATCH-0003", **{"If-Match": '"2"'}))
    assert r.status_code == 200, r.text
    assert r.json()["risk_assessment"] == a
    with engine.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM acs_patient_risk_assessments WHERE patient_id = :p"), {"p": pid}).scalar_one()
    assert n == 2  # histórico preservado
    assert op.get_patient(pid)["risk_assessment"] == a


def test_old_client_without_risk_input_gets_null(risk_env):
    client, _ = risk_env
    r = _create(client, "RISK-OLD-0001", phone="21999990000", diseases=["Hipertensão arterial"], programs=[],
                isolation_social=False)
    assert r.status_code == 201, r.text
    assert r.json()["risk_assessment"] is None
    pid = r.json()["patient_id"]
    assert client.get(f"/api/v1/acs/patients/{pid}", headers=_h()).json()["risk_assessment"] is None
    assert op.get_patient(pid)["risk_assessment"] is None


def test_client_cannot_forge_score_or_send_invalid_facts(risk_env):
    client, engine = risk_env
    for i, forged in enumerate(({"risk_score": 30}, {"risk_level": "CRITICAL"}, {"risk_assessment": {"risk_score": 30}},
                                {"eligibility_status": "ELIGIBLE"})):
        r = _create(client, f"RISK-FORGE-000{i}", risk_input=facts(), **forged)
        assert r.status_code == 422, (forged, r.text)
        r = _create(client, f"RISK-FORGE-100{i}", **forged)
        assert r.status_code == 422, (forged, r.text)
    bad_inputs = [
        {k: v for k, v in facts().items() if k != "copd"},          # ausente
        facts(copd=None), facts(copd="false"), facts(copd=1),
        facts(active_disease_count=-1), facts(active_disease_count=1.5), facts(active_disease_count="3"),
        facts(active_disease_count=True), {**facts(), "risk_score": 30},
    ]
    for i, bad in enumerate(bad_inputs):
        r = _create(client, f"RISK-BAD-00{i:02d}", risk_input=bad)
        assert r.status_code == 422, (bad, r.text)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM acs_patient_risk_assessments")).scalar_one() == 0


def test_facts_and_assessment_encrypted_at_rest(risk_env, encryption_on):
    client, engine = risk_env
    r = _create(client, "RISK-ENC-0001", risk_input=facts(heart_failure=True, social_isolation=True))
    assert r.status_code == 201, r.text
    with engine.connect() as conn:
        row = conn.execute(text("SELECT risk_input, assessment FROM acs_patient_risk_assessments")).fetchone()
    assert row[0].startswith("enc1:") and "heart_failure" not in row[0]
    assert row[1].startswith("enc1:") and "risk_score" not in row[1]
    assert r.json()["risk_assessment"]["risk_score"] == 7
    assert op.get_patient(r.json()["patient_id"])["risk_assessment"]["risk_score"] == 7


def test_without_migration_old_clients_work_and_risk_input_fails_closed(acs_env):
    client, _engine = acs_env
    store._RISK_TABLE_EXISTS.clear()
    r = _create(client, "RISK-NOMIG-01")
    assert r.status_code == 201, r.text
    assert r.json()["risk_assessment"] is None
    r = _create(client, "RISK-NOMIG-02", risk_input=facts())
    assert r.status_code == 503 and r.json()["detail"]["error_code"] == "ACS_RISK_SCHEMA_MISSING"
    store._RISK_TABLE_EXISTS.clear()
