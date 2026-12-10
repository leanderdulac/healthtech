"""
Login de usuário do painel (Auth0 OIDC) — sessão server-side em cookie assinado.

Desligado por padrão (`DASHBOARD_AUTH_MODE=off`): nada muda no piloto até o
Leandro ligar a flag. Modos:

  - off       comportamento atual (frota pública, chave colada no navegador)
  - optional  botão "Entrar" disponível; chave colada continua valendo
  - required  /dashboard/* e /api/v1/ops/fleet-summary exigem sessão (ou chave
              de leitura no header, para scripts); a chave some do navegador

Fluxo: Authorization Code + PKCE (S256) com client secret (aplicação "Regular
Web App" no Auth0). O ID token é validado (RS256 via JWKS, iss, aud, exp,
nonce). A sessão guarda só sub (hash), e-mail, papel e expiração, assinada com
HMAC-SHA256 (`DASHBOARD_SESSION_SECRET`). Nenhuma chave de API vai para o
navegador: as rotas aceitam a sessão no lugar do header X-API-Key.

Papéis vêm só de DASHBOARD_ADMIN_EMAILS / DASHBOARD_READ_EMAILS, salvo
DASHBOARD_TRUST_ROLE_CLAIMS=true. Fora da lista → 403, mesmo autenticado.

Papéis → escopos (nunca inclui `wearables:write`: ingestão é só do aparelho):
  - admin   → wearables:read + admin
  - leitura → wearables:read
Usuário autenticado sem papel é negado (fail-closed).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, Mapping, Optional, Tuple
from urllib.parse import urlencode, urlsplit

logger = logging.getLogger(__name__)

MODES = ("off", "optional", "required")
SESSION_COOKIE_SECURE = "__Host-n2u_painel"
SESSION_COOKIE_DEV = "n2u_painel"
TX_COOKIE = "n2u_painel_tx"
TX_TTL_SECONDS = 600
DEFAULT_SESSION_TTL = 8 * 3600
DEFAULT_ROLES_CLAIM = "https://higianext2u.com.br/roles"
LOGIN_PAGE = "/dashboard/login.html"
DASHBOARD_HOME = "/dashboard/index.html"
CALLBACK_PATH = "/api/v1/ops/auth/callback"

ROLE_SCOPES: Dict[str, FrozenSet[str]] = {
    "admin": frozenset({"wearables:read", "admin"}),
    "leitura": frozenset({"wearables:read"}),
}
# Nomes aceitos no claim de papéis/permissões do Auth0
_ADMIN_NAMES = frozenset({"painel:admin", "painel-admin", "admin"})
_READ_NAMES = frozenset({"painel:leitura", "painel:read", "painel-leitura", "leitura"})

# Assets que a tela de login precisa mesmo em modo `required`
_PUBLIC_DASHBOARD_FILES = frozenset(
    {
        "/dashboard/login.html",
        "/dashboard/login.js",
        "/dashboard/style.css",
        "/dashboard/favicon.ico",
        "/dashboard/favicon-32.png",
        "/dashboard/apple-touch-icon.png",
        "/dashboard/next2u-saude-logo.png",
    }
)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# ---------------------------------------------------------------- configuração


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def auth_mode() -> str:
    raw = _env("DASHBOARD_AUTH_MODE", "off").lower()
    if raw not in MODES:
        logger.warning("DASHBOARD_AUTH_MODE=%r inválido — usando 'off'.", raw)
        return "off"
    return raw


def _csv(name: str) -> FrozenSet[str]:
    return frozenset(p.strip().lower() for p in _env(name).split(",") if p.strip())


@dataclass(frozen=True)
class DashboardAuthConfig:
    domain: str
    client_id: str
    client_secret: str
    session_secret: str
    base_url: str
    audience: str
    roles_claim: str
    admin_emails: FrozenSet[str]
    read_emails: FrozenSet[str]
    session_ttl: int
    require_email_verified: bool
    trust_role_claims: bool = False

    @property
    def issuer(self) -> str:
        return f"https://{self.domain}/"

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url}{CALLBACK_PATH}"

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def session_cookie(self) -> str:
        return SESSION_COOKIE_SECURE if self.secure_cookies else SESSION_COOKIE_DEV

    @property
    def origin(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"


def load_config() -> Tuple[Optional[DashboardAuthConfig], Tuple[str, ...]]:
    """Lê o ambiente. Devolve (config, faltando). Nunca loga valores."""
    domain = _env("DASHBOARD_AUTH0_DOMAIN") or _env("AUTH0_DOMAIN")
    domain = domain.replace("https://", "").replace("http://", "").strip("/")
    cfg = DashboardAuthConfig(
        domain=domain,
        client_id=_env("DASHBOARD_AUTH0_CLIENT_ID"),
        client_secret=_env("DASHBOARD_AUTH0_CLIENT_SECRET"),
        session_secret=_env("DASHBOARD_SESSION_SECRET"),
        base_url=_env("DASHBOARD_BASE_URL").rstrip("/"),
        audience=_env("DASHBOARD_AUTH0_AUDIENCE"),
        roles_claim=_env("DASHBOARD_ROLES_CLAIM", DEFAULT_ROLES_CLAIM),
        admin_emails=_csv("DASHBOARD_ADMIN_EMAILS"),
        read_emails=_csv("DASHBOARD_READ_EMAILS"),
        session_ttl=_int_env("DASHBOARD_SESSION_TTL_SECONDS", DEFAULT_SESSION_TTL),
        require_email_verified=_env("DASHBOARD_REQUIRE_EMAIL_VERIFIED", "true").lower()
        not in {"0", "false", "no"},
        # Padrão: só as listas de e-mail do ambiente dão papel. Claims do Auth0
        # só contam se alguém ligar isto explicitamente.
        trust_role_claims=_env("DASHBOARD_TRUST_ROLE_CLAIMS", "false").lower()
        in {"1", "true", "yes"},
    )
    missing = []
    if not cfg.domain:
        missing.append("DASHBOARD_AUTH0_DOMAIN|AUTH0_DOMAIN")
    if not cfg.client_id:
        missing.append("DASHBOARD_AUTH0_CLIENT_ID")
    if not cfg.client_secret:
        missing.append("DASHBOARD_AUTH0_CLIENT_SECRET")
    if len(cfg.session_secret) < 32:
        missing.append("DASHBOARD_SESSION_SECRET(>=32)")
    if not cfg.base_url.startswith(("https://", "http://localhost", "http://127.0.0.1", "http://testserver")):
        missing.append("DASHBOARD_BASE_URL")
    if missing:
        return None, tuple(missing)
    return cfg, ()


def _int_env(name: str, default: int) -> int:
    try:
        value = int(_env(name, str(default)))
    except ValueError:
        return default
    return max(300, min(value, 24 * 3600))


# ---------------------------------------------------------- cookie assinado


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _mac(secret: str, purpose: str, body: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), f"{purpose}.{body}".encode("ascii"), hashlib.sha256
    ).digest()
    return _b64e(digest)


def sign(payload: Mapping[str, Any], secret: str, purpose: str) -> str:
    body = _b64e(json.dumps(dict(payload), separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{body}.{_mac(secret, purpose, body)}"


def unsign(token: Optional[str], secret: str, purpose: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    if not token or not secret or token.count(".") != 1:
        return None
    body, mac = token.split(".", 1)
    if not hmac.compare_digest(mac, _mac(secret, purpose, body)):
        return None
    try:
        data = json.loads(_b64d(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if not isinstance(exp, (int, float)) or exp <= (now if now is not None else time.time()):
        return None
    return data


# -------------------------------------------------------------- principal


class SessionPrincipal(str):
    """Identidade de sessão aceita onde as rotas esperam a "chave".

    O valor string é um rótulo sem PII (hash do sub) para logs mascarados;
    `get_key_scopes` lê `session_scopes` em vez de comparar com chaves.
    """

    session_scopes: FrozenSet[str]
    email: str
    role: str

    def __new__(cls, sub_hash: str, email: str, role: str, scopes: Iterable[str]):
        obj = super().__new__(cls, f"sessao_{sub_hash}")
        obj.session_scopes = frozenset(scopes)
        obj.email = email
        obj.role = role
        return obj


def _origin_ok(headers: Mapping[str, str], cfg: DashboardAuthConfig) -> bool:
    origin = (headers.get("origin") or "").rstrip("/")
    return bool(origin) and origin == cfg.origin


def principal_from_connection(conn: Any, *, require_origin: Optional[bool] = None) -> Optional[SessionPrincipal]:
    """Lê a sessão de um Request/WebSocket do Starlette.

    `require_origin`: None = automático (exige Origin igual ao painel em métodos
    não seguros e em WebSocket — proteção CSRF/CSWSH).
    """
    if auth_mode() == "off":
        return None
    cfg, _missing = load_config()
    if cfg is None:
        return None
    token = conn.cookies.get(cfg.session_cookie)
    data = unsign(token, cfg.session_secret, "session")
    if not data:
        return None
    role = data.get("role")
    if role not in ROLE_SCOPES:
        return None
    if require_origin is None:
        method = getattr(conn, "method", None)
        require_origin = method is None or method.upper() not in _SAFE_METHODS
    if require_origin and not _origin_ok(conn.headers, cfg):
        logger.warning("Sessão do painel recusada: Origin ausente ou diferente do painel.")
        return None
    return SessionPrincipal(str(data.get("sid", "")), str(data.get("email", "")), role, ROLE_SCOPES[role])


def session_scopes_of(value: Any) -> Optional[FrozenSet[str]]:
    scopes = getattr(value, "session_scopes", None)
    if isinstance(value, SessionPrincipal) and isinstance(scopes, frozenset):
        return scopes
    return None


# ---------------------------------------------------------------- papéis


def resolve_role(claims: Mapping[str, Any], cfg: DashboardAuthConfig) -> Optional[str]:
    """Papel do usuário. Admin vence leitura. Sem papel → None (negado)."""
    email = str(claims.get("email") or "").strip().lower()
    if cfg.require_email_verified and claims.get("email_verified") is not True:
        return None
    names = set()
    for key in ((cfg.roles_claim, "permissions") if cfg.trust_role_claims else ()):
        raw = claims.get(key)
        if isinstance(raw, str):
            raw = [raw]
        if isinstance(raw, (list, tuple)):
            names.update(str(r).strip().lower() for r in raw)
    if names & _ADMIN_NAMES or (email and email in cfg.admin_emails):
        return "admin"
    if names & _READ_NAMES or (email and email in cfg.read_emails):
        return "leitura"
    return None


def build_session_cookie(claims: Mapping[str, Any], role: str, cfg: DashboardAuthConfig, now: Optional[float] = None) -> str:
    now = now if now is not None else time.time()
    sub = str(claims.get("sub") or "")
    sid = hashlib.sha256(f"{cfg.client_id}:{sub}".encode("utf-8")).hexdigest()[:16]
    payload = {
        "v": 1,
        "sid": sid,
        "email": str(claims.get("email") or "").strip().lower(),
        "role": role,
        "iat": int(now),
        "exp": int(now) + cfg.session_ttl,
    }
    return sign(payload, cfg.session_secret, "session")


# ------------------------------------------------------------ OIDC / PKCE


def new_transaction(return_to: str, now: Optional[float] = None) -> Dict[str, Any]:
    verifier = _b64e(secrets.token_bytes(48))
    now = now if now is not None else time.time()
    return {
        "state": _b64e(secrets.token_bytes(24)),
        "nonce": _b64e(secrets.token_bytes(24)),
        "verifier": verifier,
        "return_to": safe_return_to(return_to),
        "exp": int(now) + TX_TTL_SECONDS,
    }


def pkce_challenge(verifier: str) -> str:
    return _b64e(hashlib.sha256(verifier.encode("ascii")).digest())


def safe_return_to(value: Optional[str]) -> str:
    """Só caminhos internos do painel (anti open-redirect)."""
    value = (value or "").strip()
    if (
        value.startswith("/dashboard/")
        and "//" not in value
        and "\\" not in value
        and not value.startswith(LOGIN_PAGE)
    ):
        return value
    return DASHBOARD_HOME


def authorize_url(cfg: DashboardAuthConfig, tx: Mapping[str, Any]) -> str:
    params = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": cfg.redirect_uri,
        "scope": "openid profile email",
        "state": tx["state"],
        "nonce": tx["nonce"],
        "code_challenge": pkce_challenge(tx["verifier"]),
        "code_challenge_method": "S256",
    }
    if cfg.audience:
        params["audience"] = cfg.audience
    return f"https://{cfg.domain}/authorize?{urlencode(params)}"


def logout_url(cfg: DashboardAuthConfig) -> str:
    params = {"client_id": cfg.client_id, "returnTo": f"{cfg.base_url}{LOGIN_PAGE}?saiu=1"}
    return f"https://{cfg.domain}/v2/logout?{urlencode(params)}"


_JWKS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_JWKS_TTL = 3600


def _fetch_jwks(cfg: DashboardAuthConfig, force: bool = False) -> Dict[str, Any]:
    cached = _JWKS_CACHE.get(cfg.domain)
    if cached and not force and cached[0] > time.time():
        return cached[1]
    import httpx

    resp = httpx.get(f"https://{cfg.domain}/.well-known/jwks.json", timeout=10.0)
    resp.raise_for_status()
    jwks = resp.json()
    _JWKS_CACHE[cfg.domain] = (time.time() + _JWKS_TTL, jwks)
    return jwks


def exchange_code(cfg: DashboardAuthConfig, code: str, verifier: str) -> Dict[str, Any]:
    import httpx

    resp = httpx.post(
        f"https://{cfg.domain}/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "code": code,
            "redirect_uri": cfg.redirect_uri,
            "code_verifier": verifier,
        },
        headers={"Accept": "application/json"},
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise IdTokenError(f"token endpoint HTTP {resp.status_code}")
    return resp.json()


class IdTokenError(Exception):
    pass


def verify_id_token(
    id_token: str,
    cfg: DashboardAuthConfig,
    nonce: str,
    jwks: Optional[Mapping[str, Any]] = None,
    now: Optional[float] = None,
    leeway: int = 60,
) -> Dict[str, Any]:
    """Valida RS256 + iss/aud/exp/iat/nonce. Levanta IdTokenError."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    try:
        header_b64, payload_b64, sig_b64 = id_token.split(".")
        header = json.loads(_b64d(header_b64))
        claims = json.loads(_b64d(payload_b64))
        signature = _b64d(sig_b64)
    except (ValueError, json.JSONDecodeError) as exc:
        raise IdTokenError("ID token malformado") from exc
    if header.get("alg") != "RS256":
        raise IdTokenError("alg não permitido")

    def _find_key(keys_doc: Mapping[str, Any]):
        for key in keys_doc.get("keys", []):
            if key.get("kid") == header.get("kid") and key.get("kty") == "RSA":
                return key
        return None

    keys_doc = jwks if jwks is not None else _fetch_jwks(cfg)
    jwk = _find_key(keys_doc)
    if jwk is None and jwks is None:
        jwk = _find_key(_fetch_jwks(cfg, force=True))
    if jwk is None:
        raise IdTokenError("kid desconhecido")
    public_key = rsa.RSAPublicNumbers(
        int.from_bytes(_b64d(jwk["e"]), "big"), int.from_bytes(_b64d(jwk["n"]), "big")
    ).public_key()
    try:
        public_key.verify(
            signature,
            f"{header_b64}.{payload_b64}".encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as exc:
        raise IdTokenError("assinatura inválida") from exc

    now = now if now is not None else time.time()
    if claims.get("iss") != cfg.issuer:
        raise IdTokenError("iss inválido")
    aud = claims.get("aud")
    if not (aud == cfg.client_id or (isinstance(aud, list) and cfg.client_id in aud)):
        raise IdTokenError("aud inválido")
    if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != cfg.client_id:
        raise IdTokenError("azp inválido")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp + leeway < now:
        raise IdTokenError("token expirado")
    iat = claims.get("iat")
    if isinstance(iat, (int, float)) and iat - leeway > now:
        raise IdTokenError("iat no futuro")
    if not nonce or not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise IdTokenError("nonce inválido")
    return claims


# --------------------------------------------------------- portão do painel


def dashboard_path_requires_login(path: str) -> bool:
    """True se, em modo `required`, este caminho estático exige sessão."""
    if not (path == "/dashboard" or path.startswith("/dashboard/")):
        return False
    return path not in _PUBLIC_DASHBOARD_FILES


def public_status() -> Dict[str, Any]:
    """Estado do login para o painel (sem segredos)."""
    mode = auth_mode()
    cfg = load_config()[0] if mode != "off" else None
    return {
        "mode": mode,
        "configured": cfg is not None,
        "login_path": "/api/v1/ops/auth/login" if cfg else None,
    }
