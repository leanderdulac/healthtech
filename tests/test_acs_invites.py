"""Convites de ACS/enfermeira (cadastro por indicação). Dados 100% fictícios.

Nenhum acesso a Auth0 real: diretório falso em memória e httpx.MockTransport.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.acs import auth as acs_auth
from src.acs import auth0_mgmt, invites, store
from src.acs.auth0_mgmt import Auth0MgmtError, Auth0User, HttpAuth0Directory, MgmtConfig
from src.acs.invite_routes import admin_ref_of, include_acs_invite_routes
from src.acs.routes import include_acs_routes
from src.ops import operational_patients as op
from tests.test_acs_api import AUDIENCE, DOMAIN, _jwks, _sqlite_ddl, _token

MIGRATIONS = Path(__file__).resolve().parents[1] / "saude_responsiva_secure" / "migrations"
ADMIN = {"X-API-Key": "ht_admin_test_key_32chars_long_token"}
READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
EMAIL = "Enfermeira.Ficticia@Exemplo.test"
LINK = "https://tenant-teste.us.auth0.com/lo/reset?ticket=FAKE-TICKET-123#"
BODY = {
    "email": EMAIL,
    "display_name": "Enfermeira Fictícia",
    "assignments": [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-07"}],
}


class FakeDirectory:
    def __init__(self):
        self.users: dict[str, Auth0User] = {}
        self.roles: set[str] = set()
        self.tickets: list[tuple[str, int]] = []
        self.emails: list[str] = []
        self.fail_on: set[str] = set()
        self.seq = 0

    def _maybe_fail(self, op_name):
        if op_name in self.fail_on:
            raise Auth0MgmtError("ACS_INVITE_AUTH0_FAILED", 500)

    def find_user_by_email(self, email):
        self._maybe_fail("find")
        return next((u for u in self.users.values() if u.email == email), None)

    def create_user(self, email, name, invite_id):
        self._maybe_fail("create")
        self.seq += 1
        user = Auth0User(user_id=f"auth0|fake{self.seq:04d}", email=email)
        self.users[user.user_id] = user
        return user

    def set_blocked(self, user_id, blocked):
        self._maybe_fail("block")
        u = self.users[user_id]
        self.users[user_id] = Auth0User(u.user_id, u.email, blocked, u.logins_count)

    def add_acs_role(self, user_id):
        self._maybe_fail("role")
        self.roles.add(user_id)

    def remove_acs_role(self, user_id):
        self._maybe_fail("unrole")
        self.roles.discard(user_id)

    def password_ticket(self, user_id, ttl_seconds):
        self._maybe_fail("ticket")
        self.tickets.append((user_id, ttl_seconds))
        return LINK

    def send_password_email(self, email):
        self._maybe_fail("email")
        self.emails.append(email)


@pytest.fixture
def inv_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ACS_API_ENABLED", "true")
    monkeypatch.setenv("ACS_INVITES_ENABLED", "true")
    monkeypatch.delenv("ACS_INVITE_EMAIL_DELIVERY", raising=False)
    monkeypatch.delenv("ACS_INVITE_TTL_HOURS", raising=False)
    monkeypatch.setenv("AUTH0_DOMAIN", DOMAIN)
    monkeypatch.setenv("ACS_AUTH0_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("ACS_AUTH0_NATIVE_CLIENT_ID", "acs-native-client")
    monkeypatch.setattr(acs_auth, "_fetch_jwks", lambda cfg, force=False: _jwks())
    engine = create_engine(f"sqlite:///{tmp_path / 'inv.db'}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, caregiver_phone TEXT, "
            "programs TEXT, diseases TEXT, isolation_social INTEGER DEFAULT 0, is_demo INTEGER DEFAULT 0, "
            "municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, registry_version INTEGER NOT NULL DEFAULT 1, "
            "created_at TEXT, updated_at TEXT)"
        ))
        for name in ("007_acs_core.sql", "009_acs_invites.sql"):
            for stmt in _sqlite_ddl((MIGRATIONS / name).read_text(encoding="utf-8")):
                conn.execute(text(stmt))
    previous_engine = op._engine
    op.set_engine(engine)
    fake = FakeDirectory()
    auth0_mgmt.set_directory(fake)
    invites.clear_gate_cache()
    app = FastAPI()
    assert include_acs_routes(app) is True
    assert include_acs_invite_routes(app) is True
    yield TestClient(app), engine, fake
    auth0_mgmt.set_directory(None)
    invites.clear_gate_cache()
    op.set_engine(previous_engine)  # não vaza o SQLite do teste para outros módulos
    engine.dispose()


def _nurse(sub, roles=("acs",)):
    return {"Authorization": f"Bearer {_token(sub, roles=roles)}"}


def _create(client, **over):
    body = {**BODY, **over}
    return client.post("/api/v1/admin/acs/invites", json=body, headers=ADMIN)


def _rows(engine, sql, params=None):
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params or {}).fetchall()]


# ------------------------------------------------------------------ flag e permissão


def test_routes_absent_and_404_when_flag_off(monkeypatch):
    monkeypatch.setenv("ACS_INVITES_ENABLED", "false")
    app = FastAPI()
    assert include_acs_invite_routes(app) is False
    from src.acs.invite_routes import router

    forced = FastAPI()
    forced.include_router(router)
    assert TestClient(forced).get("/api/v1/admin/acs/invites", headers=ADMIN).status_code == 404


def test_gate_is_noop_when_flag_off(monkeypatch):
    monkeypatch.setenv("ACS_INVITES_ENABLED", "false")

    def boom():
        raise AssertionError("o portão não deve tocar o banco com a flag desligada")

    monkeypatch.setattr(store, "_engine", boom)
    assert invites.login_gate("acs_qualquer") is None


def test_invites_require_admin_scope(inv_env):
    client, _, fake = inv_env
    assert client.get("/api/v1/admin/acs/invites").status_code == 401
    assert client.post("/api/v1/admin/acs/invites", json=BODY).status_code == 401
    assert client.post("/api/v1/admin/acs/invites", json=BODY, headers=READ).status_code == 403
    assert client.post("/api/v1/admin/acs/invites", json=BODY, headers=_nurse("auth0|x")).status_code == 401
    assert fake.users == {}


# ------------------------------------------------------------------ criar


def test_create_invite_returns_one_time_link_and_precreates_lotacao(inv_env):
    client, engine, fake = inv_env
    res = _create(client, ttl_hours=48)
    assert res.status_code == 201, res.text
    data = res.json()
    assert res.headers["cache-control"] == "no-store"
    assert data["delivery"] == "manual" and data["link"] == LINK
    assert data["status"] == "PENDING" and data["email"] == EMAIL.lower()
    assert data["assignments"] == BODY["assignments"] and data["link_count"] == 1
    (user_id,) = fake.users
    assert user_id in fake.roles and fake.tickets == [(user_id, 48 * 3600)]
    assert fake.emails == []  # nenhum e-mail por padrão
    actor = acs_auth.actor_ref_for_subject(user_id)
    assert [t.microarea_id for t in store.load_assignments(actor)] == ["ma-07"]
    # O link nunca é gravado.
    dump = json.dumps(_rows(engine, "SELECT * FROM acs_invites"), default=str)
    assert "FAKE-TICKET" not in dump and LINK not in dump
    # A listagem não devolve o link.
    listed = client.get("/api/v1/admin/acs/invites", headers=ADMIN).json()
    assert listed["total"] == 1 and "link" not in listed["items"][0]
    assert _rows(engine, "SELECT action, actor_ref FROM acs_audit_events WHERE action = 'admin.invite.create'")[0]["actor_ref"].startswith("admin:")


def test_duplicate_open_invite_conflicts(inv_env):
    client, _, fake = inv_env
    first = _create(client).json()
    res = _create(client, email=EMAIL.upper())
    assert res.status_code == 409
    assert res.json()["detail"] == {"error_code": "ACS_INVITE_EXISTS", "invite_id": first["invite_id"]}
    assert len(fake.users) == 1 and len(fake.tickets) == 1


@pytest.mark.parametrize("over,code", [
    ({"email": "sem-arroba"}, 400),
    ({"email": "a..b@exemplo.test"}, 400),
    ({"display_name": " "}, 422),
    ({"ttl_hours": 500}, 422),
    ({"ttl_hours": 0}, 422),
    ({"assignments": []}, 422),
    ({"assignments": [{"municipality_id": "mun a", "ubs_id": "u", "microarea_id": "m"}]}, 422),
    ({"extra": "x"}, 422),
])
def test_create_validation(inv_env, over, code):
    client, _, fake = inv_env
    assert _create(client, **over).status_code == code
    assert fake.users == {}


def test_not_configured_returns_503_without_side_effects(inv_env, monkeypatch):
    client, engine, _ = inv_env
    auth0_mgmt.set_directory(None)
    for name in ("ACS_AUTH0_MGMT_CLIENT_ID", "ACS_AUTH0_MGMT_CLIENT_SECRET", "ACS_AUTH0_ROLE_ID"):
        monkeypatch.delenv(name, raising=False)
    res = _create(client)
    assert res.status_code == 503 and res.json()["detail"]["error_code"] == "ACS_INVITES_NOT_CONFIGURED"
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_invites")[0]["n"] == 0


def test_auth0_failure_leaves_no_invite_and_no_lotacao(inv_env):
    client, engine, fake = inv_env
    fake.fail_on.add("role")
    res = _create(client)
    assert res.status_code == 502 and res.json()["detail"]["error_code"] == "ACS_INVITE_AUTH0_FAILED"
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_invites")[0]["n"] == 0
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_assignments WHERE active = 1")[0]["n"] == 0


def test_existing_blocked_auth0_user_is_reused_and_unblocked(inv_env):
    client, _, fake = inv_env
    fake.users["auth0|antiga"] = Auth0User("auth0|antiga", EMAIL.lower(), blocked=True, logins_count=3)
    data = _create(client).json()
    assert list(fake.users) == ["auth0|antiga"] and not fake.users["auth0|antiga"].blocked
    assert data["existing_account"] is True and "auth0|antiga" in fake.roles


def test_email_delivery_flag_uses_auth0_email_and_returns_no_link(inv_env, monkeypatch):
    client, _, fake = inv_env
    monkeypatch.setenv("ACS_INVITE_EMAIL_DELIVERY", "true")
    data = _create(client).json()
    assert data["delivery"] == "email" and data["link"] is None
    assert fake.emails == [EMAIL.lower()] and fake.tickets == []


# ------------------------------------------------------------------ login no tablet


def test_first_login_accepts_invite(inv_env):
    client, engine, fake = inv_env
    inv = _create(client).json()
    (user_id,) = fake.users
    me = client.get("/api/v1/acs/me", headers=_nurse(user_id))
    assert me.status_code == 200 and me.json()["assignments"][0]["microarea_id"] == "ma-07"
    row = client.get("/api/v1/admin/acs/invites", headers=ADMIN).json()["items"][0]
    assert row["invite_id"] == inv["invite_id"] and row["status"] == "ACCEPTED" and row["accepted_at"]
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_audit_events WHERE action = 'invite.accept'")[0]["n"] == 1
    # Segunda chamada usa o cache e não audita de novo.
    assert client.get("/api/v1/acs/me", headers=_nurse(user_id)).status_code == 200
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_audit_events WHERE action = 'invite.accept'")[0]["n"] == 1


def test_token_without_acs_role_is_still_refused(inv_env):
    client, _, fake = inv_env
    _create(client)
    (user_id,) = fake.users
    res = client.get("/api/v1/acs/me", headers=_nurse(user_id, roles=()))
    assert res.status_code == 403 and res.json()["detail"]["error_code"] == "ACS_ROLE_REQUIRED"


def _expire(engine, invite_id):
    with engine.begin() as conn:
        past = (store._now() - timedelta(hours=1)).isoformat()
        conn.execute(text("UPDATE acs_invites SET expires_at = :p WHERE invite_id = :i"), {"p": past, "i": invite_id})
    invites.clear_gate_cache()


def test_expired_pending_invite_blocks_login_even_with_password(inv_env):
    client, engine, fake = inv_env
    inv = _create(client).json()
    (user_id,) = fake.users
    _expire(engine, inv["invite_id"])
    res = client.get("/api/v1/acs/me", headers=_nurse(user_id))
    assert res.status_code == 403 and res.json()["detail"]["error_code"] == "ACS_INVITE_EXPIRED"
    listed = client.get("/api/v1/admin/acs/invites?status=EXPIRED", headers=ADMIN).json()
    assert listed["total"] == 1
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_audit_events WHERE action = 'auth.invite_expired'")[0]["n"] == 1


def test_resend_renews_expired_invite(inv_env):
    client, engine, fake = inv_env
    inv = _create(client).json()
    (user_id,) = fake.users
    _expire(engine, inv["invite_id"])
    res = client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/resend", json={"ttl_hours": 24}, headers=ADMIN)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["link"] == LINK and data["status"] == "PENDING" and data["link_count"] == 2
    assert fake.tickets[-1] == (user_id, 24 * 3600)
    assert client.get("/api/v1/acs/me", headers=_nurse(user_id)).status_code == 200


def test_resend_accepted_invite_is_password_reset_link(inv_env):
    client, _, fake = inv_env
    inv = _create(client).json()
    (user_id,) = fake.users
    client.get("/api/v1/acs/me", headers=_nurse(user_id))
    res = client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/resend", headers=ADMIN)
    assert res.status_code == 200 and res.json()["status"] == "ACCEPTED" and res.json()["link"] == LINK


def test_resend_unknown_invite_404(inv_env):
    client, _, _ = inv_env
    assert client.post("/api/v1/admin/acs/invites/INV-NAOEXISTE/resend", headers=ADMIN).status_code == 404


# ------------------------------------------------------------------ revogar


def test_revoke_cuts_access_immediately_and_blocks_auth0(inv_env):
    client, engine, fake = inv_env
    inv = _create(client).json()
    (user_id,) = fake.users
    assert client.get("/api/v1/acs/me", headers=_nurse(user_id)).status_code == 200  # aceito + cache
    res = client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/revoke", headers=ADMIN)
    assert res.status_code == 200 and res.json()["status"] == "REVOKED" and res.json()["auth0"] == "blocked"
    assert fake.users[user_id].blocked and user_id not in fake.roles
    me = client.get("/api/v1/acs/me", headers=_nurse(user_id))
    assert me.status_code == 403 and me.json()["detail"]["error_code"] == "ACS_ASSIGNMENT_REQUIRED"
    assert client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/resend", headers=ADMIN).status_code == 409
    # Revogar de novo é idempotente; um novo convite para o mesmo e-mail é permitido.
    assert client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/revoke", headers=ADMIN).status_code == 200
    again = _create(client)
    assert again.status_code == 201 and not fake.users[user_id].blocked
    assert client.get("/api/v1/acs/me", headers=_nurse(user_id)).status_code == 200


def test_revoked_invite_blocks_even_if_lotacao_is_reset_by_put(inv_env):
    client, _, fake = inv_env
    inv = _create(client).json()
    (user_id,) = fake.users
    client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/revoke", headers=ADMIN)
    store.set_assignments(acs_auth.actor_ref_for_subject(user_id), BODY["assignments"], "test")
    res = client.get("/api/v1/acs/me", headers=_nurse(user_id))
    assert res.status_code == 403 and res.json()["detail"]["error_code"] == "ACS_ACCESS_REVOKED"


def test_revoke_with_auth0_down_still_revokes_in_core(inv_env):
    client, _, fake = inv_env
    inv = _create(client).json()
    (user_id,) = fake.users
    fake.fail_on.update({"unrole", "block"})
    res = client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/revoke", headers=ADMIN)
    assert res.status_code == 200 and res.json()["auth0"] == "failed" and res.json()["status"] == "REVOKED"
    assert client.get("/api/v1/acs/me", headers=_nurse(user_id)).status_code == 403


# ------------------------------------------------------------------ compatibilidade e falhas


def test_legacy_lotacao_without_invite_keeps_working(inv_env):
    client, _, _ = inv_env
    sub = "auth0|acs-homolog-antiga"
    store.set_assignments(acs_auth.actor_ref_for_subject(sub), BODY["assignments"], "test")
    assert client.get("/api/v1/acs/me", headers=_nurse(sub)).status_code == 200


def test_gate_fails_closed_when_table_missing(inv_env):
    client, engine, _ = inv_env
    sub = "auth0|acs-sem-tabela"
    store.set_assignments(acs_auth.actor_ref_for_subject(sub), BODY["assignments"], "test")
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE acs_invites"))
    res = client.get("/api/v1/acs/me", headers=_nurse(sub))
    assert res.status_code == 503 and res.json()["detail"]["error_code"] == "ACS_STORE_UNAVAILABLE"


def test_no_email_name_or_link_in_logs(inv_env, caplog):
    client, _, fake = inv_env
    caplog.set_level(logging.DEBUG)
    inv = _create(client).json()
    client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/resend", headers=ADMIN)
    (user_id,) = fake.users
    client.get("/api/v1/acs/me", headers=_nurse(user_id))
    client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/revoke", headers=ADMIN)
    for secret in (EMAIL.lower(), "Enfermeira Fictícia", "FAKE-TICKET", user_id):
        assert secret not in caplog.text
    assert "acs_audit action=admin.invite.create outcome=ok" in caplog.text


def test_admin_ref_of_masks_identity():
    assert admin_ref_of("sessao_abcdef0123456789abcdef0123456789") == "painel:abcdef0123456789abcdef01"
    ref = admin_ref_of("ht_admin_test_key_32chars_long_token")
    assert ref.startswith("admin:") and "32chars_long_token" not in ref


# ------------------------------------------------------------------ cliente HTTP do Auth0


def _http_directory(handler, **over):
    cfg = MgmtConfig(
        domain="tenant-teste.us.auth0.com", client_id="m2m-id", client_secret="m2m-SEGREDO-NAO-LOGAR",
        connection="Username-Password-Authentication", role_id="rol_acs", result_url="", native_client_id="acs-native-client",
    )
    cfg = MgmtConfig(**{**cfg.__dict__, **over})
    return HttpAuth0Directory(cfg, http=httpx.Client(transport=httpx.MockTransport(handler))), cfg


def test_http_directory_request_shapes(caplog):
    seen = []

    def handler(request: httpx.Request):
        body = json.loads(request.content or b"null")
        seen.append((request.method, request.url.raw_path.decode().split("?")[0], body, request.headers.get("authorization")))
        path = request.url.path
        if path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "MGMT-TOKEN", "expires_in": 86400})
        if path == "/api/v2/users-by-email":
            return httpx.Response(200, json=[])
        if path == "/api/v2/users" and request.method == "POST":
            return httpx.Response(201, json={"user_id": "auth0|novo", "email": body["email"]})
        if path.endswith("/roles"):
            return httpx.Response(204)
        if path == "/api/v2/tickets/password-change":
            return httpx.Response(201, json={"ticket": "https://tenant-teste.us.auth0.com/lo/reset?ticket=abc#"})
        if path.startswith("/api/v2/users/"):
            return httpx.Response(200, json={"user_id": "auth0|novo"})
        return httpx.Response(404)

    caplog.set_level(logging.DEBUG)
    directory, cfg = _http_directory(handler)
    assert directory.find_user_by_email("x@exemplo.test") is None
    user = directory.create_user("x@exemplo.test", "Nome", "INV-1")
    directory.add_acs_role(user.user_id)
    directory.set_blocked(user.user_id, True)
    assert directory.password_ticket(user.user_id, 3600).startswith("https://")
    token_calls = [s for s in seen if s[1] == "/oauth/token"]
    assert len(token_calls) == 1  # token M2M reaproveitado
    create = next(s for s in seen if s[1] == "/api/v2/users" and s[0] == "POST")[2]
    assert create["verify_email"] is False and create["email_verified"] is False
    assert create["connection"] == cfg.connection and len(create["password"]) >= 32
    roles = next(s for s in seen if s[1].endswith("/roles"))
    assert roles[1] == "/api/v2/users/auth0%7Cnovo/roles" and roles[2] == {"roles": ["rol_acs"]}
    ticket = next(s for s in seen if s[1] == "/api/v2/tickets/password-change")[2]
    assert ticket == {"user_id": "auth0|novo", "ttl_sec": 3600, "mark_email_as_verified": True, "includeEmailInRedirect": False}
    assert all(s[3] == "Bearer MGMT-TOKEN" for s in seen if s[1].startswith("/api/v2/"))
    assert "m2m-SEGREDO-NAO-LOGAR" not in repr(cfg) and "m2m-SEGREDO-NAO-LOGAR" not in caplog.text
    # O httpx loga a URL; a busca por e-mail não pode vazar o e-mail.
    assert "exemplo.test" not in caplog.text and "MGMT-TOKEN" not in caplog.text


def test_http_directory_errors_hide_body(caplog):
    def handler(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "T", "expires_in": 600})
        return httpx.Response(409, json={"message": "The user already exists: x@exemplo.test"})

    caplog.set_level(logging.DEBUG)
    directory, _ = _http_directory(handler)
    with pytest.raises(Auth0MgmtError) as err:
        directory.create_user("x@exemplo.test", "Nome", "INV-1")
    assert err.value.code == "ACS_INVITE_AUTH0_CONFLICT"
    assert "x@exemplo.test" not in caplog.text and "x@exemplo.test" not in str(err.value)


def test_http_directory_token_failure():
    directory, _ = _http_directory(lambda request: httpx.Response(401, json={"error": "access_denied"}))
    with pytest.raises(Auth0MgmtError) as err:
        directory.find_user_by_email("x@exemplo.test")
    assert err.value.code == "ACS_INVITE_AUTH0_UNAVAILABLE"


def test_mgmt_config_requires_all_parts(monkeypatch):
    for name in ("ACS_AUTH0_MGMT_CLIENT_ID", "ACS_AUTH0_MGMT_CLIENT_SECRET", "ACS_AUTH0_ROLE_ID", "ACS_AUTH0_MGMT_DOMAIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AUTH0_DOMAIN", DOMAIN)
    assert auth0_mgmt.load_mgmt_config() is None
    monkeypatch.setenv("ACS_AUTH0_MGMT_CLIENT_ID", "id")
    monkeypatch.setenv("ACS_AUTH0_MGMT_CLIENT_SECRET", "s")
    assert auth0_mgmt.load_mgmt_config() is None
    monkeypatch.setenv("ACS_AUTH0_ROLE_ID", "rol_x")
    cfg = auth0_mgmt.load_mgmt_config()
    assert cfg is not None and cfg.domain == DOMAIN and cfg.connection == "Username-Password-Authentication"


# ------------------------------------------------------------------ sessão admin do painel (healthtech-responsive)


def test_dashboard_admin_session_can_invite_with_origin_only(inv_env, monkeypatch):
    from src.security import dashboard_session as ds

    _, _, fake = inv_env
    base = "https://painel.teste.next2u"
    monkeypatch.setenv("DASHBOARD_AUTH_MODE", "required")
    monkeypatch.setenv("DASHBOARD_AUTH0_DOMAIN", DOMAIN)
    monkeypatch.setenv("DASHBOARD_AUTH0_CLIENT_ID", "painel-client")
    monkeypatch.setenv("DASHBOARD_AUTH0_CLIENT_SECRET", "segredo-de-teste-nao-usar")
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("DASHBOARD_BASE_URL", base)
    monkeypatch.setenv("DASHBOARD_ADMIN_EMAILS", "admin.teste@example.org")
    cfg, missing = ds.load_config()
    assert cfg is not None, missing
    app = FastAPI()
    include_acs_invite_routes(app)

    def client_for(role, email):
        claims = {"sub": f"auth0|{role}", "email": email, "email_verified": True}
        c = TestClient(app, base_url=base)
        c.cookies.set(cfg.session_cookie, ds.build_session_cookie(claims, role, cfg))
        return c

    admin = client_for("admin", "admin.teste@example.org")
    assert admin.get("/api/v1/admin/acs/invites").status_code == 200
    # POST com sessão sem Origin do painel: recusado (CSRF).
    assert admin.post("/api/v1/admin/acs/invites", json=BODY).status_code == 401
    assert admin.post("/api/v1/admin/acs/invites", json=BODY, headers={"Origin": "https://evil.example"}).status_code == 401
    assert fake.users == {}
    res = admin.post("/api/v1/admin/acs/invites", json=BODY, headers={"Origin": base})
    assert res.status_code == 201 and res.json()["link"] == LINK
    reader = client_for("leitura", "leitura.teste@example.org")
    assert reader.get("/api/v1/admin/acs/invites").status_code == 403


def test_apply_migration_script_refuses_without_confirm(monkeypatch, capsys):
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "apply_acs_invites_migration.py"
    spec = importlib.util.spec_from_file_location("apply_acs_invites_migration", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("ACS_INVITES_MIGRATION_CONFIRM", raising=False)
    assert mod.main([]) == 2 and "Recusado" in capsys.readouterr().err
    stmts = mod.statements((MIGRATIONS / "009_acs_invites.sql").read_text(encoding="utf-8"))
    assert len(stmts) == 4 and all("IF NOT EXISTS" in s for s in stmts)
    assert not any("DROP" in s.upper() for s in stmts)


# ------------------------------------------------------------------ catálogo de territórios


def test_territories_requires_admin_and_flag(inv_env, monkeypatch):
    client, engine, _ = inv_env
    assert client.get("/api/v1/admin/acs/invites/territories").status_code == 401
    assert client.get("/api/v1/admin/acs/invites/territories", headers=READ).status_code == 403
    assert client.get("/api/v1/admin/acs/invites/territories", headers=_nurse("auth0|x")).status_code == 401
    monkeypatch.setenv("ACS_INVITES_ENABLED", "false")
    from src.acs.invite_routes import router

    forced = FastAPI()
    forced.include_router(router)
    assert TestClient(forced).get("/api/v1/admin/acs/invites/territories", headers=ADMIN).status_code == 404


def test_territories_lists_ids_in_use_without_patient_data(inv_env, monkeypatch):
    client, engine, _ = inv_env
    with engine.begin() as conn:
        for pid, mun, ubs, micro in (
            ("P1", "mun-a", "ubs-1", "HOMOLOG-MICRO"),
            ("P2", "mun-a", "ubs-1", "HOMOLOG-MICRO"),
            ("P3", "mun-a", "ubs-2", None),
            ("P4", None, None, None),
        ):
            conn.execute(text(
                "INSERT INTO enrollments (patient_id, display_name, municipality_id, ubs_id, microarea_id) "
                "VALUES (:p, 'Nome Sintetico', :m, :u, :a)"), {"p": pid, "m": mun, "u": ubs, "a": micro})
    store.set_assignments("acs_x", [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "MA-NOVA"}], "admin:test")
    res = client.get("/api/v1/admin/acs/invites/territories", headers=ADMIN)
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    body = res.json()
    assert "Nome Sintetico" not in res.text and "P1" not in res.text
    (mun,) = body["municipalities"]
    assert mun == {"id": "mun-a", "name": None, "ubs": [
        {"id": "ubs-1", "name": None, "microareas": [{"id": "HOMOLOG-MICRO", "name": None}, {"id": "MA-NOVA", "name": None}]},
        {"id": "ubs-2", "name": None, "microareas": []},
    ]}
    monkeypatch.setenv("ACS_TERRITORY_CATALOG_JSON", json.dumps({
        "mun-a": {"name": "Município A", "ubs": {"ubs-1": {"name": "UBS Um", "microareas": {"HOMOLOG-MICRO": "Homologação"}}}},
        "BH": {"name": "Belo Horizonte", "ubs": {"BH01": {"name": "UBS BH 01", "microareas": {"Belvedere": "Belvedere"}}}},
    }))
    named = client.get("/api/v1/admin/acs/invites/territories", headers=ADMIN).json()["municipalities"]
    assert [m["id"] for m in named] == ["BH", "mun-a"]
    assert named[0] == {"id": "BH", "name": "Belo Horizonte", "ubs": [
        {"id": "BH01", "name": "UBS BH 01", "microareas": [{"id": "Belvedere", "name": "Belvedere"}]}]}
    assert named[1]["name"] == "Município A" and named[1]["ubs"][0]["microareas"][0]["name"] == "Homologação"
    monkeypatch.setenv("ACS_TERRITORY_CATALOG_JSON", "{nao-json")
    assert client.get("/api/v1/admin/acs/invites/territories", headers=ADMIN).status_code == 200


def test_web_access_lists_subject_territory_and_effective_status_without_pii(inv_env):
    client, engine, directory = inv_env
    assert client.get("/api/v1/admin/acs/invites/web-access").status_code == 401
    assert client.get("/api/v1/admin/acs/invites/web-access", headers=READ).status_code == 403
    one = client.post("/api/v1/admin/acs/invites", headers=ADMIN, json={
        "email": "enfermeira.um@exemplo.test", "display_name": "Enfermeira Um",
        "assignments": [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-1"}]}).json()
    two = client.post("/api/v1/admin/acs/invites", headers=ADMIN, json={
        "email": "enfermeira.dois@exemplo.test", "display_name": "Enfermeira Dois",
        "assignments": [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-2"}]}).json()
    assert client.post(f"/api/v1/admin/acs/invites/{two['invite_id']}/revoke", headers=ADMIN, json={}).status_code == 200
    res = client.get("/api/v1/admin/acs/invites/web-access", headers=ADMIN)
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    items = {item["invite_id"]: item for item in res.json()["items"]}
    assert items[one["invite_id"]]["status"] == "PENDING"
    assert items[one["invite_id"]]["assignments"] == [{"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-1"}]
    assert items[two["invite_id"]]["status"] == "REVOKED"
    assert items[one["invite_id"]]["subject"]
    assert "exemplo.test" not in res.text and "Enfermeira" not in res.text
    assert set(items[one["invite_id"]]) == {"invite_id", "subject", "status", "assignments"}
