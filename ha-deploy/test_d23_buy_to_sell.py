"""Local D23 buy-to-sell unit checks (no HA)."""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# Import as loose modules (not package)
import importlib.util


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


surplus = _load("live_surplus", HERE / "live_surplus.py")
validator = _load("live_validator", HERE / "live_validator.py")


def slots(*rates):
    out = []
    for i, r in enumerate(rates):
        h = i // 2
        m = 0 if i % 2 == 0 else 30
        eh, em = (h, 30) if m == 0 else (h + 1, 0)
        out.append(
            {
                "gbp_per_kwh": r,
                "start": f"{h:02d}:{m:02d}",
                "end": f"{eh:02d}:{em:02d}",
            }
        )
    return out


def test_evaluate_gap():
    ok = surplus.evaluate_buy_to_sell(
        export_remaining=slots(0.20),
        export_tomorrow=slots(0.25),
        import_now_gbp=0.324,
        import_tomorrow=slots(0.05, 0.08),
        min_gap_gbp=0.15,
    )
    assert ok["eligible"] is True, ok
    # Round trip: export × η_c × η_d − import (0.25 × 0.828 − 0.05 = 0.157).
    assert abs(ok["gap_gbp"] - (0.25 * surplus.ETA_ROUND_TRIP - 0.05)) < 1e-4, ok

    # 18.3p raw gap no longer clears 15p once the round-trip loss is paid.
    rt = surplus.evaluate_buy_to_sell(
        export_remaining=slots(0.20),
        export_tomorrow=slots(0.233),
        import_now_gbp=0.324,
        import_tomorrow=slots(0.05, 0.08),
        min_gap_gbp=0.15,
    )
    assert rt["eligible"] is False, rt

    thin = surplus.evaluate_buy_to_sell(
        export_remaining=slots(0.157),
        export_tomorrow=slots(0.157),
        import_now_gbp=0.12,
        import_tomorrow=slots(0.12),
        min_gap_gbp=0.15,
    )
    assert thin["eligible"] is False, thin
    assert thin["gap_gbp"] is not None and thin["gap_gbp"] < 0.15


def test_charge_intent():
    d18 = validator.charge_intent(
        {"meta": {"tranche": "arbitrage_D18"}},
        {"surplus": {}},
    )
    assert d18 == "d18_refill"

    house = validator.charge_intent(
        {"meta": {}},
        {"surplus": {"pv_balance": {"horizon_deficit_kwh": 4.0, "horizon_ok": False}}},
    )
    assert house == "house_need"

    bts = validator.charge_intent(
        {"meta": {}},
        {
            "surplus": {
                "pv_balance": {
                    "horizon_deficit_kwh": 0,
                    "horizon_ok": True,
                    "load_remaining_today_kwh": 0,
                    "pv_remaining_today_kwh": 0,
                }
            },
            "battery": {"energy_kwh": 10},
        },
    )
    assert bts == "buy_to_sell"

    p10 = validator.charge_intent(
        {"meta": {}},
        {
            "surplus": {
                "weather_bridge_active": True,
                "pv_balance": {
                    "horizon_deficit_kwh": 0.0,
                    "horizon_ok": True,
                    "p10_horizon_ok": False,
                    "load_remaining_today_kwh": 0,
                    "pv_remaining_today_kwh": 0,
                },
            },
            "battery": {"energy_kwh": 10},
        },
    )
    assert p10 == "house_need"


def test_v15_buy_to_sell_strips_thin():
    plan = {
        "mode": "charge",
        "charge": {"enabled": True, "start": "02:00", "end": "03:00", "kwh": 5, "day": "tomorrow"},
        "export": {"enabled": False},
        "actions": [{"type": "charge"}],
        "meta": {},
    }
    ctx = {
        "surplus": {
            "buy_to_sell": {
                "eligible": False,
                "min_gap_gbp": 0.15,
                "best_export_gbp": 0.157,
                "gap_gbp": 0.037,
            },
            "pv_balance": {"horizon_ok": True, "horizon_deficit_kwh": 0},
        },
        "rates": {
            "tomorrow_import": [
                {"gbp_per_kwh": 0.12, "start": "02:00", "end": "02:30"},
                {"gbp_per_kwh": 0.12, "start": "02:30", "end": "03:00"},
            ]
        },
        "constraints": {"min_charge_spread_gbp": 0.15, "assumed_peak_import_gbp": 0.40},
        "battery": {"energy_kwh": 10},
    }
    out, errors, rules = validator.v15_charge_eligibility(plan, ctx)
    assert out["charge"]["enabled"] is False, (out, errors, rules)
    assert any("buy_to_sell" in e for e in errors), errors


def test_v15_house_need_allows_25p():
    plan = {
        "mode": "charge",
        "charge": {"enabled": True, "start": "02:00", "end": "03:00", "kwh": 5, "day": "tomorrow"},
        "export": {"enabled": False},
        "actions": [{"type": "charge"}],
        "meta": {},
    }
    ctx = {
        "surplus": {
            "buy_to_sell": {"eligible": False, "min_gap_gbp": 0.15, "best_export_gbp": 0.16},
            "pv_balance": {"horizon_ok": False, "horizon_deficit_kwh": 6.0},
        },
        "rates": {
            "tomorrow_import": [
                {"gbp_per_kwh": 0.25, "start": "02:00", "end": "02:30"},
                {"gbp_per_kwh": 0.25, "start": "02:30", "end": "03:00"},
            ]
        },
        "constraints": {"min_charge_spread_gbp": 0.15, "assumed_peak_import_gbp": 0.40},
        "battery": {"energy_kwh": 8},
    }
    out, errors, rules = validator.v15_charge_eligibility(plan, ctx)
    assert out["charge"]["enabled"] is True, (out, errors, rules)
    assert "V15:PASS" in rules


def test_v15_d18_allows_zero_import():
    plan = {
        "mode": "export_and_charge",
        "charge": {"enabled": True, "start": "02:00", "end": "03:00", "kwh": 5, "day": "tomorrow"},
        "export": {"enabled": True},
        "actions": [{"type": "charge"}],
        "meta": {"tranche": "arbitrage_D18", "arbitrage_mode": True},
    }
    ctx = {
        "surplus": {
            "prefer_negative_arbitrage": True,
            "arbitrage_mode": True,
            "buy_to_sell": {"eligible": False, "min_gap_gbp": 0.15, "best_export_gbp": 0.05},
            "pv_balance": {"horizon_ok": True, "horizon_deficit_kwh": 0},
        },
        "rates": {
            "tomorrow_import": [
                {"gbp_per_kwh": -0.02, "start": "02:00", "end": "02:30"},
                {"gbp_per_kwh": 0.0, "start": "02:30", "end": "03:00"},
            ]
        },
        "constraints": {"min_charge_spread_gbp": 0.15, "assumed_peak_import_gbp": 0.40},
    }
    out, errors, rules = validator.v15_charge_eligibility(plan, ctx)
    assert out["charge"]["enabled"] is True, (out, errors, rules)
    assert "V15:PASS" in rules


if __name__ == "__main__":
    test_evaluate_gap()
    test_charge_intent()
    test_v15_buy_to_sell_strips_thin()
    test_v15_house_need_allows_25p()
    test_v15_d18_allows_zero_import()
    print("D23 tests OK")
