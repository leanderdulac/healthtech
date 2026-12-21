"""Operação de vínculo relógio↔paciente ACS para o prontuário (higianext2u).

Lista só metadados técnicos, sem PII. Vincular exige patient_id existente em
enrollments. Auditoria sem nome, telefone ou chave completa.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from src.ops.device_patient_overrides import (
    delete_override,
    get_override,
    list_overrides,
    normalize_device_id,
    upsert_override,
    validate_patient_id,
)

logger = logging.getLogger(__name__)

LINK_STATUSES = frozenset({"unlinked", "mismatch", "linked", "needs_action", "all"})


def enrollment_exists(patient_id: str) -> bool:
    pid = validate_patient_id(patient_id)
    if not pid:
        return False
    try:
        from src.ops.operational_patients import get_engine

        engine = get_engine()
    except Exception:
        engine = None
    if engine is None:
        return False
    from sqlalchemy import inspect, text

    try:
        from src.ops.operational_patients import enrollments_have_archive, ensure_archive_schema

        ensure_archive_schema(engine)
        with engine.connect() as conn:
            if not inspect(conn).has_table("enrollments"):
                return False
            sql = "SELECT 1 FROM enrollments WHERE patient_id = :pid"
            if enrollments_have_archive(conn):
                sql += " AND archived_at IS NULL"
            row = conn.execute(text(sql + " LIMIT 1"), {"pid": pid}).fetchone()
        return row is not None
    except Exception as exc:
        logger.warning("Vínculo: cadastro operacional indisponível (%s)", type(exc).__name__)
        return False


def enrollment_ids() -> Optional[set]:
    try:
        from src.ops.operational_patients import get_engine

        engine = get_engine()
    except Exception:
        engine = None
    if engine is None:
        return None
    from sqlalchemy import inspect, text

    try:
        from src.ops.operational_patients import enrollments_have_archive, ensure_archive_schema

        ensure_archive_schema(engine)
        with engine.connect() as conn:
            if not inspect(conn).has_table("enrollments"):
                return None
            sql = "SELECT patient_id FROM enrollments"
            if enrollments_have_archive(conn):
                sql += " WHERE archived_at IS NULL"
            rows = conn.execute(text(sql)).fetchall()
        return {str(r[0]) for r in rows if r and r[0]}
    except Exception as exc:
        logger.warning("Vínculo: falha ao ler enrollments (%s)", type(exc).__name__)
        return None


def _latest_device_rows() -> List[Dict[str, Any]]:
    try:
        from app.services import telemetry_store

        payload = telemetry_store.list_devices(limit=500, offset=0, include_latest=False, include_synthetic=False)
        devices = payload.get("devices") if isinstance(payload, dict) else payload
        if isinstance(devices, list):
            return [dict(row) for row in devices if isinstance(row, dict)]
    except Exception as exc:
        logger.warning("Vínculo: frota indisponível (%s)", type(exc).__name__)
    return []


def _public_device(
    row: Dict[str, Any],
    override: Optional[Dict[str, Any]],
    enrolled: Optional[set],
) -> Dict[str, Any]:
    device_id = normalize_device_id(row.get("device_id"))
    reading_patient = str(row.get("reported_patient_id") or row.get("patient_id") or "").strip() or None
    override_patient = str((override or {}).get("patient_id") or "").strip() or None
    linked_to_enrollment = bool(override_patient and enrolled is not None and override_patient in enrolled)
    if override_patient and enrolled is None:
        linked_to_enrollment = True
    if not override_patient:
        status = "unlinked"
    elif reading_patient and override_patient != reading_patient:
        status = "mismatch"
    elif enrolled is not None and override_patient not in enrolled:
        status = "mismatch"
    else:
        status = "linked"
    last_reading_at = row.get("received_at") or row.get("last_seen") or row.get("timestamp")
    model = row.get("device_model") or row.get("model")
    battery = row.get("watch_battery_pct")
    if battery is None:
        battery = row.get("battery_pct")
    return {
        "device_id": device_id,
        "last_reading_at": last_reading_at,
        "current_patient_id": override_patient or reading_patient,
        "reading_patient_id": reading_patient,
        "override_patient_id": override_patient,
        "linked_to_enrollment": linked_to_enrollment,
        "link_status": status,
        "model": model,
        "battery_pct": battery,
    }


def list_devices_for_link(*, status: str = "needs_action", limit: int = 200) -> Dict[str, Any]:
    wanted = (status or "needs_action").strip().lower()
    if wanted not in LINK_STATUSES:
        raise ValueError("status inválido. Use unlinked, mismatch, linked, needs_action ou all.")
    overrides = {normalize_device_id(r.get("device_id")): r for r in list_overrides()}
    enrolled = enrollment_ids()
    items = []
    for row in _latest_device_rows():
        device_id = normalize_device_id(row.get("device_id"))
        if not device_id:
            continue
        public = _public_device(row, overrides.get(device_id), enrolled)
        link_status = public["link_status"]
        if wanted == "all":
            items.append(public)
        elif wanted == "needs_action" and link_status in {"unlinked", "mismatch"}:
            items.append(public)
        elif wanted == link_status:
            items.append(public)
    items.sort(key=lambda r: str(r.get("device_id") or ""))
    items.sort(key=lambda r: str(r.get("last_reading_at") or ""), reverse=True)
    cap = max(1, min(int(limit or 200), 500))
    return {"ok": True, "status": wanted, "total": len(items), "devices": items[:cap]}


def bind_device(*, device_id: str, patient_id: str, created_by: str, motivo: Optional[str] = None) -> Dict[str, Any]:
    key = normalize_device_id(device_id)
    pid = validate_patient_id(patient_id)
    if not key:
        raise ValueError("device_id é obrigatório.")
    if not pid:
        raise ValueError("patient_id inválido.")
    if not enrollment_exists(pid):
        raise LookupError("patient_id não encontrado no cadastro.")
    row = upsert_override(
        device_id=key,
        patient_id=pid,
        created_by=created_by,
        motivo=(motivo or "").strip() or "ops_prontuario_link",
    )
    logger.info("Vínculo operacional gravado (device hash omitido no detalhe)")
    return {"ok": True, "link": row, "latest_visible": True}


def unbind_device(*, device_id: str) -> Dict[str, Any]:
    key = normalize_device_id(device_id)
    if not key:
        raise ValueError("device_id é obrigatório.")
    existing = get_override(key)
    if existing is None:
        raise LookupError("Nenhum vínculo canônico para este aparelho.")
    delete_override(key)
    return {"ok": True, "deleted": True, "device_id": key}
