"""
API Keys + scopes + autorização por paciente (anti-IDOR).

Escopos:
  - wearables:write  — ingestão de telemetria
  - wearables:read   — latest / history
  - admin            — search reindex / status / LGPD
  - care_plan:write  — Web/BFF cadastra plano, consentimento WhatsApp e agendas
  - whatsapp:care_plan — SM Click busca lembretes devidos e reporta status/relatos

Chaves (exatas, comparadas com hmac.compare_digest — sem prefix matching):
  - ADMIN_API_KEY ou API_KEY → todos os escopos
  - INGEST_API_KEY → wearables:write
  - READ_API_KEY → wearables:read
  - SMCLICK_READ_API_KEY → wearables:read (exclusiva do SM Click)
  - SMCLICK_CARE_PLAN_API_KEY → whatsapp:care_plan (SM Click; separada da de leitura)
  - CARE_PLAN_WRITE_API_KEY → care_plan:write + central:write (BFF da Web: plano WhatsApp e ações da Central)

A chave de leitura do SM Click NUNCA ganha whatsapp:care_plan: ver um paciente
não autoriza enviar conteúdo a ele por WhatsApp.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from typing import Callable, Optional, Set

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

try:  # login do painel (opcional; não existe na imagem secure enxuta)
    from src.security import dashboard_session as _dashboard_session
except ImportError:  # pragma: no cover
    _dashboard_session = None


def _session_principal(conn):
    """Sessão do painel (login Auth0) no lugar da chave, se o login estiver ligado."""
    if _dashboard_session is None or conn is None:
        return None
    try:
        return _dashboard_session.principal_from_connection(conn)
    except Exception as exc:  # nunca derruba a rota por causa do login
        logger.warning("Falha ao ler sessão do painel: %s", type(exc).__name__)
        return None


def _session_scopes(value):
    if _dashboard_session is None:
        return None
    return _dashboard_session.session_scopes_of(value)

CARE_PLAN_WRITE_SCOPE = "care_plan:write"
WHATSAPP_CARE_PLAN_SCOPE = "whatsapp:care_plan"
CENTRAL_WRITE_SCOPE = "central:write"
ALL_SCOPES = frozenset(
    {"wearables:write", "wearables:read", "admin", CARE_PLAN_WRITE_SCOPE, WHATSAPP_CARE_PLAN_SCOPE, CENTRAL_WRITE_SCOPE}
)

API_KEY_HEADER_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_HEADER_NAME, auto_error=False)

_WEAK_KEYS = frozenset(
    {
        "",
        "healthtech_live_key_2026",
        "default-key",
        "change-me",
        "secret",
        "123456",
    }
)

_WEAK_SALTS = frozenset(
    {
        "",
        "default-salt",
        "altere-este-salt-em-producao",
        "change-me",
        "secret",
    }
)


def mask_api_key(key: Optional[str]) -> str:
    if not key:
        return "anonymous"
    if len(key) <= 8:
        return "***"
    return f"{key[:7]}***{key[-4:]}"


def _safe_eq(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except Exception:
        return False


def get_key_scopes(provided_key: Optional[str], settings: Optional[Settings] = None) -> Set[str]:
    settings = settings or get_settings()

    if settings.is_auth_disabled:
        return set(ALL_SCOPES)

    if not provided_key:
        return set()

    session_scopes = _session_scopes(provided_key)
    if session_scopes is not None:
        return set(session_scopes)

    scopes: Set[str] = set()
    admin_key = (settings.admin_api_key or settings.api_key or "").strip()
    ingest_key = (settings.ingest_api_key or "").strip()
    read_key = (settings.read_api_key or "").strip()
    smclick_key = (settings.smclick_read_api_key or "").strip()
    smclick_care_key = (settings.smclick_care_plan_api_key or "").strip()
    care_write_key = (settings.care_plan_write_api_key or "").strip()

    if admin_key and _safe_eq(provided_key, admin_key):
        scopes.update(ALL_SCOPES)

    if ingest_key and _safe_eq(provided_key, ingest_key):
        scopes.add("wearables:write")

    if read_key and _safe_eq(provided_key, read_key):
        scopes.add("wearables:read")

    if smclick_key and _safe_eq(provided_key, smclick_key):
        scopes.add("wearables:read")

    if smclick_care_key and _safe_eq(provided_key, smclick_care_key):
        scopes.add(WHATSAPP_CARE_PLAN_SCOPE)

    if care_write_key and _safe_eq(provided_key, care_write_key):
        scopes.add(CARE_PLAN_WRITE_SCOPE)
        scopes.add(CENTRAL_WRITE_SCOPE)

    # Dev-only: chaves de teste longas usadas nos testes unitários (nunca em prod)
    if not settings.is_production:
        dev_map = {
            "ht_admin_test_key_32chars_long_token": set(ALL_SCOPES),
            "ht_ingest_test_key_32chars_long_token": {"wearables:write"},
            "ht_read_test_key_32chars_long_token": {"wearables:read"},
            "ht_smclick_care_test_key_32chars_token": {WHATSAPP_CARE_PLAN_SCOPE},
            "ht_care_write_test_key_32chars_token": {CARE_PLAN_WRITE_SCOPE, CENTRAL_WRITE_SCOPE},
        }
        if provided_key in dev_map:
            scopes.update(dev_map[provided_key])

    return scopes


def verify_api_key(provided: Optional[str], settings: Optional[Settings] = None) -> bool:
    settings = settings or get_settings()
    if settings.is_auth_disabled:
        return True
    return len(get_key_scopes(provided, settings)) > 0



def _resolve_credential(request, x_api_key, required_scope, verify, scopes_of):
    """Credencial efetiva da requisição: chave do header ou sessão do painel.

    - chave válida com o escopo pedido → a chave (clientes de API seguem iguais);
    - senão, sessão válida do painel com o escopo → a sessão. Isso cobre o
      navegador logado que ainda guarda uma chave antiga/rotacionada no
      localStorage: a chave recusada não derruba quem já entrou no painel;
    - sem sessão → devolve a própria chave (o chamador responde 401/403).
    A chave recusada nunca é logada.
    """
    if x_api_key and verify(x_api_key) and required_scope in scopes_of(x_api_key):
        return x_api_key
    session = _session_principal(request)
    if session is not None and (
        not x_api_key
        or not verify(x_api_key)
        or required_scope in scopes_of(session)
    ):
        return session
    return x_api_key


async def require_api_key(
    x_api_key: Optional[str] = Security(api_key_header),
    settings: Settings = Depends(get_settings),
) -> str:
    if verify_api_key(x_api_key, settings) and x_api_key:
        return x_api_key
    if settings.is_auth_disabled:
        return x_api_key or "dev_bypass_key"
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="API key inválida ou ausente. Envie o header X-API-Key válido.",
        headers={"WWW-Authenticate": "ApiKey"},
    )


def require_scope(required_scope: str) -> Callable:
    async def scope_dependency(
        request: Request,
        x_api_key: Optional[str] = Security(api_key_header),
        settings: Settings = Depends(get_settings),
    ) -> str:
        x_api_key = _resolve_credential(
            request,
            x_api_key,
            required_scope,
            lambda key: verify_api_key(key, settings),
            lambda key: get_key_scopes(key, settings),
        )
        if settings.is_auth_disabled:
            return x_api_key or "dev_bypass_key"

        if not x_api_key or not verify_api_key(x_api_key, settings):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="API key inválida ou ausente. Envie o header X-API-Key.",
                headers={"WWW-Authenticate": "ApiKey"},
            )

        user_scopes = get_key_scopes(x_api_key, settings)
        if required_scope not in user_scopes:
            logger.warning(
                "Acesso negado: chave '%s' sem escopo '%s' (atual: %s)",
                mask_api_key(x_api_key),
                required_scope,
                user_scopes,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Acesso proibido. O escopo '{required_scope}' "
                    "é necessário para esta operação."
                ),
            )
        return x_api_key

    return scope_dependency


def check_patient_authorization(
    provided_key: Optional[str],
    target_patient_id: str,
    settings: Optional[Settings] = None,
) -> bool:
    settings = settings or get_settings()
    if settings.is_auth_disabled:
        return True
    if not provided_key:
        return False

    scopes = get_key_scopes(provided_key, settings)
    if "admin" in scopes:
        return True

    allowed = settings.get_allowed_patients()
    if allowed:
        if allowed & {"*", "ALL", "all"}:
            return True
        return target_patient_id in allowed
    if settings.is_production:
        logger.warning(
            "IDOR: ALLOWED_PATIENT_IDS não configurado em produção — "
            "negando acesso cross-patient para chave não-admin."
        )
        return False
    return True


def require_patient_access(required_scope: str = "wearables:read") -> Callable:
    async def patient_dependency(
        patient_id: str,
        request: Request,
        x_api_key: Optional[str] = Security(api_key_header),
        settings: Settings = Depends(get_settings),
    ) -> str:
        x_api_key = _resolve_credential(
            request,
            x_api_key,
            required_scope,
            lambda key: verify_api_key(key, settings),
            lambda key: get_key_scopes(key, settings),
        )
        if settings.is_auth_disabled:
            return x_api_key or "dev_bypass_key"

        if not x_api_key or not verify_api_key(x_api_key, settings):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="API key inválida ou ausente. Envie o header X-API-Key.",
                headers={"WWW-Authenticate": "ApiKey"},
            )

        user_scopes = get_key_scopes(x_api_key, settings)
        if required_scope not in user_scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Acesso proibido. O escopo '{required_scope}' "
                    "é necessário para esta operação."
                ),
            )

        if not check_patient_authorization(x_api_key, patient_id, settings):
            logger.warning(
                "IDOR bloqueado: chave '%s' tentou acessar paciente '%s'",
                mask_api_key(x_api_key),
                patient_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Acesso proibido. A chave fornecida não tem autorização "
                    f"para os dados do paciente '{patient_id}'."
                ),
            )
        return x_api_key

    return patient_dependency


def validate_secret_salt(settings: Optional[Settings] = None) -> str:
    settings = settings or get_settings()
    salt = settings.secret_salt
    weak = salt.strip().lower() in _WEAK_SALTS or salt in _WEAK_SALTS
    if weak:
        msg = (
            "SECRET_SALT ausente ou inseguro. "
            "Defina um valor forte em .env (ex.: openssl rand -hex 32)."
        )
        if settings.is_production:
            raise RuntimeError(msg)
        logger.warning(msg)
    return salt


def validate_api_keys_on_startup(settings: Optional[Settings] = None) -> None:
    settings = settings or get_settings()
    if settings.is_auth_disabled or not settings.is_production:
        return
    keys = [
        settings.admin_api_key or settings.api_key,
        settings.ingest_api_key,
        settings.read_api_key,
        settings.smclick_read_api_key,
        settings.smclick_care_plan_api_key,
        settings.care_plan_write_api_key,
    ]
    configured = [k for k in keys if k and k.strip()]
    if not configured:
        raise RuntimeError(
            "Em produção é obrigatório configurar API_KEY/ADMIN_API_KEY "
            "(e preferencialmente INGEST_API_KEY / READ_API_KEY)."
        )
    for k in configured:
        if k.strip().lower() in _WEAK_KEYS or len(k) < 24:
            raise RuntimeError(
                "API key fraca ou curta detectada. Use chaves fortes "
                "(ex.: openssl rand -hex 32)."
            )


def generate_api_key(prefix: str = "ht_live_") -> str:
    return f"{prefix}{secrets.token_urlsafe(32)}"
