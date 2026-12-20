"""Onda 1: nome do cuidador/responsável e medicamentos do cadastro do ACS (migração 018).

Dados 100% fictícios. Cobre criação com e sem os campos (retrocompatibilidade com ACS 1.1.6),
PATCH, leitura pela API do ACS (lista e detalhe) e por GET /api/v1/patients/{id}, e cifra em repouso.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest
from app.security import field_crypto
from sqlalchemy import text

from src.acs import store
from src.ops import operational_patients as op
from tests.test_acs_api import _h
from tests.test_acs_registry_consent import TERR

pytest_plugins = ("tests.test_acs_api",)  # fixture acs_env

MIG018 = (
    Path(__file__).resolve().parents[1]
    / "saude_responsiva_secure" / "migrations" / "018_acs_caregiver_name_and_medications.sql"
)

MEDS = [{"name": "Losartana 50 mg", "dosage": "1 comprimido pela manhã"}, {"name": "Metformina 850 mg", "dosage": "1 após o almoço"}]


def _apply_018(engine) -> None:
    sql = "\n".join(ln.split("--", 1)[0] for ln in MIG018.read_text(encoding="utf-8").splitlines())
    with engine.begin() as conn:
        for stmt in (s.strip() for s in sql.split(";")):
            if stmt:
                conn.execute(text(stmt.replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN")))
    store._ENROLLMENT_HAS_CARE.clear()
    op._ENROLLMENT_HAS_CARE.clear()


@pytest.fixture
def care_env(acs_env):
    client, engine = acs_env
    _apply_018(engine)
    yield client, engine
    store._ENROLLMENT_HAS_CARE.clear()
    op._ENROLLMENT_HAS_CARE.clear()


@pytest.fixture
def encryption_on(monkeypatch):
    key = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", key)
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY_ID", "v1")
    monkeypatch.setenv("FIELD_BLIND_INDEX_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.delenv("FIELD_ENCRYPTION_KEYS", raising=False)
    monkeypatch.delenv("FIELD_ENCRYPTION_KMS_KEY", raising=False)
    field_crypto.reset_cache()
    yield
    field_crypto.reset_cache()


def _raw(engine, pid):
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT caregiver_name, medications FROM enrollments WHERE patient_id = :p"), {"p": pid}
        ).fetchone()
    return row[0], row[1]


def test_migration_is_additive_and_idempotent():
    sql = MIG018.read_text(encoding="utf-8")
    assert sum(1 for ln in sql.splitlines() if ln.startswith("ALTER TABLE") and "ADD COLUMN IF NOT EXISTS" in ln) == 2
    assert "DROP" not in "\n".join(ln for ln in sql.splitlines() if not ln.strip().startswith("--")).upper()


def test_create_with_caregiver_and_medications_roundtrip(care_env):
    client, _engine = care_env
    r = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Fictício A", "caregiver_name": "  Cuidadora Fictícia ", "medications": MEDS, **TERR},
        headers=_h(idem="CARE-CREATE-0001"),
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["caregiver_name"] == "Cuidadora Fictícia"
    assert body["medications"] == MEDS
    pid = body["patient_id"]
    detail = client.get(f"/api/v1/acs/patients/{pid}", headers=_h()).json()
    assert detail["caregiver_name"] == "Cuidadora Fictícia" and detail["medications"] == MEDS
    listed = next(p for p in client.get("/api/v1/acs/patients", headers=_h()).json()["items"] if p["patient_id"] == pid)
    assert listed["caregiver_name"] == "Cuidadora Fictícia" and listed["medications"] == MEDS
    web = op.get_patient(pid)
    assert web["caregiver_name"] == "Cuidadora Fictícia" and web["medications"] == MEDS


def test_old_client_without_new_fields_still_works(care_env):
    client, engine = care_env
    # Payload igual ao do ACS 1.1.6.
    r = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Fictício Antigo", "phone": "21999990000", "caregiver_phone": None,
              "diseases": ["Hipertensão arterial"], "programs": [], "isolation_social": False, **TERR},
        headers=_h(idem="CARE-OLD-0001"),
    )
    assert r.status_code == 201, r.text
    pid = r.json()["patient_id"]
    assert r.json()["caregiver_name"] is None and r.json()["medications"] is None
    assert _raw(engine, pid) == (None, None)
    upd = client.patch(
        f"/api/v1/acs/patients/{pid}", json={"phone": "21999990001"}, headers=_h(idem="CARE-OLD-0002", **{"If-Match": '"1"'})
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["caregiver_name"] is None and upd.json()["medications"] is None


def test_patch_sets_keeps_and_clears(care_env):
    client, _ = care_env
    pid = client.post(
        "/api/v1/acs/patients", json={"display_name": "Paciente Fictício B", **TERR}, headers=_h(idem="CARE-PATCH-0001")
    ).json()["patient_id"]
    r = client.patch(
        f"/api/v1/acs/patients/{pid}",
        json={"caregiver_name": "Responsável Fictício", "medications": [MEDS[0]]},
        headers=_h(idem="CARE-PATCH-0002", **{"If-Match": '"1"'}),
    )
    assert r.status_code == 200, r.text
    assert r.json()["caregiver_name"] == "Responsável Fictício" and r.json()["medications"] == [MEDS[0]]
    # PATCH sem os campos não apaga.
    r = client.patch(
        f"/api/v1/acs/patients/{pid}", json={"display_name": "Paciente Fictício B2"},
        headers=_h(idem="CARE-PATCH-0003", **{"If-Match": '"2"'}),
    )
    assert r.status_code == 200, r.text
    assert r.json()["caregiver_name"] == "Responsável Fictício" and r.json()["medications"] == [MEDS[0]]
    # Lista vazia informada fica []; nome vazio limpa.
    r = client.patch(
        f"/api/v1/acs/patients/{pid}", json={"caregiver_name": "", "medications": []},
        headers=_h(idem="CARE-PATCH-0004", **{"If-Match": '"3"'}),
    )
    assert r.status_code == 200, r.text
    assert r.json()["caregiver_name"] is None and r.json()["medications"] == []
    assert op.get_patient(pid)["medications"] == []


def test_blank_medication_rows_are_dropped_and_invalid_shapes_rejected(care_env):
    client, _ = care_env
    r = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Fictício C", "medications": [{"name": "", "dosage": ""}, *MEDS], **TERR},
        headers=_h(idem="CARE-BLANK-0001"),
    )
    assert r.status_code == 201, r.text
    assert r.json()["medications"] == MEDS
    for i, bad in enumerate((["Losartana"], [{"name": "X", "dose": "1"}], "Losartana", [{"name": "x" * 201}])):
        r = client.post(
            "/api/v1/acs/patients", json={"display_name": "Paciente Fictício D", "medications": bad, **TERR},
            headers=_h(idem=f"CARE-BAD-000{i}"),
        )
        assert r.status_code == 422, (bad, r.text)


def test_stored_encrypted_at_rest(care_env, encryption_on):
    client, engine = care_env
    r = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Fictício E", "caregiver_name": "Cuidadora Sigilosa", "medications": MEDS, **TERR},
        headers=_h(idem="CARE-ENC-0001"),
    )
    assert r.status_code == 201, r.text
    pid = r.json()["patient_id"]
    raw_name, raw_meds = _raw(engine, pid)
    assert raw_name.startswith("enc1:") and "Sigilosa" not in raw_name
    assert raw_meds.startswith("enc1:") and "Losartana" not in raw_meds and "Metformina" not in raw_meds
    detail = client.get(f"/api/v1/acs/patients/{pid}", headers=_h()).json()
    assert detail["caregiver_name"] == "Cuidadora Sigilosa" and detail["medications"] == MEDS
    web = op.get_patient(pid)
    assert web["caregiver_name"] == "Cuidadora Sigilosa" and web["medications"] == MEDS


def test_without_migration_old_clients_work_and_new_fields_fail_closed(acs_env):
    client, _engine = acs_env
    store._ENROLLMENT_HAS_CARE.clear()
    op._ENROLLMENT_HAS_CARE.clear()
    r = client.post(
        "/api/v1/acs/patients", json={"display_name": "Paciente Fictício F", **TERR}, headers=_h(idem="CARE-NOMIG-01")
    )
    assert r.status_code == 201, r.text
    pid = r.json()["patient_id"]
    assert "caregiver_name" not in r.json()
    assert client.get(f"/api/v1/acs/patients/{pid}", headers=_h()).status_code == 200
    assert "medications" not in op.get_patient(pid)
    r = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Fictício G", "caregiver_name": "Alguém", **TERR},
        headers=_h(idem="CARE-NOMIG-02"),
    )
    assert r.status_code == 503 and r.json()["detail"]["error_code"] == "ACS_CARE_SCHEMA_MISSING"
    store._ENROLLMENT_HAS_CARE.clear()
    op._ENROLLMENT_HAS_CARE.clear()


def test_web_patient_detail_route_returns_new_fields(care_env):
    client, _engine = care_env
    pid = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Fictício H", "caregiver_name": "Cuidador H", "medications": MEDS, **TERR},
        headers=_h(idem="CARE-WEB-0001"),
    ).json()["patient_id"]
    from fastapi.testclient import TestClient

    from src.api_server import app

    res = TestClient(app).get(f"/api/v1/patients/{pid}", headers={"X-API-Key": "ht_read_test_key_32chars_long_token"})
    if res.status_code in (401, 403):
        pytest.skip(f"chave de leitura de teste não configurada neste ambiente ({res.status_code})")
    assert res.status_code == 200, res.text
    assert res.json()["caregiver_name"] == "Cuidador H" and res.json()["medications"] == MEDS
