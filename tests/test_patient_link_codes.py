"""Vínculo automático de relógio: MAC, Fluxo A (ACS) e Fluxo B (código/QR).

Dados 100% fictícios. Sem PII nos asserts de log.
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
from src.acs import store as acs_store  # noqa: E402
from src.ops import device_patient_overrides as overrides  # noqa: E402
from src.ops import operational_patients as op  # noqa: E402
from src.ops import patient_link_codes as link_codes  # noqa: E402
from src.ops.device_patient_overrides import normalize_device_id  # noqa: E402
from src.security.rate_limiter import reset_rate_limiter  # noqa: E402
from tests.test_acs_api import MIN_PATIENT, SUB_A, SUB_B, _h  # noqa: E402

pytest_plugins = ["tests.test_acs_api"]

ADMIN = {"X-API-Key": "ht_admin_test_key_32chars_long_token"}
WRITE = {"X-API-Key": "ht_care_write_test_key_32chars_token"}
INGEST = {"X-API-Key": "ht_ingest_test_key_32chars_long_token"}
READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}

DEVICE = "AA:BB:CC:11:22:44"
DEVICE_HYPHEN = "aa-bb-cc-11-22-44"
DEVICE_COMPACT = "aabbcc112244"
OTHER_DEVICE = "AA:BB:CC:11:22:55"
PATIENT = "PAT-LINK-0001"
OTHER_PATIENT = "PAT-LINK-0002"

MIG022 = (
    Path(__file__).resolve().parents[1]
    / "saude_responsiva_secure"
    / "migrations"
    / "022_patient_link_codes.sql"
)


def _reset_limits() -> None:
    reset_rate_limiter()
    try:
        from app.security.rate_limit import _counter

        _counter._hits.clear()
    except Exception:
        pass


@pytest.fixture
def enroll_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'link.db'}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, "
                "caregiver_phone TEXT, programs TEXT, diseases TEXT, isolation_social INTEGER DEFAULT 0, "
                "is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, "
                "created_at TEXT, updated_at TEXT, archived_at TEXT, archived_by TEXT, archive_reason TEXT)"
            )
        )
        conn.execute(
            text("INSERT INTO enrollments (patient_id, display_name) VALUES (:p, :n)"),
            {"p": PATIENT, "n": "Paciente Ficticio Link"},
        )
        conn.execute(
            text("INSERT INTO enrollments (patient_id, display_name) VALUES (:p, :n)"),
            {"p": OTHER_PATIENT, "n": "Outro Ficticio Link"},
        )
    previous = getattr(op, "_engine", None)
    op.set_engine(engine)
    overrides.clear_memory()
    link_codes.clear_memory()
    try:
        yield engine
    finally:
        op.set_engine(previous)
        overrides.clear_memory()
        link_codes.clear_memory()
        engine.dispose()


@pytest.fixture
def client(enroll_db):
    _reset_limits()
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    _reset_limits()


def _error_code(response) -> str | None:
    body = response.json()
    detail = body.get("detail")
    if isinstance(detail, dict):
        return detail.get("error_code")
    return body.get("error_code")


# ------------------------------------------------------------------ normalização


def test_normalize_mac_colon_hyphen_and_compact():
    assert normalize_device_id("aa:bb:cc:dd:ee:ff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_device_id("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_device_id("aabbccddeeff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_device_id("  AABBCCDDEEFF  ") == "AA:BB:CC:DD:EE:FF"
    assert normalize_device_id("  wrist_wearable  ") == "wrist_wearable"
    assert normalize_device_id("VE30-ABC") == "VE30-ABC"


def test_migration_022_is_idempotent_and_out_of_boot():
    sql = MIG022.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS patient_link_codes" in sql
    assert "code_hash TEXT PRIMARY KEY" in sql
    assert "CREATE INDEX IF NOT EXISTS ix_patient_link_codes_patient_created" in sql
    assert "CREATE INDEX IF NOT EXISTS ix_patient_link_codes_expires_at" in sql
    from app.services.durable_readings import MIGRATION_NAMES

    assert "022_patient_link_codes.sql" not in MIGRATION_NAMES


def test_code_alphabet_hash_and_ttl_clamp():
    assert link_codes.clamp_ttl_hours(None) == 24
    assert link_codes.clamp_ttl_hours(0) == 1
    assert link_codes.clamp_ttl_hours(999) == 168
    assert link_codes.normalize_link_code("k7m9-p2qr") == "K7M9P2QR"
    assert link_codes.normalize_link_code("K7M9 P2QR") == "K7M9P2QR"
    digest = link_codes.hash_link_code("K7M9P2QR")
    assert digest == hashlib.sha256(b"K7M9P2QR").hexdigest()
    assert "I" not in link_codes.ALPHABET and "O" not in link_codes.ALPHABET
    assert "0" not in link_codes.ALPHABET and "1" not in link_codes.ALPHABET


# ------------------------------------------------------------------ Fluxo A


def test_fluxo_a_create_links_device(acs_env):
    client, _ = acs_env
    overrides.clear_memory()
    payload = {**MIN_PATIENT, "device_id": DEVICE_HYPHEN}
    response = client.post("/api/v1/acs/patients", json=payload, headers=_h(idem="ACS-LINK-A-0001"))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["device_link"] == {"status": "LINKED", "device_id": DEVICE}
    stored = overrides.get_override(DEVICE)
    assert stored is not None
    assert stored["patient_id"] == body["patient_id"]
    assert stored["motivo"] == "acs_enrollment"


def test_fluxo_a_conflict_does_not_block_enrollment(acs_env):
    client, engine = acs_env
    overrides.clear_memory()
    overrides.upsert_override(
        device_id=DEVICE,
        patient_id="PAT-T1",
        created_by="test",
        motivo="previo",
    )
    payload = {**MIN_PATIENT, "display_name": "Conflito Ficticio", "device_id": DEVICE_COMPACT}
    response = client.post("/api/v1/acs/patients", json=payload, headers=_h(idem="ACS-LINK-A-0002"))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["display_name"] == "Conflito Ficticio"
    assert body["device_link"] == {"status": "CONFLICT", "device_id": DEVICE}
    with engine.connect() as conn:
        count = conn.execute(
            text("SELECT COUNT(*) FROM enrollments WHERE display_name = 'Conflito Ficticio'")
        ).scalar_one()
    assert count == 1
    assert overrides.get_override(DEVICE)["patient_id"] == "PAT-T1"


def test_fluxo_a_invalid_device_does_not_block_and_patch_links(acs_env):
    client, _ = acs_env
    overrides.clear_memory()
    too_long = "X" * 129
    created = client.post(
        "/api/v1/acs/patients",
        json={**MIN_PATIENT, "display_name": "Invalido Ficticio", "device_id": too_long},
        headers=_h(idem="ACS-LINK-A-0003"),
    )
    assert created.status_code == 201, created.text
    assert created.json()["device_link"]["status"] == "INVALID"
    pid = created.json()["patient_id"]
    patched = client.patch(
        f"/api/v1/acs/patients/{pid}",
        json={"device_id": DEVICE},
        headers=_h(idem="ACS-LINK-A-0004", **{"If-Match": '"1"'}),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["device_link"] == {"status": "LINKED", "device_id": DEVICE}
    omitted = client.post(
        "/api/v1/acs/patients",
        json={**MIN_PATIENT, "display_name": "Sem Relogio"},
        headers=_h(idem="ACS-LINK-A-0005"),
    )
    assert omitted.status_code == 201
    assert omitted.json().get("device_link") is None


# ------------------------------------------------------------------ Fluxo B geração


def test_acs_generates_link_code(acs_env):
    client, engine = acs_env
    link_codes.clear_memory()
    response = client.post(
        "/api/v1/acs/patients/PAT-T1/link-code",
        json={"ttl_hours": 24},
        headers=_h(idem="ACS-LINK-B-0001"),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["patient_id"] == "PAT-T1"
    assert len(body["code"]) == 9 and body["code"][4] == "-"
    compact = body["code"].replace("-", "")
    assert body["qr_payload"] == f"next2u://link?c={compact}"
    assert body["deep_link"] == body["qr_payload"]
    assert body["code"] in body["share_message"]
    assert body["deep_link"] in body["share_message"]
    assert "Paciente" not in body["share_message"]
    assert body["expires_at"]
    outside = client.post(
        "/api/v1/acs/patients/PAT-B1/link-code",
        json={},
        headers=_h(idem="ACS-LINK-B-0002"),
    )
    assert outside.status_code == 404
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT code_hash, patient_id FROM patient_link_codes")).fetchall()
    blob = " ".join(str(v) for row in rows for v in row)
    assert compact not in blob
    assert body["code"] not in blob
    assert hashlib.sha256(compact.encode()).hexdigest() in blob


def test_higia_generates_link_code_and_rejects_archived(client, enroll_db):
    denied = client.post(f"/api/v1/patients/{PATIENT}/link-code", headers=READ, json={})
    assert denied.status_code == 403
    created = client.post(
        f"/api/v1/patients/{PATIENT}/link-code",
        headers=WRITE,
        json={"ttl_hours": 0},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["patient_id"] == PATIENT
    compact = body["code"].replace("-", "")
    assert body["qr_payload"] == f"next2u://link?c={compact}"
    assert body["deep_link"] == body["qr_payload"]
    assert "Paciente Ficticio Link" not in body["share_message"]
    assert body["code"] in body["share_message"]
    expires = datetime.fromisoformat(body["expires_at"])
    delta = expires - datetime.now(timezone.utc)
    assert timedelta(minutes=50) < delta < timedelta(hours=2)

    admin = client.post(f"/api/v1/patients/{PATIENT}/link-code", headers=ADMIN)
    assert admin.status_code == 201, admin.text

    missing = client.post("/api/v1/patients/PAT-MISSING/link-code", headers=WRITE, json={})
    assert missing.status_code == 404

    with enroll_db.begin() as conn:
        conn.execute(
            text("UPDATE enrollments SET archived_at = '2026-12-21T00:00:00' WHERE patient_id = :p"),
            {"p": PATIENT},
        )
    archived = client.post(f"/api/v1/patients/{PATIENT}/link-code", headers=WRITE, json={})
    assert archived.status_code == 410
    assert _error_code(archived) == "PATIENT_ARCHIVED"


# ------------------------------------------------------------------ Fluxo B resgate


def _issue(client) -> str:
    created = client.post(f"/api/v1/patients/{PATIENT}/link-code", headers=WRITE, json={})
    assert created.status_code == 201, created.text
    return created.json()["code"]


def test_redeem_success_idempotent_and_formats(client):
    code = _issue(client)
    compact = code.replace("-", "").lower()
    first = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": f" {compact[:4]}-{compact[4:]} ", "device_id": DEVICE_HYPHEN},
    )
    assert first.status_code == 200, first.text
    assert first.json() == {
        "ok": True,
        "status": "LINKED",
        "patient_id": PATIENT,
        "device_id": DEVICE,
    }
    again = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": DEVICE},
    )
    assert again.status_code == 200, again.text
    assert again.json()["status"] == "ALREADY_LINKED"
    stored = overrides.get_override(DEVICE)
    assert stored["patient_id"] == PATIENT
    assert stored["motivo"] == "patient_app_link_code"


def test_redeem_already_linked_same_patient_marks_code_used(client):
    overrides.upsert_override(
        device_id=DEVICE,
        patient_id=PATIENT,
        created_by="test",
        motivo="previo",
    )
    code = _issue(client)
    response = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": DEVICE_COMPACT},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ALREADY_LINKED"
    reused = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": OTHER_DEVICE},
    )
    assert reused.status_code == 410
    assert _error_code(reused) == "LINK_CODE_USED"


def test_redeem_expired_used_invalid_and_conflict(client):
    expired_code = _issue(client)
    link_codes.expire_code_for_tests(expired_code)
    expired = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": expired_code, "device_id": DEVICE},
    )
    assert expired.status_code == 410
    assert _error_code(expired) == "LINK_CODE_EXPIRED"

    invalid = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": "ZZZZ-ZZZZ", "device_id": DEVICE},
    )
    assert invalid.status_code == 404
    assert _error_code(invalid) == "LINK_CODE_INVALID"

    bad_device = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": "K7M9-P2QR", "device_id": "   "},
    )
    assert bad_device.status_code == 422
    assert _error_code(bad_device) == "INVALID_DEVICE_ID"

    code = _issue(client)
    first = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": DEVICE},
    )
    assert first.status_code == 200
    other = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": OTHER_DEVICE},
    )
    assert other.status_code == 410
    assert _error_code(other) == "LINK_CODE_USED"

    overrides.upsert_override(
        device_id=OTHER_DEVICE,
        patient_id=OTHER_PATIENT,
        created_by="test",
        motivo="outro",
    )
    conflict_code = _issue(client)
    conflict = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": conflict_code, "device_id": OTHER_DEVICE},
    )
    assert conflict.status_code == 409
    assert _error_code(conflict) == "DEVICE_BOUND_TO_OTHER_PATIENT"
    retry_device = "AA:BB:CC:11:22:66"
    still_open = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": conflict_code, "device_id": retry_device},
    )
    assert still_open.status_code == 200
    assert still_open.json()["status"] == "LINKED"
    assert still_open.json()["device_id"] == retry_device


def test_redeem_archived_patient(client, enroll_db):
    code = _issue(client)
    with enroll_db.begin() as conn:
        conn.execute(
            text("UPDATE enrollments SET archived_at = '2026-12-21T00:00:00' WHERE patient_id = :p"),
            {"p": PATIENT},
        )
    response = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": DEVICE},
    )
    assert response.status_code == 410
    assert _error_code(response) == "PATIENT_ARCHIVED"


def test_redeem_requires_ingest_scope(client):
    code = _issue(client)
    denied = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=READ,
        json={"code": code, "device_id": DEVICE},
    )
    assert denied.status_code == 403
    anon = client.post(
        "/api/v1/wearables/link-codes/redeem",
        json={"code": code, "device_id": DEVICE},
    )
    assert anon.status_code == 401


def test_link_code_not_in_logs(client, caplog):
    caplog.set_level(logging.DEBUG)
    created = client.post(f"/api/v1/patients/{PATIENT}/link-code", headers=WRITE, json={})
    code = created.json()["code"]
    client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": DEVICE},
    )
    logs = caplog.text
    assert code not in logs
    assert code.replace("-", "") not in logs
    assert "Paciente Ficticio Link" not in logs


def test_memory_fallback_without_engine(monkeypatch):
    monkeypatch.setattr(link_codes, "_engine", lambda: None)
    link_codes.clear_memory()
    overrides.clear_memory()
    generated = link_codes.generate_link_code(patient_id=PATIENT, created_by="test", ttl_hours=2)
    assert generated["qr_payload"].startswith("next2u://link?c=")
    monkeypatch.setattr(link_codes, "_patient_status", lambda pid: "active")
    redeemed = link_codes.redeem_link_code(
        code=generated["code"],
        device_id=DEVICE,
        created_by="test",
    )
    assert redeemed["status"] == "LINKED"
    overrides.clear_memory()
    link_codes.clear_memory()


def test_acs_store_issue_requires_visible_patient(acs_env):
    from src.acs.auth import AcsPrincipal, Territory, actor_ref_for_subject

    principal = AcsPrincipal(
        actor_ref=actor_ref_for_subject(SUB_A),
        assignments=(Territory("mun-a", "ubs-1", "ma-01"),),
    )
    with pytest.raises(acs_store.AcsError) as exc:
        acs_store.issue_link_code(principal, "PAT-B1")
    assert exc.value.status == 404
    other = AcsPrincipal(
        actor_ref=actor_ref_for_subject(SUB_B),
        assignments=(Territory("mun-a", "ubs-1", "ma-02"),),
    )
    issued = acs_store.issue_link_code(other, "PAT-B1")
    assert issued["patient_id"] == "PAT-B1"
    assert issued["deep_link"] == issued["qr_payload"]
    assert issued["code"] in issued["share_message"]


# ------------------------------------------------------------------ invalidação e rate limit


def test_new_code_expires_previous_pending_for_same_patient(client):
    first = _issue(client)
    other = client.post(f"/api/v1/patients/{OTHER_PATIENT}/link-code", headers=WRITE, json={})
    assert other.status_code == 201, other.text
    other_code = other.json()["code"]
    second = _issue(client)
    assert second != first

    stale = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": first, "device_id": DEVICE},
    )
    assert stale.status_code == 410
    assert _error_code(stale) == "LINK_CODE_EXPIRED"

    still_other = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": other_code, "device_id": OTHER_DEVICE},
    )
    assert still_other.status_code == 200, still_other.text
    assert still_other.json()["patient_id"] == OTHER_PATIENT

    fresh = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": second, "device_id": DEVICE},
    )
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["status"] == "LINKED"


def test_used_code_stays_used_after_new_generation(client):
    code = _issue(client)
    linked = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": DEVICE},
    )
    assert linked.status_code == 200
    _issue(client)
    reused = client.post(
        "/api/v1/wearables/link-codes/redeem",
        headers=INGEST,
        json={"code": code, "device_id": OTHER_DEVICE},
    )
    assert reused.status_code == 410
    assert _error_code(reused) == "LINK_CODE_USED"


def test_acs_new_code_expires_previous(acs_env):
    client, _ = acs_env
    link_codes.clear_memory()
    overrides.clear_memory()
    first = client.post(
        "/api/v1/acs/patients/PAT-T1/link-code",
        json={},
        headers=_h(idem="ACS-LINK-B-EXP-1"),
    )
    second = client.post(
        "/api/v1/acs/patients/PAT-T1/link-code",
        json={},
        headers=_h(idem="ACS-LINK-B-EXP-2"),
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    with pytest.raises(link_codes.LinkCodeError) as exc:
        link_codes.redeem_link_code(
            code=first.json()["code"],
            device_id=DEVICE,
            created_by="test",
        )
    assert exc.value.status == 410
    assert exc.value.code == "LINK_CODE_EXPIRED"
    redeemed = link_codes.redeem_link_code(
        code=second.json()["code"],
        device_id=DEVICE,
        created_by="test",
    )
    assert redeemed["status"] == "LINKED"


def test_memory_new_code_expires_previous(monkeypatch):
    monkeypatch.setattr(link_codes, "_engine", lambda: None)
    link_codes.clear_memory()
    overrides.clear_memory()
    first = link_codes.generate_link_code(patient_id=PATIENT, created_by="test", ttl_hours=2)
    second = link_codes.generate_link_code(patient_id=PATIENT, created_by="test", ttl_hours=2)
    monkeypatch.setattr(link_codes, "_patient_status", lambda pid: "active")
    with pytest.raises(link_codes.LinkCodeError) as exc:
        link_codes.redeem_link_code(code=first["code"], device_id=DEVICE, created_by="test")
    assert exc.value.code == "LINK_CODE_EXPIRED"
    redeemed = link_codes.redeem_link_code(code=second["code"], device_id=DEVICE, created_by="test")
    assert redeemed["status"] == "LINKED"
    overrides.clear_memory()
    link_codes.clear_memory()


def test_redeem_rate_limit_is_per_ip(enroll_db, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_LINK_CODE_REDEEM", "3/minute")
    get_settings.cache_clear()
    _reset_limits()
    app = create_app()
    with TestClient(app) as limited:
        code = _issue(limited)
        ip_a = {**INGEST, "X-Forwarded-For": "198.51.100.1, 203.0.113.10"}
        ip_b = {**INGEST, "X-Forwarded-For": "203.0.113.20"}
        for _ in range(3):
            miss = limited.post(
                "/api/v1/wearables/link-codes/redeem",
                headers=ip_a,
                json={"code": "ZZZZ-ZZZZ", "device_id": DEVICE},
            )
            assert miss.status_code == 404
        blocked = limited.post(
            "/api/v1/wearables/link-codes/redeem",
            headers=ip_a,
            json={"code": code, "device_id": DEVICE},
        )
        assert blocked.status_code == 429, blocked.text
        assert _error_code(blocked) == "LINK_CODE_REDEEM_RATE_LIMITED"
        assert "Aguarde" in str(blocked.json())
        other_ip = limited.post(
            "/api/v1/wearables/link-codes/redeem",
            headers=ip_b,
            json={"code": code, "device_id": DEVICE},
        )
        assert other_ip.status_code == 200, other_ip.text
        assert other_ip.json()["status"] == "LINKED"
    _reset_limits()
    get_settings.cache_clear()


def test_client_ip_uses_rightmost_trusted_hop():
    from starlette.requests import Request

    from app.security.rate_limit import client_ip_for_request

    settings = get_settings()

    def _req(headers, client_host="10.0.0.1"):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/wearables/link-codes/redeem",
            "raw_path": b"/api/v1/wearables/link-codes/redeem",
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": (client_host, 1234),
            "server": ("test", 80),
        }
        return Request(scope)

    spoofed = _req({"X-Forwarded-For": "198.51.100.9, 203.0.113.10"})
    assert client_ip_for_request(spoofed, settings) == "203.0.113.10"
    direct = _req({})
    assert client_ip_for_request(direct, settings) == "10.0.0.1"
    junk = _req({"X-Forwarded-For": "not-an-ip"})
    assert client_ip_for_request(junk, settings) == "10.0.0.1"
