"""Login do painel (Auth0 OIDC + PKCE, sessão em cookie). Flag DASHBOARD_AUTH_MODE."""

from __future__ import annotations

import base64
import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from src.api_monolith_runtime import app  # app real do healthtech-responsive (APP_MODE=full)
from src.ops.device_patient_overrides import clear_memory
from src.ops.device_registry import clear_all
from src.security import dashboard_session as ds

DOMAIN = "tenant-teste.us.auth0.com"
CLIENT_ID = "painel-client-id-teste"
BASE = "http://testserver"
ORIGIN = {"Origin": BASE}
READ_KEY = "ht_read_test_key_32chars_long_token"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KID = "kid-teste"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwks(key=_KEY, kid=_KID):
    nums = key.public_key().public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "kid": kid,
                "alg": "RS256",
                "n": _b64(nums.n.to_bytes((nums.n.bit_length() + 7) // 8, "big")),
                "e": _b64(nums.e.to_bytes(3, "big")),
            }
        ]
    }


def _id_token(claims: dict, key=_KEY, alg="RS256", kid=_KID) -> str:
    header = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
    payload = _b64(json.dumps(claims).encode())
    sig = key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64(sig)}"


def _claims(nonce: str, **extra) -> dict:
    now = int(time.time())
    base = {
        "iss": f"https://{DOMAIN}/",
        "aud": CLIENT_ID,
        "sub": "auth0|abc123",
        "email": "leitura.teste@example.org",
        "email_verified": True,
        "iat": now,
        "exp": now + 600,
        "nonce": nonce,
    }
    base.update(extra)
    return base


@pytest.fixture
def login_env(monkeypatch):
    monkeypatch.setenv("DASHBOARD_AUTH_MODE", "required")
    monkeypatch.setenv("AUTH0_DOMAIN", DOMAIN)
    monkeypatch.setenv("DASHBOARD_AUTH0_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("DASHBOARD_AUTH0_CLIENT_SECRET", "segredo-de-teste-nao-usar")
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("DASHBOARD_BASE_URL", BASE)
    monkeypatch.setenv(
        "DASHBOARD_ADMIN_EMAILS",
        "leandro.mello@iainstituto.org.br,leanderdulac@gmail.com,rafaeldepaulafigo@gmail.com",
    )
    monkeypatch.setenv("DASHBOARD_READ_EMAILS", "leitura.teste@example.org")
    monkeypatch.delenv("DASHBOARD_TRUST_ROLE_CLAIMS", raising=False)
    monkeypatch.setattr(ds, "_fetch_jwks", lambda cfg, force=False: _jwks())
    clear_all()
    clear_memory()
    yield
    clear_all()
    clear_memory()


def _cfg():
    cfg, missing = ds.load_config()
    assert cfg is not None, missing
    return cfg


def _login(client: TestClient, monkeypatch, **claim_overrides):
    res = client.get("/api/v1/ops/auth/login", follow_redirects=False)
    assert res.status_code == 303
    q = parse_qs(urlsplit(res.headers["location"]).query)
    nonce = q["nonce"][0]
    state = q["state"][0]
    token = _id_token(_claims(nonce, **claim_overrides))
    seen = {}

    def fake_exchange(cfg, code, verifier):
        seen["verifier"] = verifier
        return {"id_token": token, "access_token": "x"}

    monkeypatch.setattr(ds, "exchange_code", fake_exchange)
    cb = client.get(
        f"/api/v1/ops/auth/callback?code=abc&state={state}", follow_redirects=False
    )
    return cb, q, seen


# ------------------------------------------------------------------ unidade


def test_signed_cookie_rejects_tamper_and_expiry():
    tok = ds.sign({"role": "leitura", "exp": time.time() + 60}, "k" * 40, "session")
    assert ds.unsign(tok, "k" * 40, "session")["role"] == "leitura"
    _body, mac = tok.split(".")
    forged = ds._b64e(json.dumps({"role": "admin", "exp": time.time() + 60}).encode())
    assert ds.unsign(f"{forged}.{mac}", "k" * 40, "session") is None
    assert ds.unsign(tok, "k" * 40, "tx") is None  # propósito diferente
    assert ds.unsign(tok, "outra" * 10, "session") is None
    old = ds.sign({"exp": time.time() - 1}, "k" * 40, "session")
    assert ds.unsign(old, "k" * 40, "session") is None


@pytest.mark.parametrize(
    "value,expected",
    [
        ("/dashboard/index.html#frota", "/dashboard/index.html#frota"),
        ("https://evil.example/", ds.DASHBOARD_HOME),
        ("//evil.example/dashboard/", ds.DASHBOARD_HOME),
        ("/dashboard//evil", ds.DASHBOARD_HOME),
        ("/api/v1/admin", ds.DASHBOARD_HOME),
        ("/dashboard/login.html", ds.DASHBOARD_HOME),
        (None, ds.DASHBOARD_HOME),
    ],
)
def test_return_to_is_internal_only(value, expected):
    assert ds.safe_return_to(value) == expected


def test_resolve_role(login_env, monkeypatch):
    cfg = _cfg()
    v = {"email_verified": True}
    assert ds.resolve_role({**v, "email": "Leandro.Mello@iainstituto.org.br"}, cfg) == "admin"
    assert ds.resolve_role({**v, "email": "leanderdulac@gmail.com"}, cfg) == "admin"
    assert ds.resolve_role({**v, "email": "rafaeldepaulafigo@gmail.com"}, cfg) == "admin"
    assert ds.resolve_role({**v, "email": "leitura.teste@example.org"}, cfg) == "leitura"
    for fora in (
        "leandro.mello+salaops@iainstituto.org.br",
        "leandro.mello+enfermeira@iainstituto.org.br",
        "leandro.mello+semacesso@iainstituto.org.br",
    ):
        assert ds.resolve_role({**v, "email": fora}, cfg) is None
    # claims do Auth0 não dão papel por padrão (só a lista de e-mails)
    assert ds.resolve_role({**v, "email": "x@y.z", ds.DEFAULT_ROLES_CLAIM: ["painel:admin"]}, cfg) is None
    assert ds.resolve_role({**v, "email": "x@y.z", "permissions": ["painel:leitura"]}, cfg) is None
    monkeypatch.setenv("DASHBOARD_TRUST_ROLE_CLAIMS", "true")
    cfg = _cfg()
    assert ds.resolve_role({**v, "email": "x@y.z", ds.DEFAULT_ROLES_CLAIM: ["painel:admin"]}, cfg) == "admin"
    assert ds.resolve_role({**v, "email": "x@y.z", "permissions": ["painel:leitura"]}, cfg) == "leitura"
    # e-mail não verificado nunca ganha papel
    assert ds.resolve_role({"email": "leandro.mello@iainstituto.org.br", "email_verified": False}, cfg) is None


def test_verify_id_token_checks(login_env):
    cfg = _cfg()
    jwks = _jwks()
    good = _id_token(_claims("n1"))
    assert ds.verify_id_token(good, cfg, "n1", jwks=jwks)["sub"] == "auth0|abc123"
    bad_cases = [
        _id_token(_claims("outro")),
        _id_token(_claims("n1", aud="outro-cliente")),
        _id_token(_claims("n1", iss="https://evil.example/")),
        _id_token(_claims("n1", exp=int(time.time()) - 3600)),
        _id_token(_claims("n1"), key=rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        _id_token(_claims("n1"), kid="desconhecido"),
    ]
    for tok in bad_cases:
        with pytest.raises(ds.IdTokenError):
            ds.verify_id_token(tok, cfg, "n1", jwks=jwks)
    # alg none / HS256 não passam
    header = _b64(json.dumps({"alg": "none", "kid": _KID}).encode())
    payload = _b64(json.dumps(_claims("n1")).encode())
    with pytest.raises(ds.IdTokenError):
        ds.verify_id_token(f"{header}.{payload}.", cfg, "n1", jwks=jwks)


def test_missing_config_is_reported_without_values(monkeypatch):
    monkeypatch.setenv("DASHBOARD_AUTH_MODE", "required")
    monkeypatch.delenv("DASHBOARD_AUTH0_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", "curto")
    cfg, missing = ds.load_config()
    assert cfg is None
    assert "DASHBOARD_AUTH0_CLIENT_SECRET" in missing
    assert "DASHBOARD_SESSION_SECRET(>=32)" in missing


def test_invalid_mode_falls_back_to_off(monkeypatch):
    monkeypatch.setenv("DASHBOARD_AUTH_MODE", "talvez")
    assert ds.auth_mode() == "off"


# --------------------------------------------------------------- integração


def test_mode_off_keeps_current_behaviour(monkeypatch):
    monkeypatch.delenv("DASHBOARD_AUTH_MODE", raising=False)
    client = TestClient(app)
    assert client.get("/api/v1/ops/auth/login", follow_redirects=False).status_code == 404
    assert client.get("/api/v1/ops/fleet-summary").status_code == 200
    assert client.get("/dashboard/index.html", follow_redirects=False).status_code == 200
    me = client.get("/api/v1/ops/auth/me").json()
    assert me["auth"]["mode"] == "off" and me["authenticated"] is False
    boot = client.get("/api/v1/ops/dashboard-bootstrap").json()
    assert boot["auth"]["mode"] == "off"


def test_required_mode_gates_dashboard_and_fleet(login_env):
    client = TestClient(app)
    res = client.get("/dashboard/index.html", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == ds.LOGIN_PAGE
    assert client.get("/dashboard/app.js", follow_redirects=False).status_code == 303
    assert client.get("/dashboard/login.html").status_code == 200
    assert client.get("/dashboard/login.js").status_code == 200
    assert client.get("/api/v1/ops/fleet-summary").status_code == 401
    # scripts com chave de leitura no header continuam
    assert client.get("/api/v1/ops/fleet-summary", headers={"X-API-Key": READ_KEY}).status_code == 200
    assert client.get("/api/health").status_code == 200
    assert client.get("/openapi.json").status_code == 401
    assert client.get("/openapi.json", headers={"X-API-Key": READ_KEY}).status_code == 200


def test_legacy_api_server_refuses_production(monkeypatch):
    import importlib
    import sys

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ALLOW_LEGACY_API_SERVER", raising=False)
    saved = sys.modules.pop("src.api_server", None)
    try:
        with pytest.raises(RuntimeError):
            importlib.import_module("src.api_server")
    finally:
        sys.modules.pop("src.api_server", None)
        if saved is not None:
            sys.modules["src.api_server"] = saved


def test_required_mode_without_config_returns_503(monkeypatch):
    monkeypatch.setenv("DASHBOARD_AUTH_MODE", "required")
    for name in ("DASHBOARD_AUTH0_CLIENT_ID", "DASHBOARD_AUTH0_CLIENT_SECRET", "DASHBOARD_SESSION_SECRET"):
        monkeypatch.delenv(name, raising=False)
    client = TestClient(app)
    res = client.get("/api/v1/ops/auth/login", follow_redirects=False)
    assert res.status_code == 503
    assert "segredo" not in res.text


def test_login_flow_pkce_and_session(login_env, monkeypatch):
    client = TestClient(app)
    cb, q, seen = _login(client, monkeypatch)
    assert q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == [f"{BASE}{ds.CALLBACK_PATH}"]
    assert q["client_id"] == [CLIENT_ID]
    assert "client_secret" not in q
    assert q["code_challenge"][0] == ds.pkce_challenge(seen["verifier"])
    assert cb.status_code == 303 and cb.headers["location"] == ds.DASHBOARD_HOME
    set_cookie = cb.headers.get("set-cookie", "")
    assert "httponly" in set_cookie.lower() and "samesite=lax" in set_cookie.lower()
    assert cb.headers["cache-control"] == "no-store"

    me = client.get("/api/v1/ops/auth/me").json()
    assert me["authenticated"] is True
    assert me["role"] == "leitura"
    assert me["scopes"] == ["wearables:read"]
    assert client.get("/dashboard/index.html", follow_redirects=False).status_code == 200
    assert client.get("/api/v1/ops/fleet-summary").status_code == 200
    # detalhe do aparelho autentica pela sessão (404 = passou da autenticação)
    assert client.get("/api/v1/ops/devices/nao-existe").status_code == 404
    # leitura não é admin
    assert client.get("/api/v1/admin/device-patient-overrides").status_code == 403
    # nenhuma chave de API foi entregue ao navegador
    assert "X-API-Key" not in cb.headers and "api_key" not in client.get("/api/v1/ops/auth/me").text


def test_admin_session_and_csrf_origin_check(login_env, monkeypatch):
    client = TestClient(app)
    cb, _q, _seen = _login(client, monkeypatch, email="leandro.mello@iainstituto.org.br")
    assert cb.status_code == 303
    assert client.get("/api/v1/admin/device-patient-overrides").status_code == 200
    # método não seguro sem Origin do painel: a sessão não vale
    res = client.delete("/api/v1/admin/device-patient-overrides/dev-x")
    assert res.status_code == 401
    res = client.delete(
        "/api/v1/admin/device-patient-overrides/dev-x", headers={"Origin": "https://evil.example"}
    )
    assert res.status_code == 401
    res = client.delete("/api/v1/admin/device-patient-overrides/dev-x", headers=ORIGIN)
    assert res.status_code != 401 and res.status_code != 403
    # sessão nunca ganha escrita de ingestão
    res = client.post("/api/v1/wearables/ingest", json={}, headers=ORIGIN)
    assert res.status_code in (401, 403)


def test_user_without_role_is_denied(login_env, monkeypatch):
    client = TestClient(app)
    for fora in ("leandro.mello+semacesso@iainstituto.org.br", "leandro.mello+salaops@iainstituto.org.br"):
        cb, _q, _s = _login(client, monkeypatch, email=fora)
        assert cb.status_code == 403
        assert "acesso negado" in cb.text
        assert client.get("/api/v1/ops/auth/me").json()["authenticated"] is False
        assert client.get("/dashboard/index.html", follow_redirects=False).status_code == 303
        assert client.get("/api/v1/ops/fleet-summary").status_code == 401


def test_callback_rejects_wrong_state_and_bad_token(login_env, monkeypatch):
    client = TestClient(app)
    client.get("/api/v1/ops/auth/login", follow_redirects=False)
    res = client.get("/api/v1/ops/auth/callback?code=abc&state=forjado", follow_redirects=False)
    assert res.headers["location"].endswith("erro=sessao_expirada")
    cb, _q, _s = _login(client, monkeypatch, aud="outro-cliente")
    assert cb.headers["location"].endswith("erro=token")
    res = client.get("/api/v1/ops/auth/callback?error=access_denied", follow_redirects=False)
    assert res.headers["location"].endswith("erro=auth0")


def test_forged_session_cookie_is_ignored(login_env):
    client = TestClient(app)
    cfg = _cfg()
    forged = ds.sign({"role": "admin", "sid": "x", "exp": time.time() + 600}, "outro" * 10, "session")
    client.cookies.set(cfg.session_cookie, forged)
    assert client.get("/api/v1/ops/auth/me").json()["authenticated"] is False
    assert client.get("/api/v1/admin/device-patient-overrides").status_code == 401


def test_logout_requires_origin_and_clears_cookie(login_env, monkeypatch):
    client = TestClient(app)
    _login(client, monkeypatch)
    assert client.post("/api/v1/ops/auth/logout").status_code == 403
    res = client.post("/api/v1/ops/auth/logout", headers=ORIGIN)
    assert res.status_code == 200
    assert res.json()["logout_url"].startswith(f"https://{DOMAIN}/v2/logout?")
    assert client.get("/api/v1/ops/auth/me").json()["authenticated"] is False


def test_websocket_accepts_session_only_with_panel_origin(login_env, monkeypatch):
    client = TestClient(app)
    _login(client, monkeypatch)
    with client.websocket_connect("/ws/telemetry", headers=ORIGIN) as ws:
        assert ws.receive_json()["type"] == "config"
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/telemetry", headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_json()
