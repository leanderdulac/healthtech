"""Bateria do relógio (watch_battery_pct) na frota e no detalhe: 0..100, zero vale, sem inventar."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from src.api_server import app
from src.ops.dashboard_fleet import _normalize
from src.ops.dashboard_routes import _PUBLIC_DEVICE_FIELDS, _public_device_row
from src.ops.device_detail import build_device_detail
from src.ops.device_registry import clear_all, upsert_frame
from src.ops.live_devices import (
    COMPACT_FIELDS,
    carry_last_activity,
    compact_devices_from_frames,
    summarize_frame,
    valid_battery_pct,
)

client = TestClient(app)
ROOT = Path(__file__).resolve().parents[1]


def _frame(extra=None, *, device="VE30-A", at="2026-12-09T12:00:00+00:00"):
    return {
        "device_id": device,
        "patient_id": "PAT-X",
        "timestamp": at,
        "received_at": at,
        "raw_telemetry": {"heart_rate_bpm": 70},
        "extra": extra or {},
    }


def test_valid_battery_pct_accepts_zero_and_rejects_garbage():
    assert valid_battery_pct(63) == 63
    assert valid_battery_pct(0) == 0
    assert valid_battery_pct(100) == 100
    assert valid_battery_pct(62.6) == 63
    for bad in (None, True, False, -1, 101, "abc", float("nan")):
        assert valid_battery_pct(bad) is None


def test_summary_reads_battery_from_extra_and_old_apps_stay_null():
    new = summarize_frame(_frame({"watch_battery_pct": 63}), apply_override=False)
    assert new["watch_battery_pct"] == 63
    assert new["watch_battery_at"]
    old = summarize_frame(_frame({}), apply_override=False)
    assert old["watch_battery_pct"] is None
    assert old["watch_battery_at"] is None
    assert "watch_battery_pct" in COMPACT_FIELDS


def test_json_null_from_ios_unknown_battery_is_not_a_reading():
    row = summarize_frame(_frame({"watch_battery_pct": None}), apply_override=False)
    assert row["watch_battery_pct"] is None


def test_last_valid_battery_is_carried_over_a_frame_without_it():
    first = summarize_frame(_frame({"watch_battery_pct": 41}, at="2026-12-09T10:00:00+00:00"), apply_override=False)
    second = summarize_frame(_frame({}, at="2026-12-09T11:00:00+00:00"), apply_override=False)
    carried = carry_last_activity(first, second)
    assert carried["watch_battery_pct"] == 41
    assert carried["watch_battery_at"] == first["watch_battery_at"]


def test_fleet_rows_expose_battery_per_device():
    frames = [
        _frame({"watch_battery_pct": 88}, device="A"),
        _frame({"watch_battery_pct": 0}, device="B"),
        _frame({}, device="C"),
    ]
    rows = {r["device_id"]: r for r in compact_devices_from_frames(frames, now=datetime(2026, 12, 9, 12, 5, tzinfo=timezone.utc))}
    assert rows["A"]["watch_battery_pct"] == 88
    assert rows["B"]["watch_battery_pct"] == 0
    assert rows["C"]["watch_battery_pct"] is None


def test_device_detail_includes_battery():
    row = summarize_frame(_frame({"watch_battery_pct": 19}), apply_override=False)
    detail = build_device_detail(row)
    assert detail["watch_battery_pct"] == 19


def test_normalize_keeps_battery_value_and_null():
    now = datetime(2026, 12, 9, 12, 5, tzinfo=timezone.utc)
    valued = _normalize(
        {
            "device_id": "VE30-BAT",
            "patient_id": "PAT-X",
            "received_at": "2026-12-09T12:00:00+00:00",
            "watch_battery_pct": 63,
            "watch_battery_at": "2026-12-09T12:00:00+00:00",
        },
        now,
    )
    assert valued is not None
    assert valued["watch_battery_pct"] == 63
    assert valued["watch_battery_at"] == "2026-12-09T12:00:00+00:00"

    zero = _normalize(
        {
            "device_id": "VE30-ZERO",
            "received_at": "2026-12-09T12:00:00+00:00",
            "watch_battery_pct": 0,
            "watch_battery_at": "2026-12-09T11:00:00+00:00",
        },
        now,
    )
    assert zero is not None
    assert zero["watch_battery_pct"] == 0
    assert zero["watch_battery_at"] == "2026-12-09T11:00:00+00:00"

    missing = _normalize(
        {"device_id": "VE30-OLD", "received_at": "2026-12-09T12:00:00+00:00"},
        now,
    )
    assert missing is not None
    assert missing["watch_battery_pct"] is None
    assert missing["watch_battery_at"] is None

    explicit_null = _normalize(
        {
            "device_id": "VE30-NULL",
            "received_at": "2026-12-09T12:00:00+00:00",
            "watch_battery_pct": None,
            "watch_battery_at": None,
        },
        now,
    )
    assert explicit_null is not None
    assert explicit_null["watch_battery_pct"] is None
    assert explicit_null["watch_battery_at"] is None

    nested = _normalize(
        {
            "device_id": "VE30-EXTRA",
            "received_at": "2026-12-09T12:00:00+00:00",
            "extra": {"watch_battery_pct": 41, "watch_battery_at": "2026-12-09T12:00:00+00:00"},
        },
        now,
    )
    assert nested is not None
    assert nested["watch_battery_pct"] == 41
    assert nested["watch_battery_at"] == "2026-12-09T12:00:00+00:00"

    garbage = _normalize(
        {
            "device_id": "VE30-BAD",
            "received_at": "2026-12-09T12:00:00+00:00",
            "watch_battery_pct": 140,
            "watch_battery_at": "2026-12-09T12:00:00+00:00",
        },
        now,
    )
    assert garbage is not None
    assert garbage["watch_battery_pct"] is None
    assert garbage["watch_battery_at"] is None


def test_public_device_fields_include_battery():
    assert "watch_battery_pct" in _PUBLIC_DEVICE_FIELDS
    assert "watch_battery_at" in _PUBLIC_DEVICE_FIELDS
    public = _public_device_row(
        {
            "device_id": "VE30-BAT",
            "watch_battery_pct": 55,
            "watch_battery_at": "2026-12-09T12:00:00+00:00",
            "app_version": "1.4.2",
        }
    )
    assert public["watch_battery_pct"] == 55
    assert public["watch_battery_at"] == "2026-12-09T12:00:00+00:00"
    assert "app_version" not in public
    empty = _public_device_row({"device_id": "VE30-OLD", "watch_battery_pct": None, "watch_battery_at": None})
    assert empty["watch_battery_pct"] is None
    assert empty["watch_battery_at"] is None


def test_fleet_summary_returns_battery_from_secure_snapshot(monkeypatch):
    fresh = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(
        "src.ops.dashboard_fleet.fetch_secure_fleet",
        lambda timeout=8.0: [
            {
                "device_id": "VE30-BAT-A",
                "patient_id": "PAT-KEEP",
                "last_seen": fresh,
                "received_at": fresh,
                "heart_rate": 72,
                "watch_battery_pct": 63,
                "watch_battery_at": fresh,
            },
            {
                "device_id": "VE30-BAT-ZERO",
                "patient_id": "PAT-KEEP",
                "last_seen": fresh,
                "received_at": fresh,
                "heart_rate": 70,
                "watch_battery_pct": 0,
                "watch_battery_at": fresh,
            },
            {
                "device_id": "VE30-BAT-NULL",
                "patient_id": "PAT-KEEP",
                "last_seen": fresh,
                "received_at": fresh,
                "heart_rate": 68,
                "watch_battery_pct": None,
                "watch_battery_at": None,
            },
            {
                "device_id": "VE30-BAT-ABSENT",
                "patient_id": "PAT-KEEP",
                "last_seen": fresh,
                "received_at": fresh,
                "heart_rate": 66,
            },
        ],
    )
    res = client.get("/api/v1/ops/fleet-summary?limit=50")
    assert res.status_code == 200
    rows = {row["device_id"]: row for row in res.json()["devices"]}
    assert rows["VE30-BAT-A"]["watch_battery_pct"] == 63
    assert rows["VE30-BAT-A"]["watch_battery_at"] == fresh
    assert rows["VE30-BAT-ZERO"]["watch_battery_pct"] == 0
    assert rows["VE30-BAT-ZERO"]["watch_battery_at"] == fresh
    assert rows["VE30-BAT-NULL"]["watch_battery_pct"] is None
    assert rows["VE30-BAT-NULL"]["watch_battery_at"] is None
    assert rows["VE30-BAT-ABSENT"]["watch_battery_pct"] is None
    assert rows["VE30-BAT-ABSENT"]["watch_battery_at"] is None


def test_fleet_summary_local_fallback_keeps_battery(monkeypatch):
    clear_all()
    monkeypatch.setattr("src.ops.dashboard_fleet.fetch_secure_fleet", lambda timeout=8.0: None)
    stamp = datetime.now(timezone.utc).isoformat()
    upsert_frame(
        {
            "patient_id": "PAT-KEEP",
            "device_id": "VE30-LOCAL-BAT",
            "timestamp": stamp,
            "received_at": stamp,
            "raw_telemetry": {"heart_rate_bpm": 70, "spo2_percent": 97},
            "extra": {"watch_battery_pct": 28},
        }
    )
    upsert_frame(
        {
            "patient_id": "PAT-KEEP",
            "device_id": "VE30-LOCAL-OLD",
            "timestamp": stamp,
            "received_at": stamp,
            "raw_telemetry": {"heart_rate_bpm": 71, "spo2_percent": 96},
        }
    )
    try:
        res = client.get("/api/v1/ops/fleet-summary?limit=50")
        assert res.status_code == 200
        body = res.json()
        assert body["source"] == "local"
        rows = {row["device_id"]: row for row in body["devices"]}
        assert rows["VE30-LOCAL-BAT"]["watch_battery_pct"] == 28
        assert rows["VE30-LOCAL-BAT"]["watch_battery_at"]
        assert rows["VE30-LOCAL-OLD"]["watch_battery_pct"] is None
        assert rows["VE30-LOCAL-OLD"]["watch_battery_at"] is None
    finally:
        clear_all()


def test_dashboard_js_copies_live_battery_without_wiping():
    app_js = (ROOT / "dashboard" / "app.js").read_text(encoding="utf-8")
    assert "fleetLogic.batteryFromFrame" in app_js
    upsert = app_js.split("function upsertFleetFromIngest", 1)[1].split("function filteredFleet", 1)[0]
    assert "battery.present" in upsert
    assert "next.watch_battery_pct" in upsert
    assert "next.watch_battery_at" in upsert
    device_to_ingest = app_js.split("function deviceToIngest", 1)[1].split("function includeSyntheticFleet", 1)[0]
    assert "watch_battery_pct" in device_to_ingest
    assert "watch_battery_at" in device_to_ingest
