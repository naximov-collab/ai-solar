"""D26 reserve-and-continue + hole-charge. No HA."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


surplus = _load("live_surplus", HERE / "live_surplus.py")
pe = _load("live_plain_english", HERE / "live_plain_english.py")


def slot(start: str, rate: float, end: str | None = None) -> dict:
    if end is None:
        h, m = [int(x) for x in start.split(":")]
        mins = h * 60 + m + 30
        end = f"{mins // 60:02d}:{mins % 60:02d}"
    return {"gbp_per_kwh": rate, "start": start, "end": end}


def peak_slots(rate: float = 0.224) -> list[dict]:
    return [
        slot("16:00", rate),
        slot("16:30", rate),
        slot("17:00", rate),
        slot("17:30", rate),
        slot("18:00", rate),
        slot("18:30", rate),
    ]


def tonight_horizon() -> dict:
    """Sunday 16 Aug 2026 card: ok=True, horizon_marginal, deficit 2.4, weak 1."""
    return {
        "horizon_ok": True,
        "horizon_reason": "horizon_marginal",
        "total_deficit_kwh": 2.4,
        "weak_days": 1,
        "days_available": 6,
        "days": [],
    }


def covering_horizon() -> dict:
    return {
        "horizon_ok": True,
        "horizon_reason": "horizon_covers_load",
        "total_deficit_kwh": 0.2,
        "weak_days": 0,
        "days_available": 6,
        "days": [],
    }


def cloudy_horizon() -> dict:
    return {
        "horizon_ok": False,
        "horizon_reason": "cloudy_or_deficit_ahead",
        "total_deficit_kwh": 8.0,
        "weak_days": 3,
        "days_available": 6,
        "days": [],
    }


def _balance(
    *,
    hz: dict,
    pv_tom: float = 20.0,
    spare: float = 8.0,
    energy_now_kwh: float = 16.0,
) -> dict:
    return surplus.compute_pv_balance(
        energy_now_kwh=energy_now_kwh,
        capacity_kwh=32.0,
        hard_min_soc_pct=10.0,
        overnight_use_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        pv_remaining_today_kwh=0.0,
        pv_tomorrow_kwh=pv_tom,
        load_forecast={
            "remaining_today_kwh": 0.0,
            "tomorrow_kwh": 12.0,
            "full_day_today_kwh": 12.0,
        },
        soc_spare_kwh=spare,
        pv_horizon=hz,
    )


def test_marginal_reserves_does_not_freeze():
    d26 = surplus.evaluate_horizon_deficit_hold(
        horizon_ok=True,
        horizon_reason="horizon_marginal",
        horizon_deficit_kwh=2.4,
        horizon_weak_days=1,
        horizon_days_available=6,
    )
    assert d26["prefer_hold_for_horizon_deficit"] is False
    assert d26["horizon_reserve_active"] is True
    assert d26["latched"] is False
    assert d26["reason"] == "horizon_reserve"


def test_covers_load_resumes():
    d26 = surplus.evaluate_horizon_deficit_hold(
        horizon_ok=True,
        horizon_reason="horizon_covers_load",
        horizon_deficit_kwh=0.2,
        horizon_weak_days=0,
        horizon_days_available=6,
    )
    assert d26["prefer_hold_for_horizon_deficit"] is False
    assert d26["horizon_reserve_active"] is False
    assert d26["reason"] == "horizon_covers_load_resume"


def test_tiny_deficit_does_not_reserve():
    d26 = surplus.evaluate_horizon_deficit_hold(
        horizon_ok=True,
        horizon_reason="horizon_covers_load",
        horizon_deficit_kwh=0.3,
        horizon_weak_days=1,
        horizon_days_available=6,
    )
    assert d26["horizon_reserve_active"] is False
    assert d26["prefer_hold_for_horizon_deficit"] is False


def test_marginal_reserves_even_if_tiny_deficit():
    d26 = surplus.evaluate_horizon_deficit_hold(
        horizon_ok=True,
        horizon_reason="horizon_marginal",
        horizon_deficit_kwh=0.3,
        horizon_weak_days=1,
        horizon_days_available=6,
    )
    assert d26["horizon_reserve_active"] is True
    assert d26["prefer_hold_for_horizon_deficit"] is False


def test_cloudy_reserves():
    d26 = surplus.evaluate_horizon_deficit_hold(
        horizon_ok=False,
        horizon_reason="cloudy_or_deficit_ahead",
        horizon_deficit_kwh=8.0,
        horizon_weak_days=3,
        horizon_days_available=6,
    )
    assert d26["horizon_reserve_active"] is True
    assert d26["prefer_hold_for_horizon_deficit"] is False


def test_surplus_mode_on_after_reserve_raised():
    # Mean-marginal 2.4 kWh hole is a D28 weather-bridge (not remainder-sell).
    pb_hold = _balance(hz=tonight_horizon(), pv_tom=20.0, spare=8.0)
    assert pb_hold["horizon_reserve_active"] is True
    assert pb_hold["weather_bridge_active"] is True
    assert pb_hold["prefer_hold_for_horizon_deficit"] is False
    assert pb_hold["surplus_mode"] is False
    # D30 clamps helper 10 → 20. overnight_floor = 20+20 = 12.8 kWh;
    # need is then capped at energy − 20% = 9.6 kWh.
    overnight_floor = 32.0 * (20.0 + 20.0) / 100.0
    hard_min_kwh = 32.0 * 0.20
    assert pb_hold["battery_need_kwh"] + 1e-9 >= min(
        2.4 + overnight_floor, 16.0 - hard_min_kwh
    ) - 1e-6
    assert float(pb_hold["sellable_surplus_kwh"]) + 1e-9 < 0.5

    pb_ok = _balance(hz=covering_horizon(), pv_tom=20.0, spare=8.0)
    assert pb_ok["horizon_reserve_active"] is False
    assert pb_ok["weather_bridge_active"] is False
    assert pb_ok["surplus_mode"] is True
    assert pb_ok["battery_need_kwh"] < pb_hold["battery_need_kwh"]
    assert pb_ok["sellable_surplus_kwh"] > pb_hold["sellable_surplus_kwh"]


def test_d18_still_runs_on_marginal():
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=10.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "max_charge_power_kw": 3.6,
            "negative_refill_potential_kwh": 10.0,
            "charge_eff": 0.95,
        },
        horizon_ok=True,
        prefer_hold_for_horizon_deficit=True,
        export_remaining=peak_slots(),
        p_export_kw=3.6,
    )
    assert arb["prefer_negative_arbitrage"] is True
    assert "horizon_deficit_hold" not in (arb.get("blockers") or [])


def test_d18_resumes_when_window_passes():
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=10.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "max_charge_power_kw": 3.6,
            "negative_refill_potential_kwh": 10.0,
            "charge_eff": 0.95,
        },
        horizon_ok=True,
        prefer_hold_for_horizon_deficit=False,
        export_remaining=peak_slots(),
        p_export_kw=3.6,
    )
    assert arb["prefer_negative_arbitrage"] is True


def test_compose_allows_d25_on_reserve():
    pb = _balance(hz=tonight_horizon(), pv_tom=20.0, spare=15.0, energy_now_kwh=24.0)
    today = peak_slots(0.20)
    tom = peak_slots(0.28)
    out = {
        "pv_balance": pb,
        "prefer_negative_arbitrage": False,
        "arbitrage_mode": False,
        "any_surplus_clears": True,
        "prefer_export_surplus": True,
        "any_reserve_clears": True,
        "tranches": {"min_export_rate_surplus": 0.08},
    }
    surplus.apply_d19_d25_to_surplus(
        out,
        export_past=today,
        export_today_all=today,
        export_tomorrow=tom,
        export_remaining=peak_slots(0.224),
        p_export_kw=3.6,
        min_sell_b_gbp=0.08,
    )
    assert out["horizon_reserve_active"] is True
    assert out["weather_bridge_active"] is True
    assert out["prefer_hold_for_horizon_deficit"] is True
    assert out["prefer_split_sell"] is False
    assert out["recommended_mode_hint"] == "hold_for_horizon_reserve"
    assert out["split_sell"].get("weather_bridge_clip_only") or out["split_sell"].get(
        "reason"
    ) == "weather_bridge_no_clip"


def test_compose_resumes_d25_when_covering():
    pb = _balance(hz=covering_horizon(), pv_tom=20.0, spare=15.0, energy_now_kwh=24.0)
    today = peak_slots(0.20)
    tom = peak_slots(0.28)
    out = {
        "pv_balance": pb,
        "prefer_negative_arbitrage": False,
        "arbitrage_mode": False,
        "any_surplus_clears": True,
        "prefer_export_surplus": True,
        "any_reserve_clears": True,
        "tranches": {"min_export_rate_surplus": 0.08},
    }
    surplus.apply_d19_d25_to_surplus(
        out,
        export_past=today,
        export_today_all=today,
        export_tomorrow=tom,
        export_remaining=peak_slots(0.224),
        p_export_kw=3.6,
        min_sell_b_gbp=0.08,
    )
    assert out["prefer_hold_for_horizon_deficit"] is False
    assert out["horizon_reserve_active"] is False
    # Covering horizon + tomorrow 4–7pm 28p vs tonight 20p → D19 hold
    # (expected £/kWh margin ≥ 1.5p). D25 split is off while D19 wins.
    assert out["prefer_split_sell"] is False
    assert out["prefer_hold_for_better_export"] is True
    assert out["recommended_mode_hint"] == "hold_for_tomorrow_export"


def test_hole_charge_when_negative_and_d18_off():
    hole = surplus.evaluate_horizon_hole_charge(
        reserve_active=True,
        horizon_deficit_kwh=2.4,
        prefer_negative_arbitrage=False,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "negative_refill_potential_kwh": 10.0,
        },
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        headroom_kwh=16.0,
    )
    assert hole["prefer_charge_horizon_hole"] is True
    assert abs(hole["charge_kwh"] - 2.4) < 1e-6
    assert hole["intent"] == "house_need"
    assert hole["day"] == "tomorrow"


def test_hole_charge_skipped_when_d18():
    hole = surplus.evaluate_horizon_hole_charge(
        reserve_active=True,
        horizon_deficit_kwh=2.4,
        prefer_negative_arbitrage=True,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "negative_refill_potential_kwh": 10.0,
        },
        headroom_kwh=16.0,
    )
    assert hole["prefer_charge_horizon_hole"] is False
    assert "d18_refill_covers" in hole["blockers"]


def test_why_matches_spec():
    why = surplus.format_horizon_deficit_why(
        {
            "horizon_ok": True,
            "horizon_reason": "horizon_marginal",
            "horizon_deficit_kwh": 2.4,
            "horizon_weak_days": 1,
            "horizon_days_available": 6,
        }
    )
    assert why == (
        "Kept ~2.4 kWh for the forward weather hole over 6 day(s), "
        "1 weak day (horizon marginal). Energy above that reserve follows the usual rules."
    )


def test_s7_d26_hold_only_when_nothing_sellable():
    plan = {"mode": "hold", "why": "", "export": {}, "charge": {}, "meta": {}}
    ctx = {
        "battery": {"spare_exportable_kwh": 0.2},
        "surplus": {
            "horizon_reserve_active": True,
            "prefer_hold_for_horizon_deficit": True,
            "prefer_hold_for_better_export": True,
            "pv_balance": {
                "sellable_surplus_kwh": 0.2,
                "horizon_ok": True,
                "horizon_reason": "horizon_marginal",
                "horizon_deficit_kwh": 2.4,
                "horizon_weak_days": 1,
                "horizon_days_available": 6,
            },
            "forward_export": {
                "export_max_tomorrow_gbp": 0.28,
                "export_avg_past_gbp": 0.20,
            },
        },
        "derived": {},
        "rates": {},
    }
    why = pe._hold_reason_code(plan, ctx)
    assert "forward weather hole" in why
    assert "2.4" in why
    assert "nothing useful is left to sell" in why
    assert "tomorrow 4–7pm" not in why


def test_s7_d19_wins_when_reserve_leaves_sellable():
    plan = {"mode": "hold", "why": "", "export": {}, "charge": {}, "meta": {}}
    ctx = {
        "battery": {"spare_exportable_kwh": 3.2},
        "surplus": {
            "horizon_reserve_active": True,
            "prefer_hold_for_horizon_deficit": False,
            "prefer_hold_for_better_export": True,
            "pv_balance": {
                "sellable_surplus_kwh": 3.2,
                "horizon_ok": True,
                "horizon_reason": "horizon_marginal",
                "horizon_deficit_kwh": 2.4,
                "horizon_weak_days": 1,
                "horizon_days_available": 6,
            },
            "forward_export": {
                "tomorrow_eff_gbp": 0.28,
                "tonight_eff_gbp": 0.20,
                "export_max_tomorrow_gbp": 0.28,
                "export_avg_past_gbp": 0.20,
            },
        },
        "derived": {},
        "rates": {},
    }
    why = pe._hold_reason_code(plan, ctx)
    assert "tomorrow 4–7pm" in why
    assert "1.5p" in why
    assert "Keep spare until that window passes" not in why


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
