"""Scorecard pós-implantação por município/UBS: só métricas agregadas, sem PII.

Janela padrão: últimos 30 dias. Território obrigatório (mesmo fail-closed da Central).
Município ou UBS sem evento devolve zeros e ``empty=true``, nunca lista de pacientes.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from src.ops.central_commands import OVERRIDE_REASONS
from src.ops.central_store import (
    _engine,
    _iso,
    _table_exists,
    _territory_where,
    utcnow,
)
from src.ops.operational_patients import OperationalDbUnavailable, TerritoryScope

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 365
RECENT_TELEMETRY = timedelta(hours=48)
FALSE_ALARM_REASONS = frozenset({"SENSOR_FALSE_ALARM", "MOTION_ARTIFACT", "READING_ERROR"})
ESCALATED_STATUSES = ("AWAITING_RT", "ESCALATED")
PII_KEYS = frozenset({
    "patient_id", "display_name", "phone", "device_id", "cpf", "email",
    "natural_patient_id", "caregiver_phone", "note", "note_enc",
})


def parse_window_days(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_WINDOW_DAYS
    try:
        days = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("days inválido") from exc
    if days < 1 or days > MAX_WINDOW_DAYS:
        raise ValueError("days inválido")
    return days


def _count(conn, sql: str, params: Dict[str, Any]) -> int:
    from sqlalchemy import text

    value = conn.execute(text(sql), params).scalar()
    return int(value or 0)


def _empty_reasons() -> Dict[str, int]:
    return {code: 0 for code in OVERRIDE_REASONS}


def _scope_payload(scope: TerritoryScope) -> Dict[str, Optional[str]]:
    return {
        "municipality_id": scope.municipality_id,
        "ubs_id": scope.ubs_id,
        "microarea_id": scope.microarea_id,
    }


def _zero_metrics() -> Dict[str, Any]:
    return {
        "active_patients": 0,
        "patients_with_recent_telemetry": 0,
        "telemetry_adherence_rate": 0.0,
        "alerts_generated": 0,
        "alerts_escalated": 0,
        "alerts_closed": 0,
        "overrides": 0,
        "override_rate": 0.0,
        "false_alarm_overrides": 0,
        "false_alarm_rate": 0.0,
        "override_reasons": _empty_reasons(),
        "follow_up": {
            "transitions_completed": 0,
            "transitions_open": 0,
            "visits_completed": 0,
            "care_plans_completed": 0,
        },
    }


def _rate(part: int, whole: int) -> float:
    if whole <= 0:
        return 0.0
    return round(part / whole, 4)


def _assert_no_pii(payload: Any) -> None:
    if isinstance(payload, dict):
        leaked = PII_KEYS.intersection(payload)
        if leaked:
            raise RuntimeError("scorecard recusou campo identificável")
        for value in payload.values():
            _assert_no_pii(value)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_pii(item)


def build_scorecard(
    territories: Sequence[TerritoryScope],
    *,
    days: int = DEFAULT_WINDOW_DAYS,
    now: Optional[datetime] = None,
    engine=None,
) -> Dict[str, Any]:
    """Agrega operação real no território. Sem território → ValueError (a rota traduz para 422)."""
    scopes = list(territories)
    if not scopes:
        raise ValueError("território obrigatório")
    window_days = parse_window_days(days)
    at = now or utcnow()
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    start = at - timedelta(days=window_days)
    recent_cut = at - RECENT_TELEMETRY
    engine = engine or _engine()

    groups: List[Dict[str, Any]] = []
    totals = _zero_metrics()
    try:
        with engine.connect() as conn:
            for scope in scopes:
                metrics = _metrics_for_scope(conn, scope, start, recent_cut, at)
                empty = (
                    metrics["active_patients"] == 0
                    and metrics["alerts_generated"] == 0
                    and metrics["overrides"] == 0
                    and metrics["follow_up"]["visits_completed"] == 0
                    and metrics["follow_up"]["transitions_completed"] == 0
                    and metrics["follow_up"]["care_plans_completed"] == 0
                )
                groups.append({**_scope_payload(scope), "empty": empty, "metrics": metrics})
                _accumulate(totals, metrics)
    except OperationalDbUnavailable:
        raise
    except Exception as exc:
        logger.warning("Falha ao montar scorecard: %s", type(exc).__name__)
        raise OperationalDbUnavailable(type(exc).__name__) from exc

    payload = {
        "ok": True,
        "window_days": window_days,
        "window_start": _iso(start),
        "window_end": _iso(at),
        "aggregated": True,
        "pii": False,
        "groups": groups,
        "totals": totals,
        "empty": all(g["empty"] for g in groups),
    }
    _assert_no_pii(payload)
    return payload


def _accumulate(totals: Dict[str, Any], metrics: Dict[str, Any]) -> None:
    for key in (
        "active_patients", "patients_with_recent_telemetry", "alerts_generated",
        "alerts_escalated", "alerts_closed", "overrides", "false_alarm_overrides",
    ):
        totals[key] += metrics[key]
    for code, n in metrics["override_reasons"].items():
        totals["override_reasons"][code] = totals["override_reasons"].get(code, 0) + n
    for key, n in metrics["follow_up"].items():
        totals["follow_up"][key] += n
    totals["telemetry_adherence_rate"] = _rate(totals["patients_with_recent_telemetry"], totals["active_patients"])
    totals["override_rate"] = _rate(totals["overrides"], totals["alerts_generated"])
    totals["false_alarm_rate"] = _rate(totals["false_alarm_overrides"], totals["overrides"])


def _metrics_for_scope(conn, scope: TerritoryScope, start: datetime, recent_cut: datetime, at: datetime) -> Dict[str, Any]:
    metrics = _zero_metrics()
    params: Dict[str, Any] = {
        "start": _iso(start),
        "end": _iso(at),
        "recent": _iso(recent_cut),
    }
    enroll_where = _territory_where("e", [scope], params)
    alert_where = _territory_where("a", [scope], params)

    if _table_exists(conn, "enrollments"):
        metrics["active_patients"] = _count(
            conn, f"SELECT COUNT(*) FROM enrollments e WHERE {enroll_where}", params
        )
        if _table_exists(conn, "wearable_readings") and metrics["active_patients"]:
            metrics["patients_with_recent_telemetry"] = _count(
                conn,
                "SELECT COUNT(DISTINCT e.patient_id) FROM enrollments e "
                "JOIN wearable_readings r ON r.patient_id = e.patient_id "
                f"WHERE {enroll_where} AND r.received_at >= :recent AND r.received_at <= :end",
                params,
            )
        metrics["telemetry_adherence_rate"] = _rate(
            metrics["patients_with_recent_telemetry"], metrics["active_patients"]
        )

    if _table_exists(conn, "ops_alerts"):
        metrics["alerts_generated"] = _count(
            conn,
            f"SELECT COUNT(*) FROM ops_alerts a WHERE {alert_where} "
            "AND a.received_at >= :start AND a.received_at <= :end",
            params,
        )
        metrics["alerts_escalated"] = _count(
            conn,
            f"SELECT COUNT(*) FROM ops_alerts a WHERE {alert_where} "
            "AND a.received_at >= :start AND a.received_at <= :end "
            "AND a.status IN ('AWAITING_RT', 'ESCALATED')",
            params,
        )
        if _table_exists(conn, "ops_record_events"):
            metrics["alerts_escalated"] = max(
                metrics["alerts_escalated"],
                _count(
                    conn,
                    "SELECT COUNT(DISTINCT a.alert_id) FROM ops_alerts a "
                    "JOIN ops_record_events ev ON ev.entity_type='ALERT' AND ev.entity_id=a.alert_id "
                    f"WHERE {alert_where} AND a.received_at >= :start AND a.received_at <= :end "
                    "AND ev.action='ALERT_REFERRED'",
                    params,
                ),
            )
        metrics["alerts_closed"] = _count(
            conn,
            f"SELECT COUNT(*) FROM ops_alerts a WHERE {alert_where} "
            "AND a.closed_at IS NOT NULL AND a.closed_at >= :start AND a.closed_at <= :end",
            params,
        )

    if _table_exists(conn, "ops_alert_overrides"):
        ov_where = _territory_where("o", [scope], params)
        metrics["overrides"] = _count(
            conn,
            f"SELECT COUNT(*) FROM ops_alert_overrides o WHERE {ov_where} "
            "AND o.decided_at >= :start AND o.decided_at <= :end",
            params,
        )
        from sqlalchemy import text

        rows = conn.execute(
            text(
                f"SELECT o.override_reason, COUNT(*) AS n FROM ops_alert_overrides o WHERE {ov_where} "
                "AND o.decided_at >= :start AND o.decided_at <= :end GROUP BY o.override_reason"
            ),
            params,
        ).mappings().fetchall()
        reasons = _empty_reasons()
        false_n = 0
        for row in rows:
            code = row["override_reason"]
            n = int(row["n"] or 0)
            if code in reasons:
                reasons[code] = n
            if code in FALSE_ALARM_REASONS:
                false_n += n
        metrics["override_reasons"] = reasons
        metrics["false_alarm_overrides"] = false_n
        metrics["override_rate"] = _rate(metrics["overrides"], metrics["alerts_generated"])
        metrics["false_alarm_rate"] = _rate(false_n, metrics["overrides"])

    follow = metrics["follow_up"]
    if _table_exists(conn, "ops_care_transitions") and _table_exists(conn, "acs_hospitalizations"):
        hosp_where = _territory_where("h", [scope], params)
        follow["transitions_completed"] = _count(
            conn,
            "SELECT COUNT(*) FROM ops_care_transitions t "
            "JOIN acs_hospitalizations h ON h.hospitalization_id = t.hospitalization_id "
            f"WHERE {hosp_where} AND t.status='COMPLETED' AND t.completed_at >= :start AND t.completed_at <= :end",
            params,
        )
        follow["transitions_open"] = _count(
            conn,
            "SELECT COUNT(*) FROM ops_care_transitions t "
            "JOIN acs_hospitalizations h ON h.hospitalization_id = t.hospitalization_id "
            f"WHERE {hosp_where} AND t.status <> 'COMPLETED'",
            params,
        )
    if _table_exists(conn, "acs_visits"):
        visit_where = _territory_where("v", [scope], params)
        follow["visits_completed"] = _count(
            conn,
            f"SELECT COUNT(*) FROM acs_visits v WHERE {visit_where} "
            "AND v.status='COMPLETED' AND v.completed_at >= :start AND v.completed_at <= :end",
            params,
        )
    if _table_exists(conn, "wa_care_plans") and _table_exists(conn, "enrollments"):
        from sqlalchemy import bindparam, text
        from src.ops.central_store import _patient_ref

        enrolled = conn.execute(
            text(f"SELECT e.patient_id FROM enrollments e WHERE {enroll_where}"), params
        ).fetchall()
        refs = [_patient_ref(row[0]) for row in enrolled]
        if refs:
            follow["care_plans_completed"] = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM wa_care_plans p WHERE p.patient_ref IN :refs "
                        "AND p.status='COMPLETED' AND p.updated_at >= :start AND p.updated_at <= :end"
                    ).bindparams(bindparam("refs", expanding=True)),
                    {"refs": refs, "start": params["start"], "end": params["end"]},
                ).scalar()
                or 0
            )
    return metrics
