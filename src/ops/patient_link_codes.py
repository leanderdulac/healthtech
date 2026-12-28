"""Códigos curtos de vínculo relógio↔paciente (Fluxo B).

O código em claro só existe na resposta de geração. A tabela guarda SHA-256
do código normalizado. Logs e erros não incluem o código, o hash nem PII.
Postgres quando há engine; memória nos testes sem banco.
SQLite de teste cria a tabela se faltar. Postgres não é migrado no boot.
Gerar um código novo expira os pendentes anteriores do mesmo paciente
(expires_at da migração 022; sem coluna nova).
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from src.ops.device_patient_overrides import (
    get_override,
    normalize_device_id,
    upsert_override,
    validate_patient_id,
)

logger = logging.getLogger(__name__)

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LEN = 8
DEFAULT_TTL_HOURS = 24
MIN_TTL_HOURS = 1
MAX_TTL_HOURS = 168
DEVICE_ID_MAX = 128
MOTIVO_REDEEM = "patient_app_link_code"
QR_PREFIX = "next2u://link?c="

_memory: Dict[str, Dict[str, Any]] = {}
_memory_lock = threading.Lock()
_schema_lock = threading.Lock()
_SQLITE_READY: set[str] = set()

UTC = timezone.utc


class LinkCodeError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def clamp_ttl_hours(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_TTL_HOURS
    try:
        hours = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TTL_HOURS
    return max(MIN_TTL_HOURS, min(MAX_TTL_HOURS, hours))


def normalize_link_code(value: Optional[str]) -> Optional[str]:
    raw = str(value or "").upper()
    cleaned = "".join(ch for ch in raw if ch not in "- \t")
    if len(cleaned) != CODE_LEN:
        return None
    if any(ch not in ALPHABET for ch in cleaned):
        return None
    return cleaned


def hash_link_code(normalized: str) -> str:
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


def format_link_code(normalized: str) -> str:
    return f"{normalized[:4]}-{normalized[4:]}"


def qr_payload_for(normalized: str) -> str:
    return f"{QR_PREFIX}{normalized}"


def share_message_for(normalized: str, expires_at: datetime) -> str:
    """Instrução curta para o ACS/Hígia encaminhar. Sem PII do paciente."""
    code = format_link_code(normalized)
    deep = qr_payload_for(normalized)
    until = expires_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"Abra o app Next2U e informe o código {code} "
        f"ou o link {deep} para vincular o relógio. "
        f"Válido até {until}."
    )


def validate_link_device_id(device_id: Optional[str]) -> Optional[str]:
    key = normalize_device_id(device_id)
    if not key or len(key) > DEVICE_ID_MAX:
        return None
    return key


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    text = str(value).strip()
    return text or None


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def clear_memory() -> None:
    """Só para testes: esvazia o fallback em memória."""
    with _memory_lock:
        _memory.clear()
    with _schema_lock:
        _SQLITE_READY.clear()


def _engine():
    try:
        from src.ops.operational_patients import get_engine

        engine = get_engine()
        if engine is not None:
            return engine
    except Exception:
        pass
    try:
        from app.services.durable_readings import get_engine as durable_engine

        return durable_engine()
    except Exception:
        return None


def _dialect(engine) -> str:
    return (getattr(getattr(engine, "dialect", None), "name", "") or "").lower()


def _sqlite_ddl() -> tuple[str, ...]:
    return (
        """
        CREATE TABLE IF NOT EXISTS patient_link_codes (
            code_hash TEXT PRIMARY KEY,
            patient_id TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT NULL,
            used_device_id TEXT NULL,
            created_by TEXT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_patient_link_codes_patient_created "
        "ON patient_link_codes (patient_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_patient_link_codes_expires_at "
        "ON patient_link_codes (expires_at)",
    )


def ensure_sqlite_schema(engine=None) -> None:
    """SQLite de teste: cria a tabela da 022 se ainda não existir.

    Postgres não é migrado no boot — a 022 continua fora da inicialização.
    """
    engine = engine if engine is not None else _engine()
    if engine is None or _dialect(engine) != "sqlite":
        return
    key = str(engine.url)
    with _schema_lock:
        if key in _SQLITE_READY:
            return
    from sqlalchemy import text

    try:
        with engine.begin() as conn:
            for stmt in _sqlite_ddl():
                conn.execute(text(stmt))
        with _schema_lock:
            _SQLITE_READY.add(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Link codes: falha ao garantir schema SQLite (%s)", type(exc).__name__)


def _table_ready(engine) -> bool:
    from sqlalchemy import inspect

    try:
        with engine.connect() as conn:
            return bool(inspect(conn).has_table("patient_link_codes"))
    except Exception:
        return False


def _use_durable() -> bool:
    engine = _engine()
    if engine is None:
        return False
    if _dialect(engine) == "sqlite":
        ensure_sqlite_schema(engine)
        return _table_ready(engine)
    return _table_ready(engine)


def _require_store() -> None:
    engine = _engine()
    if engine is None:
        return
    if _dialect(engine) == "sqlite":
        ensure_sqlite_schema(engine)
        if not _table_ready(engine):
            raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE")
        return
    if not _table_ready(engine):
        raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE")


def _new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))


def _public_generation(normalized: str, patient_id: str, expires_at: datetime) -> Dict[str, Any]:
    deep_link = qr_payload_for(normalized)
    return {
        "code": format_link_code(normalized),
        "qr_payload": deep_link,
        "deep_link": deep_link,
        "share_message": share_message_for(normalized, expires_at),
        "expires_at": expires_at.astimezone(UTC).isoformat(),
        "patient_id": patient_id,
    }


def _conn_dialect(conn) -> str:
    return (getattr(getattr(conn, "dialect", None), "name", "") or "").lower()


def _ensure_schema_on_conn(conn) -> None:
    from sqlalchemy import inspect, text

    dialect = _conn_dialect(conn)
    if dialect == "sqlite":
        for stmt in _sqlite_ddl():
            conn.execute(text(stmt))
        return
    if not inspect(conn).has_table("patient_link_codes"):
        raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE")


def _expire_pending_on_conn(conn, patient_id: str, now: datetime) -> None:
    """Invalida códigos pendentes do paciente usando expires_at (schema 022)."""
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    stamp: Any = now if _conn_dialect(conn) != "sqlite" else _iso(now)
    try:
        conn.execute(
            text(
                "UPDATE patient_link_codes SET expires_at = :now "
                "WHERE patient_id = :pid AND used_at IS NULL AND expires_at > :now"
            ),
            {"now": stamp, "pid": patient_id},
        )
    except SQLAlchemyError as exc:
        logger.warning("Link codes: falha ao invalidar anteriores (%s)", type(exc).__name__)
        raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc


def _expire_pending_memory(patient_id: str, now: datetime) -> None:
    for row in _memory.values():
        if str(row.get("patient_id") or "") != patient_id:
            continue
        if row.get("used_at") not in (None, ""):
            continue
        exp = _parse_dt(row.get("expires_at"))
        if exp is None or exp > now:
            row["expires_at"] = now


def _new_row(
    *,
    normalized: str,
    patient_id: str,
    expires: datetime,
    actor: Optional[str],
    now: datetime,
) -> Dict[str, Any]:
    return {
        "code_hash": hash_link_code(normalized),
        "patient_id": patient_id,
        "expires_at": expires,
        "used_at": None,
        "used_device_id": None,
        "created_by": actor,
        "created_at": now,
    }


def _insert_generated(pid: str, actor: Optional[str], expires: datetime, now: datetime, conn) -> Dict[str, Any]:
    last_error: Optional[LinkCodeError] = None
    for _ in range(8):
        normalized = _new_code()
        row = _new_row(normalized=normalized, patient_id=pid, expires=expires, actor=actor, now=now)
        try:
            _insert_row(row, conn=conn)
        except LinkCodeError as exc:
            if exc.code == "LINK_CODE_COLLISION":
                last_error = exc
                continue
            raise
        logger.info("Link code gerado")
        return _public_generation(normalized, pid, expires)
    raise last_error or LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE")


def _insert_row(row: Dict[str, Any], conn=None) -> None:
    if conn is not None:
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError, SQLAlchemyError

        _ensure_schema_on_conn(conn)
        payload = dict(row)
        if _conn_dialect(conn) == "sqlite":
            payload["expires_at"] = _iso(row["expires_at"])
            payload["created_at"] = _iso(row["created_at"])
            payload["used_at"] = _iso(row.get("used_at"))
        try:
            conn.execute(
                text(
                    "INSERT INTO patient_link_codes ("
                    "code_hash, patient_id, expires_at, used_at, used_device_id, created_by, created_at"
                    ") VALUES ("
                    ":code_hash, :patient_id, :expires_at, :used_at, :used_device_id, :created_by, :created_at"
                    ")"
                ),
                payload,
            )
            return
        except IntegrityError as exc:
            raise LinkCodeError(409, "LINK_CODE_COLLISION") from exc
        except SQLAlchemyError as exc:
            logger.warning("Link codes: falha ao gravar (%s)", type(exc).__name__)
            raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc
    if _use_durable():
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError, SQLAlchemyError

        engine = _engine()
        dialect = _dialect(engine)
        payload = dict(row)
        if dialect == "sqlite":
            payload["expires_at"] = _iso(row["expires_at"])
            payload["created_at"] = _iso(row["created_at"])
            payload["used_at"] = _iso(row.get("used_at"))
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO patient_link_codes ("
                        "code_hash, patient_id, expires_at, used_at, used_device_id, created_by, created_at"
                        ") VALUES ("
                        ":code_hash, :patient_id, :expires_at, :used_at, :used_device_id, :created_by, :created_at"
                        ")"
                    ),
                    payload,
                )
            return
        except IntegrityError as exc:
            raise LinkCodeError(409, "LINK_CODE_COLLISION") from exc
        except SQLAlchemyError as exc:
            logger.warning("Link codes: falha ao gravar (%s)", type(exc).__name__)
            raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc
    with _memory_lock:
        if row["code_hash"] in _memory:
            raise LinkCodeError(409, "LINK_CODE_COLLISION")
        _memory[row["code_hash"]] = dict(row)


def generate_link_code(
    *,
    patient_id: str,
    created_by: Optional[str] = None,
    ttl_hours: Any = None,
    conn=None,
) -> Dict[str, Any]:
    pid = validate_patient_id(patient_id)
    if not pid:
        raise LinkCodeError(400, "INVALID_PATIENT_ID")
    if conn is None:
        _require_store()
    else:
        _ensure_schema_on_conn(conn)
    hours = clamp_ttl_hours(ttl_hours)
    actor = (created_by or "").strip() or None
    if actor and len(actor) > 80:
        actor = actor[:20] + "***"
    now = _now()
    expires = now + timedelta(hours=hours)
    if conn is not None:
        _expire_pending_on_conn(conn, pid, now)
        return _insert_generated(pid, actor, expires, now, conn)
    if _use_durable():
        from sqlalchemy.exc import SQLAlchemyError

        engine = _engine()
        try:
            with engine.begin() as active:
                _ensure_schema_on_conn(active)
                _expire_pending_on_conn(active, pid, now)
                return _insert_generated(pid, actor, expires, now, active)
        except LinkCodeError:
            raise
        except SQLAlchemyError as exc:
            logger.warning("Link codes: falha ao gerar (%s)", type(exc).__name__)
            raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc
    with _memory_lock:
        _expire_pending_memory(pid, now)
        last_error: Optional[LinkCodeError] = None
        for _ in range(8):
            normalized = _new_code()
            row = _new_row(normalized=normalized, patient_id=pid, expires=expires, actor=actor, now=now)
            if row["code_hash"] in _memory:
                last_error = LinkCodeError(409, "LINK_CODE_COLLISION")
                continue
            _memory[row["code_hash"]] = dict(row)
            logger.info("Link code gerado")
            return _public_generation(normalized, pid, expires)
        raise last_error or LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE")


def _row_from_mapping(mapping: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "code_hash": mapping.get("code_hash"),
        "patient_id": mapping.get("patient_id"),
        "expires_at": mapping.get("expires_at"),
        "used_at": mapping.get("used_at"),
        "used_device_id": mapping.get("used_device_id"),
        "created_by": mapping.get("created_by"),
        "created_at": mapping.get("created_at"),
    }


def _load_row(code_hash: str) -> Optional[Dict[str, Any]]:
    if _use_durable():
        from sqlalchemy import text
        from sqlalchemy.exc import SQLAlchemyError

        engine = _engine()
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT code_hash, patient_id, expires_at, used_at, used_device_id, "
                        "created_by, created_at FROM patient_link_codes WHERE code_hash = :h"
                    ),
                    {"h": code_hash},
                ).fetchone()
        except SQLAlchemyError as exc:
            logger.warning("Link codes: falha ao ler (%s)", type(exc).__name__)
            raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc
        if row is None:
            return None
        mapping = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)
        return _row_from_mapping(mapping)
    with _memory_lock:
        found = _memory.get(code_hash)
        return dict(found) if found else None


def _mark_used(code_hash: str, device_id: str, used_at: datetime) -> bool:
    if _use_durable():
        from sqlalchemy import text
        from sqlalchemy.exc import SQLAlchemyError

        engine = _engine()
        stamp: Any = used_at if _dialect(engine) != "sqlite" else _iso(used_at)
        try:
            with engine.begin() as conn:
                result = conn.execute(
                    text(
                        "UPDATE patient_link_codes SET used_at = :used_at, used_device_id = :dev "
                        "WHERE code_hash = :h AND used_at IS NULL"
                    ),
                    {"used_at": stamp, "dev": device_id, "h": code_hash},
                )
            return int(result.rowcount or 0) > 0
        except SQLAlchemyError as exc:
            logger.warning("Link codes: falha ao marcar uso (%s)", type(exc).__name__)
            raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc
    with _memory_lock:
        row = _memory.get(code_hash)
        if row is None or row.get("used_at") is not None:
            return False
        row["used_at"] = used_at
        row["used_device_id"] = device_id
        return True


def _patient_status(patient_id: str) -> str:
    """'missing' | 'archived' | 'active'. Sem PII no retorno."""
    try:
        from src.ops.operational_patients import OperationalDbUnavailable, get_patient

        patient = get_patient(patient_id)
    except OperationalDbUnavailable as exc:
        raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc
    except Exception as exc:
        logger.warning("Link codes: cadastro indisponível (%s)", type(exc).__name__)
        raise LinkCodeError(503, "LINK_CODE_STORE_UNAVAILABLE") from exc
    if patient is None:
        return "missing"
    if patient.get("archived"):
        return "archived"
    return "active"


def _already_linked_payload(patient_id: str, device_id: str) -> Dict[str, Any]:
    return {
        "ok": True,
        "status": "ALREADY_LINKED",
        "patient_id": patient_id,
        "device_id": device_id,
    }


def redeem_link_code(*, code: Optional[str], device_id: Optional[str], created_by: str) -> Dict[str, Any]:
    device = validate_link_device_id(device_id)
    if not device:
        raise LinkCodeError(422, "INVALID_DEVICE_ID")
    normalized = normalize_link_code(code)
    if not normalized:
        raise LinkCodeError(404, "LINK_CODE_INVALID")
    _require_store()
    digest = hash_link_code(normalized)
    row = _load_row(digest)
    if row is None:
        raise LinkCodeError(404, "LINK_CODE_INVALID")
    patient_id = str(row.get("patient_id") or "").strip()
    expires = _parse_dt(row.get("expires_at"))
    used_at = row.get("used_at")
    used_device = normalize_device_id(row.get("used_device_id")) if row.get("used_device_id") else ""
    now = _now()
    if used_at not in (None, ""):
        if used_device == device and patient_id:
            return _already_linked_payload(patient_id, device)
        raise LinkCodeError(410, "LINK_CODE_USED")
    if expires is None or expires <= now:
        raise LinkCodeError(410, "LINK_CODE_EXPIRED")
    status = _patient_status(patient_id)
    if status == "missing":
        raise LinkCodeError(404, "LINK_CODE_INVALID")
    if status == "archived":
        raise LinkCodeError(410, "PATIENT_ARCHIVED")
    existing = get_override(device)
    existing_patient = str((existing or {}).get("patient_id") or "").strip()
    if existing_patient and existing_patient != patient_id:
        raise LinkCodeError(409, "DEVICE_BOUND_TO_OTHER_PATIENT")
    if existing_patient == patient_id:
        _mark_used(digest, device, now)
        logger.info("Link code resgatado (já vinculado)")
        return _already_linked_payload(patient_id, device)
    upsert_override(
        device_id=device,
        patient_id=patient_id,
        created_by=created_by,
        motivo=MOTIVO_REDEEM,
    )
    marked = _mark_used(digest, device, now)
    if not marked:
        fresh = _load_row(digest)
        fresh_device = normalize_device_id((fresh or {}).get("used_device_id")) if fresh else ""
        if fresh and fresh_device == device:
            return _already_linked_payload(patient_id, device)
        raise LinkCodeError(410, "LINK_CODE_USED")
    logger.info("Link code resgatado")
    return {
        "ok": True,
        "status": "LINKED",
        "patient_id": patient_id,
        "device_id": device,
    }


def expire_code_for_tests(code: str) -> None:
    """Só testes: força expires_at no passado sem gravar o código em claro."""
    normalized = normalize_link_code(code)
    if not normalized:
        return
    digest = hash_link_code(normalized)
    past = _now() - timedelta(hours=1)
    if _use_durable():
        from sqlalchemy import text

        engine = _engine()
        stamp: Any = past if _dialect(engine) != "sqlite" else _iso(past)
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE patient_link_codes SET expires_at = :exp WHERE code_hash = :h"),
                {"exp": stamp, "h": digest},
            )
        return
    with _memory_lock:
        row = _memory.get(digest)
        if row is not None:
            row["expires_at"] = past
