"""Painel logado não depende de chave manual (11/12/2026).

Causa do modal "A chave salva foi recusada": após a rotação da READ_API_KEY o
navegador seguia mandando a chave antiga (localStorage) em X-API-Key e o backend
só caía para a sessão quando NÃO havia header — chave recusada = 401, mesmo com
a sessão do painel válida. Agora: chave válida com o escopo → chave; senão,
sessão válida do painel → sessão; sem sessão e sem chave válida → 401/4401.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.api_monolith_runtime import app
from src.ops.device_registry import upsert_frame
from tests.test_security_dashboard_login import (  # noqa: F401  (fixture reaproveitada)
    ORIGIN,
    READ_KEY,
    _login,
    login_env,
)

DEVICE_ID = "VE30-SESSAO:00:11:22"
PATIENT_ID = "PAT-SESSAO"
STALE_KEY = "ht_read_chave_antiga_rotacionada_0000000000"
INGEST_KEY = "ht_ingest_test_key_32chars_long_token"
ADMIN_EMAIL = "leandro.mello@iainstituto.org.br"


def _watch() -> None:
    upsert_frame(
        {
            "patient_id": PATIENT_ID,
            "device_id": DEVICE_ID,
            "timestamp": "2026-12-11T20:00:00+00:00",
            "received_at": "2026-12-11T20:00:00+00:00",
            "ingest_source": "ble_hband",
            "raw_telemetry": {"heart_rate_bpm": 80, "device_model": "Galaxy Watch8"},
            "cleaned_telemetry": {"heart_rate_clean": 80},
        }
    )


def _detail(client: TestClient, headers: dict | None = None):
    return client.get(f"/api/v1/ops/devices/{DEVICE_ID}", headers=headers or {})


def _logged(monkeypatch, email: str = ADMIN_EMAIL) -> TestClient:
    client = TestClient(app)
    cb, _q, _s = _login(client, monkeypatch, email=email)
    assert cb.status_code == 303
    return client


# ------------------------------------------------------------ HTTP (detalhes)


def test_session_without_key_opens_device_details(login_env, monkeypatch):
    _watch()
    client = _logged(monkeypatch)
    res = _detail(client)
    assert res.status_code == 200, res.text
    assert res.json()["device_id"] == DEVICE_ID


@pytest.mark.parametrize("email", [ADMIN_EMAIL, "leitura.teste@example.org"])
def test_session_with_stale_key_is_not_rejected(login_env, monkeypatch, email):
    """O caso do Leandro: sessão válida + chave antiga no localStorage."""
    _watch()
    client = _logged(monkeypatch, email=email)
    res = _detail(client, {"X-API-Key": STALE_KEY})
    assert res.status_code == 200, res.text
    assert res.json()["device_id"] == DEVICE_ID


def test_session_with_valid_key_without_scope_uses_session(login_env, monkeypatch):
    _watch()
    client = _logged(monkeypatch)
    assert _detail(client, {"X-API-Key": INGEST_KEY}).status_code == 200


def test_no_session_no_key_is_401(login_env):
    _watch()
    client = TestClient(app)
    assert _detail(client).status_code == 401
    assert _detail(client, {"X-API-Key": STALE_KEY}).status_code == 401


def test_valid_key_without_session_still_works(login_env):
    _watch()
    client = TestClient(app)
    assert _detail(client, {"X-API-Key": READ_KEY}).status_code == 200
    # chave válida sem o escopo, sem sessão: continua 403
    assert _detail(client, {"X-API-Key": INGEST_KEY}).status_code == 403


def test_forged_session_with_stale_key_is_401(login_env):
    from src.security import dashboard_session as ds

    _watch()
    client = TestClient(app)
    cfg, _missing = ds.load_config()
    forged = ds.sign({"role": "admin", "sid": "x", "exp": 9e12}, "outro" * 10, "session")
    client.cookies.set(cfg.session_cookie, forged)
    assert _detail(client, {"X-API-Key": STALE_KEY}).status_code == 401


def test_patient_routes_accept_session_with_stale_key(login_env, monkeypatch):
    _watch()
    client = _logged(monkeypatch)
    res = client.get(
        f"/api/v1/wearables/patient/{PATIENT_ID}/latest", headers={"X-API-Key": STALE_KEY}
    )
    assert res.status_code not in (401, 403), res.text
    anon = TestClient(app).get(
        f"/api/v1/wearables/patient/{PATIENT_ID}/latest", headers={"X-API-Key": STALE_KEY}
    )
    assert anon.status_code == 401


def test_stale_key_never_gives_session_write_scope(login_env, monkeypatch):
    client = _logged(monkeypatch)
    res = client.post(
        "/api/v1/wearables/ingest", json={}, headers={**ORIGIN, "X-API-Key": STALE_KEY}
    )
    assert res.status_code in (401, 403)


def test_unsafe_method_with_stale_key_still_requires_panel_origin(login_env, monkeypatch):
    client = _logged(monkeypatch)
    url = "/api/v1/admin/device-patient-overrides/dev-x"
    assert client.delete(url, headers={"X-API-Key": STALE_KEY}).status_code == 401
    res = client.delete(url, headers={**ORIGIN, "X-API-Key": STALE_KEY})
    assert res.status_code not in (401, 403)


# ------------------------------------------------------------- WebSocket


def test_ws_session_without_key_connects(login_env, monkeypatch):
    client = _logged(monkeypatch)
    with client.websocket_connect("/ws/telemetry", headers=ORIGIN) as ws:
        assert ws.receive_json()["type"] == "config"
        # painel antigo ainda manda a auth com a chave velha: ignorada, sem cair
        ws.send_json({"type": "auth", "api_key": STALE_KEY})
        ws.send_json({"action": "set_kalman", "value": "UKF"})
        assert ws.receive_json()["type"] == "config"


def test_ws_query_key_reject_still_closes_even_with_session(login_env, monkeypatch):
    monkeypatch.setenv("WS_QUERY_API_KEY", "reject")
    client = _logged(monkeypatch)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/telemetry?api_key={STALE_KEY}", headers=ORIGIN) as ws:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_without_session_and_stale_key_is_4401(login_env):
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/telemetry", headers=ORIGIN) as ws:
            ws.send_json({"type": "auth", "api_key": STALE_KEY})
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_valid_key_first_message_without_session(login_env):
    client = TestClient(app)
    with client.websocket_connect("/ws/telemetry", headers=ORIGIN) as ws:
        ws.send_json({"type": "auth", "api_key": READ_KEY})
        assert ws.receive_json()["type"] == "config"


# ------------------------------------------------------------- frontend


def test_app_js_does_not_send_stored_key_with_session():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    app_js = (root / "dashboard" / "app.js").read_text(encoding="utf-8")
    # todas as leituras passam por readHeaders (que omite a chave com sessão)
    assert 'if (apiKey) headers["X-API-Key"]' not in app_js
    assert "buildReadHeaders(apiKey, !!sessionUser" in app_js
    assert "buildWsAuthMessage(apiKey, !!sessionUser)" in app_js
