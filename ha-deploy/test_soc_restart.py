"""SOC restart guards — unavailable / false 0 / real low SOC."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pk = _load("live_packager_soc", HERE / "live_packager.py")
pe = _load("live_plain_english_soc", HERE / "live_plain_english.py")
act = _load("live_actuator_soc", HERE / "live_actuator.py")


def test_unavailable_soc_defers_without_inventing_zero():
    r = pk.resolve_battery_reading(soc_raw="unavailable", energy_raw="unavailable")
    assert r["soc_pct"] is None
    assert r["soc_valid"] is False
    assert r["deferred"] is True
    assert r["deferred_reason"] == "soc_unavailable"
    assert r["raw_soc"] is None


def test_unknown_soc_uses_last_good_within_ttl():
    r = pk.resolve_battery_reading(
        soc_raw="unknown",
        energy_raw="unknown",
        last_good_soc=44.0,
        last_good_energy=14.1,
        last_good_mono=1000.0,
        now_mono=1000.0 + 60.0,
    )
    assert r["soc_valid"] is True
    assert r["soc_pct"] == 44.0
    assert r["energy_kwh"] == 14.1
    assert r["soc_source"] == "last_good"
    assert r["deferred"] is False
    assert r["last_good_used"] is True


def test_zero_after_high_uses_last_good_not_zero():
    r = pk.resolve_battery_reading(
        soc_raw="0",
        energy_raw="0.0",
        last_good_soc=25.0,
        last_good_energy=8.0,
        last_good_mono=500.0,
        now_mono=530.0,
    )
    assert r["soc_pct"] == 25.0
    assert r["soc_valid"] is True
    assert r["soc_source"] == "last_good"
    assert r["deferred_reason"] == "soc_zero_after_high"
    assert r["energy_kwh"] == 8.0


def test_zero_unconfirmed_without_last_good_defers():
    r = pk.resolve_battery_reading(soc_raw=0.0, energy_raw=0.0)
    assert r["soc_pct"] is None
    assert r["soc_valid"] is False
    assert r["deferred"] is True
    assert r["deferred_reason"] == "soc_zero_unconfirmed"


def test_real_low_soc_accepted_when_healthy():
    """BMS floor / D30 path — real 12% must still plan."""
    r = pk.resolve_battery_reading(
        soc_raw="12.0",
        energy_raw="3.8",
        last_good_soc=18.0,
        last_good_energy=5.8,
        last_good_mono=100.0,
        now_mono=200.0,
    )
    assert r["soc_valid"] is True
    assert r["soc_pct"] == 12.0
    assert r["soc_source"] == "live"
    assert r["deferred"] is False
    assert r["energy_kwh"] == 3.8


def test_near_empty_accepted_when_last_was_also_low():
    r = pk.resolve_battery_reading(
        soc_raw="0.5",
        energy_raw="0.1",
        last_good_soc=8.0,
        last_good_energy=2.5,
        last_good_mono=50.0,
        now_mono=80.0,
    )
    assert r["soc_valid"] is True
    assert r["soc_pct"] == 0.5
    assert r["soc_source"] == "live"


def test_energy_zero_glitch_derived_from_soc():
    r = pk.resolve_battery_reading(
        soc_raw="25.0",
        energy_raw="0.0",
        last_good_soc=26.0,
        last_good_energy=8.3,
        last_good_mono=10.0,
        now_mono=20.0,
        capacity_default=32.0,
    )
    assert r["soc_valid"] is True
    assert r["soc_pct"] == 25.0
    assert r["soc_source"] == "live"
    assert r["deferred"] is False
    # Prefer last-good energy when live energy is a reconnect zero.
    assert r["energy_kwh"] == 8.3
    assert r["energy_source"] == "last_good"


def test_plain_english_waiting_not_battery_zero():
    plan = {
        "mode": "hold",
        "plan_date": "2026-08-30",
        "why": "SOC deferred",
        "export": {},
        "charge": {},
        "meta": {"path": "soc_deferred"},
    }
    ctx = {
        "meta": {"generated_at": "2026-08-30T07:14:00+01:00"},
        "battery": {
            "soc_pct": None,
            "soc_valid": False,
            "soc_deferred": True,
            "soc_deferred_reason": "soc_unavailable",
        },
        "pv": {},
        "surplus": {"load_forecast": {}, "pv_balance": {}},
        "rates": {},
        "constraints": {},
    }
    text = pe.plain_summary(plan, ctx)
    assert "Battery — (waiting for inverter)" in text
    assert "Battery ~0%" not in text
    assert "Battery ~None" not in text


def test_plain_english_real_low_soc_still_shown():
    plan = {
        "mode": "hold",
        "plan_date": "2026-08-30",
        "why": "Hold near BMS floor",
        "export": {},
        "charge": {},
        "meta": {"path": "policy"},
    }
    ctx = {
        "meta": {"generated_at": "2026-08-30T07:14:00+01:00"},
        "battery": {"soc_pct": 12.0, "soc_valid": True, "soc_source": "live"},
        "pv": {},
        "surplus": {"load_forecast": {}, "pv_balance": {}},
        "rates": {},
        "constraints": {},
    }
    text = pe.plain_summary(plan, ctx)
    assert "Battery ~12%" in text


def test_actuator_refuses_arm_when_soc_deferred():
    plan = {
        "mode": "export_and_charge",
        "export": {"enabled": True, "start": "16:00", "end": "18:00", "kwh": 2},
        "charge": {"enabled": True, "start": "02:00", "end": "05:00", "kwh": 10},
        "meta": {},
    }
    ctx = {
        "battery": {
            "soc_pct": None,
            "soc_valid": False,
            "soc_deferred": True,
            "soc_deferred_reason": "soc_zero_unconfirmed",
            "hard_min_soc_pct": 20,
            "post_export_target_soc_pct": 43,
        },
        "surplus": {},
        "constraints": {},
    }
    prop = act.build_overlay_program(plan, ctx, live={"ok": True, "pav": "1", "times": []})
    assert prop["ok"] is False
    assert prop["export"]["arm"] is False
    assert prop["charge"]["arm"] is False
    assert any("SOC deferred" in n for n in prop["notes"])


def test_parse_ha_float_rejects_unavailable():
    assert pk.parse_ha_float("unavailable") is None
    assert pk.parse_ha_float("unknown") is None
    assert pk.parse_ha_float(None) is None
    assert pk.parse_ha_float("25.0") == 25.0
    assert pk.parse_ha_float(0) == 0.0


if __name__ == "__main__":
    tests = [
        test_unavailable_soc_defers_without_inventing_zero,
        test_unknown_soc_uses_last_good_within_ttl,
        test_zero_after_high_uses_last_good_not_zero,
        test_zero_unconfirmed_without_last_good_defers,
        test_real_low_soc_accepted_when_healthy,
        test_near_empty_accepted_when_last_was_also_low,
        test_energy_zero_glitch_derived_from_soc,
        test_plain_english_waiting_not_battery_zero,
        test_plain_english_real_low_soc_still_shown,
        test_actuator_refuses_arm_when_soc_deferred,
        test_parse_ha_float_rejects_unavailable,
    ]
    for t in tests:
        t()
        print(f"OK {t.__name__}")
    print(f"{len(tests)} passed")
