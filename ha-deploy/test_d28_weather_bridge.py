"""D28 weather peri-bridge — p10 cover including today. No HA."""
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
pack = _load("live_packager", HERE / "live_packager.py")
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


def _sunny_p10_ok() -> dict:
    return pack.build_pv_horizon(
        day_forecasts=[
            {
                "offset_days": 0,
                "label": "today remaining",
                "raw_kwh": 12.0,
                "estimate10_kwh": 10.0,
                "load_kwh": 6.0,
            },
            {
                "offset_days": 1,
                "label": "tomorrow",
                "raw_kwh": 28.0,
                "estimate10_kwh": 22.0,
                "load_kwh": 12.0,
            },
            {
                "offset_days": 2,
                "label": "Fri",
                "raw_kwh": 26.0,
                "estimate10_kwh": 20.0,
                "load_kwh": 12.0,
            },
        ],
        daily_load_kwh=12.0,
        dampen_scale=1.0,
    )


def _cloudy_p10_hole() -> dict:
    """Mean can look ok; p10 including today is a hole (18 Aug shape)."""
    return pack.build_pv_horizon(
        day_forecasts=[
            {
                "offset_days": 0,
                "label": "today remaining",
                "raw_kwh": 12.0,
                "estimate10_kwh": 5.6,
                "load_kwh": 8.0,
            },
            {
                "offset_days": 1,
                "label": "tomorrow",
                "raw_kwh": 14.0,
                "estimate10_kwh": 6.0,
                "load_kwh": 12.0,
            },
            {
                "offset_days": 2,
                "label": "Fri",
                "raw_kwh": 8.0,
                "estimate10_kwh": 3.3,
                "load_kwh": 12.0,
            },
            {
                "offset_days": 3,
                "label": "Sat",
                "raw_kwh": 9.0,
                "estimate10_kwh": 3.5,
                "load_kwh": 12.0,
            },
        ],
        daily_load_kwh=12.0,
        dampen_scale=0.55,
    )


def _mean_covers_p10_fails() -> dict:
    return {
        "horizon_ok": True,
        "horizon_reason": "horizon_covers_load",
        "total_deficit_kwh": 0.0,
        "weak_days": 0,
        "days_available": 4,
        "p10_horizon_ok": False,
        "p10_horizon_reason": "cloudy_or_deficit_ahead",
        "p10_deficit_kwh": 8.5,
        "p10_weak_days": 3,
        "p10_after_refill_ok": False,
        "includes_today_remaining": True,
        "days": [
            {
                "offset_days": 0,
                "dampened_kwh": 6.0,
                "p10_kwh": 3.0,
                "load_kwh": 8.0,
            },
            {
                "offset_days": 1,
                "dampened_kwh": 14.0,
                "p10_kwh": 6.0,
                "load_kwh": 12.0,
            },
        ],
    }


def _balance(hz: dict, *, spare: float = 8.0, energy: float = 8.0, pv_tom: float = 8.0,
             load_tom: float = 12.0, load_rem: float = 8.0, pv_rem: float = 6.0) -> dict:
    return surplus.compute_pv_balance(
        energy_now_kwh=energy,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        overnight_use_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        pv_remaining_today_kwh=pv_rem,
        pv_tomorrow_kwh=pv_tom,
        load_forecast={
            "remaining_today_kwh": load_rem,
            "tomorrow_kwh": load_tom,
            "full_day_today_kwh": 12.0,
        },
        soc_spare_kwh=spare,
        pv_horizon=hz,
    )


def test_horizon_includes_today_and_p10():
    hz = _cloudy_p10_hole()
    assert hz["includes_today_remaining"] is True
    assert hz["p10_horizon_ok"] is False
    assert hz["p10_deficit_kwh"] > 0.5
    offs = [int(d["offset_days"]) for d in hz["days"]]
    assert 0 in offs
    today = next(d for d in hz["days"] if d["offset_days"] == 0)
    # p10 = site_scale × estimate10, not fail-open
    assert abs(today["p10_kwh"] - 5.6 * 0.55) < 1e-6


def test_missing_estimate10_uses_damp_not_fail_open():
    hz = pack.build_pv_horizon(
        day_forecasts=[
            {"offset_days": 1, "raw_kwh": 4.0, "load_kwh": 12.0},
            {"offset_days": 2, "raw_kwh": 4.0, "load_kwh": 12.0},
        ],
        daily_load_kwh=12.0,
        dampen_scale=1.0,
    )
    assert hz["p10_horizon_ok"] is False
    for d in hz["days"]:
        assert d["p10_kwh"] == d["dampened_kwh"]


def test_p10_hole_mean_cover_activates_bridge():
    pb = _balance(_mean_covers_p10_fails(), energy=8.0, spare=0.0)
    assert pb["weather_bridge_active"] is True
    assert pb["p10_horizon_ok"] is False
    assert pb["surplus_mode"] is False
    assert float(pb["sellable_surplus_kwh"]) < 0.5


def test_sunny_p10_cover_still_sells_surplus():
    hz = _sunny_p10_ok()
    pb = _balance(
        hz,
        energy=28.0,
        spare=16.0,
        pv_tom=28.0,
        load_tom=12.0,
        load_rem=2.0,
        pv_rem=10.0,
    )
    assert pb["weather_bridge_active"] is False
    assert pb["p10_horizon_ok"] is True
    assert pb["surplus_mode"] is True
    assert float(pb["sellable_surplus_kwh"]) >= 0.5


def test_bridge_sells_only_expected_clip():
    hz = dict(_mean_covers_p10_fails())
    # Nearly full pack + fat tomorrow → clip
    pb = _balance(
        hz,
        energy=31.0,
        spare=18.0,
        pv_tom=28.0,
        load_tom=8.0,
        load_rem=1.0,
        pv_rem=2.0,
    )
    assert pb["weather_bridge_active"] is True
    clip = float(pb.get("spill_clip_kwh") or 0.0)
    assert clip >= 0.5
    floor = float(pb["overnight_floor_kwh"])
    assert abs(
        float(pb["sellable_surplus_kwh"]) - min(clip, 31.0 - floor)
    ) < 0.02
    assert pb["surplus_mode"] is True


def test_today_remaining_not_double_counted_in_need():
    hz = {
        "horizon_ok": True,
        "horizon_reason": "horizon_covers_load",
        "total_deficit_kwh": 0.0,
        "weak_days": 0,
        "days_available": 2,
        "p10_horizon_ok": True,
        "p10_horizon_reason": "horizon_covers_load",
        "p10_deficit_kwh": 0.0,
        "days": [
            {"offset_days": 0, "dampened_kwh": 6.0, "load_kwh": 8.0, "p10_kwh": 5.0},
            {"offset_days": 1, "dampened_kwh": 20.0, "load_kwh": 12.0, "p10_kwh": 16.0},
        ],
    }
    pb = _balance(hz, energy=20.0, spare=8.0, pv_rem=6.0, load_rem=8.0, pv_tom=20.0)
    # Forward sums skip offset 0; need uses rem + tomorrow only once.
    assert abs(pb["pv_forward_kwh"] - 20.0) < 1e-6
    assert abs(pb["load_forward_kwh"] - 12.0) < 1e-6


def test_d18_blocked_when_post_refill_p10_fails():
    """Weak ≤0 refill cannot restore sold kWh — weather-bridge still blocks."""
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "max_charge_power_kw": 3.6,
            "negative_refill_potential_kwh": 0.2,
            "charge_eff": 0.95,
        },
        horizon_ok=True,
        weather_bridge_active=True,
        p10_after_refill_ok=False,
        export_remaining=peak_slots(),
        p_export_kw=3.6,
    )
    assert arb["prefer_negative_arbitrage"] is False
    assert "p10_after_refill_not_covered" in (arb.get("blockers") or [])


def test_d18_sells_on_weather_bridge_when_negative_refill_restores():
    """≤0 hours can replace sold kWh — D18 fires even if later days fail p10."""
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "max_charge_power_kw": 7.7,
            "negative_refill_potential_kwh": 18.0,
            "charge_eff": 0.95,
        },
        horizon_ok=False,
        weather_bridge_active=True,
        p10_after_refill_ok=False,
        export_remaining=peak_slots(),
        p_export_kw=3.6,
        drain_until_refill_kwh=5.0,
    )
    assert arb["prefer_negative_arbitrage"] is True
    assert arb["sellable_arbitrage_kwh"] >= 0.5
    assert "p10_after_refill_not_covered" not in (arb.get("blockers") or [])


def test_d18_allowed_when_post_refill_p10_covers():
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "max_charge_power_kw": 3.6,
            "negative_refill_potential_kwh": 10.0,
            "charge_eff": 0.95,
        },
        horizon_ok=True,
        weather_bridge_active=True,
        p10_after_refill_ok=True,
        export_remaining=peak_slots(),
        p_export_kw=3.6,
    )
    assert arb["prefer_negative_arbitrage"] is True


def test_d28_hole_charge_not_capped_by_neg_pot():
    hole = surplus.evaluate_horizon_hole_charge(
        reserve_active=True,
        horizon_deficit_kwh=10.0,
        prefer_negative_arbitrage=False,
        tomorrow_refill={
            "includes_negative": False,
            "negative_hours": 0.0,
            "negative_refill_potential_kwh": 2.0,
        },
        energy_now_kwh=8.0,
        capacity_kwh=32.0,
        headroom_kwh=24.0,
        allow_non_negative=True,
    )
    assert hole["prefer_charge_horizon_hole"] is True
    assert abs(hole["charge_kwh"] - 10.0) < 1e-6


def test_d26_hole_charge_still_needs_negative():
    hole = surplus.evaluate_horizon_hole_charge(
        reserve_active=True,
        horizon_deficit_kwh=10.0,
        prefer_negative_arbitrage=False,
        tomorrow_refill={
            "includes_negative": False,
            "negative_hours": 0.0,
            "negative_refill_potential_kwh": 2.0,
        },
        headroom_kwh=24.0,
        allow_non_negative=False,
    )
    assert hole["prefer_charge_horizon_hole"] is False
    assert "no_negative_import_tomorrow" in hole["blockers"]


def test_compose_clip_only_on_bridge():
    pb = _balance(
        _mean_covers_p10_fails(),
        energy=31.0,
        spare=18.0,
        pv_tom=28.0,
        load_tom=8.0,
        load_rem=1.0,
        pv_rem=2.0,
    )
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
        export_past=peak_slots(0.20),
        export_today_all=peak_slots(0.20),
        export_tomorrow=peak_slots(0.28),
        export_remaining=peak_slots(0.224),
        p_export_kw=3.6,
        min_sell_b_gbp=0.08,
    )
    assert out["weather_bridge_active"] is True
    clip = float(pb.get("spill_clip_kwh") or 0.0)
    assert out["prefer_hold_for_better_export"] is False
    if clip + 1e-12 >= 0.5:
        assert out["prefer_export_surplus"] is True
        assert out["recommended_mode_hint"] in (
            "export_surplus_today",
            "split_sell_tonight",
        )
    if out.get("prefer_split_sell"):
        assert float(out["split_sell"]["sell_tonight_kwh"]) <= clip + 1e-9
        assert out["split_sell"].get("weather_bridge_clip_only") is True
    else:
        assert clip < 0.5 or out["prefer_export_surplus"] is True


def test_why_weather_bridge():
    why = surplus.format_horizon_deficit_why(
        {
            "horizon_ok": True,
            "horizon_reason": "horizon_covers_load",
            "horizon_deficit_kwh": 0.0,
            "horizon_weak_days": 3,
            "horizon_days_available": 4,
            "weather_bridge_active": True,
        },
        {
            "weather_bridge_active": True,
            "p10_deficit_kwh": 8.5,
            "spill_tomorrow_kwh": 0.0,
        },
    )
    assert "Weather bridge" in why
    assert "8.5" in why
    assert "100%" in why


def test_s7_hold_weather_bridge():
    plan = {"mode": "hold", "why": "", "export": {}, "charge": {}, "meta": {}}
    ctx = {
        "battery": {"spare_exportable_kwh": 0.2},
        "surplus": {
            "weather_bridge_active": True,
            "horizon_reserve_active": True,
            "prefer_hold_for_horizon_deficit": True,
            "pv_balance": {
                "sellable_surplus_kwh": 0.2,
                "horizon_ok": True,
                "horizon_reason": "horizon_covers_load",
                "horizon_deficit_kwh": 0.0,
                "horizon_weak_days": 3,
                "horizon_days_available": 4,
                "weather_bridge_active": True,
                "p10_deficit_kwh": 8.5,
                "p10_horizon_ok": False,
            },
        },
        "derived": {},
        "rates": {},
    }
    why = pe._hold_reason_code(plan, ctx)
    assert "cloudy stretch at p10" in why
    assert "weather bridge" in why
    assert "8.5" in why


def test_s7_horizon_prints_p10():
    plan = {"mode": "hold", "why": "Hold.", "export": {}, "charge": {}}
    ctx = {
        "battery": {
            "soc_pct": 25,
            "energy_kwh": 8.0,
            "capacity_kwh": 32,
            "spare_exportable_kwh": 0.0,
        },
        "pv": {
            "horizon": {
                "days_available": 4,
                "horizon_ok": True,
                "horizon_reason": "horizon_covers_load",
                "total_deficit_kwh": 0.2,
                "weak_days": 0,
                "p10_horizon_ok": False,
                "p10_deficit_kwh": 8.5,
            }
        },
        "surplus": {"pv_balance": {"sellable_surplus_kwh": 0.0}},
        "forecast_accuracy": {},
        "history_signals": {},
        "rates": {},
    }
    text = pe.plain_summary(plan, ctx)
    # Option B house card omits engineer p10 flags
    assert "p10_ok" not in text
    assert "p10 deficit" not in text
    assert "Keep for the house" in text


def test_build_pv_pack_prepends_today_remaining():
    out = pack.build_pv_pack(
        solcast_today=14.0,
        solcast_tomorrow=26.0,
        solcast_remaining=11.9,
        estimate10_today=6.9,
        estimate10_tomorrow=12.0,
        estimate10_remaining=5.6,
        dampen_factor=1.0,
        site_bias=0.55,
        remaining_today_load_kwh=8.0,
        daily_load_kwh=12.0,
    )
    hz = out["horizon"]
    assert hz["includes_today_remaining"] is True
    assert hz["days"][0]["offset_days"] == 0
    assert abs(hz["days"][0]["p10_kwh"] - 5.6 * 0.55) < 1e-6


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
