"""Cadastro ampliado (CPF + dados opcionais, sem CNS) e termo de consentimento LGPD do ACS.

Dados 100% fictícios (CPFs de teste gerados pelo algoritmo do dígito verificador). Sem GCS real.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from src.acs import consents, store
from src.acs.routes import cpf_is_valid
from src.ops import operational_patients as op
from tests.test_acs_api import SUB_B, _count, _h, _sqlite_ddl, acs_env  # noqa: F401  (fixture)

MIG016 = Path(__file__).resolve().parents[1] / "saude_responsiva_secure" / "migrations" / "016_acs_patient_registry_consent.sql"
TERR = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-01"}
TERR_B = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-02"}


def _cpf(base9: str) -> str:
    d = [int(c) for c in base9]
    for size in (9, 10):
        total = sum(v * w for v, w in zip(d, range(size + 1, 1, -1)))
        d.append((total * 10) % 11 % 10)
    return "".join(map(str, d))


CPF_A = _cpf("123456789")   # fictício
CPF_B = _cpf("987654321")   # fictício
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"termo-sintetico" + b"\xff\xd9"
DATA_URI = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()


class FakeStorage:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.signed: list[str] = []

    def put(self, path, data, content_type):
        assert path not in self.objects
        self.objects[path] = (data, content_type)

    def delete(self, path):
        self.objects.pop(path, None)

    def signed_url(self, path, minutes):
        self.signed.append(path)
        return f"https://storage.example.test/{path}?X-Goog-Expires={minutes * 60}&X-Goog-Signature=abc"


@pytest.fixture
def reg_env(acs_env):
    client, engine = acs_env
    with engine.begin() as conn:
        for col in ("cpf", "cpf_bidx", "mother_name", "birth_date", "sex", "address", "record_number", "functional_status"):
            conn.execute(text(f"ALTER TABLE enrollments ADD COLUMN {col} TEXT"))
        for stmt in _sqlite_ddl(MIG016.read_text(encoding="utf-8")):
            conn.execute(text(stmt))
    store._ENROLLMENT_HAS_REGISTRY.clear()
    fake = FakeStorage()
    consents.set_storage_for_tests(fake)
    yield client, engine, fake
    consents.set_storage_for_tests(None)
    store._ENROLLMENT_HAS_REGISTRY.clear()


FULL = {
    "display_name": "Paciente Fictício Completo",
    "cpf": "",
    "mother_name": "Mãe Fictícia",
    "birth_date": "1950-03-04",
    "sex": "FEMALE",
    "address": "Rua Fictícia, 100",
    "record_number": "PR-0001",
    "functional_status": "PARTIALLY_DEPENDENT",
    **TERR,
}


def test_cpf_check_digit():
    assert cpf_is_valid(CPF_A) and cpf_is_valid(CPF_B)
    assert not cpf_is_valid("11111111111")
    assert not cpf_is_valid(CPF_A[:-1] + str((int(CPF_A[-1]) + 1) % 10))
    assert not cpf_is_valid("123")


def test_create_with_all_registry_fields_and_detail_returns_them(reg_env):
    client, engine, _ = reg_env
    masked = f"{CPF_A[:3]}.{CPF_A[3:6]}.{CPF_A[6:9]}-{CPF_A[9:]}"
    r = client.post("/api/v1/acs/patients", json={**FULL, "cpf": masked}, headers=_h(idem="REG-FULL-0001"))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["cpf"] == CPF_A and body["sex"] == "FEMALE" and body["birth_date"] == "1950-03-04"
    assert body["functional_status"] == "PARTIALLY_DEPENDENT" and body["mother_name"] == "Mãe Fictícia"
    pid = body["patient_id"]
    detail = client.get(f"/api/v1/acs/patients/{pid}", headers=_h()).json()
    assert detail["cpf"] == CPF_A and detail["address"] == "Rua Fictícia, 100"
    listed = [p for p in client.get("/api/v1/acs/patients", headers=_h()).json()["items"] if p["patient_id"] == pid][0]
    assert "cpf" not in listed  # lista mínima: dado pessoal só no detalhe
    with engine.connect() as conn:
        bidx = conn.execute(text("SELECT cpf_bidx FROM enrollments WHERE patient_id = :p"), {"p": pid}).scalar_one()
    assert bidx and CPF_A not in bidx


def test_cns_is_not_accepted_anymore(reg_env):
    client, _, _ = reg_env
    r = client.post("/api/v1/acs/patients", json={**FULL, "cns": "898001160123456"}, headers=_h(idem="REG-CNS-0001"))
    assert r.status_code == 422


@pytest.mark.parametrize("field,value", [
    ("cpf", "12345678900"), ("cpf", "111.111.111-11"), ("sex", "X"), ("functional_status", "OK"),
    ("birth_date", "2999-01-01"), ("birth_date", "31/12/1950"),
])
def test_invalid_registry_values_are_422(reg_env, field, value):
    client, _, _ = reg_env
    r = client.post("/api/v1/acs/patients", json={**FULL, field: value}, headers=_h(idem=f"REG-BAD-{field}-{len(value)}"))
    assert r.status_code == 422, r.text


def test_blank_registry_fields_become_null_and_name_only_still_works(reg_env):
    client, _, _ = reg_env
    blank = {k: "" for k in ("cpf", "mother_name", "birth_date", "sex", "address", "record_number", "functional_status")}
    r = client.post("/api/v1/acs/patients", json={"display_name": "Só Nome", **blank, **TERR}, headers=_h(idem="REG-BLANK-01"))
    assert r.status_code == 201, r.text
    assert all(r.json()[k] is None for k in blank)
    r = client.post("/api/v1/acs/patients", json={"display_name": "Só Nome Dois", **TERR}, headers=_h(idem="REG-BLANK-02"))
    assert r.status_code == 201


def test_duplicate_cpf_in_same_territory_is_409_but_other_territory_ok(reg_env):
    client, _, _ = reg_env
    r1 = client.post("/api/v1/acs/patients", json={**FULL, "cpf": CPF_B}, headers=_h(idem="REG-DUP-0001"))
    assert r1.status_code == 201
    r2 = client.post("/api/v1/acs/patients", json={**FULL, "display_name": "Outro", "cpf": CPF_B}, headers=_h(idem="REG-DUP-0002"))
    assert r2.status_code == 409
    assert r2.json()["detail"]["error_code"] == "ACS_PATIENT_CPF_DUPLICATE"
    assert r2.json()["detail"]["existing_patient_id"] == r1.json()["patient_id"]
    r3 = client.post("/api/v1/acs/patients", json={**FULL, "cpf": CPF_B, **TERR_B}, headers=_h(SUB_B, idem="REG-DUP-0003"))
    assert r3.status_code == 201
    # sem CPF nunca bloqueia
    for i in range(2):
        r = client.post("/api/v1/acs/patients", json={**FULL, "display_name": f"Sem CPF {i}"}, headers=_h(idem=f"REG-NOCPF-{i:04d}"))
        assert r.status_code == 201


def test_archived_cpf_can_be_reenrolled_from_scratch(reg_env):
    client, engine, _ = reg_env
    first = client.post("/api/v1/acs/patients", json={**FULL, "cpf": CPF_A}, headers=_h(idem="REG-ARCH-CPF-1"))
    assert first.status_code == 201, first.text
    old_id = first.json()["patient_id"]
    archived = op.archive_patient(old_id, archived_by="teste", reason="cadastro anterior")
    assert archived["archived"] is True
    listed = client.get("/api/v1/acs/patients", headers=_h()).json()["items"]
    assert all(row["patient_id"] != old_id for row in listed)
    detail = client.get(f"/api/v1/acs/patients/{old_id}", headers=_h())
    assert detail.status_code == 200
    assert detail.json()["archived"] is True
    again = client.post(
        "/api/v1/acs/patients",
        json={**FULL, "display_name": "Cadastro Novo", "cpf": CPF_A},
        headers=_h(idem="REG-ARCH-CPF-2"),
    )
    assert again.status_code == 201, again.text
    assert again.json()["patient_id"] != old_id
    conflict = None
    try:
        op.unarchive_patient(old_id, archived_by="teste")
    except ValueError as exc:
        conflict = str(exc)
    assert conflict == "cpf_conflict"
    with engine.connect() as conn:
        active = conn.execute(
            text("SELECT COUNT(*) FROM enrollments WHERE cpf_bidx IS NOT NULL AND archived_at IS NULL")
        ).scalar_one()
    assert int(active) >= 1


def test_patch_cpf_duplicate_is_409_and_patch_registry_ok(reg_env):
    client, _, _ = reg_env
    a = client.post("/api/v1/acs/patients", json={**FULL, "cpf": CPF_A}, headers=_h(idem="REG-PATCH-001")).json()
    b = client.post("/api/v1/acs/patients", json={**FULL, "display_name": "Paciente B"}, headers=_h(idem="REG-PATCH-002")).json()
    r = client.patch(f"/api/v1/acs/patients/{b['patient_id']}", json={"cpf": CPF_A}, headers=_h(idem="REG-PATCH-003", **{"If-Match": '"1"'}))
    assert r.status_code == 409 and r.json()["detail"]["existing_patient_id"] == a["patient_id"]
    r = client.patch(f"/api/v1/acs/patients/{b['patient_id']}", json={"cpf": CPF_B, "sex": "MALE"}, headers=_h(idem="REG-PATCH-004", **{"If-Match": '"1"'}))
    assert r.status_code == 200 and r.json()["cpf"] == CPF_B and r.json()["sex"] == "MALE"
    r = client.patch(f"/api/v1/acs/patients/{b['patient_id']}", json={"cpf": None}, headers=_h(idem="REG-PATCH-005", **{"If-Match": '"2"'}))
    assert r.status_code == 200 and r.json()["cpf"] is None


def test_registry_data_without_migration_fails_closed(acs_env):
    client, _ = acs_env
    store._ENROLLMENT_HAS_REGISTRY.clear()
    r = client.post("/api/v1/acs/patients", json={"display_name": "Sem migração", "cpf": CPF_A, **TERR}, headers=_h(idem="REG-NOMIG-01"))
    assert r.status_code == 503 and r.json()["detail"]["error_code"] == "ACS_REGISTRY_SCHEMA_MISSING"
    r = client.post("/api/v1/acs/patients", json={"display_name": "Sem migração ok", **TERR}, headers=_h(idem="REG-NOMIG-02"))
    assert r.status_code == 201
    store._ENROLLMENT_HAS_REGISTRY.clear()


# ------------------------------------------------------------------ termo


def _patient(client, idem="CON-PAT-0001"):
    return client.post("/api/v1/acs/patients", json={**FULL}, headers=_h(idem=idem)).json()["patient_id"]


def test_consent_upload_list_revoke_and_signed_url(reg_env):
    client, engine, fake = reg_env
    pid = _patient(client)
    sha = hashlib.sha256(JPEG).hexdigest()
    body = {"term_version": "v1-2026-12", "image_data_uri": DATA_URI, "sha256": sha, "captured_at": "2026-12-16T10:00:00-03:00"}
    r = client.post(f"/api/v1/acs/patients/{pid}/consents", json=body, headers=_h(idem="CON-UP-000001"))
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["status"] == "ACTIVE" and c["sha256"] == sha and c["term_version"] == "v1-2026-12"
    assert "art. 11" in c["legal_basis"] and c["purpose"] and c["collected_by"].startswith("acs_")
    assert "object_path" not in c
    (path, (data, ct)), = fake.objects.items()
    assert data == JPEG and ct == "image/jpeg" and re.fullmatch(r"acs-consents/CON-[0-9A-F]{24}\.jpg", path)
    # idempotente
    r2 = client.post(f"/api/v1/acs/patients/{pid}/consents", json=body, headers=_h(idem="CON-UP-000001"))
    assert r2.status_code == 201 and r2.headers.get("Idempotent-Replayed") == "true" and len(fake.objects) == 1
    # lista no território; fora do território = 404
    assert client.get(f"/api/v1/acs/patients/{pid}/consents", headers=_h()).json()["items"][0]["consent_id"] == c["consent_id"]
    assert client.get(f"/api/v1/acs/patients/{pid}/consents", headers=_h(SUB_B)).status_code == 404
    assert client.post(f"/api/v1/acs/patients/{pid}/consents", json=body, headers=_h(SUB_B, idem="CON-UP-B00001")).status_code == 404
    # URL assinada: só admin (rota HTTP sem chave admin recusa) + auditoria
    assert client.get(f"/api/v1/admin/acs/consents/{c['consent_id']}/signed-url").status_code in (401, 403)
    assert client.get(f"/api/v1/admin/acs/consents/{c['consent_id']}/signed-url", headers=_h()).status_code in (401, 403)
    out = consents.admin_signed_url(c["consent_id"], "admin:teste")
    assert out["url"].startswith("https://") and out["expires_in_seconds"] == 300
    assert _count(engine, "SELECT COUNT(*) FROM acs_audit_events WHERE action = 'consent.read_url' AND actor_ref = 'admin:teste'") == 1
    with pytest.raises(store.AcsError) as missing:
        consents.admin_signed_url("CON-000000000000000000000000", "admin:teste")
    assert missing.value.status == 404
    # o evento not_found precisa sobreviver ao 404 (achado do E2E sintético em produção, 16/12)
    assert _count(engine, "SELECT COUNT(*) FROM acs_audit_events WHERE action = 'consent.read_url' AND outcome = 'not_found'") == 1
    # revogação
    r = client.post(f"/api/v1/acs/patients/{pid}/consents/{c['consent_id']}/revoke", json={"reason": "titular pediu"},
                    headers=_h(idem="CON-REV-000001"))
    assert r.status_code == 200 and r.json()["status"] == "REVOKED" and r.json()["revoked_at"]
    r = client.post(f"/api/v1/acs/patients/{pid}/consents/{c['consent_id']}/revoke", json={}, headers=_h(idem="CON-REV-000002"))
    assert r.status_code == 409
    with pytest.raises(store.AcsError):
        consents.admin_revoke(c["consent_id"], "admin:teste", None)
    assert _count(engine, "SELECT COUNT(*) FROM acs_audit_events WHERE action IN ('consent.create', 'consent.revoke')") == 2
    # prova do consentimento anterior continua guardada
    assert len(fake.objects) == 1


@pytest.mark.parametrize("uri,code", [
    ("data:image/gif;base64,R0lGODlhAQABAAAAACw=", 422),
    ("data:image/jpeg;base64," + base64.b64encode(b"nao-e-jpeg-de-verdade").decode(), 422),
])
def test_consent_rejects_bad_images(reg_env, uri, code):
    client, _, fake = reg_env
    pid = _patient(client, "CON-PAT-BAD1")
    r = client.post(f"/api/v1/acs/patients/{pid}/consents", json={"term_version": "v1", "image_data_uri": uri},
                    headers=_h(idem=f"CON-BAD-{len(uri):06d}"))
    assert r.status_code == code and not fake.objects


def test_consent_sha_mismatch_and_storage_failure(reg_env, monkeypatch):
    client, engine, fake = reg_env
    pid = _patient(client, "CON-PAT-SHA1")
    r = client.post(f"/api/v1/acs/patients/{pid}/consents", json={"term_version": "v1", "image_data_uri": DATA_URI, "sha256": "0" * 64},
                    headers=_h(idem="CON-SHA-000001"))
    assert r.status_code == 422 and r.json()["detail"]["error_code"] == "ACS_CONSENT_SHA256_MISMATCH"

    def boom(*a, **k):
        raise RuntimeError("gcs fora")

    monkeypatch.setattr(fake, "put", boom)
    r = client.post(f"/api/v1/acs/patients/{pid}/consents", json={"term_version": "v1", "image_data_uri": DATA_URI},
                    headers=_h(idem="CON-GCS-000001"))
    assert r.status_code == 503
    assert _count(engine, "SELECT COUNT(*) FROM acs_patient_consents") == 0


def test_no_storage_configured_is_503(acs_env, monkeypatch):
    client, engine = acs_env
    monkeypatch.delenv("ACS_CONSENT_BUCKET", raising=False)
    consents.set_storage_for_tests(None)
    with pytest.raises(store.AcsError) as exc:
        consents._storage()
    assert exc.value.code == "ACS_CONSENT_STORAGE_NOT_CONFIGURED"


def test_no_pii_in_logs(reg_env, caplog):
    client, _, _ = reg_env
    caplog.set_level(logging.DEBUG)
    r = client.post("/api/v1/acs/patients", json={**FULL, "cpf": CPF_A}, headers=_h(idem="REG-LOG-0001"))
    pid = r.json()["patient_id"]
    client.post(f"/api/v1/acs/patients/{pid}/consents", json={"term_version": "v1", "image_data_uri": DATA_URI}, headers=_h(idem="CON-LOG-0001"))
    client.post("/api/v1/acs/patients", json={**FULL, "cpf": "12345678900"}, headers=_h(idem="REG-LOG-0002"))
    logs = caplog.text
    for secret in (CPF_A, "12345678900", "Mãe Fictícia", "Rua Fictícia", "1950-03-04", base64.b64encode(JPEG).decode()[:20]):
        assert secret not in logs
