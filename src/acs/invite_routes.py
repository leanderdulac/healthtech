"""Rotas admin dos convites de ACS/enfermeira (DRAFT). Montadas só com ACS_INVITES_ENABLED=true.

Quem pode: escopo `admin` — chave admin (X-API-Key) na API secure, ou a sessão admin do
painel no servidor principal (DASHBOARD_ADMIN_EMAILS). A sessão em POST exige Origin do
painel (CSRF), regra já existente em `dashboard_session`.

O link de uso único volta só na resposta de criar/reenviar; nunca é gravado nem logado.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from src.acs import invites
from src.acs.config import INVITE_TTL_MAX_HOURS, INVITE_TTL_MIN_HOURS, invites_enabled
from src.acs.store import AcsError

try:
    from app.security.auth import mask_api_key, require_scope
except ImportError:  # monólito
    from src.security.auth import mask_api_key, require_scope


def ensure_invites_enabled() -> None:
    if not invites_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(
    prefix="/api/v1/admin/acs/invites",
    tags=["admin", "acs"],
    dependencies=[Depends(ensure_invites_enabled)],
)

TerritoryId = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TerritoryIn(Strict):
    municipality_id: str = TerritoryId
    ubs_id: str = TerritoryId
    microarea_id: str = TerritoryId


class InviteCreate(Strict):
    email: str = Field(..., min_length=6, max_length=254)
    display_name: str = Field(..., min_length=2, max_length=120)
    assignments: list[TerritoryIn] = Field(..., min_length=1, max_length=invites.MAX_TERRITORIES)
    ttl_hours: int | None = Field(default=None, ge=INVITE_TTL_MIN_HOURS, le=INVITE_TTL_MAX_HOURS)


class InviteResend(Strict):
    ttl_hours: int | None = Field(default=None, ge=INVITE_TTL_MIN_HOURS, le=INVITE_TTL_MAX_HOURS)


def admin_ref_of(principal: str) -> str:
    """Rótulo do admin para auditoria: hash da sessão do painel ou chave mascarada."""
    value = str(principal or "")
    if value.startswith("sessao_"):
        return "painel:" + value[len("sessao_"):][:24]
    return f"admin:{mask_api_key(value)}"


def _error(exc: AcsError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"error_code": exc.code, **exc.extra})


@router.get("/territories")
def admin_list_acs_territories(principal: str = Depends(require_scope("admin"))):
    """Catálogo somente leitura de IDs (e nomes opcionais) de município/UBS/microárea em uso."""
    try:
        data = invites.list_territories()
    except AcsError as exc:
        raise _error(exc) from exc
    return JSONResponse(data, headers=NO_STORE)


@router.get("/web-access")
def admin_list_acs_web_access(principal: str = Depends(require_scope("admin"))):
    """Base da reconciliação de acesso Web (Identity): subject, território e situação efetiva. Sem PII."""
    try:
        data = invites.list_web_access()
    except AcsError as exc:
        raise _error(exc) from exc
    return JSONResponse(data, headers=NO_STORE)


class WebAccessLookup(Strict):
    email: str = Field(..., min_length=6, max_length=254)


@router.post("/web-access/lookup")
def admin_lookup_acs_web_access(body: WebAccessLookup, principal: str = Depends(require_scope("admin"))):
    """1º login na Hygia Web: convite em aberto (um território) do e-mail VERIFICADO da sessão. Sem nome/subject."""
    try:
        data = invites.web_access_lookup(body.email)
    except AcsError as exc:
        raise _error(exc) from exc
    return JSONResponse(data, headers=NO_STORE)


@router.get("")
def admin_list_acs_invites(
    status: Literal["PENDING", "ACCEPTED", "REVOKED", "EXPIRED"] | None = Query(default=None),
    principal: str = Depends(require_scope("admin")),
):
    try:
        items = invites.list_invites(status)
    except AcsError as exc:
        raise _error(exc) from exc
    return JSONResponse({"items": items, "total": len(items)}, headers=NO_STORE)


@router.post("", status_code=201)
def admin_create_acs_invite(body: InviteCreate, principal: str = Depends(require_scope("admin"))):
    try:
        out = invites.create_invite(
            admin_ref_of(principal),
            body.email,
            body.display_name,
            [a.model_dump() for a in body.assignments],
            body.ttl_hours,
        )
    except AcsError as exc:
        raise _error(exc) from exc
    return JSONResponse(out, status_code=201, headers=NO_STORE)


@router.post("/{invite_id}/resend")
def admin_resend_acs_invite(
    invite_id: str,
    body: InviteResend | None = None,
    principal: str = Depends(require_scope("admin")),
):
    try:
        out = invites.resend_invite(admin_ref_of(principal), invite_id, (body.ttl_hours if body else None))
    except AcsError as exc:
        raise _error(exc) from exc
    return JSONResponse(out, headers=NO_STORE)


@router.post("/{invite_id}/revoke")
def admin_revoke_acs_invite(invite_id: str, principal: str = Depends(require_scope("admin"))):
    try:
        out = invites.revoke_invite(admin_ref_of(principal), invite_id)
    except AcsError as exc:
        raise _error(exc) from exc
    return JSONResponse(out, headers=NO_STORE)


def include_acs_invite_routes(application) -> bool:
    """Monta as rotas só com a flag ligada. Devolve True se montou."""
    if not invites_enabled():
        return False
    application.include_router(router)
    return True
