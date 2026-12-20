"""Vínculo operacional relógio↔paciente ACS: lista sem PII, bind/unbind e /latest imediato."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

os.environ["APP_MODE"] = "secure"
os.environ["AUTH_DISABLED"] = "false"
os.environ["ENVIRONMENT"] = "development"
os.environ.setdefault("SECRET_SALT", "test-salt-not-for-production-use-32b")

from app.config import get_settings  # noqa: E402

get_settings.cache_clear()

from app.main import create_app  # noqa: E402
from app.services import telemetry_store  # noqa: E402
from src.ops import operational_patients as op  # noqa: E402
from src.ops.device_patient_overrides import clear_memory  # noqa: E402

ADMIN = {"X-API-Key": "ht_admin_test_key_32chars_long_token"}
READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
WRITE = {"X-API-Key": "ht_care_write_test_key_32chars_token"}
INGEST = {"X-API-Key": "ht_ingest_test_key_32chars_long_token"}

DEVICE = "AA:BB:CC:11:22:99"
APP_PATIENT = "PAT-APP-MARIA1"
ACS_PATIENT = "PAT-ABCDEF0123456789ABCD"


@pytest.fixture
def client(tmp_path):
    telemetry_store.clear_all()
    clear_memory()
    engine = create_engine(f"sqlite:///{tmp_path / 'enroll.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT)"))
        conn.execute(
            text("INSERT INTO enrollments (patient_id, display_name) VALUES (:p, :n)"),
            {"p": ACS_PATIENT, "n": "Paciente Ficticio ACS"},
        )
    previous = getattr(op, "_engine", None)
    op.set_engine(engine)
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    op.set_engine(previous)
    telemetry_store.clear_all()
    clear_memory()
    engine.dispose()


def _ingest(client: TestClient, patient_id: str = APP_PATIENT):
    response = client.post(
        "/api/v1/wearables/ingest",
        headers=INGEST,
        json={
            "patient_id": patient_id,
            "device_id": DEVICE,
            "heart_rate": 74.0,
            "spo2": 97.0,
            "ingest_source": "companion_manual",
            "device_model": "VE30",
            "watch_battery_pct": 81,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_unlinked_list_has_no_pii_and_latest_404_before_bind(client: TestClient):
    _ingest(client)
    missing = client.get(f"/api/v1/wearables/patient/{ACS_PATIENT}/latest", headers=READ)
    assert missing.status_code == 404

    listed = client.get("/api/v1/wearables/devices/unlinked", headers=READ)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    match = next(row for row in body["devices"] if row["device_id"] == DEVICE)
    assert match["link_status"] == "unlinked"
    assert match["reading_patient_id"] == APP_PATIENT
    blob = listed.text
    for secret in ("Paciente Ficticio ACS", "Maria", "98888", "display_name", "phone"):
        assert secret not in blob
    assert "heart_rate" not in match
    assert "spo2" not in match


def test_bind_makes_latest_visible_without_rewriting_history(client: TestClient):
    _ingest(client)
    denied = client.put(
        f"/api/v1/wearables/devices/{DEVICE}/link",
        headers=READ,
        json={"patient_id": ACS_PATIENT},
    )
    assert denied.status_code == 403

    unknown = client.put(
        f"/api/v1/wearables/devices/{DEVICE}/link",
        headers=WRITE,
        json={"patient_id": "PAT-DOES-NOT-EXIST"},
    )
    assert unknown.status_code == 404

    bound = client.put(
        f"/api/v1/wearables/devices/{DEVICE}/link",
        headers=WRITE,
        json={"patient_id": ACS_PATIENT, "motivo": "ops_prontuario_link"},
    )
    assert bound.status_code == 200, bound.text
    assert bound.json()["link"]["patient_id"] == ACS_PATIENT
    assert "***" in (bound.json()["link"].get("created_by") or "")

    latest = client.get(f"/api/v1/wearables/patient/{ACS_PATIENT}/latest", headers=READ)
    assert latest.status_code == 200, latest.text
    assert latest.json()["patient_id"] == ACS_PATIENT
    assert latest.json()["device_id"] == DEVICE
    assert latest.json().get("reported_patient_id") == APP_PATIENT

    history = client.get(f"/api/v1/wearables/patient/{ACS_PATIENT}/history", headers=READ)
    assert history.status_code == 200
    assert history.json()["records"][-1]["device_id"] == DEVICE

    listed = client.get("/api/v1/wearables/devices/unlinked?status=all", headers=WRITE)
    assert listed.status_code == 200
    match = next(row for row in listed.json()["devices"] if row["device_id"] == DEVICE)
    assert match["linked_to_enrollment"] is True
    assert match["override_patient_id"] == ACS_PATIENT

    removed = client.delete(f"/api/v1/wearables/devices/{DEVICE}/link", headers=ADMIN)
    assert removed.status_code == 200
    gone = client.get(f"/api/v1/wearables/patient/{ACS_PATIENT}/latest", headers=READ)
    assert gone.status_code == 404
