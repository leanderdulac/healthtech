"""Ponte de relógios ociosa sem painel + auth do WebSocket sem chave na URL."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import src.api_monolith_runtime as rt
from src.ops.bridge_activity import BridgeActivity

READ_KEY = "ht_read_test_key_32chars_long_token"
ROOT = Path(__file__).resolve().parents[1]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _FakeSocket:
    async def accept(self) -> None:
        return None

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, message: dict) -> None:
        self.sent.append(message)


class _Poll:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return [], [{"device_id": "d1", "n": self.calls}]


@pytest.fixture
def bridge(monkeypatch):
    clock = _Clock()
    activity = BridgeActivity(window_seconds=60.0, clock=clock)
    monkeypatch.setattr(rt, "bridge_activity", activity)
    monkeypatch.setattr(rt.manager, "active_connections", [])
    monkeypatch.setenv("SECURE_API_BASE_URL", "https://core.example")
    return clock, activity


async def _run_loop(poll, scenario, *, idle_recheck: float = 60.0):
    task = asyncio.create_task(
        rt.secure_watch_bridge_loop(poll=poll, interval_seconds=0.01, idle_recheck_seconds=idle_recheck)
    )
    try:
        await scenario()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_bridge_idle_does_not_call_core(bridge):
    poll = _Poll()

    async def scenario():
        await asyncio.sleep(0.3)

    asyncio.run(_run_loop(poll, scenario, idle_recheck=0.02))
    assert poll.calls == 0


def test_bridge_wakes_immediately_on_panel_activity(bridge):
    _clock, activity = bridge
    poll = _Poll()

    async def scenario():
        await asyncio.sleep(0.05)
        assert poll.calls == 0
        activity.touch()  # ex.: GET /api/v1/ops/fleet-summary
        await asyncio.sleep(0.05)  # bem menor que a reconferência ociosa (60 s)
        assert poll.calls >= 1

    asyncio.run(_run_loop(poll, scenario, idle_recheck=60.0))


def test_bridge_wakes_immediately_on_websocket_and_broadcasts_after_priming(bridge):
    poll = _Poll()
    sock = _FakeSocket()

    async def scenario():
        await asyncio.sleep(0.05)
        assert poll.calls == 0
        await rt.manager.connect(sock)
        await asyncio.sleep(0.1)
        assert poll.calls >= 2
        # 1º ciclo só atualiza a referência; os seguintes vão para o painel.
        assert len(sock.sent) == poll.calls - 1
        assert all(msg["type"] == "patient_ingest" for msg in sock.sent)
        rt.manager.disconnect(sock)

    asyncio.run(_run_loop(poll, scenario, idle_recheck=60.0))


def test_bridge_goes_idle_after_activity_window(bridge):
    clock, activity = bridge
    poll = _Poll()

    async def scenario():
        activity.touch()
        await asyncio.sleep(0.05)
        busy = poll.calls
        assert busy >= 1
        clock.now += 61.0  # passou a janela de 60 s sem consulta do painel
        await asyncio.sleep(0.05)
        idle_from = poll.calls
        await asyncio.sleep(0.2)
        assert poll.calls == idle_from

    asyncio.run(_run_loop(poll, scenario, idle_recheck=0.02))


def test_fleet_summary_marks_panel_activity_only_on_success(bridge, monkeypatch):
    _clock, activity = bridge
    from fastapi import HTTPException

    def _denied(**_kw):
        raise HTTPException(status_code=401, detail="sem sessão")

    client = TestClient(rt.app)
    monkeypatch.setattr("src.ops.dashboard_fleet.present_fleet", _denied)
    assert client.get("/api/v1/ops/fleet-summary").status_code == 401
    assert client.get("/api/health").status_code == 200  # outras rotas não contam
    assert activity.recently_active() is False
    monkeypatch.setattr("src.ops.dashboard_fleet.present_fleet", lambda **_kw: {"devices": []})
    assert client.get("/api/v1/ops/fleet-summary").status_code == 200
    assert activity.recently_active() is True


# ---------------------------------------------------------------- WebSocket auth


@pytest.fixture
def ws_env(monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "false")
    monkeypatch.delenv("DASHBOARD_AUTH_MODE", raising=False)
    monkeypatch.delenv("WS_QUERY_API_KEY", raising=False)
    monkeypatch.setattr(rt, "WS_AUTH_TIMEOUT_SECONDS", 0.3)
    return TestClient(rt.app)


def test_ws_auth_by_first_message(ws_env):
    with ws_env.websocket_connect("/ws/telemetry") as ws:
        ws.send_json({"type": "auth", "api_key": READ_KEY})
        assert ws.receive_json()["type"] == "config"
        # repetir a auth depois de conectado não derruba nem difunde nada
        ws.send_json({"type": "auth", "api_key": READ_KEY})
        ws.send_json({"action": "set_filter", "value": "Wavelet"})
        assert ws.receive_json()["filter_type"] == "Wavelet"


@pytest.mark.parametrize("message", [{"type": "auth", "api_key": "chave-errada"}, {"action": "start"}, {"type": "auth"}])
def test_ws_first_message_rejects_bad_or_missing_key(ws_env, message):
    with ws_env.websocket_connect("/ws/telemetry") as ws:
        ws.send_json(message)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_without_auth_message_times_out(ws_env):
    with ws_env.websocket_connect("/ws/telemetry") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_header_key_still_works(ws_env):
    with ws_env.websocket_connect("/ws/telemetry", headers={"X-API-Key": READ_KEY}) as ws:
        assert ws.receive_json()["type"] == "config"


def test_ws_legacy_query_key_warns_without_logging_key(ws_env, caplog):
    caplog.set_level(logging.WARNING)
    with ws_env.websocket_connect(f"/ws/telemetry?api_key={READ_KEY}") as ws:
        assert ws.receive_json()["type"] == "config"
    assert "obsoleto" in caplog.text
    assert READ_KEY not in caplog.text


def test_ws_legacy_query_key_can_be_rejected(ws_env, monkeypatch, caplog):
    monkeypatch.setenv("WS_QUERY_API_KEY", "reject")
    with pytest.raises(WebSocketDisconnect) as exc:
        with ws_env.websocket_connect(f"/ws/telemetry?api_key={READ_KEY}") as ws:
            ws.receive_json()
    assert exc.value.code == 4401
    assert READ_KEY not in caplog.text


def test_dashboard_never_puts_key_in_ws_url_and_pauses_hidden_tab():
    js = (ROOT / "dashboard" / "app.js").read_text(encoding="utf-8")
    start = js.index("function wsUrl()")
    ws_url_fn = js[start : js.index("}", start)]
    assert "api_key" not in ws_url_fn and "apiKey" not in ws_url_fn
    assert 'type: "auth", api_key: apiKey' in js
    assert "visibilitychange" in js and "HIDDEN_PAUSE_MS = 60000" in js
    assert "if (!hasCredential() || panelPaused) return;" in js
