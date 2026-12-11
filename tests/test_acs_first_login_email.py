"""Acesso garantido no 1º login do tablet: convite por e-mail + vínculo pelo e-mail VERIFICADO (Google ou senha).

Dados 100% fictícios. Sem Auth0 real: diretório falso e httpx.MockTransport.
"""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import text

from src.acs import invites
from src.acs.auth0_mgmt import Auth0MgmtError, Auth0Profile
from tests.test_acs_api import _sqlite_ddl
from tests.test_acs_invites import (  # noqa: F401  (fixture reaproveitada)
    ADMIN,
    BODY,
    EMAIL,
    MIGRATIONS,
    FakeDirectory,
    _create,
    _expire,
    _http_directory,
    _nurse,
    _rows,
    inv_env,
)

GOOGLE = "google-oauth2|109876543210-ficticio"


class ProfileDirectory(FakeDirectory):
    """Diretório falso com o perfil autoritativo (e-mail + email_verified) de cada conta."""

    def __init__(self, base: FakeDirectory):
        self.__dict__.update(base.__dict__)
        self.profiles: dict[str, Auth0Profile] = {}
        self.profile_calls = 0

    def set_blocked(self, user_id, blocked):
        if user_id in getattr(self, "google_users", {}):
            self.blocked = {*getattr(self, "blocked", set()), user_id} if blocked else getattr(self, "blocked", set()) - {user_id}
            return
        super().set_blocked(user_id, blocked)

    def get_profile(self, user_id):
        self.profile_calls += 1
        self._maybe_fail("profile")
        return self.profiles.get(user_id)


@pytest.fixture
def env(inv_env, monkeypatch):
    client, engine, fake = inv_env
    with engine.begin() as conn:
        for stmt in _sqlite_ddl((MIGRATIONS / "013_acs_invite_identities.sql").read_text(encoding="utf-8")):
            conn.execute(text(stmt))
    directory = ProfileDirectory(fake)
    from src.acs import auth0_mgmt

    auth0_mgmt.set_directory(directory)
    return client, engine, directory


def _google(directory, email=EMAIL.lower(), verified=True, sub=GOOGLE):
    directory.profiles[sub] = Auth0Profile(user_id=sub, email=email, email_verified=verified)
    directory.google_users = {**getattr(directory, "google_users", {}), sub: email}


def test_google_login_with_verified_invite_email_enters_first_time(env):
    client, engine, directory = env
    inv = _create(client).json()
    _google(directory, email=EMAIL)  # mesmo e-mail, outra caixa: normalizado
    me = client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=()))  # token novo ainda sem o papel acs
    assert me.status_code == 200, me.text
    assert me.json()["assignments"][0]["microarea_id"] == "ma-07"
    assert GOOGLE in directory.roles  # papel pedido ao Auth0 para os próximos tokens
    row = client.get("/api/v1/admin/acs/invites", headers=ADMIN).json()["items"][0]
    assert row["invite_id"] == inv["invite_id"] and row["status"] == "ACCEPTED"
    links = _rows(engine, "SELECT invite_id, actor_ref, auth0_user_id FROM acs_invite_identities")
    assert len(links) == 1 and links[0]["invite_id"] == inv["invite_id"]
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_audit_events WHERE action = 'invite.email_claim' AND outcome = 'ok'")[0]["n"] == 1


def test_second_login_is_idempotent(env):
    client, engine, directory = env
    _create(client)
    _google(directory)
    assert client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=())).status_code == 200
    invites.clear_gate_cache()
    assert client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=())).status_code == 200
    assert client.get("/api/v1/acs/me", headers=_nurse(GOOGLE)).status_code == 200  # token já com o papel
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_invite_identities")[0]["n"] == 1


def test_password_invite_user_keeps_working(env):
    client, _, directory = env
    _create(client)
    (user_id,) = [u for u in directory.users]
    assert client.get("/api/v1/acs/me", headers=_nurse(user_id)).status_code == 200


def test_unverified_email_is_refused_without_link(env):
    client, engine, directory = env
    _create(client)
    _google(directory, verified=False)
    res = client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=()))
    assert res.status_code == 403 and res.json()["detail"]["error_code"] == "ACS_ROLE_REQUIRED"
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_invite_identities")[0]["n"] == 0
    assert GOOGLE not in directory.roles


def test_other_email_or_no_invite_is_refused(env):
    client, engine, directory = env
    _create(client)
    _google(directory, email="outra.pessoa@exemplo.test")
    res = client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=()))
    assert res.status_code == 403
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_invite_identities")[0]["n"] == 0
    # cache de negativa: não martela o Auth0 a cada chamada
    calls = directory.profile_calls
    client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=()))
    assert directory.profile_calls == calls


def test_expired_invite_is_not_claimed(env):
    client, engine, directory = env
    inv = _create(client).json()
    _expire(engine, inv["invite_id"])
    _google(directory)
    assert client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=())).status_code == 403


def test_revoke_cuts_linked_google_account_too(env):
    client, engine, directory = env
    inv = _create(client).json()
    _google(directory)
    assert client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=())).status_code == 200
    out = client.post(f"/api/v1/admin/acs/invites/{inv['invite_id']}/revoke", headers=ADMIN).json()
    assert out["status"] == "REVOKED"
    res = client.get("/api/v1/acs/me", headers=_nurse(GOOGLE))
    assert res.status_code == 403
    assert GOOGLE not in directory.roles and GOOGLE in directory.blocked
    assert _rows(engine, "SELECT COUNT(*) AS n FROM acs_assignments WHERE active = :t", {"t": True})[0]["n"] == 0


def test_auth0_failure_or_missing_table_never_500(env):
    client, engine, directory = env
    _create(client)
    _google(directory)
    directory.fail_on.add("profile")
    res = client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=()))
    assert res.status_code == 403
    directory.fail_on.discard("profile")
    invites.clear_gate_cache()
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE acs_invite_identities"))
    res = client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=()))
    assert res.status_code == 403  # sem a 013, falha fechada (sem vínculo), nunca 500
    (user_id,) = [u for u in directory.users]
    assert client.get("/api/v1/acs/me", headers=_nurse(user_id)).status_code == 200  # convite por senha segue


def test_web_access_lookup_for_hygia_first_login(env):
    client, _, _ = env
    inv = _create(client).json()
    url = "/api/v1/admin/acs/invites/web-access/lookup"
    assert client.post(url, json={"email": EMAIL}).status_code in (401, 403)
    res = client.post(url, json={"email": "  " + EMAIL.upper() + " "}, headers=ADMIN)
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    body = res.json()
    assert body == {"match": True, "invite_id": inv["invite_id"], "status": "PENDING",
                    "territory": {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-07"}}
    assert "Fictícia" not in res.text and "auth0|" not in res.text
    assert client.post(url, json={"email": "ninguem@exemplo.test"}, headers=ADMIN).json() == {"match": False}
    assert client.post(url, json={"email": "nao-e-email"}, headers=ADMIN).json() == {"match": False}


def test_web_access_list_includes_linked_subject(env):
    client, _, directory = env
    _create(client)
    _google(directory)
    client.get("/api/v1/acs/me", headers=_nurse(GOOGLE, roles=()))
    items = client.get("/api/v1/admin/acs/invites/web-access", headers=ADMIN).json()["items"]
    assert {i["subject"] for i in items} == {next(iter(directory.users)), GOOGLE}
    assert len({i["invite_id"] for i in items}) == 1


def test_http_directory_get_profile_shape():
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.raw_path.decode()))
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "MGMT-TOKEN", "expires_in": 86400})
        if request.url.path.endswith("ausente"):
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"user_id": GOOGLE, "email": "x@exemplo.test", "email_verified": True})

    directory, _ = _http_directory(handler)
    profile = directory.get_profile(GOOGLE)
    assert profile == Auth0Profile(user_id=GOOGLE, email="x@exemplo.test", email_verified=True)
    get = next(s for s in seen if s[0] == "GET")
    assert get[1].startswith("/api/v2/users/google-oauth2%7C109876543210-ficticio?")
    assert "fields=user_id%2Cemail%2Cemail_verified" in get[1]
    assert directory.get_profile("auth0|ausente") is None

    def failing(request: httpx.Request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "T", "expires_in": 86400})
        return httpx.Response(500, json={"message": "x@exemplo.test"})

    directory, _ = _http_directory(failing)
    with pytest.raises(Auth0MgmtError):
        directory.get_profile(GOOGLE)
    assert json.dumps(BODY)  # payload de convite intacto
