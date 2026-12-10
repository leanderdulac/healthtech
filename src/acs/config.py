"""Configuração da API do ACS. Tudo desligado por padrão (fail-closed)."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_ROLES_CLAIM = "https://higianext2u.com.br/roles"
# Nomes aceitos no claim de papéis/permissões do Auth0 para o papel ACS.
ACS_ROLE_NAMES: frozenset[str] = frozenset({"acs", "next2u:acs", "role:acs", "acs:field"})


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def acs_enabled() -> bool:
    """Flag mestra. Sem `ACS_API_ENABLED=true` as rotas não são montadas e respondem 404."""
    return _env("ACS_API_ENABLED", "false").lower() in {"1", "true", "yes", "on"}


def _flag(name: str) -> bool:
    return _env(name, "false").lower() in {"1", "true", "yes", "on"}


def invites_enabled() -> bool:
    """Convites de ACS/enfermeira (cadastro por indicação). Desligado por padrão.

    Liga as rotas admin `/api/v1/admin/acs/invites*` e o portão de convite no login
    do ACS (expiração/revogação). Exige a migração 009 aplicada antes.
    """
    return _flag("ACS_INVITES_ENABLED")


def invite_email_delivery() -> bool:
    """Se true, o Auth0 manda o e-mail de definição de senha. Padrão: false (admin copia o link)."""
    return _flag("ACS_INVITE_EMAIL_DELIVERY")


def territory_catalog_json() -> str:
    """Catálogo opcional de NOMES de território (não há tabela de nomes no Core).

    JSON: {"<municipio_id>": {"name": "...", "ubs": {"<ubs_id>": {"name": "...",
    "microareas": {"<microarea_id>": "nome"}}}}}. Só rótulos e IDs; nenhum dado de paciente.
    """
    return _env("ACS_TERRITORY_CATALOG_JSON")


INVITE_TTL_MIN_HOURS = 1
INVITE_TTL_MAX_HOURS = 168  # 7 dias


def invite_default_ttl_hours() -> int:
    try:
        value = int(_env("ACS_INVITE_TTL_HOURS", "72"))
    except ValueError:
        value = 72
    return max(INVITE_TTL_MIN_HOURS, min(INVITE_TTL_MAX_HOURS, value))


@dataclass(frozen=True)
class AcsAuthConfig:
    domain: str
    audience: str
    roles_claim: str
    native_client_id: str

    @property
    def issuer(self) -> str:
        return f"https://{self.domain}/"


def load_auth_config() -> AcsAuthConfig | None:
    """Auth0: mesmo tenant do painel (AUTH0_DOMAIN), API própria do ACS (audience).

    `ACS_AUTH0_NATIVE_CLIENT_ID` é público (app nativo com PKCE, sem client secret);
    serve só para conferir `azp` quando o token traz várias audiences.
    """
    domain = _env("ACS_AUTH0_DOMAIN") or _env("AUTH0_DOMAIN")
    audience = _env("ACS_AUTH0_AUDIENCE")
    if not domain or not audience or "/" in domain or ":" in domain:
        return None
    return AcsAuthConfig(
        domain=domain,
        audience=audience,
        roles_claim=_env("ACS_ROLES_CLAIM", DEFAULT_ROLES_CLAIM),
        native_client_id=_env("ACS_AUTH0_NATIVE_CLIENT_ID"),
    )
