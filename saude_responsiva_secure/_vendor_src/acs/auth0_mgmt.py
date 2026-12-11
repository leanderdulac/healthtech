"""Cliente mínimo da Management API do Auth0 para os convites de ACS/enfermeira.

Escopo (M2M "Next2U Core — convites ACS", client credentials):
  read:users, create:users, update:users, create:user_tickets,
  create:role_members, delete:role_members

Regras:
- client secret e access token NUNCA vão para log, resposta ou exceção;
- senha inicial é aleatória, descartada na hora (ninguém a conhece): a enfermeira
  define a dela pelo link de uso único (ticket de troca de senha);
- `verify_email=False` na criação: o Auth0 não manda e-mail nenhum por conta própria.
  O único caminho que envia e-mail é `send_password_email` (flag desligada por padrão).
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

from src.acs.config import _env

logger = logging.getLogger(__name__)

DEFAULT_CONNECTION = "Username-Password-Authentication"


class _RedactAuth0Urls(logging.Filter):
    """O httpx loga a URL em INFO; a busca por e-mail leva o e-mail na query.

    Para chamadas à Management API/dbconnections, troca a mensagem por uma sem URL.
    """

    _MARKERS = ("/api/v2/", "/dbconnections/", "/oauth/token")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "auth0.com" in msg and any(m in msg for m in self._MARKERS):
            record.msg = "HTTP Request: auth0 management (URL omitida)"
            record.args = ()
        return True


_REDACTOR = _RedactAuth0Urls()
for _name in ("httpx", "httpcore"):
    if not any(isinstance(f, _RedactAuth0Urls) for f in logging.getLogger(_name).filters):
        logging.getLogger(_name).addFilter(_REDACTOR)


class Auth0MgmtError(Exception):
    """Falha da Management API. `code` é seguro para resposta; nada de corpo cru."""

    def __init__(self, code: str, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Auth0User:
    user_id: str
    email: str
    blocked: bool = False
    logins_count: int = 0


@dataclass(frozen=True)
class Auth0Profile:
    """Só o necessário para o vínculo do 1º login: e-mail e se o Auth0 o considera verificado."""

    user_id: str
    email: str
    email_verified: bool


@dataclass(frozen=True)
class MgmtConfig:
    domain: str
    client_id: str
    client_secret: str
    connection: str
    role_id: str
    result_url: str
    native_client_id: str

    def __repr__(self) -> str:  # nunca expõe o segredo em repr/log
        return f"MgmtConfig(domain={self.domain!r}, connection={self.connection!r}, role_id=***)"


def load_mgmt_config() -> MgmtConfig | None:
    domain = _env("ACS_AUTH0_MGMT_DOMAIN") or _env("ACS_AUTH0_DOMAIN") or _env("AUTH0_DOMAIN")
    client_id = _env("ACS_AUTH0_MGMT_CLIENT_ID")
    client_secret = _env("ACS_AUTH0_MGMT_CLIENT_SECRET")
    role_id = _env("ACS_AUTH0_ROLE_ID")
    if not (domain and client_id and client_secret and role_id) or "/" in domain or ":" in domain:
        return None
    return MgmtConfig(
        domain=domain,
        client_id=client_id,
        client_secret=client_secret,
        connection=_env("ACS_AUTH0_CONNECTION", DEFAULT_CONNECTION),
        role_id=role_id,
        result_url=_env("ACS_INVITE_RESULT_URL"),
        native_client_id=_env("ACS_AUTH0_NATIVE_CLIENT_ID"),
    )


class Auth0Directory(Protocol):
    def find_user_by_email(self, email: str) -> Auth0User | None: ...
    def create_user(self, email: str, name: str, invite_id: str) -> Auth0User: ...
    def set_blocked(self, user_id: str, blocked: bool) -> None: ...
    def add_acs_role(self, user_id: str) -> None: ...
    def remove_acs_role(self, user_id: str) -> None: ...
    def password_ticket(self, user_id: str, ttl_seconds: int) -> str: ...
    def send_password_email(self, email: str) -> None: ...
    def get_profile(self, user_id: str) -> Auth0Profile | None: ...


def _random_password() -> str:
    # Atende qualquer política do Auth0 (maiúscula, minúscula, número, símbolo, 32+).
    return "Aa1!" + secrets.token_urlsafe(32)


class HttpAuth0Directory:
    """Implementação real (httpx). Usada só com a flag e o M2M configurados."""

    def __init__(self, cfg: MgmtConfig, http: Any = None):
        self._cfg = cfg
        self._http = http
        self._token: tuple[float, str] | None = None

    # -------------------------------------------------------------- transporte
    def _client(self):
        if self._http is None:
            import httpx

            self._http = httpx.Client(timeout=10.0)
        return self._http

    def _access_token(self) -> str:
        if self._token and self._token[0] > time.time():
            return self._token[1]
        resp = self._client().post(
            f"https://{self._cfg.domain}/oauth/token",
            json={
                "grant_type": "client_credentials",
                "client_id": self._cfg.client_id,
                "client_secret": self._cfg.client_secret,
                "audience": f"https://{self._cfg.domain}/api/v2/",
            },
        )
        if resp.status_code != 200:
            logger.warning("acs_invite auth0_token_failed status=%s", resp.status_code)
            raise Auth0MgmtError("ACS_INVITE_AUTH0_UNAVAILABLE", resp.status_code)
        body = resp.json()
        ttl = int(body.get("expires_in") or 600)
        self._token = (time.time() + max(60, ttl - 60), str(body["access_token"]))
        return self._token[1]

    def _call(self, method: str, path: str, *, json: Any = None, params: Any = None, ok=(200, 201, 204)) -> Any:
        resp = self._client().request(
            method,
            f"https://{self._cfg.domain}/api/v2/{path}",
            json=json,
            params=params,
            headers={"Authorization": f"Bearer {self._access_token()}"},
        )
        if resp.status_code not in ok:
            # Só o status vai para log: o corpo do Auth0 pode ecoar o e-mail.
            logger.warning("acs_invite auth0_call_failed op=%s %s status=%s", method, path.split("/")[0], resp.status_code)
            code = "ACS_INVITE_AUTH0_CONFLICT" if resp.status_code == 409 else "ACS_INVITE_AUTH0_FAILED"
            raise Auth0MgmtError(code, resp.status_code)
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    @staticmethod
    def _user(raw: Any) -> Auth0User:
        return Auth0User(
            user_id=str(raw["user_id"]),
            email=str(raw.get("email") or ""),
            blocked=bool(raw.get("blocked")),
            logins_count=int(raw.get("logins_count") or 0),
        )

    # -------------------------------------------------------------- operações
    def find_user_by_email(self, email: str) -> Auth0User | None:
        rows = self._call("GET", "users-by-email", params={"email": email}) or []
        for raw in rows:
            ident = raw.get("identities") or []
            if any(i.get("connection") == self._cfg.connection for i in ident) or not ident:
                return self._user(raw)
        return None

    def create_user(self, email: str, name: str, invite_id: str) -> Auth0User:
        raw = self._call("POST", "users", json={
            "connection": self._cfg.connection,
            "email": email,
            "name": name,
            "password": _random_password(),
            "email_verified": False,
            "verify_email": False,
            "app_metadata": {"next2u_invite_id": invite_id, "next2u_profile": "acs"},
        })
        return self._user(raw)

    def set_blocked(self, user_id: str, blocked: bool) -> None:
        self._call("PATCH", f"users/{quote(user_id, safe='')}", json={"blocked": bool(blocked)})

    def add_acs_role(self, user_id: str) -> None:
        self._call("POST", f"users/{quote(user_id, safe='')}/roles", json={"roles": [self._cfg.role_id]})

    def remove_acs_role(self, user_id: str) -> None:
        self._call("DELETE", f"users/{quote(user_id, safe='')}/roles", json={"roles": [self._cfg.role_id]})

    def password_ticket(self, user_id: str, ttl_seconds: int) -> str:
        body: dict[str, Any] = {
            "user_id": user_id,
            "ttl_sec": int(ttl_seconds),
            "mark_email_as_verified": True,
            "includeEmailInRedirect": False,
        }
        if self._cfg.result_url:
            body["result_url"] = self._cfg.result_url
        raw = self._call("POST", "tickets/password-change", json=body)
        ticket = str((raw or {}).get("ticket") or "")
        if not ticket.startswith("https://"):
            raise Auth0MgmtError("ACS_INVITE_AUTH0_FAILED")
        return ticket

    def get_profile(self, user_id: str) -> Auth0Profile | None:
        """E-mail + email_verified da conta (fonte autoritativa: Auth0). 404 = None."""
        try:
            raw = self._call("GET", f"users/{quote(user_id, safe='')}", params={"fields": "user_id,email,email_verified", "include_fields": "true"})
        except Auth0MgmtError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(raw, dict):
            return None
        return Auth0Profile(
            user_id=str(raw.get("user_id") or user_id),
            email=str(raw.get("email") or ""),
            email_verified=raw.get("email_verified") is True,
        )

    def send_password_email(self, email: str) -> None:
        """Pede ao Auth0 o e-mail de definição de senha (só com ACS_INVITE_EMAIL_DELIVERY=true)."""
        resp = self._client().post(
            f"https://{self._cfg.domain}/dbconnections/change_password",
            json={"client_id": self._cfg.native_client_id, "email": email, "connection": self._cfg.connection},
        )
        if resp.status_code != 200:
            logger.warning("acs_invite auth0_email_failed status=%s", resp.status_code)
            raise Auth0MgmtError("ACS_INVITE_EMAIL_FAILED", resp.status_code)


_DIRECTORY: Auth0Directory | None = None


def set_directory(directory: Auth0Directory | None) -> None:
    """Testes injetam um diretório falso; produção usa o HTTP."""
    global _DIRECTORY
    _DIRECTORY = directory


_HTTP_DIRECTORY: tuple[MgmtConfig, HttpAuth0Directory] | None = None


def get_directory() -> Auth0Directory | None:
    """Diretório real, reaproveitado enquanto a config não mudar (cache do token M2M)."""
    global _HTTP_DIRECTORY
    if _DIRECTORY is not None:
        return _DIRECTORY
    cfg = load_mgmt_config()
    if cfg is None:
        return None
    if _HTTP_DIRECTORY is None or _HTTP_DIRECTORY[0] != cfg:
        _HTTP_DIRECTORY = (cfg, HttpAuth0Directory(cfg))
    return _HTTP_DIRECTORY[1]
