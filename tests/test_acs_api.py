"""API do ACS (DRAFT): flag, login Bearer Auth0, authz por território, idempotência, auditoria.

Dados 100% fictícios. Nenhum acesso a Auth0 real: JWKS e tokens gerados aqui.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.acs import auth as acs_auth
from src.acs import store
from src.acs.routes import admin_router, include_acs_routes, router
from src.ops import device_patient_overrides as overrides
from src.ops import operational_patients as op
from src.security.oidc_jwt import JwtVerificationError, verify_rs256_jwt

DOMAIN = "tenant-teste.us.auth0.com"
AUDIENCE = "https://api.teste.next2u/acs"
ROLES_CLAIM = "https://higianext2u.com.br/roles"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KID = "kid-acs-teste"
MIGRATION = Path(__file__).resolve().parents[1] / "saude_responsiva_secure" / "migrations" / "007_acs_core.sql"

SUB_A = "auth0|acs-ana"      # lotada em mun-a/ubs-1/ma-01
SUB_B = "auth0|acs-bruno"    # lotado em mun-a/ubs-1/ma-02
SUB_NOASSIGN = "auth0|acs-sem-lotacao"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwks(key=_KEY, kid=_KID):
    nums = key.public_key().public_numbers()
    return {"keys": [{
        "kty": "RSA", "kid": kid, "alg": "RS256",
        "n": _b64(nums.n.to_bytes((nums.n.bit_length() + 7) // 8, "big")),
        "e": _b64(nums.e.to_bytes(3, "big")),
    }]}


def _token(sub=SUB_A, roles=("acs",), key=_KEY, alg="RS256", kid=_KID, **over) -> str:
    now = int(time.time())
    claims = {"iss": f"https://{DOMAIN}/", "aud": [AUDIENCE, f"https://{DOMAIN}/userinfo"], "azp": "acs-native-client",
              "sub": sub, "iat": now, "exp": now + 600, ROLES_CLAIM: list(roles)}
    claims.update(over)
    header = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
    payload = _b64(json.dumps(claims).encode())
    sig = key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64(sig)}"


def _h(sub=SUB_A, idem=None, **extra):
    headers = {"Authorization": f"Bearer {_token(sub)}"}
    if idem:
        headers["Idempotency-Key"] = idem
    headers.update(extra)
    return headers


def _sqlite_ddl(sql: str):
    sql = re.sub(r"--[^\n]*", "", sql)
    for stmt in sql.split(";"):
        stmt = stmt.strip()
        if not stmt or stmt.upper().startswith("ALTER TABLE"):
            continue
        yield stmt.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")


@pytest.fixture
def acs_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ACS_API_ENABLED", "true")
    monkeypatch.setenv("AUTH0_DOMAIN", DOMAIN)
    monkeypatch.setenv("ACS_AUTH0_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("ACS_AUTH0_NATIVE_CLIENT_ID", "acs-native-client")
    monkeypatch.setattr(acs_auth, "_fetch_jwks", lambda cfg, force=False: _jwks())
    monkeypatch.setattr(overrides, "_use_durable", lambda: False)
    overrides.clear_memory()
    engine = create_engine(f"sqlite:///{tmp_path / 'acs.db'}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, caregiver_phone TEXT, "
            "programs TEXT, diseases TEXT, isolation_social INTEGER DEFAULT 0, is_demo INTEGER DEFAULT 0, "
            "municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, registry_version INTEGER NOT NULL DEFAULT 1, "
            "created_at TEXT, updated_at TEXT)"
        ))
        for stmt in _sqlite_ddl(MIGRATION.read_text(encoding="utf-8")):
            conn.execute(text(stmt))
        seed = [
            ("PAT-T1", "mun-a", "ubs-1", "ma-01", "2026-11-29T10:00:00"),
            ("PAT-T2", "mun-a", "ubs-1", "ma-01", "2026-11-29T09:00:00"),
            ("PAT-T3", "mun-a", "ubs-1", "ma-01", "2026-11-29T08:00:00"),
            ("PAT-B1", "mun-a", "ubs-1", "ma-02", "2026-11-29T12:00:00"),
            ("PAT-U1", "mun-a", "ubs-1", None, "2026-11-29T13:00:00"),
            ("PAT-X1", "mun-b", "ubs-9", "ma-01", "2026-11-29T14:00:00"),
        ]
        for pid, mun, ubs, ma, ts in seed:
            conn.execute(text(
                "INSERT INTO enrollments (patient_id, display_name, programs, diseases, municipality_id, ubs_id, microarea_id, "
                "is_demo, created_at, updated_at) VALUES (:p, :n, '[]', '[]', :m, :u, :a, 1, :t, :t)"
            ), {"p": pid, "n": f"Paciente fictício {pid}", "m": mun, "u": ubs, "a": ma, "t": ts})
    op.set_engine(engine)
    store.set_assignments(acs_auth.actor_ref_for_subject(SUB_A), [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-01"}], "test")
    store.set_assignments(acs_auth.actor_ref_for_subject(SUB_B), [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-02"}], "test")
    app = FastAPI()
    assert include_acs_routes(app) is True
    yield TestClient(app), engine
    op.reset_engine()
    overrides.clear_memory()


def _count(engine, sql, **params):
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar_one()


# ------------------------------------------------------------------ flag


def test_flag_off_routes_not_mounted_and_dependency_404(monkeypatch):
    monkeypatch.delenv("ACS_API_ENABLED", raising=False)
    app = FastAPI()
    assert include_acs_routes(app) is False
    client = TestClient(app)
    assert client.get("/api/v1/acs/me").status_code == 404
    assert "/api/v1/acs/me" not in client.get("/openapi.json").json()["paths"]
    # Mesmo se alguém montar o router à mão, a flag desligada responde 404 antes de qualquer dado.
    forced = FastAPI()
    forced.include_router(router)
    forced.include_router(admin_router)
    fc = TestClient(forced)
    assert fc.get("/api/v1/acs/patients", headers={"Authorization": "Bearer x"}).status_code == 404
    assert fc.put("/api/v1/admin/acs/assignments", json={}).status_code == 404


def test_flag_off_by_default_in_secure_app(monkeypatch):
    monkeypatch.delenv("ACS_API_ENABLED", raising=False)
    from app.main import create_app

    client = TestClient(create_app())
    assert client.get("/api/v1/acs/me").status_code == 404
    assert not any(p.startswith("/api/v1/acs") for p in client.get("/openapi.json").json()["paths"])


# ------------------------------------------------------------------ autenticação


def test_auth_failures_fail_closed(acs_env):
    client, _ = acs_env
    assert client.get("/api/v1/acs/me").status_code == 401
    assert client.get("/api/v1/acs/me", headers={"Authorization": "Basic abc"}).status_code == 401
    bad = [
        _token(key=_OTHER_KEY),                       # assinatura de outra chave
        _token(aud="https://outra-api"),             # audience errada
        _token(iss="https://evil.example/"),         # issuer errado
        _token(exp=int(time.time()) - 3600),          # expirado
        _token(kid="kid-desconhecido"),
        _token(azp="outro-client"),                   # várias audiences + azp errado
        _token(alg="HS256"),
        "nao.e.jwt",
    ]
    for tok in bad:
        r = client.get("/api/v1/acs/me", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 401, tok[:20]
        assert r.json()["detail"]["error_code"] in {"ACS_TOKEN_INVALID", "ACS_BEARER_REQUIRED"}
    r = client.get("/api/v1/acs/me", headers={"Authorization": f"Bearer {_token(roles=('painel:leitura',))}"})
    assert r.status_code == 403 and r.json()["detail"]["error_code"] == "ACS_ROLE_REQUIRED"
    r = client.get("/api/v1/acs/me", headers=_h(SUB_NOASSIGN))
    assert r.status_code == 403 and r.json()["detail"]["error_code"] == "ACS_ASSIGNMENT_REQUIRED"


def test_auth_not_configured_is_503(acs_env, monkeypatch):
    client, _ = acs_env
    monkeypatch.delenv("ACS_AUTH0_AUDIENCE")
    r = client.get("/api/v1/acs/me", headers=_h())
    assert r.status_code == 503 and r.json()["detail"]["error_code"] == "ACS_AUTH_NOT_CONFIGURED"


def test_me_returns_hashed_actor_and_assignments(acs_env):
    client, _ = acs_env
    body = client.get("/api/v1/acs/me", headers=_h()).json()
    assert body["actor_ref"].startswith("acs_") and SUB_A not in json.dumps(body)
    assert body["assignments"] == [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-01"}]


# ------------------------------------------------------------------ território


def test_patient_list_authorizes_before_limit_offset(acs_env):
    client, _ = acs_env
    page = client.get("/api/v1/acs/patients?limit=2&offset=0", headers=_h()).json()
    assert [p["patient_id"] for p in page["items"]] == ["PAT-T1", "PAT-T2"]
    assert page["total"] == 3  # só o conjunto autorizado, nunca o COUNT global (6)
    page2 = client.get("/api/v1/acs/patients?limit=2&offset=2", headers=_h()).json()
    assert [p["patient_id"] for p in page2["items"]] == ["PAT-T3"]
    other = client.get("/api/v1/acs/patients", headers=_h(SUB_B)).json()
    assert [p["patient_id"] for p in other["items"]] == ["PAT-B1"] and other["total"] == 1


def test_patient_outside_territory_is_404(acs_env):
    client, _ = acs_env
    for pid in ("PAT-B1", "PAT-U1", "PAT-X1", "PAT-NAO-EXISTE"):
        r = client.get(f"/api/v1/acs/patients/{pid}", headers=_h())
        assert r.status_code == 404 and r.json()["detail"]["error_code"] == "ACS_PATIENT_NOT_FOUND"
    r = client.get("/api/v1/acs/patients/PAT-T1", headers=_h())
    assert r.status_code == 200 and r.headers["ETag"] == '"1"'


# ------------------------------------------------------------------ cadastro + idempotência


NEW_PATIENT = {"display_name": "Maria Fictícia", "phone": "5531999990000", "programs": ["has"], "diseases": ["hipertensao"],
               "municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-01"}


def test_create_patient_idempotent_replay_and_key_reuse(acs_env):
    client, engine = acs_env
    r1 = client.post("/api/v1/acs/patients", json=NEW_PATIENT, headers=_h(idem="ACS-PATIENT_SAVE-0001"))
    assert r1.status_code == 201, r1.text
    pid = r1.json()["patient_id"]
    assert r1.json()["registry_version"] == 1 and r1.json()["microarea_id"] == "ma-01"
    r2 = client.post("/api/v1/acs/patients", json=NEW_PATIENT, headers=_h(idem="ACS-PATIENT_SAVE-0001"))
    assert r2.status_code == 201 and r2.json()["patient_id"] == pid and r2.headers["Idempotent-Replayed"] == "true"
    assert _count(engine, "SELECT COUNT(*) FROM enrollments WHERE display_name = 'Maria Fictícia'") == 1
    changed = {**NEW_PATIENT, "display_name": "Outra Pessoa"}
    r3 = client.post("/api/v1/acs/patients", json=changed, headers=_h(idem="ACS-PATIENT_SAVE-0001"))
    assert r3.status_code == 409 and r3.json()["detail"]["error_code"] == "ACS_IDEMPOTENCY_KEY_REUSED"
    # Mesma chave de OUTRO ator não colide (ledger por ator).
    r4 = client.post("/api/v1/acs/patients", json={**NEW_PATIENT, "microarea_id": "ma-02"}, headers=_h(SUB_B, idem="ACS-PATIENT_SAVE-0001"))
    assert r4.status_code == 201 and r4.json()["patient_id"] != pid


def test_create_patient_requires_key_and_own_territory(acs_env):
    client, engine = acs_env
    r = client.post("/api/v1/acs/patients", json=NEW_PATIENT, headers=_h())
    assert r.status_code == 400 and r.json()["detail"]["error_code"] == "ACS_IDEMPOTENCY_KEY_REQUIRED"
    r = client.post("/api/v1/acs/patients", json={**NEW_PATIENT, "microarea_id": "ma-02"}, headers=_h(idem="ACS-PATIENT_SAVE-0002"))
    assert r.status_code == 403 and r.json()["detail"]["error_code"] == "ACS_TERRITORY_FORBIDDEN"
    # Falha desfaz a reserva da chave: a mesma chave pode ser usada com o conteúdo corrigido.
    r = client.post("/api/v1/acs/patients", json=NEW_PATIENT, headers=_h(idem="ACS-PATIENT_SAVE-0002"))
    assert r.status_code == 201
    r = client.post("/api/v1/acs/patients", json={**NEW_PATIENT, "cpf": "000"}, headers=_h(idem="ACS-PATIENT_SAVE-0003"))
    assert r.status_code == 422  # campos fora do contrato são recusados


MIN_PATIENT = {"display_name": "Joana Fictícia", "municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-01"}


def test_create_patient_with_only_name_and_territory(acs_env):
    """Cadastro mínimo: sem telefone, cuidador, programas ou doenças (campos cadastrais opcionais)."""
    client, engine = acs_env
    r = client.post("/api/v1/acs/patients", json=MIN_PATIENT, headers=_h(idem="ACS-PATIENT_SAVE-MIN-01"))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["display_name"] == "Joana Fictícia" and body["phone"] is None and body["caregiver_phone"] is None
    assert _count(engine, "SELECT COUNT(*) FROM enrollments WHERE display_name = 'Joana Fictícia' AND phone IS NULL") == 1


def test_create_patient_blank_optional_fields_become_null(acs_env):
    client, _ = acs_env
    payload = {**MIN_PATIENT, "phone": "", "caregiver_phone": "   ", "programs": [], "diseases": []}
    r = client.post("/api/v1/acs/patients", json=payload, headers=_h(idem="ACS-PATIENT_SAVE-MIN-02"))
    assert r.status_code == 201, r.text
    assert r.json()["phone"] is None and r.json()["caregiver_phone"] is None
    r = client.post("/api/v1/acs/patients", json={**MIN_PATIENT, "phone": None}, headers=_h(idem="ACS-PATIENT_SAVE-MIN-03"))
    assert r.status_code == 201 and r.json()["phone"] is None


def test_create_patient_phone_format_still_validated_when_filled(acs_env):
    client, _ = acs_env
    r = client.post("/api/v1/acs/patients", json={**MIN_PATIENT, "phone": "(31) 98888-1032"}, headers=_h(idem="ACS-PATIENT_SAVE-MIN-04"))
    assert r.status_code == 201 and r.json()["phone"] == "31988881032"
    for bad in ("123", "abc-defg-hij", "+55 31 9 8888 1032 0000 99"):
        r = client.post("/api/v1/acs/patients", json={**MIN_PATIENT, "phone": bad}, headers=_h(idem="ACS-PATIENT_SAVE-MIN-05"))
        assert r.status_code == 422, bad
    for bad_name in ("", "   ", "A"):
        r = client.post("/api/v1/acs/patients", json={**MIN_PATIENT, "display_name": bad_name}, headers=_h(idem="ACS-PATIENT_SAVE-MIN-06"))
        assert r.status_code == 422, bad_name
    r = client.post("/api/v1/acs/patients", json={k: v for k, v in MIN_PATIENT.items() if k != "microarea_id"}, headers=_h(idem="ACS-PATIENT_SAVE-MIN-07"))
    assert r.status_code == 422  # território continua obrigatório (isolamento por lotação)


def test_patch_blank_phone_clears_but_blank_name_is_rejected(acs_env):
    client, _ = acs_env
    r = client.patch("/api/v1/acs/patients/PAT-T2", json={"phone": ""}, headers=_h(idem="ACS-PATCH-MIN-01", **{"If-Match": '"1"'}))
    assert r.status_code == 200 and r.json()["phone"] is None
    r = client.patch("/api/v1/acs/patients/PAT-T2", json={"display_name": "  "}, headers=_h(idem="ACS-PATCH-MIN-02", **{"If-Match": '"2"'}))
    assert r.status_code == 422


def test_create_patient_fills_enrollments_id_when_column_exists(acs_env):
    """Produção: enrollments.id TEXT NOT NULL sem DEFAULT — o cadastro precisa preenchê-lo."""
    client, engine = acs_env
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE enrollments RENAME TO enrollments_sem_id"))
        conn.execute(text(
            "CREATE TABLE enrollments (id TEXT NOT NULL, patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, caregiver_phone TEXT, "
            "programs TEXT, diseases TEXT, isolation_social INTEGER DEFAULT 0, is_demo INTEGER DEFAULT 0, "
            "municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, registry_version INTEGER NOT NULL DEFAULT 1, "
            "created_at TEXT, updated_at TEXT)"
        ))
    store._ENROLLMENT_HAS_ID.clear()
    try:
        r = client.post("/api/v1/acs/patients", json=MIN_PATIENT, headers=_h(idem="ACS-PATIENT_SAVE-ID-01"))
        assert r.status_code == 201, r.text
        pid = r.json()["patient_id"]
        assert _count(engine, "SELECT COUNT(*) FROM enrollments WHERE id = :p AND patient_id = :p", p=pid) == 1
    finally:
        store._ENROLLMENT_HAS_ID.clear()


def test_patch_requires_if_match_and_detects_conflict(acs_env):
    client, _ = acs_env
    r = client.patch("/api/v1/acs/patients/PAT-T1", json={"phone": "5531988887777"}, headers=_h(idem="ACS-PATCH-00001"))
    assert r.status_code == 428
    r = client.patch("/api/v1/acs/patients/PAT-T1", json={"phone": "5531988887777"}, headers=_h(idem="ACS-PATCH-00001", **{"If-Match": '"1"'}))
    assert r.status_code == 200 and r.json()["registry_version"] == 2 and r.json()["phone"] == "5531988887777"
    r = client.patch("/api/v1/acs/patients/PAT-T1", json={"phone": "5531900000000"}, headers=_h(idem="ACS-PATCH-00002", **{"If-Match": '"1"'}))
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error_code"] == "ACS_REGISTRY_VERSION_CONFLICT" and detail["current"]["registry_version"] == 2
    r = client.patch("/api/v1/acs/patients/PAT-T1", json={"microarea_id": "ma-02"}, headers=_h(idem="ACS-PATCH-00003", **{"If-Match": '"2"'}))
    assert r.status_code == 403
    r = client.patch("/api/v1/acs/patients/PAT-B1", json={"phone": "5531900000000"}, headers=_h(idem="ACS-PATCH-00004", **{"If-Match": '"1"'}))
    assert r.status_code == 404


# ------------------------------------------------------------------ agenda e visitas


def test_visit_lifecycle_agenda_and_idempotent_complete(acs_env):
    client, engine = acs_env
    r = client.post("/api/v1/acs/visits", json={"patient_id": "PAT-T1", "scheduled_for": "2026-12-01"}, headers=_h(idem="ACS-VISIT-NEW-001"))
    assert r.status_code == 201, r.text
    vid = r.json()["visit_id"]
    r = client.post("/api/v1/acs/visits", json={"patient_id": "PAT-B1", "scheduled_for": "2026-12-01"}, headers=_h(idem="ACS-VISIT-NEW-002"))
    assert r.status_code == 404
    agenda = client.get("/api/v1/acs/agenda?from=2026-11-30&to=2026-12-07", headers=_h()).json()
    assert [v["visit_id"] for v in agenda["items"]] == [vid] and agenda["total"] == 1
    assert client.get("/api/v1/acs/agenda?from=2026-11-30&to=2026-12-07", headers=_h(SUB_B)).json()["total"] == 0
    assert client.get("/api/v1/acs/agenda?from=2026-12-07&to=2026-11-30", headers=_h()).status_code == 400
    assert client.post(f"/api/v1/acs/visits/{vid}/start", headers=_h(SUB_B, idem="ACS-VISIT-START-B")).status_code == 404
    r = client.post(f"/api/v1/acs/visits/{vid}/start", headers=_h(idem="ACS-VISIT-START-1"))
    assert r.status_code == 200 and r.json()["status"] == "IN_PROGRESS"
    report = {"outcome": "COMPLETED", "report": {"notes": "Visita fictícia ok", "checklist": {"medicacao": True}, "medication_adherence": "ADHERENT"}}
    r1 = client.post(f"/api/v1/acs/visits/{vid}/complete", json=report, headers=_h(idem="ACS-VISIT-DONE-1"))
    assert r1.status_code == 200 and r1.json()["status"] == "COMPLETED" and r1.json()["report"]["checklist"] == {"medicacao": True}
    r2 = client.post(f"/api/v1/acs/visits/{vid}/complete", json=report, headers=_h(idem="ACS-VISIT-DONE-1"))
    assert r2.status_code == 200 and r2.headers["Idempotent-Replayed"] == "true" and r2.json()["version"] == r1.json()["version"]
    r3 = client.post(f"/api/v1/acs/visits/{vid}/complete", json=report, headers=_h(idem="ACS-VISIT-DONE-2"))
    assert r3.status_code == 409 and r3.json()["detail"]["error_code"] == "ACS_VISIT_STATE_CONFLICT"
    assert _count(engine, "SELECT COUNT(*) FROM acs_audit_events WHERE action = 'visit.complete'") == 1


# ------------------------------------------------------------------ instalação VE30


def test_device_installation_binds_without_admin_and_confirms_first_reading(acs_env, monkeypatch):
    client, _ = acs_env
    r = client.post("/api/v1/acs/device-installations", json={"patient_id": "PAT-T1", "device_id": "aa:bb:cc:dd:ee:01"}, headers=_h(idem="ACS-INSTALL-0001"))
    assert r.status_code == 201, r.text
    iid = r.json()["installation_id"]
    assert r.json()["first_reading"]["status"] == "AWAITING_FIRST_READING"
    assert overrides.get_override("AA:BB:CC:DD:EE:01")["patient_id"] == "PAT-T1"
    # Aparelho já vinculado a outro paciente: ACS não toma (continua exigindo admin).
    r = client.post("/api/v1/acs/device-installations", json={"patient_id": "PAT-T2", "device_id": "AA:BB:CC:DD:EE:01"}, headers=_h(idem="ACS-INSTALL-0002"))
    assert r.status_code == 409 and r.json()["detail"]["error_code"] == "ACS_DEVICE_BOUND_TO_OTHER_PATIENT"
    # Paciente fora do território.
    r = client.post("/api/v1/acs/device-installations", json={"patient_id": "PAT-B1", "device_id": "AA:BB:CC:DD:EE:02"}, headers=_h(idem="ACS-INSTALL-0003"))
    assert r.status_code == 404
    assert client.get(f"/api/v1/acs/device-installations/{iid}", headers=_h(SUB_B)).status_code == 404
    status_before = client.get(f"/api/v1/acs/device-installations/{iid}", headers=_h()).json()
    assert status_before["first_reading"] == {"status": "AWAITING_FIRST_READING", "first_reading_at": None}
    monkeypatch.setattr(store, "reading_probe", lambda pid: {
        "patient_id": pid, "device_id": "AA:BB:CC:DD:EE:01", "measured_at": "2099-01-01T00:00:00Z",
        "heart_rate": 77, "spo2": 98,
    })
    status_after = client.get(f"/api/v1/acs/device-installations/{iid}", headers=_h()).json()
    assert status_after["first_reading"]["status"] == "CONFIRMED"
    assert "heart_rate" not in json.dumps(status_after) and "spo2" not in json.dumps(status_after)
    monkeypatch.setattr(store, "reading_probe", lambda pid: {"device_id": "OUTRO", "measured_at": "2099-01-01T00:00:00Z"})
    assert client.get(f"/api/v1/acs/device-installations/{iid}", headers=_h()).json()["first_reading"]["status"] == "AWAITING_FIRST_READING"


# ------------------------------------------------------------------ PHI / auditoria / admin


def test_no_phi_or_token_in_logs(acs_env, caplog):
    client, engine = acs_env
    caplog.set_level(logging.DEBUG)
    tok_headers = _h(idem="ACS-PATIENT_SAVE-LOG1")
    client.post("/api/v1/acs/patients", json=NEW_PATIENT, headers=tok_headers)
    client.get("/api/v1/acs/me", headers={"Authorization": f"Bearer {_token(key=_OTHER_KEY)}"})
    text_logs = caplog.text
    for secret in ("Maria Fictícia", "5531999990000", "hipertensao", SUB_A, tok_headers["Authorization"][7:40]):
        assert secret not in text_logs
    assert "acs_audit action=patient.create outcome=ok" in text_logs
    assert _count(engine, "SELECT COUNT(*) FROM acs_audit_events WHERE action = 'patient.create'") == 1
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT actor_ref, resource_ref FROM acs_audit_events")).fetchall()
    assert all(SUB_A not in (r[0] or "") and not (r[1] or "").startswith("PAT-") for r in rows)


def test_denials_are_audited(acs_env):
    client, engine = acs_env
    client.get("/api/v1/acs/me", headers=_h(SUB_NOASSIGN))
    assert _count(engine, "SELECT COUNT(*) FROM acs_audit_events WHERE action = 'auth.no_assignment' AND outcome = 'denied'") == 1


def test_admin_assignments_require_admin_scope(acs_env):
    client, _ = acs_env
    body = {"auth0_sub": SUB_NOASSIGN, "assignments": [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-03"}]}
    assert client.put("/api/v1/admin/acs/assignments", json=body).status_code in (401, 403)
    assert client.put("/api/v1/admin/acs/assignments", json=body, headers=_h()).status_code in (401, 403)  # Bearer ACS não é admin
    store.set_assignments(acs_auth.actor_ref_for_subject(SUB_NOASSIGN), body["assignments"], "test")
    me = client.get("/api/v1/acs/me", headers=_h(SUB_NOASSIGN))
    assert me.status_code == 200 and me.json()["assignments"][0]["microarea_id"] == "ma-03"
    store.set_assignments(acs_auth.actor_ref_for_subject(SUB_NOASSIGN), [], "test")
    assert client.get("/api/v1/acs/me", headers=_h(SUB_NOASSIGN)).status_code == 403


def test_redacts_acs_patient_path():
    from app.services.audit import redact_subject_path

    assert redact_subject_path("/api/v1/acs/patients/PAT-T1") == "/api/v1/acs/patients/redigido"
    assert redact_subject_path("/api/v1/acs/patients/PAT-T1/x") == "/api/v1/acs/patients/redigido/x"
    assert redact_subject_path("/api/v1/wearables/patient/P1/latest") == "/api/v1/wearables/patient/redigido/latest"


def test_oidc_jwt_rejects_alg_none_and_refreshes_jwks_on_rotation():
    calls = []

    def provider(force):
        calls.append(force)
        return _jwks(kid="velho") if not force else _jwks()

    claims = verify_rs256_jwt(_token(), issuer=f"https://{DOMAIN}/", audiences=[AUDIENCE], jwks_provider=provider)
    assert claims["sub"] == SUB_A and calls == [False, True]
    header = _b64(json.dumps({"alg": "none", "kid": _KID}).encode())
    payload = _b64(json.dumps({"sub": "x"}).encode())
    with pytest.raises(JwtVerificationError):
        verify_rs256_jwt(f"{header}.{payload}.", issuer=f"https://{DOMAIN}/", audiences=[AUDIENCE], jwks_provider=lambda f: _jwks())
    with pytest.raises(JwtVerificationError):
        verify_rs256_jwt(_token(), issuer="", audiences=[AUDIENCE], jwks_provider=lambda f: _jwks())


def test_contract_yaml_matches_routes(monkeypatch):
    import yaml

    monkeypatch.setenv("ACS_API_ENABLED", "true")
    app = FastAPI()
    include_acs_routes(app)
    live = {(p, m) for p, ops in app.openapi()["paths"].items() for m in ops}
    doc = yaml.safe_load((Path(__file__).resolve().parents[1] / "docs" / "contracts" / "acs-api-v1.yaml").read_text(encoding="utf-8"))
    documented = {(p, m) for p, ops in doc["paths"].items() for m in ops}
    assert live == documented, "regere docs/contracts/acs-api-v1.yaml (ver ACS_API_V1.md §Regerar)"
