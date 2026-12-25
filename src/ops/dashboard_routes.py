"""Rotas públicas do painel ops (sem chave privilegiada no browser)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security

from src.ops.operational_patients import InvalidTerritoryScope, OperationalDbUnavailable, parse_territory_scopes
from src.ops.scorecard import build_scorecard, parse_window_days
from src.security import dashboard_session

try:
    from app.security.auth import api_key_header, get_key_scopes
except ImportError:  # pragma: no cover - execução sem pacote secure
    from src.security.auth import api_key_header, get_key_scopes

router = APIRouter(prefix="/api/v1/ops", tags=["ops-dashboard"])

_PUBLIC_DEVICE_FIELDS = (
    "device_id",
    "patient_id",
    "last_seen",
    "received_at",
    "last_seen_local",
    "device_time_local",
    "online",
    "age_seconds",
    "heart_rate",
    "spo2",
    "steps",
    "blood_pressure_sys",
    "blood_pressure_dia",
    "device_model",
    "last_steps_at",
    "last_bp_at",
    "last_spo2_at",
    "watch_battery_pct",
    "watch_battery_at",
    "synthetic",
)


def _public_device_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {key: row.get(key) for key in _PUBLIC_DEVICE_FIELDS if key in row}


async def fleet_viewer_gate(
    request: Request,
    x_api_key: Optional[str] = Security(api_key_header),
) -> None:
    """Frota pública só enquanto o login não for obrigatório.

    Em `DASHBOARD_AUTH_MODE=required` exige sessão do painel com leitura ou
    chave com `wearables:read` no header (scripts/next2u-web).
    """
    if dashboard_session.auth_mode() != "required":
        return None
    if x_api_key:
        if "wearables:read" in get_key_scopes(x_api_key):
            return None
    else:
        principal = dashboard_session.principal_from_connection(request)
        if principal is not None and "wearables:read" in principal.session_scopes:
            return None
    raise HTTPException(
        status_code=401,
        detail="Entre no painel para ver a frota.",
        headers={"WWW-Authenticate": "ApiKey"},
    )


@router.get("/dashboard-bootstrap")
def dashboard_bootstrap() -> Dict[str, Any]:
    """Config pública do painel. Nunca inclui chave de API."""
    return {
        "auth": dashboard_session.public_status(),
        "ok": True,
        "fleet_poll_ms": 2000,
        "page_size": 50,
        "max_devices": 500,
        "fleet_summary_path": "/api/v1/ops/fleet-summary",
        "device_details_path": "/api/v1/ops/devices/{device_id}",
        "auth_required_for": ["websocket", "ingest", "patient_history", "device_details"],
    }


@router.get("/fleet-summary", dependencies=[Depends(fleet_viewer_gate)])
def fleet_summary(
    q: str = Query(default=""),
    online: Optional[bool] = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=10000),
    include_synthetic: bool = Query(
        default=False,
        description="Se true, inclui devices de smoke/probe/timecheck. Padrão: ocultos.",
    ),
) -> Dict[str, Any]:
    """Resumo somente-leitura da frota para o dashboard público.

    Expõe no máximo os campos compactos já mostrados na tabela (sem `latest`,
    sem histórico, sem chave, sem município/UBS). Devices sintéticos ficam
    de fora por padrão.
    """
    from src.ops.dashboard_fleet import present_fleet

    payload = present_fleet(
        q=q,
        online=online,
        limit=limit,
        offset=offset,
        include_latest=False,
        include_synthetic=include_synthetic,
    )
    return {
        "ok": True,
        "public": True,
        "source": payload.get("source"),
        "counts": payload.get("counts") or {},
        "limit": payload.get("limit"),
        "offset": payload.get("offset"),
        "coverage": payload.get("coverage"),
        "include_synthetic": bool(payload.get("include_synthetic")),
        "devices": [_public_device_row(row) for row in (payload.get("devices") or [])],
    }


async def scorecard_viewer_gate(
    request: Request,
    x_api_key: Optional[str] = Security(api_key_header),
) -> None:
    """Scorecard sempre autenticado: sessão do painel com leitura ou chave wearables:read."""
    if x_api_key:
        if "wearables:read" in get_key_scopes(x_api_key):
            return None
        raise HTTPException(status_code=403, detail="Acesso proibido. O escopo 'wearables:read' é necessário para esta operação.")
    principal = dashboard_session.principal_from_connection(request)
    if principal is not None and "wearables:read" in principal.session_scopes:
        return None
    raise HTTPException(
        status_code=401,
        detail="Entre no painel para ver o scorecard.",
        headers={"WWW-Authenticate": "ApiKey"},
    )


@router.get("/scorecard", dependencies=[Depends(scorecard_viewer_gate)])
def ops_scorecard(
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    days: int = Query(default=30, ge=1, le=365),
) -> Dict[str, Any]:
    """Scorecard agregado por município/UBS para o painel. Sem PII."""
    try:
        territories = parse_territory_scopes(municipality_id=municipality_id, ubs_id=ubs_id, microarea_id=microarea_id)
    except InvalidTerritoryScope as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not territories:
        raise HTTPException(status_code=422, detail="território obrigatório")
    try:
        parse_window_days(days)
        return build_scorecard(territories, days=days)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail="Scorecard indisponível.") from exc
