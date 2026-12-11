"""GET /api/v1/visits — leitura das visitas do ACS (OS) para a Web profissional.

Somente leitura sobre `acs_visits`, filtrada por território **antes** de
LIMIT/OFFSET (mesma semântica de escopo de GET /api/v1/patients). Sem
território, nenhuma página é devolvida (fail-closed, inclusive para admin).

Lacunas do contrato atual (não inventadas aqui):
- `acs_visits` não tem `alert_id`, tipo/prazo de SLA nem ACS atribuído;
- o relatório do ACS é cifrado e NÃO é devolvido: só `report_received`.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query

from src.ops.operational_patients import (
    InvalidTerritoryScope,
    OperationalDbUnavailable,
    TerritoryScope,
    _open_enrollment_field,
    get_engine,
    parse_territory_scopes,
)

try:
    from app.security.auth import require_scope
except ImportError:
    from src.security.auth import require_scope

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["visits"])

VISIT_STATUSES = ("SCHEDULED", "IN_PROGRESS", "COMPLETED")

_COLUMNS = (
    "v.visit_id, v.patient_id, v.municipality_id, v.ubs_id, v.microarea_id, v.scheduled_for, "
    "v.kind, v.status, v.started_at, v.completed_at, v.outcome, "
    "CASE WHEN v.report IS NULL THEN 0 ELSE 1 END AS report_received, "
    "v.version, v.created_at, v.updated_at, "
    "e.display_name AS patient_display_name, e.programs AS patient_programs, e.is_demo AS patient_is_demo, "
    "e.municipality_id AS patient_municipality_id, e.ubs_id AS patient_ubs_id"
)
_ORDER = "ORDER BY v.scheduled_for ASC, v.visit_id ASC"


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _programs(value: Any) -> List[str]:
    import json

    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _row(row: Any) -> Dict[str, Any]:
    m = row._mapping
    patient = None
    if m["patient_display_name"]:
        patient = {
            "patient_id": m["patient_id"],
            # Cadastro pode estar cifrado (R8, enc1:): abre igual a GET /patients e às rotas da Central.
            "display_name": _open_enrollment_field(m["patient_display_name"], "enrollment.display_name"),
            "programs": _programs(m["patient_programs"]),
            "is_demo": bool(m["patient_is_demo"]),
            "municipality_id": m["patient_municipality_id"],
            "ubs_id": m["patient_ubs_id"],
        }
    return {
        "visit_id": m["visit_id"],
        "patient_id": m["patient_id"],
        "municipality_id": m["municipality_id"],
        "ubs_id": m["ubs_id"],
        "microarea_id": m["microarea_id"],
        "scheduled_for": _iso(m["scheduled_for"]),
        "kind": m["kind"],
        "status": m["status"],
        "started_at": _iso(m["started_at"]),
        "completed_at": _iso(m["completed_at"]),
        "outcome": m["outcome"],
        "report_received": bool(m["report_received"]),
        "version": int(m["version"] or 1),
        "created_at": _iso(m["created_at"]),
        "updated_at": _iso(m["updated_at"]),
        "patient": patient,
    }


def _where(territories: Sequence[TerritoryScope], status: Optional[str], visit_id: Optional[str]):
    params: Dict[str, Any] = {}
    parts: List[str] = []
    for idx, scope in enumerate(territories):
        params[f"m{idx}"] = scope.municipality_id
        clause = f"v.municipality_id = :m{idx}"
        if scope.ubs_id is not None:
            params[f"u{idx}"] = scope.ubs_id
            clause += f" AND v.ubs_id = :u{idx}"
            if scope.microarea_id is not None:
                params[f"a{idx}"] = scope.microarea_id
                clause += f" AND v.microarea_id = :a{idx}"
        parts.append(f"({clause})")
    clauses = ["(" + " OR ".join(parts) + ")"]
    if status:
        clauses.append("v.status = :status")
        params["status"] = status
    if visit_id:
        clauses.append("v.visit_id = :visit_id")
        params["visit_id"] = visit_id
    return " WHERE " + " AND ".join(clauses), params


def list_visits(
    territories: Sequence[TerritoryScope],
    limit: int = 50,
    offset: int = 0,
    *,
    status: Optional[str] = None,
    visit_id: Optional[str] = None,
):
    scopes = list(territories)
    if not scopes:
        return [], 0
    engine = get_engine()
    if engine is None:
        raise OperationalDbUnavailable("DATABASE_URL não configurada")
    from sqlalchemy import text

    where, params = _where(scopes, status, visit_id)
    page = dict(params, limit=int(limit), offset=int(offset))
    try:
        with engine.connect() as conn:
            total = int(conn.execute(text(f"SELECT COUNT(*) FROM acs_visits v{where}"), params).scalar_one())
            rows = conn.execute(
                text(
                    f"SELECT {_COLUMNS} FROM acs_visits v "
                    f"LEFT JOIN enrollments e ON e.patient_id = v.patient_id{where} "
                    f"{_ORDER} LIMIT :limit OFFSET :offset"
                ),
                page,
            ).fetchall()
    except Exception as exc:  # nunca devolve SQL/URL ao cliente
        logger.warning("Falha ao listar visitas do ACS: %s", type(exc).__name__)
        raise OperationalDbUnavailable(type(exc).__name__) from exc
    return [_row(r) for r in rows], total


@router.get("/visits")
def get_visits(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    status: Optional[str] = Query(default=None),
    visit_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Visitas do ACS no território pedido pelo BFF (já autorizado no Identity)."""
    if status is not None and status not in VISIT_STATUSES:
        raise HTTPException(status_code=400, detail="status inválido")
    try:
        territories = parse_territory_scopes(
            municipality_id=municipality_id, ubs_id=ubs_id, microarea_id=microarea_id
        )
    except InvalidTerritoryScope as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not territories:
        raise HTTPException(status_code=422, detail="território obrigatório")
    try:
        items, total = list_visits(territories, limit, offset, status=status, visit_id=visit_id)
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail="Visitas indisponíveis.") from exc
    return {"items": items, "total": total, "limit": limit, "offset": offset}
