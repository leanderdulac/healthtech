"""Armazenamento de telemetria por paciente.

Quando DATABASE_URL / OPERATIONAL_DATABASE_URL está definido, persiste em
PostgreSQL (Cloud SQL). Sem URL, usa memória (local/testes).
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Hashable, List, Optional, Tuple
from uuid import uuid4

from app.config import get_settings
from app.services.durable_readings import (
    DurableStoreUnavailable,
    is_configured as durable_is_configured,
    log_backend as log_durable_backend,
)
from app.services.ingest_idempotency import DedupIdentity

logger = logging.getLogger(__name__)

_SYNTHETIC_TOKENS = ("smoke", "probe", "timecheck")
_MAX_REQUEST_CACHE = 2048

_lock = threading.Lock()

# patient_id -> lista de frames processados
_patient_history: Dict[str, List[Dict[str, Any]]] = {}
# chave opaca (tupla ou string) -> (patient_id, reading_id)
_dedup_index: Dict[Hashable, Tuple[str, str]] = {}
# Idempotency-Key da request HTTP -> resposta já produzida
_request_cache: Dict[str, Any] = {}
_request_cache_order: List[str] = []


def _is_synthetic_fallback(row: Dict[str, Any]) -> bool:
    flag = row.get("synthetic")
    if flag is True:
        return True
    device_id = str(row.get("device_id") or "").lower()
    patient_id = str(row.get("patient_id") or "").lower()
    if patient_id.startswith("smoke-"):
        return True
    haystack = f"{device_id} {patient_id}"
    return any(token in haystack for token in _SYNTHETIC_TOKENS)


def _lookup_unlocked(dedup_key: Optional[Hashable]) -> Optional[Dict[str, Any]]:
    if not dedup_key:
        return None
    loc = _dedup_index.get(dedup_key)
    if not loc:
        return None
    patient_id, reading_id = loc
    for frame in _patient_history.get(patient_id, []):
        if frame.get("reading_id") == reading_id:
            return frame
    _dedup_index.pop(dedup_key, None)
    return None


def _drop_index_for_frames(patient_id: str, frames: List[Dict[str, Any]]) -> None:
    dropped_ids = {frame.get("reading_id") for frame in frames if frame.get("reading_id")}
    if not dropped_ids:
        return
    stale = [
        key
        for key, (pid, rid) in _dedup_index.items()
        if pid == patient_id and rid in dropped_ids
    ]
    for key in stale:
        _dedup_index.pop(key, None)


def _as_key_list(
    dedup_key: Optional[Hashable] = None,
    dedup_keys: Optional[List[Hashable]] = None,
    identity: Optional[DedupIdentity] = None,
) -> List[Hashable]:
    keys: List[Hashable] = []
    if identity is not None:
        keys.extend(identity.memory_keys())
    if dedup_keys:
        keys.extend(k for k in dedup_keys if k)
    if dedup_key:
        keys.append(dedup_key)
    seen = set()
    unique: List[Hashable] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def _use_durable() -> bool:
    return durable_is_configured()


def log_store_backend() -> str:
    """Log de startup: durable vs in-memory. Nunca cai em memória se a URL existe."""
    return log_durable_backend()


def find_duplicate(
    dedup_key: Optional[Hashable] = None,
    dedup_keys: Optional[List[Hashable]] = None,
    patient_id: Optional[str] = None,
    identity: Optional[DedupIdentity] = None,
) -> Optional[Dict[str, Any]]:
    """Retorna o frame já persistido para qualquer chave informada."""
    keys = _as_key_list(dedup_key, dedup_keys, identity=identity)
    if _use_durable():
        from app.services import durable_readings

        pid = patient_id or (identity.patient_id if identity else None)
        if not pid:
            return None
        return durable_readings.find_duplicate(pid, identity=identity)
    with _lock:
        for key in keys:
            found = _lookup_unlocked(key)
            if found is not None:
                return dict(found)
        return None


def upsert_reading(
    patient_id: str,
    frame: Dict[str, Any],
    dedup_key: Optional[Hashable] = None,
    dedup_keys: Optional[List[Hashable]] = None,
    *,
    identity: Optional[DedupIdentity] = None,
    extra: Optional[Dict[str, Any]] = None,
    client_reading_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    measured_at: Optional[str] = None,
    metric_type: Optional[str] = None,
    device_label: Optional[str] = None,
    reported_patient_id: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    """Persiste a leitura se nenhuma das chaves ainda existir.

    Retorna ``(frame, "accepted"|"duplicate")``. Duplicate devolve o frame
    original (first write wins) sem acrescentar histórico.
    """
    keys = _as_key_list(dedup_key, dedup_keys, identity=identity)
    if _use_durable():
        from app.services import durable_readings

        stored, status = durable_readings.upsert_reading(
            patient_id,
            frame,
            identity=identity,
            extra=extra,
            client_reading_id=client_reading_id,
            idempotency_key=idempotency_key,
            measured_at=measured_at,
            metric_type=metric_type,
            device_label=device_label,
            reported_patient_id=reported_patient_id,
        )
        if status == "accepted":
            _register_device(stored)
        return stored, status
    settings = get_settings()
    stored: Dict[str, Any]
    with _lock:
        for key in keys:
            existing = _lookup_unlocked(key)
            if existing is not None:
                return dict(existing), "duplicate"
        stored = dict(frame)
        stored.setdefault("reading_id", uuid4().hex)
        stored["patient_id"] = patient_id
        if reported_patient_id:
            stored["reported_patient_id"] = reported_patient_id
        if device_label and not stored.get("device_label"):
            stored["device_label"] = device_label
        if patient_id not in _patient_history:
            _patient_history[patient_id] = []
        _patient_history[patient_id].append(stored)
        max_n = settings.history_max_per_patient
        hist = _patient_history[patient_id]
        if len(hist) > max_n:
            dropped = hist[:-max_n]
            _patient_history[patient_id] = hist[-max_n:]
            _drop_index_for_frames(patient_id, dropped)
        reading_id = str(stored["reading_id"])
        for key in keys:
            _dedup_index[key] = (patient_id, reading_id)
    _register_device(stored)
    return dict(stored), "accepted"


def _register_device(frame: Dict[str, Any]) -> None:
    try:
        from src.ops.device_registry import upsert_frame

        upsert_frame(frame)
    except Exception as exc:
        logger.warning("Falha ao registrar relógio na frota: %s", exc)


def append_reading(
    patient_id: str,
    frame: Dict[str, Any],
    dedup_key: Optional[str] = None,
    dedup_keys: Optional[List[str]] = None,
    **kwargs: Any,
) -> None:
    """Compat: sempre tenta persistir (com dedup se houver chave)."""
    upsert_reading(patient_id, frame, dedup_key=dedup_key, dedup_keys=dedup_keys, **kwargs)


def get_cached_response(cache_key: Optional[str]) -> Optional[Any]:
    if not cache_key:
        return None
    with _lock:
        cached = _request_cache.get(cache_key)
        return cached if cached is None else _clone_cached(cached)


def put_cached_response(cache_key: Optional[str], response: Any) -> None:
    if not cache_key:
        return
    with _lock:
        if cache_key not in _request_cache:
            _request_cache_order.append(cache_key)
        _request_cache[cache_key] = _clone_cached(response)
        while len(_request_cache_order) > _MAX_REQUEST_CACHE:
            old = _request_cache_order.pop(0)
            _request_cache.pop(old, None)


def _clone_cached(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _clone_cached(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clone_cached(item) for item in value]
    return value


def _memory_frames_for_devices(device_ids: List[str]) -> List[Dict[str, Any]]:
    wanted = {str(d) for d in device_ids if d}
    if not wanted:
        return []
    found: List[Dict[str, Any]] = []
    for hist in _patient_history.values():
        for frame in hist:
            if str(frame.get("device_id") or "") in wanted:
                found.append(frame)
    return found


def get_latest(patient_id: str) -> Optional[Dict[str, Any]]:
    if _use_durable():
        from app.services import durable_readings

        return durable_readings.get_latest(patient_id)
    from src.ops.device_link_reads import linked_device_ids, newest_frame, present_for_patient

    hist = _patient_history.get(patient_id) or []
    linked = _memory_frames_for_devices(linked_device_ids(patient_id))
    chosen = newest_frame([*(hist[-1:] if hist else []), *linked])
    return present_for_patient(chosen, patient_id)


def get_history(patient_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    if _use_durable():
        from app.services import durable_readings

        return durable_readings.get_history(patient_id, limit=limit)
    from src.ops.device_link_reads import linked_device_ids, merge_history

    hist = _patient_history.get(patient_id) or []
    linked = _memory_frames_for_devices(linked_device_ids(patient_id))
    return merge_history([hist, linked], patient_id=patient_id, limit=limit)


def list_devices(
    q: str = "",
    online: Optional[bool] = None,
    limit: int = 200,
    offset: int = 0,
    include_latest: bool = False,
    patient_id: Optional[str] = None,
    include_synthetic: bool = False,
) -> Dict[str, Any]:
    """Última leitura por device_id (frota, payload compacto)."""
    if _use_durable():
        from app.services import durable_readings

        frames = durable_readings.latest_frames_by_device()
        payload = _list_devices_from_frames(
            frames,
            q=q,
            online=online,
            limit=limit,
            offset=offset,
            include_latest=include_latest,
            patient_id=patient_id,
            include_synthetic=include_synthetic,
        )
        last = durable_readings.list_device_last_vitals()
        if last:
            from src.ops.live_devices import carry_last_activity

            payload["devices"] = [
                carry_last_activity(last.get(str(row.get("device_id") or "")), row)
                for row in payload.get("devices") or []
            ]
        return payload
    try:
        from src.ops.device_registry import list_devices as fleet_list

        return fleet_list(
            q=q,
            online=online,
            limit=limit,
            offset=offset,
            include_latest=include_latest,
            patient_id=patient_id,
            include_synthetic=include_synthetic,
        )
    except Exception:
        pass
    latest_by_device: Dict[str, Dict[str, Any]] = {}
    label_by_device: Dict[str, Tuple[str, str]] = {}
    for hist in _patient_history.values():
        for frame in hist:
            device_id = str(frame.get("device_id") or "unknown")
            ts = str(frame.get("timestamp") or "")
            prev = latest_by_device.get(device_id)
            if prev is None or ts >= str(prev.get("timestamp") or ""):
                latest_by_device[device_id] = frame
            label = frame.get("device_label")
            if label and ts >= label_by_device.get(device_id, ("", ""))[0]:
                label_by_device[device_id] = (ts, str(label))
    for device_id, (_ts, label) in label_by_device.items():
        frame = latest_by_device.get(device_id)
        if frame is not None and not frame.get("device_label"):
            latest_by_device[device_id] = {**frame, "device_label": label}
    frames = list(latest_by_device.values())
    return _list_devices_from_frames(
        frames,
        q=q,
        online=online,
        limit=limit,
        offset=offset,
        include_latest=include_latest,
        patient_id=patient_id,
        include_synthetic=include_synthetic,
    )


def _list_devices_from_frames(
    frames: List[Dict[str, Any]],
    *,
    q: str,
    online: Optional[bool],
    limit: int,
    offset: int,
    include_latest: bool,
    patient_id: Optional[str],
    include_synthetic: bool = False,
) -> Dict[str, Any]:
    from src.ops.live_devices import compact_devices_from_frames

    now = datetime.now(timezone.utc)
    rows = compact_devices_from_frames(
        frames, now=now, include_latest=include_latest
    )
    wanted_patient = (patient_id or "").strip() or None
    if wanted_patient:
        rows = [row for row in rows if str(row.get("patient_id") or "") == wanted_patient]
    if not include_synthetic:
        rows = [row for row in rows if not _is_synthetic_fallback(row)]
    rows.sort(key=lambda row: str(row.get("last_seen") or ""), reverse=True)
    rows.sort(key=lambda row: 0 if row.get("online") else 1)
    if online is True:
        rows = [row for row in rows if row.get("online")]
    elif online is False:
        rows = [row for row in rows if not row.get("online")]
    needle = (q or "").strip().lower()
    if needle:
        rows = [
            row
            for row in rows
            if needle in str(row.get("device_id") or "").lower()
            or needle in str(row.get("patient_id") or "").lower()
            or needle in str(row.get("device_label") or "").lower()
        ]
    total = len(rows)
    online_count = sum(1 for row in rows if row.get("online"))
    page = rows[max(0, offset) : max(0, offset) + max(1, min(limit, 500))]
    payload: Dict[str, Any] = {
        "counts": {"total": total, "online": online_count, "offline": max(0, total - online_count)},
        "limit": limit,
        "offset": offset,
        "devices": page,
        "coverage": "patient" if wanted_patient else "fleet",
        "include_synthetic": bool(include_synthetic),
    }
    if wanted_patient:
        payload["patient_id"] = wanted_patient
    return payload


def anonymize_patient(patient_id: str) -> bool:
    """Remove telemetria, frota, revisão de piloto, cadastro e o banco durável."""
    from src.ops.device_registry import purge_patient as purge_device_registry
    from app.services.pilot_review import purge_patient as purge_pilot_review

    durable_had = False
    if _use_durable():
        from app.services import durable_readings

        durable_had = durable_readings.anonymize_patient(patient_id)
    with _lock:
        had = patient_id in _patient_history
        _patient_history.pop(patient_id, None)
        for key, (pid, _rid) in list(_dedup_index.items()):
            if pid == patient_id:
                _dedup_index.pop(key, None)
        stale_cache = [
            key
            for key in _request_cache
            if f":{patient_id}:" in key or f"|{patient_id}|" in key
        ]
        for key in stale_cache:
            _request_cache.pop(key, None)
            if key in _request_cache_order:
                _request_cache_order.remove(key)
    fleet = 0
    review = 0
    enrollment = 0
    try:
        fleet = int(purge_device_registry(patient_id) or 0)
    except Exception as exc:
        logger.warning("Falha ao purgar device_registry: %s", exc)
    try:
        review = int(purge_pilot_review(patient_id) or 0)
    except Exception as exc:
        logger.warning("Falha ao purgar pilot_review: %s", exc)
    try:
        from src.ops.operational_patients import purge_patient as purge_enrollment

        enrollment = int(purge_enrollment(patient_id) or 0)
    except Exception as exc:
        logger.warning("Falha ao purgar cadastro operacional: %s", exc)
    return bool(had or durable_had or fleet or review or enrollment)


def stats() -> Dict[str, int]:
    if _use_durable():
        from app.services import durable_readings

        return durable_readings.stats()
    return {
        "patients_tracked": len(_patient_history),
        "history_entries": sum(len(v) for v in _patient_history.values()),
    }


def iter_patients() -> Dict[str, List[Dict[str, Any]]]:
    """Snapshot do histórico (durável quando configurado)."""
    if _use_durable():
        from app.services import durable_readings

        return durable_readings.iter_patients()
    return _patient_history


def clear_all() -> None:
    """Utilitário de teste."""
    if _use_durable():
        try:
            from app.services import durable_readings

            durable_readings.clear_all()
        except DurableStoreUnavailable:
            pass
        except Exception:
            logger.warning("Falha ao limpar wearable_readings durável", exc_info=True)
    with _lock:
        _patient_history.clear()
        _dedup_index.clear()
        _request_cache.clear()
        _request_cache_order.clear()
    try:
        from src.ops.device_registry import clear_all as clear_fleet

        clear_fleet()
    except Exception:
        pass
    try:
        from src.ops.device_patient_overrides import clear_memory

        clear_memory()
    except Exception:
        pass
