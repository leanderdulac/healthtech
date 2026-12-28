"""GET de detalhe devolve linked_device_id e risk_input sem migração nova."""

from __future__ import annotations

from fastapi.testclient import TestClient

from src.acs.risk import RISK_INPUT_FIELDS
from src.ops import device_patient_overrides as overrides
from tests.test_acs_api import _h
from tests.test_acs_registry_consent import TERR
from tests.test_acs_risk_eligibility import facts, risk_env  # noqa: F401

READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
WRITE = {"X-API-Key": "ht_care_write_test_key_32chars_token"}
DEVICE = "AA:BB:CC:11:22:99"


def test_get_patient_returns_linked_device_and_risk_input(risk_env):
    client, _engine = risk_env
    payload = facts(active_disease_count=2, continuous_medication_count=3, heart_failure=True)
    created = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Ficticio Detalhe", "risk_input": payload, "device_id": DEVICE, **TERR},
        headers=_h(idem="DETAIL-READ-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    assert created.json()["linked_device_id"] == DEVICE
    assert created.json()["risk_input"] == payload
    assert set(created.json()["risk_input"]) == set(RISK_INPUT_FIELDS)

    detail = client.get(f"/api/v1/acs/patients/{pid}", headers=_h())
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["linked_device_id"] == DEVICE
    assert body["risk_input"] == payload
    assert body["risk_assessment"]["risk_rule_version"] == "next2u-hospitalization-risk-v1"
    assert "evaluated_by" not in (body["risk_input"] or {})

    listed = next(p for p in client.get("/api/v1/acs/patients", headers=_h()).json()["items"] if p["patient_id"] == pid)
    assert "risk_input" not in listed
    assert "linked_device_id" not in listed

    from app.main import create_app

    operational = TestClient(create_app()).get(f"/api/v1/patients/{pid}", headers=READ)
    assert operational.status_code == 200, operational.text
    assert operational.json()["linked_device_id"] == DEVICE
    assert operational.json()["risk_input"] == payload


def test_get_patient_without_device_or_risk_returns_null(risk_env):
    client, _engine = risk_env
    overrides.clear_memory()
    created = client.post(
        "/api/v1/acs/patients",
        json={"display_name": "Paciente Ficticio Sem Extra", **TERR},
        headers=_h(idem="DETAIL-READ-0002"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    detail = client.get(f"/api/v1/acs/patients/{pid}", headers=_h()).json()
    assert detail["linked_device_id"] is None
    assert detail["risk_input"] is None
