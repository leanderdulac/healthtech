"""Termo de consentimento (LGPD) do cadastro do ACS: foto no GCS privado + registro auditável.

Regras (ver docs/lgpd-termo-consentimento.md):
- a imagem vai para um bucket privado (ACS_CONSENT_BUCKET), com nome opaco (CON-...), nunca com dado pessoal;
- o registro guarda paciente, quem coletou (hash do ACS), data/hora, versão do termo, finalidade,
  base legal (LGPD art. 11) e o SHA-256 do arquivo;
- envio, listagem e revogação exigem ACS autenticado com lotação no território do paciente;
- a leitura da imagem é só por URL assinada curta, emitida para perfil admin, e cada emissão é auditada;
- revogar não apaga a prova do consentimento anterior: marca REVOKED (data, quem, motivo cifrado).
Nada de imagem, CPF ou nome em log.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Protocol

from src.acs import store
from src.acs.auth import AcsPrincipal
from src.acs.store import AcsError

logger = logging.getLogger(__name__)

CONSENT_MAX_BYTES = 3 * 1024 * 1024
SIGNED_URL_MINUTES = 5
TERM_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
CONSENT_PURPOSE = (
    "Cadastro e acompanhamento de saúde no programa Next2U/Higia: visitas do agente comunitário de saúde, "
    "monitoramento remoto por relógio, alertas clínicos e contato da equipe de cuidado."
)
CONSENT_LEGAL_BASIS = (
    "LGPD (Lei 13.709/2018) art. 11, II, f (tutela da saúde, por profissionais de saúde/serviços de saúde) "
    "e art. 11, I (consentimento específico e destacado do titular ou responsável legal, registrado neste termo)."
)
_DATA_URI_RE = re.compile(r"^data:image/(jpeg|png);base64,([A-Za-z0-9+/]+={0,2})$")
_CONSENT_COLUMNS = (
    "consent_id, patient_id, municipality_id, ubs_id, microarea_id, collected_by, collected_at, captured_at, "
    "term_version, purpose, legal_basis, object_bucket, object_path, content_type, size_bytes, sha256, status, "
    "revoked_at, revoked_by, created_at, updated_at"
)


# ------------------------------------------------------------------ armazenamento


class ConsentStorage(Protocol):
    def put(self, path: str, data: bytes, content_type: str) -> None: ...
    def delete(self, path: str) -> None: ...
    def signed_url(self, path: str, minutes: int) -> str: ...


def consent_bucket() -> str:
    return (os.getenv("ACS_CONSENT_BUCKET") or "").strip()


class GcsConsentStorage:
    def __init__(self, bucket: str):
        self.bucket_name = bucket
        self._client = None

    def _bucket(self):
        if self._client is None:
            from google.cloud import storage

            self._client = storage.Client()
        return self._client.bucket(self.bucket_name)

    def put(self, path: str, data: bytes, content_type: str) -> None:
        blob = self._bucket().blob(path)
        blob.cache_control = "private, no-store"
        blob.upload_from_string(data, content_type=content_type, if_generation_match=0)

    def delete(self, path: str) -> None:
        self._bucket().blob(path).delete()

    def signed_url(self, path: str, minutes: int) -> str:
        import google.auth
        from google.auth.transport.requests import Request

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(Request())
        kwargs: dict[str, Any] = {}
        email = getattr(creds, "service_account_email", None)
        if email and getattr(creds, "token", None):
            # Cloud Run: assina via IAM signBlob (sem chave privada em disco).
            kwargs = {"service_account_email": email, "access_token": creds.token}
        return self._bucket().blob(path).generate_signed_url(
            version="v4", expiration=timedelta(minutes=minutes), method="GET",
            response_disposition="inline", **kwargs,
        )


_STORAGE_OVERRIDE: ConsentStorage | None = None


def set_storage_for_tests(storage: ConsentStorage | None) -> None:
    global _STORAGE_OVERRIDE
    _STORAGE_OVERRIDE = storage


def _storage() -> tuple[ConsentStorage, str]:
    if _STORAGE_OVERRIDE is not None:
        return _STORAGE_OVERRIDE, consent_bucket() or "test-bucket"
    bucket = consent_bucket()
    if not bucket:
        raise AcsError(503, "ACS_CONSENT_STORAGE_NOT_CONFIGURED")
    return GcsConsentStorage(bucket), bucket


# ------------------------------------------------------------------ validação


def decode_image(data_uri: str) -> tuple[bytes, str]:
    """Data URI JPEG/PNG (até 3 MiB) -> bytes + content-type. Confere a assinatura do arquivo."""
    if not isinstance(data_uri, str) or len(data_uri) > (CONSENT_MAX_BYTES // 3 + 2) * 4 + 40:
        raise AcsError(413, "ACS_CONSENT_IMAGE_TOO_LARGE")
    m = _DATA_URI_RE.match(data_uri.strip())
    if not m:
        raise AcsError(422, "ACS_CONSENT_IMAGE_INVALID")
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AcsError(422, "ACS_CONSENT_IMAGE_INVALID") from exc
    if not raw or len(raw) > CONSENT_MAX_BYTES:
        raise AcsError(413, "ACS_CONSENT_IMAGE_TOO_LARGE")
    kind = m.group(1)
    if kind == "jpeg" and not raw.startswith(b"\xff\xd8\xff"):
        raise AcsError(422, "ACS_CONSENT_IMAGE_INVALID")
    if kind == "png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AcsError(422, "ACS_CONSENT_IMAGE_INVALID")
    return raw, f"image/{kind}"


def _iso(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """Metadados do consentimento (sem caminho do objeto e sem motivo de revogação)."""
    return {
        "consent_id": row["consent_id"],
        "patient_id": row["patient_id"],
        "status": row["status"],
        "term_version": row["term_version"],
        "purpose": row["purpose"],
        "legal_basis": row["legal_basis"],
        "collected_by": row["collected_by"],
        "collected_at": _iso(row["collected_at"]),
        "captured_at": _iso(row.get("captured_at")),
        "content_type": row["content_type"],
        "size_bytes": int(row["size_bytes"]),
        "sha256": row["sha256"],
        "revoked_at": _iso(row.get("revoked_at")),
    }


# ------------------------------------------------------------------ comandos do ACS


def create_consent(
    principal: AcsPrincipal,
    idempotency_key: str | None,
    patient_id: str,
    term_version: str,
    data_uri: str,
    declared_sha256: str | None = None,
    captured_at: datetime | None = None,
) -> store.CommandResult:
    if not TERM_VERSION_RE.match(term_version or ""):
        raise AcsError(422, "ACS_CONSENT_TERM_VERSION_INVALID")
    raw, content_type = decode_image(data_uri)
    digest = hashlib.sha256(raw).hexdigest()
    if declared_sha256 and declared_sha256.strip().lower() != digest:
        raise AcsError(422, "ACS_CONSENT_SHA256_MISMATCH")
    payload = {"patient_id": patient_id, "term_version": term_version, "sha256": digest, "content_type": content_type,
               "captured_at": _iso(captured_at)}

    def execute(conn):
        from sqlalchemy import text

        patient = store._visible_patient(conn, principal, patient_id)
        if patient is None:
            raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
        storage, bucket = _storage()
        consent_id = f"CON-{uuid.uuid4().hex[:24].upper()}"
        ext = "jpg" if content_type == "image/jpeg" else "png"
        path = f"acs-consents/{consent_id}.{ext}"
        now = store._ts(conn)
        try:
            storage.put(path, raw, content_type)
        except Exception as exc:  # noqa: BLE001
            logger.warning("acs_consent upload_failed type=%s", type(exc).__name__)
            raise AcsError(503, "ACS_CONSENT_STORAGE_UNAVAILABLE") from exc
        try:
            conn.execute(text(
                "INSERT INTO acs_patient_consents (consent_id, patient_id, municipality_id, ubs_id, microarea_id, collected_by, "
                "collected_at, captured_at, term_version, purpose, legal_basis, object_bucket, object_path, content_type, size_bytes, "
                "sha256, status, created_at, updated_at) VALUES (:cid, :pid, :m, :u, :a, :by, :at, :cap, :tv, :purpose, :basis, "
                ":bucket, :path, :ct, :size, :sha, 'ACTIVE', :at, :at)"
            ), {
                "cid": consent_id, "pid": patient_id, "m": patient["municipality_id"], "u": patient["ubs_id"],
                "a": patient["microarea_id"], "by": principal.actor_ref, "at": now,
                "cap": store._ts(conn, captured_at) if captured_at else None, "tv": term_version,
                "purpose": CONSENT_PURPOSE, "basis": CONSENT_LEGAL_BASIS, "bucket": bucket, "path": path,
                "ct": content_type, "size": len(raw), "sha": digest,
            })
            store._audit(conn, principal.actor_ref, "consent.create", "consent", store.ref_hash("con", consent_id), "ok")
            row = conn.execute(text(f"SELECT {_CONSENT_COLUMNS} FROM acs_patient_consents WHERE consent_id = :cid"),
                               {"cid": consent_id}).fetchone()
        except Exception:
            try:
                storage.delete(path)  # sem registro não fica imagem órfã
            except Exception:  # noqa: BLE001
                logger.warning("acs_consent orphan_cleanup_failed ref=%s", store.ref_hash("con", consent_id)[:20])
            raise
        return 201, _public(dict(row._mapping))

    return store.run_idempotent(principal, idempotency_key, "consent.create", payload, execute)


def list_consents(principal: AcsPrincipal, patient_id: str) -> list[dict[str, Any]]:
    from sqlalchemy import text

    with store._engine().connect() as conn:
        if store._visible_patient(conn, principal, patient_id) is None:
            raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
        where, params = store._territory_where(principal)
        rows = store._rows(conn.execute(text(
            f"SELECT {_CONSENT_COLUMNS} FROM acs_patient_consents WHERE patient_id = :pid AND {where} "
            "ORDER BY collected_at DESC, consent_id"
        ), {**params, "pid": patient_id}))
    return [_public(r) for r in rows]


def _revoke(conn, consent_id: str, by: str, reason: str | None, extra_where: str = "", params: dict | None = None) -> dict[str, Any]:
    from sqlalchemy import text

    row = conn.execute(text(
        f"SELECT {_CONSENT_COLUMNS} FROM acs_patient_consents WHERE consent_id = :cid {extra_where}"
    ), {**(params or {}), "cid": consent_id}).fetchone()
    if row is None:
        raise AcsError(404, "ACS_CONSENT_NOT_FOUND")
    current = dict(row._mapping)
    if current["status"] == "REVOKED":
        raise AcsError(409, "ACS_CONSENT_ALREADY_REVOKED")
    now = store._ts(conn)
    conn.execute(text(
        "UPDATE acs_patient_consents SET status = 'REVOKED', revoked_at = :now, revoked_by = :by, "
        "revoke_reason = :reason, updated_at = :now WHERE consent_id = :cid AND status = 'ACTIVE'"
    ), {"now": now, "by": by, "reason": store._seal(reason, "acs_patient_consents.revoke_reason") if reason else None,
        "cid": consent_id})
    store._audit(conn, by, "consent.revoke", "consent", store.ref_hash("con", consent_id), "ok")
    fresh = conn.execute(text(f"SELECT {_CONSENT_COLUMNS} FROM acs_patient_consents WHERE consent_id = :cid"),
                         {"cid": consent_id}).fetchone()
    return _public(dict(fresh._mapping))


def revoke_consent(principal: AcsPrincipal, idempotency_key: str | None, patient_id: str, consent_id: str,
                   reason: str | None) -> store.CommandResult:
    def execute(conn):
        if store._visible_patient(conn, principal, patient_id) is None:
            raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
        where, params = store._territory_where(principal)
        return 200, _revoke(conn, consent_id, principal.actor_ref, reason,
                            f"AND patient_id = :pid AND {where}", {**params, "pid": patient_id})

    return store.run_idempotent(principal, idempotency_key, "consent.revoke",
                                {"patient_id": patient_id, "consent_id": consent_id, "reason": bool(reason)}, execute)


# ------------------------------------------------------------------ admin (perfil autorizado)


def admin_revoke(consent_id: str, admin_ref: str, reason: str | None) -> dict[str, Any]:
    with store._engine().begin() as conn:
        return _revoke(conn, consent_id, admin_ref, reason)


def admin_signed_url(consent_id: str, admin_ref: str) -> dict[str, Any]:
    """URL assinada de curta duração (5 min) para ver a imagem. Cada emissão é auditada."""
    from sqlalchemy import text

    with store._engine().begin() as conn:
        row = conn.execute(text(f"SELECT {_CONSENT_COLUMNS} FROM acs_patient_consents WHERE consent_id = :cid"),
                           {"cid": consent_id}).fetchone()
        if row is None:
            # Audita e confirma ANTES de levantar o 404 (senão o rollback do bloco apaga o evento).
            store._audit(conn, admin_ref, "consent.read_url", "consent", store.ref_hash("con", consent_id), "not_found")
    if row is None:
        raise AcsError(404, "ACS_CONSENT_NOT_FOUND")
    with store._engine().begin() as conn:
        current = dict(row._mapping)
        storage, _bucket = _storage()
        try:
            url = storage.signed_url(current["object_path"], SIGNED_URL_MINUTES)
        except Exception as exc:  # noqa: BLE001
            logger.warning("acs_consent sign_failed type=%s", type(exc).__name__)
            raise AcsError(503, "ACS_CONSENT_SIGNING_UNAVAILABLE") from exc
        store._audit(conn, admin_ref, "consent.read_url", "consent", store.ref_hash("con", consent_id), "ok")
    return {**_public(current), "url": url, "expires_in_seconds": SIGNED_URL_MINUTES * 60}
