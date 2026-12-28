"""Leitura de telemetria pelo vínculo canônico device→paciente.

Leituras antigas continuam gravadas com o patient_id enviado pelo app.
``/latest`` e ``/history`` passam a considerar também o ``device_id`` ligado
em ``device_patient_overrides``, sem reescrever o histórico.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from src.ops.device_patient_overrides import list_overrides, normalize_device_id, normalize_patient_id


def linked_device_ids(patient_id: str) -> List[str]:
    wanted = normalize_patient_id(patient_id)
    if not wanted:
        return []
    out: List[str] = []
    seen = set()
    try:
        rows = list_overrides()
    except Exception:
        return []
    for row in rows:
        if normalize_patient_id(row.get("patient_id")) != wanted:
            continue
        device_id = normalize_device_id(row.get("device_id"))
        if device_id and device_id not in seen:
            seen.add(device_id)
            out.append(device_id)
    return out


def linked_device_id(patient_id: str) -> Optional[str]:
    """MAC/device_id do vínculo mais recente do paciente, ou None."""
    wanted = normalize_patient_id(patient_id)
    if not wanted:
        return None
    try:
        rows = list_overrides()
    except Exception:
        return None
    best_id = None
    best_stamp = ""
    for row in rows:
        if normalize_patient_id(row.get("patient_id")) != wanted:
            continue
        device_id = normalize_device_id(row.get("device_id"))
        if not device_id:
            continue
        stamp = str(row.get("updated_at") or row.get("created_at") or "")
        if best_id is None or stamp >= best_stamp:
            best_id = device_id
            best_stamp = stamp
    return best_id


def frame_stamp(frame: Mapping[str, Any]) -> str:
    return str(
        frame.get("measured_at")
        or frame.get("timestamp")
        or frame.get("received_at")
        or ""
    )


def present_for_patient(frame: Optional[Mapping[str, Any]], patient_id: str) -> Optional[Dict[str, Any]]:
    if not frame:
        return None
    out = dict(frame)
    canonical = normalize_patient_id(patient_id)
    reported = normalize_patient_id(out.get("patient_id"))
    if canonical and reported and reported != canonical:
        out["reported_patient_id"] = out.get("reported_patient_id") or reported
        out["patient_id"] = canonical
    elif canonical:
        out["patient_id"] = canonical
    return out


def newest_frame(frames: Iterable[Optional[Mapping[str, Any]]]) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    best_key = ""
    for frame in frames:
        if not frame:
            continue
        key = frame_stamp(frame)
        if best is None or key >= best_key:
            best = dict(frame)
            best_key = key
    return best


def merge_history(
    chunks: Sequence[Sequence[Mapping[str, Any]]],
    *,
    patient_id: str,
    limit: int,
) -> List[Dict[str, Any]]:
    by_id: Dict[str, Dict[str, Any]] = {}
    anonymous = 0
    for chunk in chunks:
        for frame in chunk:
            presented = present_for_patient(frame, patient_id)
            if not presented:
                continue
            rid = str(presented.get("reading_id") or "")
            if not rid:
                anonymous += 1
                rid = f"anon-{anonymous}-{frame_stamp(presented)}"
            previous = by_id.get(rid)
            if previous is None or frame_stamp(presented) >= frame_stamp(previous):
                by_id[rid] = presented
    ordered = sorted(by_id.values(), key=frame_stamp)
    if limit > 0:
        ordered = ordered[-limit:]
    return ordered


def parse_stamp(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
