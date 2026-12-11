"""Leitura da Central Operacional no Core: alertas, planos de cuidado e transições de cuidado.

GET /api/v1/alerts, /api/v1/care-plans e /api/v1/care-transitions, com a mesma semântica de
GET /api/v1/visits: escopo ``wearables:read`` (chave do BFF), território obrigatório e aplicado
ANTES de LIMIT/OFFSET; sem território → 422 (fail-closed, inclusive para admin). O BFF da Web
autoriza o profissional no Identity (atribuições + capability) e audita antes de chamar aqui.
"""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from src.ops.central_store import ALERT_STATUSES, list_alerts, list_care_plans, list_transitions
from src.ops.operational_patients import (
    InvalidTerritoryScope,
    OperationalDbUnavailable,
    parse_territory_scopes,
)

try:
    from app.security.auth import require_scope
except ImportError:
    from src.security.auth import require_scope

router = APIRouter(prefix="/api/v1", tags=["central-operacional"])


def _scopes(municipality_id, ubs_id, microarea_id):
    try:
        territories = parse_territory_scopes(municipality_id=municipality_id, ubs_id=ubs_id, microarea_id=microarea_id)
    except InvalidTerritoryScope as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not territories:
        raise HTTPException(status_code=422, detail="território obrigatório")
    return territories


def _page(fn, territories, limit, offset, label, **kwargs):
    try:
        items, total = fn(territories, limit, offset, **kwargs)
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"{label} indisponíveis.") from exc
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/alerts")
def get_alerts(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    status: Optional[str] = Query(default=None),
    alert_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Alertas da Central no território pedido pelo BFF (já autorizado no Identity)."""
    if status is not None and status not in ALERT_STATUSES:
        raise HTTPException(status_code=400, detail="status inválido")
    territories = _scopes(municipality_id, ubs_id, microarea_id)
    return _page(list_alerts, territories, limit, offset, "Alertas", status=status, alert_id=alert_id)


@router.get("/care-plans")
def get_care_plans(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    care_plan_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Planos de cuidado (WHATSAPP_CARE_PLAN, 008) dos pacientes do território; sem texto ao paciente."""
    territories = _scopes(municipality_id, ubs_id, microarea_id)
    return _page(list_care_plans, territories, limit, offset, "Planos de cuidado", care_plan_id=care_plan_id)


@router.get("/care-transitions")
def get_care_transitions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    hospitalization_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Internações e transições de cuidado (pós-alta) do território."""
    territories = _scopes(municipality_id, ubs_id, microarea_id)
    return _page(list_transitions, territories, limit, offset, "Transições", hospitalization_id=hospitalization_id)
