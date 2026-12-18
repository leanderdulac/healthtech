"""Rotas de login do painel (Auth0 OIDC + PKCE, sessão em cookie HttpOnly).

Só ficam ativas com `DASHBOARD_AUTH_MODE` = optional|required. Com `off`
(padrão) respondem 404, e o painel segue como hoje.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from src.security import dashboard_session as ds

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/ops/auth", tags=["ops-dashboard-auth"])



def _forbidden_html(email: str) -> str:
    """Página 403. Mostra qual e-mail entrou (escapado) e oferece trocar de conta."""
    email = (email or "").strip()
    if email:
        who = (
            "<p>A conta que entrou foi: <strong>"
            + html.escape(email.lower(), quote=True)
            + "</strong></p>"
        )
    else:
        who = "<p>A conta que entrou não informou e-mail.</p>"
    return (
        "<!DOCTYPE html><html lang=\"pt-br\"><head><meta charset=\"UTF-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
        "<meta name=\"robots\" content=\"noindex\">"
        "<title>Acesso negado</title></head><body>"
        "<h1>403 — acesso negado</h1>"
        "<p>Sua conta entrou, mas não está na lista de acesso deste painel.</p>"
        + who
        + "<p>Se você tem mais de uma conta, use <strong>Entrar com outra conta</strong> "
        "e escolha a sua conta Google autorizada.</p>"
        "<p><a href=\"/api/v1/ops/auth/switch-account\">Entrar com outra conta</a>"
        " &middot; <a href=\"/dashboard/login.html?erro=sem_acesso\">Voltar</a></p>"
        "</body></html>"
    )


def _config_or_404() -> ds.DashboardAuthConfig:
    if ds.auth_mode() == "off":
        raise HTTPException(status_code=404, detail="Login do painel desligado.")
    cfg, missing = ds.load_config()
    if cfg is None:
        logger.error("Login do painel sem configuração: faltam %s", ", ".join(missing))
        raise HTTPException(status_code=503, detail="Login do painel não configurado.")
    return cfg


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _to_login(cfg: ds.DashboardAuthConfig, erro: str) -> RedirectResponse:
    resp = RedirectResponse(url=f"{ds.LOGIN_PAGE}?erro={erro}", status_code=303)
    resp.delete_cookie(ds.TX_COOKIE, path="/api/v1/ops/auth", secure=cfg.secure_cookies, httponly=True, samesite="lax")
    return _no_store(resp)


def _set_retry_marker(resp, cfg: ds.DashboardAuthConfig):
    resp.set_cookie(
        ds.RETRY_COOKIE,
        "1",
        max_age=ds.RETRY_TTL_SECONDS,
        path="/api/v1/ops/auth",
        secure=cfg.secure_cookies,
        httponly=True,
        samesite="lax",
    )
    return resp


def _clear_retry_marker(resp, cfg: ds.DashboardAuthConfig):
    resp.delete_cookie(ds.RETRY_COOKIE, path="/api/v1/ops/auth", secure=cfg.secure_cookies, httponly=True, samesite="lax")
    return resp


def _auth0_logout_redirect(cfg: ds.DashboardAuthConfig) -> RedirectResponse:
    """Encerra a sessão no Auth0 e volta para a tela de login do painel."""
    resp = RedirectResponse(url=ds.logout_url(cfg), status_code=303)
    resp.delete_cookie(ds.TX_COOKIE, path="/api/v1/ops/auth", secure=cfg.secure_cookies, httponly=True, samesite="lax")
    resp.delete_cookie(cfg.session_cookie, path="/", secure=cfg.secure_cookies, httponly=True, samesite="lax")
    _clear_retry_marker(resp, cfg)
    return _no_store(resp)


@router.get("/login")
def login(return_to: Optional[str] = Query(default=None)):
    cfg = _config_or_404()
    tx = ds.new_transaction(return_to or ds.DASHBOARD_HOME)
    resp = RedirectResponse(url=ds.authorize_url(cfg, tx), status_code=303)
    resp.set_cookie(
        ds.TX_COOKIE,
        ds.sign(tx, cfg.session_secret, "tx"),
        max_age=ds.TX_TTL_SECONDS,
        path="/api/v1/ops/auth",
        secure=cfg.secure_cookies,
        httponly=True,
        samesite="lax",
    )
    return _no_store(resp)


@router.get("/callback")
def callback(
    request: Request,
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
):
    cfg = _config_or_404()
    if error:
        logger.info("Login do painel cancelado/negado pelo Auth0: %s", error[:64])
        return _clear_retry_marker(_to_login(cfg, "auth0"), cfg)
    tx = ds.unsign(request.cookies.get(ds.TX_COOKIE), cfg.session_secret, "tx")
    if not tx or not code or not state or not hmac.compare_digest(str(tx.get("state")), state):
        # State ausente/inválido/expirado (cookie de transação perdido, aba antiga,
        # volta duplicada do Auth0): reinicia UM login limpo. Se falhar de novo,
        # mostra o erro em vez de ficar em loop.
        if request.cookies.get(ds.RETRY_COOKIE) == "1":
            logger.info("Login do painel: state inválido/expirado de novo após reinício automático")
            return _clear_retry_marker(_to_login(cfg, "sessao_expirada"), cfg)
        logger.info("Login do painel: state inválido/expirado; reiniciando login uma vez")
        resp = RedirectResponse(url="/api/v1/ops/auth/login", status_code=303)
        resp.delete_cookie(ds.TX_COOKIE, path="/api/v1/ops/auth", secure=cfg.secure_cookies, httponly=True, samesite="lax")
        return _no_store(_set_retry_marker(resp, cfg))
    try:
        tokens = ds.exchange_code(cfg, code, str(tx["verifier"]))
        claims = ds.verify_id_token(str(tokens.get("id_token") or ""), cfg, nonce=str(tx["nonce"]))
    except ds.IdTokenError as exc:
        logger.warning("Login do painel recusado: %s", exc)
        return _to_login(cfg, "token")
    except Exception as exc:  # rede/Auth0 fora
        logger.error("Login do painel falhou ao falar com o Auth0: %s", type(exc).__name__)
        return _to_login(cfg, "indisponivel")

    role = ds.resolve_role(claims, cfg)
    if role is None:
        logger.warning("Login do painel sem papel (sub hash=%s)", hashlib.sha256(str(claims.get("sub")).encode()).hexdigest()[:12])
        resp = HTMLResponse(_forbidden_html(str(claims.get("email") or "")), status_code=403)
        resp.delete_cookie(ds.TX_COOKIE, path="/api/v1/ops/auth", secure=cfg.secure_cookies, httponly=True, samesite="lax")
        resp.delete_cookie(cfg.session_cookie, path="/", secure=cfg.secure_cookies, httponly=True, samesite="lax")
        return _no_store(_clear_retry_marker(resp, cfg))

    resp = RedirectResponse(url=ds.safe_return_to(str(tx.get("return_to") or "")), status_code=303)
    resp.delete_cookie(ds.TX_COOKIE, path="/api/v1/ops/auth", secure=cfg.secure_cookies, httponly=True, samesite="lax")
    resp.set_cookie(
        cfg.session_cookie,
        ds.build_session_cookie(claims, role, cfg),
        max_age=cfg.session_ttl,
        path="/",
        secure=cfg.secure_cookies,
        httponly=True,
        samesite="lax",
    )
    logger.info("Login do painel ok (papel=%s)", role)
    return _no_store(_clear_retry_marker(resp, cfg))


@router.get("/switch-account")
def switch_account():
    """"Entrar com outra conta": apaga a sessão do painel e a do Auth0.

    Link simples (GET), então não exige Origin; o efeito máximo é sair.
    O retorno vai para a tela de login, que está nas Allowed Logout URLs.
    """
    cfg = _config_or_404()
    return _auth0_logout_redirect(cfg)


def _clear_session(resp, cfg: ds.DashboardAuthConfig):
    resp.delete_cookie(cfg.session_cookie, path="/", secure=cfg.secure_cookies, httponly=True, samesite="lax")
    return _no_store(resp)


@router.post("/logout")
def logout(request: Request):
    cfg = _config_or_404()
    # POST com Origin do próprio painel (sem CSRF de logout forçado)
    if not ds._origin_ok(request.headers, cfg):
        raise HTTPException(status_code=403, detail="Origem inválida.")
    return _clear_session(JSONResponse({"ok": True, "logout_url": ds.logout_url(cfg)}), cfg)


@router.get("/me")
def me(request: Request) -> Any:
    status = ds.public_status()
    body: Dict[str, Any] = {"ok": True, "auth": status, "authenticated": False}
    if status["mode"] != "off":
        principal = ds.principal_from_connection(request)
        if principal is not None:
            body.update(
                authenticated=True,
                email=principal.email,
                role=principal.role,
                scopes=sorted(principal.session_scopes),
            )
    return _no_store(JSONResponse(body))
