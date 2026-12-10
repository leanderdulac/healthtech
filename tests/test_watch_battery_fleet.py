"""Bateria do relógio (watch_battery_pct) na frota e no detalhe: 0..100, zero vale, sem inventar."""

from __future__ import annotations

from datetime import datetime, timezone

from src.ops.device_detail import build_device_detail
from src.ops.live_devices import (
    COMPACT_FIELDS,
    carry_last_activity,
    compact_devices_from_frames,
    summarize_frame,
    valid_battery_pct,
)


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
