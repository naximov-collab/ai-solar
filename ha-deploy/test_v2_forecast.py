"""P2: owned p10 / horizon / DST grid. No packager or surplus edits."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TZ = ZoneInfo("Europe/London")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    sys.modules[f"ai_solar.{name}"] = mod
    return mod


facts = _load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")
present = _load("present", HERE / "live_present.py")
rails = _load("rails", HERE / "live_rails.py")
policy = _load("policy", HERE / "live_policy.py")


def _day(offset, raw, p10, load):
    return {
        "offset_days": offset,
        "raw_kwh": raw,
        "planned_kwh": raw * 0.55,  # packager already scaled
        "estimate10_kwh": p10,
        "p10_kwh": p10 * 0.55 * 0.75 + p10 * 0.25,  # double-conservative junk
        "load_kwh": load,
        "dampened_kwh": 0.75 * raw * 0.55 + 0.25 * p10,
    }

def test_p10_scaled_once_not_double():
    ctx = {
        "battery": {"soc_pct": 70, "energy_kwh": 22, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 20,
            "horizon": {
                "days": [
                    _day(1, 30.0, 20.0, 12.0),
                    _day(2, 28.0, 18.0, 12.0),
                ]
            },
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    # <7 ledger days → scale 1.0; p10 = 20+18, load = 24 → covers
    hz = facts.compute_owned_horizon(ctx, site_scale=1.0)
    assert hz["state"] == "ok"
    assert hz["p10_kwh"] == 38.0
    assert hz["load_kwh"] == 24.0
    assert hz["p10_covers"] is True
    # Double-scale would be 20*0.55 + 18*0.55 = 20.9 and a fake deficit
    assert hz["p10_deficit_kwh"] == 0.0
    assert hz["p10_kwh"] != 20.9

def test_double_scale_would_invent_deficit():
    ctx = {
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [_day(1, 20.0, 12.0, 11.0)]},
        }
    }
    once = facts.compute_owned_horizon(ctx, site_scale=0.55)
    # once: p10=6.6 load=11 deficit=4.4
    assert once["p10_kwh"] == 6.6
    assert once["p10_deficit_kwh"] == 4.4
    twice = 12.0 * 0.55 * 0.55
    assert abs(once["p10_kwh"] - twice) > 1.0

def test_missing_load_is_unknown_fail_closed():
    ctx = {
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "surplus": {"weather_bridge_active": False, "prefer_hold_for_horizon_deficit": False},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, now=datetime(2026, 9, 7, 12, 0, tzinfo=TZ))
    hz = f.data_quality["horizon"]
    assert hz["state"] == "unknown"
    sur = f.surplus
    # C5: unknown is fail-closed hold, not a D28 fill-to-100
    assert sur["weather_bridge_active"] is False
    assert sur["prefer_hold_for_horizon_deficit"] is True
    assert sur.get("prefer_charge_horizon_hole") is False

def test_solcast_missing_is_bad():
    hz = facts.compute_owned_horizon({"pv": {}}, site_scale=1.0)
    assert hz["state"] == "bad"

def test_ratio_of_sums_not_mean_of_ratios():
    ledger = {
        "days": {
            "2026-09-01": {"pv_actual_kwh": 1.0, "pv_forecast_raw_kwh": 2.0},  # 0.50
            "2026-09-02": {"pv_actual_kwh": 30.0, "pv_forecast_raw_kwh": 30.0},  # 1.00
            "2026-09-03": {"pv_actual_kwh": 10.0, "pv_forecast_raw_kwh": 20.0},
            "2026-09-04": {"pv_actual_kwh": 10.0, "pv_forecast_raw_kwh": 20.0},
            "2026-09-05": {"pv_actual_kwh": 10.0, "pv_forecast_raw_kwh": 20.0},
            "2026-09-06": {"pv_actual_kwh": 10.0, "pv_forecast_raw_kwh": 20.0},
            "2026-09-07": {"pv_actual_kwh": 10.0, "pv_forecast_raw_kwh": 20.0},
        }
    }
    info = facts.site_scale_ratio_of_sums(ledger)
    # sums 81 / 132 = 0.6136, not mean of ratios ~0.69
    assert 0.60 < info["pv_scale"] < 0.63
    assert info["n"] == 7

def test_clip_streak_and_alert():
    days = {
        f"2026-09-{i:02d}": {"pv_actual_kwh": 5.0, "pv_forecast_raw_kwh": 12.0}
        for i in range(1, 10)
    }
    info = facts.site_scale_ratio_of_sums({"days": days})
    assert info["clipped"] is True
    assert info["pv_scale"] == 0.50
    assert info["clip_streak_days"] >= 3
    assert present.clip_alert_needed(
        {"clip_streak_days": info["clip_streak_days"], "pv_scale": 0.50}
    )

def test_dst_grid_25_oct_2026_is_98():
    ctx = {
        "battery": {"soc_pct": 40, "energy_kwh": 13, "capacity_kwh": 32, "soc_valid": True},
        "pv": {},
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    now = datetime(2026, 10, 25, 12, 0, tzinfo=TZ)
    slots = facts.build_slots(ctx, now)
    assert len(slots) == 98, len(slots)
    today_n = sum(1 for s in slots if s.day == "today")
    assert today_n == 50
    # Distinct UTC epochs even when local clock repeats 01:00
    utc = [s.start_utc for s in slots]
    assert len(set(utc)) == len(utc)

def test_dst_grid_29_mar_2026_is_94():
    ctx = {
        "battery": {"soc_pct": 40, "energy_kwh": 13, "capacity_kwh": 32, "soc_valid": True},
        "pv": {},
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    slots = facts.build_slots(ctx, datetime(2026, 3, 29, 12, 0, tzinfo=TZ))
    assert len(slots) == 94, len(slots)

def test_typical_day_is_96():
    ctx = {
        "battery": {"soc_pct": 40, "energy_kwh": 13, "capacity_kwh": 32, "soc_valid": True},
        "pv": {},
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    slots = facts.build_slots(ctx, datetime(2026, 9, 7, 12, 0, tzinfo=TZ))
    assert len(slots) == 96

def test_duplicate_today_remaining_does_not_double_count():
    """Live ctx can list offset 0 twice (remaining 5.3 + full-day 19.3)."""
    ctx = {
        "battery": {"soc_pct": 66, "energy_kwh": 21, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 12,
            "horizon": {
                "days": [
                    _day(0, 1.0, 0.4, 5.3),
                    _day(0, 1.0, 0.4, 19.3),
                    _day(1, 20.0, 12.0, 15.6),
                    _day(2, 24.0, 16.0, 16.0),
                ]
            },
        },
        "surplus": {"load_forecast": {"remaining_today_kwh": 5.3}},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    hz = facts.compute_owned_horizon(ctx, site_scale=1.0)
    assert hz["state"] == "ok"
    assert hz["days"] == 3
    assert hz["load_kwh"] == round(5.3 + 15.6 + 16.0, 2)
    assert hz["p10_kwh"] == round(0.4 + 12.0 + 16.0, 2)

def test_mean_sunny_p10_miss_is_not_weather_bridge():
    """Aug 18 evening: 7-day p10 slips under 95% while mean still covers.

    That is D26 reserve, not a D28 fill-to-100 / p10-morning walk.
    """
    ctx = {
        "battery": {"soc_pct": 27, "energy_kwh": 8.6, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 13.4,
            "horizon": {
                "days": [
                    _day(0, 0.6, 0.4, 2.2),
                    _day(1, 24.3, 8.4, 11.2),
                    _day(2, 27.3, 11.6, 11.2),
                    _day(3, 26.8, 6.9, 11.2),
                    _day(4, 27.1, 7.5, 11.0),
                    _day(5, 32.1, 15.1, 11.1),
                    _day(6, 33.0, 12.9, 8.6),
                ]
            },
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    hz = facts.compute_owned_horizon(ctx, site_scale=1.0)
    assert hz["p10_covers"] is False
    assert hz["mean_covers"] is True
    f = facts.build_facts(ctx, now=datetime(2026, 8, 18, 18, 8, tzinfo=TZ))
    # D28 stays on (no D17 into a p10 hole) but D30 need is expected tonight.
    assert f.surplus["weather_bridge_active"] is True
    used = f.extras.get("trajectory") or {}
    assert used.get("path_used") == "expected"


def test_mean_and_p10_miss_is_weather_bridge():
    ctx = {
        "battery": {"soc_pct": 54, "energy_kwh": 17.3, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 8.0,
            "horizon": {
                "days": [
                    _day(1, 12.0, 6.0, 16.0),
                    _day(2, 10.0, 5.0, 16.0),
                    _day(3, 11.0, 4.0, 16.0),
                ]
            },
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    hz = facts.compute_owned_horizon(ctx, site_scale=1.0)
    assert hz["p10_covers"] is False
    assert hz["mean_covers"] is False
    f = facts.build_facts(ctx, now=datetime(2026, 9, 8, 16, 5, tzinfo=TZ))
    assert f.surplus["weather_bridge_active"] is True
    used = f.extras.get("trajectory") or {}
    assert used.get("path_used") == "p10"


def test_owned_cover_clears_fake_d28_soup():
    """Packager leftover weather-bridge must not survive when owned p10 covers."""
    ctx = {
        "battery": {"soc_pct": 70, "energy_kwh": 22, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 20,
            "horizon": {
                "days": [
                    _day(1, 30.0, 20.0, 12.0),
                    _day(2, 28.0, 18.0, 12.0),
                ]
            },
        },
        "surplus": {
            "weather_bridge_active": True,
            "prefer_hold_for_horizon_deficit": True,
            "prefer_charge_horizon_hole": True,
            "horizon_reserve_active": True,
            "horizon_hole_charge": {"charge_kwh": 80.0},
            "recommended_mode_hint": "hold_for_horizon_reserve",
            "agile_buy": {},
        },
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, now=datetime(2026, 9, 7, 12, 0, tzinfo=TZ))
    assert f.data_quality["horizon"]["p10_covers"] is True
    assert f.surplus["weather_bridge_active"] is False
    assert f.surplus["prefer_hold_for_horizon_deficit"] is False
    assert f.surplus["prefer_charge_horizon_hole"] is False

def test_unknown_policy_strips_sell_not_d30():
    ctx = {
        "battery": {
            "soc_pct": 80,
            "energy_kwh": 25.6,
            "capacity_kwh": 32,
            "soc_valid": True,
            "spare_exportable_kwh": 8.0,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "surplus": {
            "prefer_export_surplus": True,
            "any_surplus_clears": True,
            "pv_balance": {"sellable_surplus_kwh": 8.0},
        },
        "rates": {
            "export_remaining_today": [
                {"start": "17:30", "gbp_per_kwh": 0.26},
                {"start": "18:00", "gbp_per_kwh": 0.24},
            ]
        },
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, now=datetime(2026, 9, 7, 16, 10, tzinfo=TZ))
    assert f.data_quality["horizon"]["state"] == "unknown"
    intent = policy.decide(f)
    assert intent.sell is None, intent.to_dict()
    assert "horizon_fail_closed_no_sell" in intent.reasons or intent.mode == "hold"

def test_unknown_keeps_live_sell():
    """C5 fail-closed must not cancel a helper that is already ON."""
    ctx = {
        "battery": {
            "soc_pct": 80,
            "energy_kwh": 25.6,
            "capacity_kwh": 32,
            "soc_valid": True,
            "spare_exportable_kwh": 8.0,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "surplus": {
            "prefer_export_surplus": True,
            "any_surplus_clears": True,
            "pv_balance": {"sellable_surplus_kwh": 8.0},
        },
        "rates": {
            "export_remaining_today": [
                {"start": "17:30", "gbp_per_kwh": 0.26},
                {"start": "18:00", "gbp_per_kwh": 0.24},
            ]
        },
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    live = {
        "sell": {
            "kind": "sell",
            "start": "17:30",
            "end": "00:30",
            "date": "2026-09-07",
            "helper_on": True,
            "keep_soc": 23,
        },
        "charge": None,
    }
    f = facts.build_facts(
        ctx, now=datetime(2026, 9, 7, 18, 10, tzinfo=TZ), live_windows=live
    )
    assert f.data_quality["horizon"]["state"] == "unknown"
    intent = policy.decide(f)
    assert intent.sell is not None, intent.to_dict()
    assert intent.sell.start == "17:30"
    assert intent.sell.end == "00:30"
    assert "horizon_fail_closed_no_sell" not in intent.reasons
    assert "live_sell_start_pinned" in intent.reasons or "live_sell_kept" in intent.reasons

def test_unknown_keeps_live_cover_charge():
    ctx = {
        "battery": {
            "soc_pct": 40,
            "energy_kwh": 12.8,
            "capacity_kwh": 32,
            "soc_valid": True,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    live = {
        "sell": None,
        "charge": {
            "kind": "cover",
            "start": "23:30",
            "end": "06:00",
            "date": "2026-09-07",
            "helper_on": True,
            "target": 90,
        },
    }
    f = facts.build_facts(
        ctx, now=datetime(2026, 9, 7, 23, 50, tzinfo=TZ), live_windows=live
    )
    assert f.data_quality["horizon"]["state"] == "unknown"
    intent = policy.decide(f)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "23:30"
    assert "horizon_fail_closed_no_d28_fill" not in intent.reasons

def test_fail_closed_promotes_pending_when_cover_stripped():
    """C5 drops a new cover; the tomorrow ≤0 fill must become the charge slot."""
    ctx = {
        "battery": {
            "soc_pct": 40,
            "energy_kwh": 12.8,
            "capacity_kwh": 32,
            "soc_valid": True,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, now=datetime(2026, 9, 7, 16, 10, tzinfo=TZ))
    assert f.data_quality["horizon"]["state"] == "unknown"
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "20:00", "21:00", "2026-09-07", kwh=3.0, soc_end=40, kind="cover"
        ),
        pending_charge=policy.Window(
            "09:00", "12:00", "2026-09-08", kwh=8.0, soc_end=100, kind="fill_bridge"
        ),
        keep_soc=20,
        plan={"mode": "charge", "charge": {"enabled": True}, "export": {"enabled": False}, "meta": {}},
        reasons=["today cover"],
    )
    out = policy.apply_owned_horizon_gates(intent, f)
    assert out.charge is not None
    assert out.charge.start == "09:00"
    assert out.charge.kind == "fill_bridge"
    assert out.pending_charge is None
    assert "horizon_fail_closed_no_d28_fill" in out.reasons
    assert out.mode == "charge"

def test_fail_closed_does_not_lift_pending_overlapping_live_sell():
    """C5 may strip a new cover; do not put an overlapping fill on charge."""
    ctx = {
        "battery": {
            "soc_pct": 40,
            "energy_kwh": 12.8,
            "capacity_kwh": 32,
            "soc_valid": True,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    live = {
        "sell": {
            "kind": "sell",
            "start": "17:30",
            "end": "00:30",
            "date": "2026-09-07",
            "helper_on": True,
            "keep_soc": 23,
        },
        "charge": None,
    }
    f = facts.build_facts(
        ctx, now=datetime(2026, 9, 7, 18, 10, tzinfo=TZ), live_windows=live
    )
    intent = policy.Intent(
        mode="export_and_charge",
        sell=policy.Window("17:30", "00:30", "2026-09-07", kwh=8.0, keep_soc=23, kind="sell"),
        charge=policy.Window(
            "20:00", "21:00", "2026-09-07", kwh=3.0, soc_end=40, kind="cover"
        ),
        pending_charge=policy.Window(
            "22:00", "23:30", "2026-09-07", kwh=8.0, soc_end=100, kind="fill_bridge"
        ),
        keep_soc=23,
        plan={"mode": "export_and_charge", "charge": {"enabled": True}, "export": {"enabled": True}, "meta": {}},
        reasons=["d18 + today fill"],
    )
    out = policy.apply_owned_horizon_gates(intent, f)
    assert out.sell is not None
    assert out.charge is None
    assert out.pending_charge is not None
    assert out.pending_charge.start == "22:00"
    assert "horizon_fail_closed_no_d28_fill" in out.reasons
    assert out.mode == "export"

def test_fail_closed_does_not_lift_pending_cover():
    """C5 must not put a second D28 cover back on after stripping the first."""
    ctx = {
        "battery": {
            "soc_pct": 40,
            "energy_kwh": 12.8,
            "capacity_kwh": 32,
            "soc_valid": True,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, now=datetime(2026, 9, 7, 16, 10, tzinfo=TZ))
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "20:00", "21:00", "2026-09-07", kwh=3.0, soc_end=40, kind="cover"
        ),
        pending_charge=policy.Window(
            "22:00", "23:00", "2026-09-07", kwh=3.0, soc_end=40, kind="cover"
        ),
        pending_later=policy.Window(
            "09:00", "12:00", "2026-09-08", kwh=8.0, soc_end=100, kind="fill_bridge"
        ),
        keep_soc=20,
        plan={"mode": "charge", "charge": {"enabled": True}, "export": {"enabled": False}, "meta": {}},
        reasons=["today cover"],
    )
    out = policy.apply_owned_horizon_gates(intent, f)
    assert out.charge is not None
    assert out.charge.start == "09:00"
    assert out.charge.kind == "fill_bridge"
    assert out.pending_charge is None
    assert out.pending_later is None
    assert "horizon_fail_closed_no_d28_fill" in out.reasons

def test_fail_closed_stamps_reason_when_only_pending_cover():
    """Writer drop of leftover pending cover keys off this reason."""
    ctx = {
        "battery": {
            "soc_pct": 40,
            "energy_kwh": 12.8,
            "capacity_kwh": 32,
            "soc_valid": True,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 10,
            "horizon": {"days": [{"offset_days": 1, "raw_kwh": 20, "estimate10_kwh": 12}]},
        },
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, now=datetime(2026, 9, 7, 16, 10, tzinfo=TZ))
    intent = policy.Intent(
        mode="hold",
        pending_charge=policy.Window(
            "20:00", "21:00", "2026-09-07", kwh=3.0, soc_end=40, kind="cover"
        ),
        keep_soc=20,
        plan={"mode": "hold", "charge": {"enabled": False}, "export": {"enabled": False}, "meta": {}},
        reasons=["hold"],
    )
    out = policy.apply_owned_horizon_gates(intent, f)
    assert out.charge is None
    assert out.pending_charge is None
    assert "horizon_fail_closed_no_d28_fill" in out.reasons

def test_present_skips_identical_fingerprint():
    class H:
        pass
    hass = H()
    plan = {"meta": {"intent_fingerprint": "abc"}, "mode": "hold"}
    wr = {"sell_state": "idle", "charge_state": "idle", "wrote_mailbox": False}
    key = present.present_key("v2", plan, wr)
    assert present.should_publish(hass, key) is True
    assert present.should_publish(hass, key) is False

def test_f24_empty_hist_caches_five_minutes():
    cache = {}
    key = ("hist", "sensor.load", 14)
    facts.cache_store_hist(cache, key, [], 100.0, allow_empty=True)
    assert facts.cache_lookup_hist(cache, key, 100.0 + 60.0, allow_empty=True) == []
    assert facts.cache_lookup_hist(cache, key, 100.0 + 5 * 60 + 1.0, allow_empty=True) is None
    cache2 = {}
    facts.cache_store_hist(cache2, key, [], 100.0, allow_empty=False)
    assert key not in cache2

def test_intent_sensor_mirrors_required_attrs():
    class H:
        def __init__(self):
            self.states = {}

        def set_state(self, eid, state=None, attributes=None, replace=False):
            self.states[eid] = {"state": state, "attributes": attributes or {}}

        def call_service(self, *a, **k):
            pass

    hass = H()
    plan = {
        "mode": "hold",
        "export": {"enabled": False},
        "charge": {"enabled": False},
        "meta": {"intent_fingerprint": "abc"},
    }
    wr = {
        "sell_state": "idle",
        "charge_state": "reserved",
        "timers": {"arm_charge": 100, "end_charge": None, "end_sell": None, "restamp": 200},
        "expected_payload": "v2#c1:10;c2:10;c3:10;c4:10;c5:10;c6:10",
        "state": {"charge_state": "reserved"},
    }
    assert present.publish_intent_sensor(
        hass, architecture="v1", plan=plan, ok=True, writer_result=wr, shadow=True
    )
    attrs = hass.states[present.INTENT_SENSOR]["attributes"]
    for k in present.INTENT_ATTRS:
        assert k in attrs, k
    assert attrs["architecture"] == "v1"
    assert attrs["shadow"] is True
    assert attrs["charge_state"] == "reserved"
    assert "c5:10" in attrs["expected_payload"]
    assert present.publish_intent_sensor(
        hass, architecture="v1", plan=plan, ok=True, writer_result=wr, shadow=True
    ) is False

def test_dst_rail_rejects_fold_window():
    ctx = {
        "battery": {"soc_pct": 40, "energy_kwh": 13, "capacity_kwh": 32, "soc_valid": True},
        "pv": {},
        "surplus": {},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, now=datetime(2026, 10, 25, 12, 0, tzinfo=TZ))
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("01:00", "02:30", "2026-10-25", kwh=4.0, soc_end=40, kind="hole"),
        keep_soc=20,
        reasons=["dst"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert any("DST" in n for n in r.notes)


def test_load_bias_uses_v2_slot_sum_only():
    ledger = {"days": {}}
    for i in range(10):
        day = f"2026-08-{i+1:02d}"
        ledger["days"][day] = {
            "load_actual_kwh": 8.0,
            "load_fc_0005_unbiased_kwh": 10.0,
            "load_fc_0005_kwh": 8.0,
        }
    assert facts.load_bias_14d(ledger) == 1.0
    for rec in ledger["days"].values():
        rec["load_fc_v2_unbiased_kwh"] = 10.0
    bias = facts.load_bias_14d(ledger)
    assert abs(bias - 0.8) < 1e-6
    short = {"days": {k: v for k, v in list(ledger["days"].items())[:6]}}
    assert facts.load_bias_14d(short) == 1.0


def test_midnight_records_v2_slot_sum_beside_the_old_key(tmp_path):
    path = tmp_path / "ledger.json"
    facts.record_v2_load_forecast(
        path,
        "2026-10-16",
        trigger="midnight_arm",
        load_fc_kwh=17.12,
        load_fc_remaining_kwh=None,
        load_profile_source="v2_weighted_mean",
        load_fc_v2_unbiased_kwh=12.4,
    )
    rec = json.loads(path.read_text(encoding="utf-8"))["days"]["2026-10-16"]
    assert rec["load_fc_0005_unbiased_kwh"] == 17.12
    assert rec["load_fc_v2_unbiased_kwh"] == 12.4
    facts.record_v2_load_forecast(
        path,
        "2026-10-16",
        trigger="primary_daily",
        load_fc_kwh=99,
        load_fc_remaining_kwh=4,
        load_profile_source="v2_weighted_mean",
        load_fc_v2_unbiased_kwh=99,
    )
    rec = json.loads(path.read_text(encoding="utf-8"))["days"]["2026-10-16"]
    assert rec["load_fc_0005_unbiased_kwh"] == 17.12
    assert rec["load_fc_v2_unbiased_kwh"] == 12.4

