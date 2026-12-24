"""Autenticação do ACS: Bearer (access token Auth0, RS256) + papel `acs` + lotação no Core.

- A identidade vem do Auth0 (mesmo tenant do painel, API com audience própria).
- O território NÃO vem do token: vem da tabela `acs_assignments` no Core,
  gerida por admin. Sem lotação ativa => 403 (fail-closed).
- O `sub` é guardado só como hash (`actor_ref`); token e claims nunca vão para log.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, status

from src.acs.config import ACS_ROLE_NAMES, AcsAuthConfig, acs_enabled, load_auth_config
from src.security.oidc_jwt import JwtVerificationError, verify_rs256_jwt

logger = logging.getLogger(__name__)

_JWKS_CACHE: dict[str, tuple[float, Mapping[str, Any]]] = {}
_JWKS_TTL = 3600


@dataclass(frozen=True)
class Territory:
    municipality_id: str
    ubs_id: str
    microarea_id: str


@dataclass(frozen=True)
class AcsPrincipal:
    actor_ref: str
    assignments: tuple[Territory, ...]
    clinic_wide: bool = False

    def covers(self, municipality_id: Any, ubs_id: Any, microarea_id: Any) -> bool:
        if self.clinic_wide:
            return True
        return any(
            t.municipality_id == municipality_id and t.ubs_id == ubs_id and t.microarea_id == microarea_id
            for t in self.assignments
        )


def actor_ref_for_subject(sub: str) -> str:
    """Hash estável do `sub` do Auth0 (minimização em log/auditoria)."""
    return "acs_" + hashlib.sha256(sub.encode("utf-8")).hexdigest()[:32]


def _fetch_jwks(cfg: AcsAuthConfig, force: bool = False) -> Mapping[str, Any]:
    cached = _JWKS_CACHE.get(cfg.domain)
    if cached and not force and cached[0] > time.time():
        return cached[1]
    import httpx

    resp = httpx.get(f"https://{cfg.domain}/.well-known/jwks.json", timeout=10.0)
    resp.raise_for_status()
    jwks = resp.json()
    _JWKS_CACHE[cfg.domain] = (time.time() + _JWKS_TTL, jwks)
    return jwks


def ensure_enabled() -> None:
    if not acs_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _unauthorized(code: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"error_code": code},
        headers={"WWW-Authenticate": 'Bearer realm="acs"'},
    )


def _forbidden(code: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={"error_code": code})


def has_acs_role(claims: Mapping[str, Any], cfg: AcsAuthConfig) -> bool:
    for key in (cfg.roles_claim, "permissions"):
        raw = claims.get(key)
        values = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
        if any(str(v).strip().lower() in ACS_ROLE_NAMES for v in values):
            return True
    return False


def verify_access_token(token: str, cfg: AcsAuthConfig) -> dict[str, Any]:
    return verify_rs256_jwt(
        token,
        issuer=cfg.issuer,
        audiences=[cfg.audience],
        jwks_provider=lambda force: _fetch_jwks(cfg, force=force),
        expected_azp=cfg.native_client_id or None,
    )


def clinic_principal_from_api_key(api_key: str) -> AcsPrincipal:
    """Enfermagem/Hígia: chave care_plan:write ou admin, sem lotação ACS."""
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:32]
    return AcsPrincipal(actor_ref="clinic_" + digest, assignments=(), clinic_wide=True)


def get_acs_or_clinic_principal(request: Request) -> AcsPrincipal:
    """ACS (Bearer + lotação) ou enfermagem/clínica (X-API-Key care_plan:write/admin)."""
    ensure_enabled()
    api_key = (request.headers.get("x-api-key") or "").strip()
    if api_key:
        try:
            from app.security.auth import get_key_scopes, verify_api_key
        except ImportError:  # monólito
            from src.security.auth import get_key_scopes, verify_api_key

        if verify_api_key(api_key):
            scopes = get_key_scopes(api_key)
            if scopes & {"admin", "care_plan:write"}:
                principal = clinic_principal_from_api_key(api_key)
                request.state.acs_actor_ref = principal.actor_ref
                return principal
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "ACS_CLINIC_SCOPE_REQUIRED",
                    "message": "A edição de cadastro pela enfermagem exige o escopo care_plan:write ou admin.",
                },
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "ACS_API_KEY_INVALID", "message": "API key inválida ou ausente."},
            headers={"WWW-Authenticate": "ApiKey"},
        )
    return get_acs_principal(request)


def get_acs_principal(request: Request) -> AcsPrincipal:
    """Dependency FastAPI. Ordem: flag → config → Bearer → assinatura/claims → papel → lotação."""
    ensure_enabled()
    cfg = load_auth_config()
    if cfg is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={"error_code": "ACS_AUTH_NOT_CONFIGURED"})
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("ACS_BEARER_REQUIRED")
    try:
        claims = verify_access_token(token.strip(), cfg)
    except JwtVerificationError as exc:
        logger.info("acs_auth rejected reason=%s", exc)
        raise _unauthorized("ACS_TOKEN_INVALID") from exc
    except Exception as exc:  # JWKS indisponível etc.
        logger.warning("acs_auth jwks_unavailable type=%s", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={"error_code": "ACS_AUTH_UNAVAILABLE"}) from exc
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise _unauthorized("ACS_TOKEN_INVALID")
    actor_ref = actor_ref_for_subject(sub)
    from src.acs import invites, store

    role_ok = has_acs_role(claims, cfg)
    assignments = store.load_assignments(actor_ref) if role_ok else ()
    if not role_ok or not assignments:
        # Acesso garantido no 1º login: conta nova (ex.: Google) com o MESMO e-mail VERIFICADO de um convite em
        # aberto é vinculada agora (e-mail lido do Auth0, nunca do aparelho). Sem convite = negação de sempre.
        if invites.claim_identity_by_email(sub, actor_ref):
            role_ok = True
            assignments = store.load_assignments(actor_ref)
    if not role_ok:
        _audit_denied(actor_ref, "auth.role_missing")
        raise _forbidden("ACS_ROLE_REQUIRED")
    if not assignments:
        _audit_denied(actor_ref, "auth.no_assignment")
        raise _forbidden("ACS_ASSIGNMENT_REQUIRED")

    try:
        denied = invites.login_gate(actor_ref)
    except store.AcsError as exc:
        raise HTTPException(status_code=exc.status, detail={"error_code": exc.code}) from exc
    if denied:
        _audit_denied(actor_ref, "auth." + denied.lower().removeprefix("acs_"))
        raise _forbidden(denied)
    principal = AcsPrincipal(actor_ref=actor_ref, assignments=assignments)
    request.state.acs_actor_ref = actor_ref
    return principal


def _audit_denied(actor_ref: str, action: str) -> None:
    try:
        from src.acs import store

        store.audit_standalone(actor_ref, action, "auth", None, "denied")
    except Exception:  # auditoria de negação é best-effort
        logger.info("acs_audit action=%s outcome=denied actor=%s", action, actor_ref[:12])
