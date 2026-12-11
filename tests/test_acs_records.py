"""API do ACS: internação/alta e vínculo informativo de profissionais (migração 011).

Dados 100% fictícios (pacientes PAT-T*, CPFs inventados). Sem Auth0 real.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from sqlalchemy import text

from src.acs import records
from tests.test_acs_api import SUB_A, SUB_B, _count, _h, _sqlite_ddl, _token, acs_env  # noqa: F401  (fixture)

MIGRATION_011 = (
    Path(__file__).resolve().parents[1] / "saude_responsiva_secure" / "migrations" / "011_acs_hospitalizations_professionals.sql"
)
ADMIT = {"patient_id": "PAT-T1", "hospital_label": "Hospital Fictício Central", "unit_label": "Clínica médica",
         "admission_reason": "Dispneia informada", "diagnoses": "ICC informada"}
DISCHARGE = {"current_state": "Estável", "symptoms": "Sem queixas", "ac_classification": "AC-2",
             "medication_update_notes": "Furosemida mantida"}
PRO = {"display_name": "Joana Fictícia", "cpf": "123.456.789-01", "mother_name": "Mãe Fictícia", "phone": "(31) 99999-0000",
       "role": "Enfermeiro", "employment": "Efetivo", "cnes": "1234567", "ine": "0000123456"}


@pytest.fixture
def env(acs_env):
    client, engine = acs_env
    with engine.begin() as conn:
        for stmt in _sqlite_ddl(MIGRATION_011.read_text(encoding="utf-8")):
            conn.execute(text(stmt))
    return client, engine


# ------------------------------------------------------------------ internação / alta


def test_hospitalization_lifecycle_idempotent_and_encrypted_columns(env):
    client, engine = env
    r1 = client.post("/api/v1/acs/hospitalizations", json=ADMIT, headers=_h(idem="ACS-HOSP-START-0001"))
    assert r1.status_code == 201, r1.text
    body = r1.json()
    hid = body["hospitalization_id"]
    assert hid.startswith("HOS-") and body["status"] == "HOSPITALIZED" and body["microarea_id"] == "ma-01"
    assert body["hospital_label"] == ADMIT["hospital_label"] and body["discharged_at"] is None
    replay = client.post("/api/v1/acs/hospitalizations", json=ADMIT, headers=_h(idem="ACS-HOSP-START-0001"))
    assert replay.status_code == 201 and replay.json()["hospitalization_id"] == hid
    assert replay.headers["Idempotent-Replayed"] == "true"
    # Segunda internação aberta para o mesmo paciente é recusada.
    again = client.post("/api/v1/acs/hospitalizations", json=ADMIT, headers=_h(idem="ACS-HOSP-START-0002"))
    assert again.status_code == 409 and again.json()["detail"]["error_code"] == "ACS_HOSPITALIZATION_ALREADY_OPEN"

    listed = client.get("/api/v1/acs/hospitalizations?patient_id=PAT-T1", headers=_h()).json()
    assert listed["total"] == 1 and listed["items"][0]["hospitalization_id"] == hid

    d1 = client.post(f"/api/v1/acs/hospitalizations/{hid}/discharge", json=DISCHARGE, headers=_h(idem="ACS-HOSP-DIS-0001"))
    assert d1.status_code == 200, d1.text
    assert d1.json()["status"] == "DISCHARGED" and d1.json()["discharged_at"] and d1.json()["ac_classification"] == "AC-2"
    d2 = client.post(f"/api/v1/acs/hospitalizations/{hid}/discharge", json=DISCHARGE, headers=_h(idem="ACS-HOSP-DIS-0002"))
    assert d2.status_code == 409 and d2.json()["detail"]["error_code"] == "ACS_HOSPITALIZATION_STATE_CONFLICT"
    # Após a alta, nova internação é permitida (histórico preservado).
    r3 = client.post("/api/v1/acs/hospitalizations", json=ADMIT, headers=_h(idem="ACS-HOSP-START-0003"))
    assert r3.status_code == 201
    assert client.get("/api/v1/acs/hospitalizations?patient_id=PAT-T1", headers=_h()).json()["total"] == 2
    assert _count(engine, "SELECT COUNT(*) FROM acs_audit_events WHERE action = 'hospitalization.discharge'") == 1


def test_hospitalization_rejects_client_risk_score_and_requires_hospital(env):
    client, _ = env
    r = client.post("/api/v1/acs/hospitalizations", json={**ADMIT, "hospital_label": "  "}, headers=_h(idem="ACS-HOSP-START-0101"))
    assert r.status_code == 400 and r.json()["detail"]["error_code"] == "ACS_HOSPITAL_REQUIRED"
    hid = client.post("/api/v1/acs/hospitalizations", json=ADMIT, headers=_h(idem="ACS-HOSP-START-0102")).json()["hospitalization_id"]
    r = client.post(f"/api/v1/acs/hospitalizations/{hid}/discharge", json={**DISCHARGE, "risk_at_discharge": {"risk_score": 9}},
                    headers=_h(idem="ACS-HOSP-DIS-0102"))
    assert r.status_code == 422


def test_hospitalization_territory_is_enforced(env):
    client, engine = env
    # PAT-B1 é da ma-02 (Bruno): Ana não interna nem enxerga.
    r = client.post("/api/v1/acs/hospitalizations", json={**ADMIT, "patient_id": "PAT-B1"}, headers=_h(idem="ACS-HOSP-START-0201"))
    assert r.status_code == 404 and r.json()["detail"]["error_code"] == "ACS_PATIENT_NOT_FOUND"
    hid = client.post("/api/v1/acs/hospitalizations", json={**ADMIT, "patient_id": "PAT-B1"},
                      headers=_h(SUB_B, idem="ACS-HOSP-START-0202")).json()["hospitalization_id"]
    assert client.get("/api/v1/acs/hospitalizations", headers=_h()).json()["total"] == 0
    r = client.post(f"/api/v1/acs/hospitalizations/{hid}/discharge", json=DISCHARGE, headers=_h(idem="ACS-HOSP-DIS-0202"))
    assert r.status_code == 404 and r.json()["detail"]["error_code"] == "ACS_HOSPITALIZATION_NOT_FOUND"
    assert _count(engine, "SELECT COUNT(*) FROM acs_hospitalizations WHERE status = 'HOSPITALIZED'") == 1


def test_hospitalization_and_professional_data_not_in_logs(env, caplog):
    client, engine = env
    caplog.set_level(logging.DEBUG)
    client.post("/api/v1/acs/hospitalizations", json=ADMIT, headers=_h(idem="ACS-HOSP-START-LOG1"))
    client.post("/api/v1/acs/professionals", json=PRO, headers=_h(idem="ACS-PRO-SAVE-LOG1"))
    for secret in ("Hospital Fictício", "ICC informada", "Joana Fictícia", "12345678901", "Mãe Fictícia", SUB_A):
        assert secret not in caplog.text
    assert "acs_audit action=hospitalization.start outcome=ok" in caplog.text
    assert "acs_audit action=professional.create outcome=ok" in caplog.text
    with engine.connect() as conn:
        refs = [r[0] for r in conn.execute(text("SELECT cpf_ref FROM acs_team_professionals")).fetchall()]
    assert refs and all("12345678901" not in r for r in refs)


# ------------------------------------------------------------------ profissionais


def test_professional_is_informational_link_without_access(env):
    client, engine = env
    r = client.post("/api/v1/acs/professionals", json=PRO, headers=_h(idem="ACS-PRO-SAVE-0001"))
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["kind"] == "INFORMATIONAL_LINK" and p["access_granted"] is False
    assert p["ubs_id"] == "ubs-1" and p["municipality_id"] == "mun-a"
    assert p["cpf_masked"] == "***.***.*89-01" and "cpf" not in p
    assert p["phone"] == "31999990000" and p["version"] == 1
    # Nenhuma lotação, convite ou papel nasce do cadastro.
    assert _count(engine, "SELECT COUNT(*) FROM acs_assignments") == 2
    dup = client.post("/api/v1/acs/professionals", json={**PRO, "display_name": "Outra"}, headers=_h(idem="ACS-PRO-SAVE-0002"))
    assert dup.status_code == 409 and dup.json()["detail"]["error_code"] == "ACS_PROFESSIONAL_DUPLICATE"
    # Campos de acesso não fazem parte do contrato.
    for extra in ({"email": "x@example.org"}, {"capabilities": ["patient:read"]}, {"auth0_sub": "auth0|x"}):
        r = client.post("/api/v1/acs/professionals", json={**PRO, **extra}, headers=_h(idem="ACS-PRO-SAVE-0003"))
        assert r.status_code == 422


def test_professional_scope_is_ubs_of_assignment(env):
    client, _ = env
    pid = client.post("/api/v1/acs/professionals", json=PRO, headers=_h(idem="ACS-PRO-SAVE-0101")).json()["professional_id"]
    # Bruno está na mesma UBS (outra microárea): enxerga a equipe da UBS.
    assert client.get("/api/v1/acs/professionals", headers=_h(SUB_B)).json()["total"] == 1
    r = client.post("/api/v1/acs/professionals", json={**PRO, "cpf": "98765432100", "municipality_id": "mun-b", "ubs_id": "ubs-9"},
                    headers=_h(idem="ACS-PRO-SAVE-0102"))
    assert r.status_code == 403 and r.json()["detail"]["error_code"] == "ACS_TERRITORY_FORBIDDEN"
    assert pid.startswith("PRO-")


def test_professional_patch_requires_if_match_and_keeps_cpf(env):
    client, _ = env
    created = client.post("/api/v1/acs/professionals", json=PRO, headers=_h(idem="ACS-PRO-SAVE-0201")).json()
    pid = created["professional_id"]
    url = f"/api/v1/acs/professionals/{pid}"
    r = client.patch(url, json={"phone": "31988887777"}, headers=_h(idem="ACS-PRO-SAVE-0202"))
    assert r.status_code == 428
    r = client.patch(url, json={"phone": "31988887777", "role": "Médico"}, headers=_h(idem="ACS-PRO-SAVE-0203", **{"If-Match": '"1"'}))
    assert r.status_code == 200, r.text
    assert r.json()["phone"] == "31988887777" and r.json()["role"] == "Médico" and r.json()["version"] == 2
    assert r.json()["cpf_masked"] == created["cpf_masked"]
    r = client.patch(url, json={"phone": "31977776666"}, headers=_h(idem="ACS-PRO-SAVE-0204", **{"If-Match": '"1"'}))
    assert r.status_code == 409 and r.json()["detail"]["error_code"] == "ACS_PROFESSIONAL_VERSION_CONFLICT"
    r = client.patch(url, json={"cpf": "11122233344"}, headers=_h(idem="ACS-PRO-SAVE-0205", **{"If-Match": '"2"'}))
    assert r.status_code == 422


def test_routes_require_acs_bearer(env):
    client, _ = env
    for method, path in (("get", "/api/v1/acs/hospitalizations"), ("get", "/api/v1/acs/professionals")):
        assert getattr(client, method)(path).status_code == 401
    assert client.get("/api/v1/acs/professionals", headers={"Authorization": f"Bearer {_token(roles=())}"}).status_code == 403


def test_mask_cpf():
    assert records.mask_cpf("12345678901") == "***.***.*89-01"
    assert records.mask_cpf("123") == "***"
