"""Rev 44 rails: V4 D18 keep, V3 tomorrow charge, chronological actuator. No HA."""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


val = _load("live_validator", HERE / "live_validator.py")
act = _load("live_actuator", HERE / "live_actuator.py")
pe = _load("live_plain_english", HERE / "live_plain_english.py")


def test_v4_d18_allows_keep_13pct():
    plan = {
        "mode": "export_and_charge",
        "export": {"enabled": True, "start": "16:30", "end": "19:00", "kwh": 11.8},
        "charge": {"enabled": True, "start": "02:00", "end": "05:00", "kwh": 10.0, "day": "tomorrow"},
        "meta": {"tranche": "arbitrage_D18", "arbitrage_mode": True},
    }
    ctx = {
        "battery": {
            "capacity_kwh": 32.0,
            "energy_kwh": 16.0,
            "soc_pct": 50.0,
            "spare_exportable_kwh": 12.0,
            "hard_min_soc_pct": 10.0,
            "overnight_use_soc_pct": 20.0,
            "post_export_buffer_soc_pct": 3.0,
            "arbitrage_mode": True,
            "arbitrage_keep_kwh": 32.0 * 0.13,
            "effective_target_kwh": 32.0 * 0.33,
        },
        "surplus": {"prefer_negative_arbitrage": True, "arbitrage_mode": True},
        "constraints": {},
    }
    out, errors, rules = val.v4_end_soc(plan, ctx)
    assert "V4:FORCE_HOLD" not in rules, (rules, errors)
    assert (out.get("meta") or {}).get("v4", {}).get("d18_keep") is True
    assert out["export"]["enabled"] is True
    # D18 keep 13% is still tagged, but D30 never ends a sale below 20%
    # (16 − 6.4 = 9.6 kWh).
    assert float(out["export"]["kwh"]) + 1e-9 >= 9.6
    assert float(out["export"]["kwh"]) + 1e-6 < 11.8


def test_v4_non_d18_still_uses_overnight_floor():
    plan = {
        "mode": "export",
        "export": {"enabled": True, "start": "16:30", "end": "19:00", "kwh": 11.8},
        "charge": {"enabled": False},
        "meta": {},
    }
    ctx = {
        "battery": {
            "capacity_kwh": 32.0,
            "energy_kwh": 16.0,
            "soc_pct": 50.0,
            "spare_exportable_kwh": 12.0,
            "hard_min_soc_pct": 10.0,
            "overnight_use_soc_pct": 20.0,
            "post_export_buffer_soc_pct": 3.0,
            "effective_target_kwh": 32.0 * 0.33,
        },
        "surplus": {},
        "constraints": {},
    }
    out, errors, rules = val.v4_end_soc(plan, ctx)
    assert "V4:FORCE_HOLD" in rules or "V4:CLAMP" in rules, (rules, errors)
    if out["export"].get("enabled"):
        assert float(out["export"]["kwh"]) + 1e-6 < 11.8


def test_v3_tomorrow_charge_not_clamped_to_past():
    plan = {
        "mode": "export_and_charge",
        "export": {"enabled": False},
        "charge": {
            "enabled": True,
            "start": "02:00",
            "end": "05:00",
            "kwh": 4.0,
            "day": "tomorrow",
        },
        "meta": {},
    }
    out, errors, rules = val.v3_window_shape(plan, {})
    assert "V3:PASS_CHARGE_TOMORROW" in rules, rules
    assert out["charge"]["enabled"] is True
    assert out["charge"]["start"] == "02:00"
    assert "entirely in the past" not in " ".join(errors)


def test_actuator_overlay_export_and_tomorrow_charge():
    """Rev 46: do not rewrite times. Drive existing sell/charge helpers."""
    plan = {
        "mode": "export_and_charge",
        "export": {"enabled": True, "start": "16:30", "end": "19:00", "kwh": 8.0, "power_kw": 3.6},
        "charge": {"enabled": True, "start": "02:00", "end": "05:00", "kwh": 6.0, "day": "tomorrow"},
        "meta": {"arbitrage_mode": True},
    }
    ctx = {
        "battery": {
            "arbitrage_mode": True,
            "arbitrage_keep_soc_pct": 13,
            "post_export_target_soc_pct": 33,
            "hard_min_soc_pct": 10,
        },
        "power": {"p_export_kw": 3.6},
        "constraints": {"charge_soc_ceiling": 90},
    }
    prop = act.build_overlay_program(
        plan, ctx, now=datetime(2026, 9, 7, 16, 40, tzinfo=ZoneInfo("Europe/London"))
    )
    assert prop["kind"] == "overlay"
    assert prop["ok"] is True
    assert "sellTime1" not in prop["settings"]
    assert "peakAndVallery" not in prop["settings"]
    assert prop["export"]["arm"] is True
    assert prop["export"]["start"] == "16:30"
    assert prop["export"]["end"] == "19:00"
    assert prop["export"]["min_soc"] == 20  # D30 drain floor, never 15
    assert prop["charge"]["arm"] is False
    assert prop["charge"]["pending"] is True
    assert prop["payload_len"] <= act.SETTINGS_MAX
    assert act.payload_is_safe(prop["payload"])


def test_actuator_hold_does_not_kill_timers():
    plan = {"mode": "hold", "export": {"enabled": False}, "charge": {"enabled": False}, "meta": {}}
    live = {
        "ok": True,
        "times": list(act.FIXED_SLOT_TIMES),
        "swm": "2",
        "pav": "1",
        "em": "1",
    }
    prop = act.build_overlay_program(plan, {}, live=live)
    assert prop["ok"] is True
    assert prop["export"]["arm"] is False
    assert prop["charge"]["arm"] is False
    assert "pav" not in (prop.get("payload") or "")
    assert "peakAndVallery" not in prop["settings"]
    assert prop["settings"] == {}
    assert prop["payload"] == ""


def test_actuator_today_charge_arms_helper_not_times():
    from datetime import datetime

    plan = {
        "mode": "charge",
        "export": {"enabled": False},
        "charge": {"enabled": True, "start": "02:00", "end": "05:00", "kwh": 4.0, "day": "today"},
        "meta": {},
    }
    ctx = {
        "battery": {"post_export_target_soc_pct": 33, "hard_min_soc_pct": 10},
        "constraints": {"charge_soc_ceiling": 90},
    }
    prop = act.build_overlay_program(plan, ctx, now=datetime(2026, 8, 17, 0, 10))
    # Rev 59: reserved-today stays OFF until 2 min before start (00:10 vs 02:00).
    assert prop["charge"]["arm"] is False
    assert prop["charge"]["reserved_today"] is True
    assert prop["charge"]["pending"] is True
    assert prop["charge"]["target"] == 90
    assert "c5:10" in prop["charge"]["payload_when_on"]
    assert "s1:" not in prop["charge"]["payload_when_on"]


def test_actuator_fail_closed_over_helper_max():
    stuffed = {k: "x" * 20 for k in act.ALLOWED_DIRECT}
    payload = act.format_v2_system(stuffed)
    assert payload == ""


def test_actuator_never_reads_grok_maps():
    plan = {
        "mode": "hold",
        "meta": {
            "phase2_settings_proposal": {
                "settings": {"sysWorkMode": "0", "peakAndVallery": "1"},
                "payload": "v2#swm:0;pav:1",
            }
        },
    }
    assert act.build_proposal_from_grok_meta(plan) is None


def test_s7_path_is_policy():
    text = pe.plain_summary(
        {
            "mode": "hold",
            "why": "Hold: nothing to sell tonight.",
            "export": {},
            "charge": {},
            "meta": {"path": "policy", "source": "deterministic_policy"},
        },
        {
            "battery": {"soc_pct": 33, "energy_kwh": 10.6, "capacity_kwh": 32, "spare_exportable_kwh": 1.0},
            "pv": {},
            "surplus": {"pv_balance": {}, "load_forecast": {}},
            "forecast_accuracy": {},
            "history_signals": {},
            "rates": {},
            "constraints": {"control_phase": "plan_only", "inverter_control_enabled": False},
        },
    )
    # Option B omits routine Path: Policy from the house card
    assert "Path: Policy" not in text
    assert "Path: Grok" not in text
    assert "Keep for the house" in text


def test_s7_d19_policy_stub_becomes_expected_gbp():
    """Already-hold D19 must not keep the generic 'Policy hold — better tomorrow' stub."""
    plan = {
        "mode": "hold",
        "why": "Policy hold — better tomorrow export — policy",
        "export": {},
        "charge": {},
        "meta": {
            "path": "policy",
            "source": "deterministic_forward_export",
            "forward_export_d19": True,
        },
    }
    ctx = {
        "battery": {
            "soc_pct": 33,
            "energy_kwh": 10.6,
            "capacity_kwh": 32,
            "spare_exportable_kwh": 2.2,
        },
        "pv": {},
        "surplus": {
            "prefer_hold_for_better_export": True,
            "horizon_reserve_active": True,
            "pv_balance": {
                "sellable_surplus_kwh": 2.24,
                "horizon_deficit_kwh": 2.37,
                "horizon_reserve_active": True,
            },
            "load_forecast": {},
            "forward_export": {
                "tomorrow_eff_gbp": 0.260,
                "tonight_eff_gbp": 0.170,
                "margin_gbp": 0.090,
                "baseline_source": "expected_gbp",
            },
        },
        "forecast_accuracy": {},
        "history_signals": {},
        "rates": {},
        "constraints": {"control_phase": "plan_only", "inverter_control_enabled": False},
    }
    why = pe.reconcile_why(plan, ctx)
    assert "Policy hold" not in why
    assert "26.0p" in why
    assert "17.0p" in why
    text = pe.plain_summary(plan, ctx)
    assert "Path: Policy" not in text
    assert "Holding for tomorrow's better evening export" in text
    assert "Policy hold — better tomorrow export" not in text
    # reconciler still keeps the £/p detail on plan['why']
    assert "26.0p" in why


if __name__ == "__main__":
    tests = [v for k, v in globals().items() if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"OK  {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    if failed:
        raise SystemExit(failed)
    print(f"{len(tests)} passed")
