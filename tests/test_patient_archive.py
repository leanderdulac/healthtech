"""Arquivamento auditado de cadastro e recadastro do mesmo CPF.

Dados 100% fictícios. SQLite local; a migração 021 entra pelas colunas
garantidas em operational_patients (sem Postgres).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.api_server import app
from src.ops import operational_patients as op
from src.ops.device_link_ops import list_devices_for_link

READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
INGEST = {"X-API-Key": "ht_ingest_test_key_32chars_long_token"}
ADMIN = {"X-API-Key": "ht_admin_test_key_32chars_long_token"}

MIG021 = (
    Path(__file__).resolve().parents[1]
    / "saude_responsiva_secure"
    / "migrations"
    / "021_enrollments_archive.sql"
)

_CREATE_SQL = """
CREATE TABLE enrollments (
    patient_id TEXT PRIMARY KEY,
    display_name TEXT,
    phone TEXT,
    caregiver_phone TEXT,
    programs TEXT,
    diseases TEXT,
    isolation_social INTEGER DEFAULT 0,
    is_demo INTEGER DEFAULT 0,
    municipality_id TEXT,
    ubs_id TEXT,
    microarea_id TEXT,
    created_at TEXT,
    updated_at TEXT
)
"""


@pytest.fixture
def archive_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'archive.db'}")
    with engine.begin() as conn:
        conn.execute(text(_CREATE_SQL))
        conn.execute(
            text(
                "INSERT INTO enrollments (patient_id, display_name, programs, diseases, "
                "municipality_id, ubs_id, microarea_id, created_at, updated_at) "
                "VALUES ('PAT-ARCH-1', 'Paciente Ficticio', '[]', '[]', "
                "'mun-a', 'ubs-1', 'ma-1', '2026-12-01T00:00:00', '2026-12-01T00:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO enrollments (patient_id, display_name, programs, diseases, "
                "municipality_id, ubs_id, microarea_id, created_at, updated_at) "
                "VALUES ('PAT-ARCH-2', 'Outro Ficticio', '[]', '[]', "
                "'mun-a', 'ubs-1', 'ma-1', '2026-12-02T00:00:00', '2026-12-02T00:00:00')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE acs_audit_events ("
                "event_id TEXT PRIMARY KEY, occurred_at TEXT, actor_ref TEXT, action TEXT, "
                "resource_type TEXT, resource_ref TEXT, outcome TEXT)"
            )
        )
    op.set_engine(engine)
    try:
        yield engine
    finally:
        op.reset_engine()
        engine.dispose()


@pytest.fixture
def client():
    return TestClient(app)


def test_migration_021_is_idempotent_and_partial_index():
    sql = MIG021.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ" in sql
    assert "ADD COLUMN IF NOT EXISTS archived_by TEXT" in sql
    assert "ADD COLUMN IF NOT EXISTS archive_reason TEXT" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_enrollments_archived_at" in sql
    assert "WHERE archived_at IS NULL" in sql


def test_archive_unarchive_idempotent_and_list_filter(archive_db, client):
    listed = client.get("/api/v1/patients", headers=ADMIN)
    assert listed.status_code == 200
    ids = {row["patient_id"] for row in listed.json()["items"]}
    assert ids == {"PAT-ARCH-1", "PAT-ARCH-2"}
    sample = next(row for row in listed.json()["items"] if row["patient_id"] == "PAT-ARCH-1")
    assert sample["archived"] is False
    assert sample["archived_at"] is None
    assert sample["archive_reason"] is None

    denied = client.post("/api/v1/patients/PAT-ARCH-1/archive", headers=READ, json={})
    assert denied.status_code == 403
    ingest = client.post("/api/v1/patients/PAT-ARCH-1/archive", headers=INGEST, json={})
    assert ingest.status_code == 403
    missing_auth = client.post("/api/v1/patients/PAT-ARCH-1/archive", json={})
    assert missing_auth.status_code == 401

    archived = client.post(
        "/api/v1/patients/PAT-ARCH-1/archive",
        headers=ADMIN,
        json={"reason": "  cadastro de teste ACS  "},
    )
    assert archived.status_code == 200, archived.text
    body = archived.json()
    assert body["ok"] is True
    assert body["patient_id"] == "PAT-ARCH-1"
    assert body["archived"] is True
    assert body["archive_reason"] == "cadastro de teste ACS"
    assert body["archived_at"]
    first_at = body["archived_at"]

    again = client.post("/api/v1/patients/PAT-ARCH-1/archive", headers=ADMIN)
    assert again.status_code == 200
    assert again.json()["archived_at"] == first_at
    assert again.json()["archive_reason"] == "cadastro de teste ACS"

    active = client.get("/api/v1/patients", headers=ADMIN)
    assert {row["patient_id"] for row in active.json()["items"]} == {"PAT-ARCH-2"}
    assert active.json()["total"] == 1

    with_archived = client.get("/api/v1/patients?include_archived=true", headers=ADMIN)
    archived_ids = {row["patient_id"] for row in with_archived.json()["items"]}
    assert archived_ids == {"PAT-ARCH-1", "PAT-ARCH-2"}
    archived_row = next(row for row in with_archived.json()["items"] if row["patient_id"] == "PAT-ARCH-1")
    assert archived_row["archived"] is True
    assert archived_row["archive_reason"] == "cadastro de teste ACS"

    detail = client.get("/api/v1/patients/PAT-ARCH-1", headers=READ)
    assert detail.status_code == 200
    assert detail.json()["archived"] is True
    assert detail.json()["archived_at"] == first_at

    missing = client.post("/api/v1/patients/PAT-MISSING/archive", headers=ADMIN, json={})
    assert missing.status_code == 404

    restored = client.post("/api/v1/patients/PAT-ARCH-1/unarchive", headers=ADMIN)
    assert restored.status_code == 200
    assert restored.json() == {
        "ok": True,
        "patient_id": "PAT-ARCH-1",
        "archived": False,
        "archived_at": None,
        "archive_reason": None,
    }
    again_active = client.post("/api/v1/patients/PAT-ARCH-1/unarchive", headers=ADMIN)
    assert again_active.status_code == 200
    assert again_active.json()["archived"] is False

    listed_again = client.get("/api/v1/patients", headers=ADMIN)
    assert {row["patient_id"] for row in listed_again.json()["items"]} == {"PAT-ARCH-1", "PAT-ARCH-2"}

    with archive_db.connect() as conn:
        actions = [
            row[0]
            for row in conn.execute(text("SELECT action FROM acs_audit_events ORDER BY occurred_at, action"))
        ]
        refs = [row[0] for row in conn.execute(text("SELECT resource_ref FROM acs_audit_events"))]
        actors = [row[0] for row in conn.execute(text("SELECT actor_ref FROM acs_audit_events"))]
    assert "patient.archived" in actions
    assert "patient.unarchived" in actions
    assert all(ref.startswith("pat_") for ref in refs)
    assert all("PAT-ARCH" not in (actor or "") for actor in actors)
    blob = " ".join(actors)
    assert "ht_admin_test_key_32chars_long_token" not in blob


def test_legacy_schema_without_archive_columns_still_lists(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.execute(text(_CREATE_SQL))
        conn.execute(
            text(
                "INSERT INTO enrollments (patient_id, display_name, programs, diseases, "
                "municipality_id, ubs_id, created_at, updated_at) "
                "VALUES ('PAT-LEGACY', 'Legado', '[]', '[]', 'mun-a', 'ubs-1', "
                "'2026-12-01T00:00:00', '2026-12-01T00:00:00')"
            )
        )
    op.set_engine(engine)
    try:
        items, total = op.list_patients(limit=10, offset=0)
        assert total == 1
        assert items[0]["patient_id"] == "PAT-LEGACY"
        assert items[0]["archived"] is False
        detail = op.get_patient("PAT-LEGACY")
        assert detail is not None
        assert detail["archived"] is False
    finally:
        op.reset_engine()
        engine.dispose()


def test_unlinked_devices_sort_by_latest_reading_then_device_id(monkeypatch):
    rows = [
        {"device_id": "CC:CC:CC:00:00:03", "received_at": None, "patient_id": "PAT-A"},
        {"device_id": "BB:BB:BB:00:00:02", "received_at": "2026-12-20T10:00:00+00:00", "patient_id": "PAT-B"},
        {"device_id": "AA:AA:AA:00:00:01", "received_at": "2026-12-21T10:00:00+00:00", "patient_id": "PAT-C"},
        {"device_id": "AA:AA:AA:00:00:09", "received_at": "2026-12-21T10:00:00+00:00", "patient_id": "PAT-D"},
        {"device_id": "DD:DD:DD:00:00:04", "received_at": "", "patient_id": "PAT-E"},
    ]
    monkeypatch.setattr("src.ops.device_link_ops._latest_device_rows", lambda: rows)
    monkeypatch.setattr("src.ops.device_link_ops.list_overrides", lambda: [])
    monkeypatch.setattr("src.ops.device_link_ops.enrollment_ids", lambda: set())
    payload = list_devices_for_link(status="all", limit=10)
    ordered = [row["device_id"] for row in payload["devices"]]
    assert ordered == [
        "AA:AA:AA:00:00:01",
        "AA:AA:AA:00:00:09",
        "BB:BB:BB:00:00:02",
        "CC:CC:CC:00:00:03",
        "DD:DD:DD:00:00:04",
    ]
