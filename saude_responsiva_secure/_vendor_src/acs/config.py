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
