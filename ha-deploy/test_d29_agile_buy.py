"""D29 agile buy-bridge — cover-until-next-cheap. No HA."""
from __future__ import annotations

import importlib.util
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
    spec.loader.exec_module(mod)
    return mod


surplus = _load("live_surplus", HERE / "live_surplus.py")
pack = _load("live_packager", HERE / "live_packager.py")
fa = _load("live_forecast_accuracy", HERE / "live_forecast_accuracy.py")
pe = _load("live_plain_english", HERE / "live_plain_english.py")


def slot(start: str, rate: float, end: str | None = None, day: str | None = None) -> dict:
    if end is None:
        h, m = [int(x) for x in start.split(":")]
        mins = h * 60 + m + 30
        end = f"{mins // 60:02d}:{mins % 60:02d}"
    out = {"gbp_per_kwh": rate, "start": start, "end": end}
    if day:
        out["day"] = day
    return out


def _now(hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 8, 18, hh, mm, tzinfo=TZ)


def test_planned_pv_has_no_p10_blend():
    pv = fa.apply_pv_accuracy_scale(
        {
            "solcast_tomorrow_kwh_raw": 20.0,
            "estimate10_tomorrow_kwh": 8.0,
            "solcast_remaining_today_kwh_raw": 10.0,
            "estimate10_remaining_kwh": 4.0,
            "dampen_factor": 1.0,
        },
        1.0,
    )
    assert pv["solcast_tomorrow_kwh_planned"] == 20.0
    assert pv["solcast_tomorrow_kwh_dampened"] == 17.0
    assert pv["solcast_remaining_today_kwh_planned"] == 10.0
    assert pv["solcast_remaining_today_kwh_dampened"] == 8.5


def test_horizon_planned_is_unblended():
    hz = pack.build_pv_horizon(
        day_forecasts=[
            {
                "offset_days": 0,
                "raw_kwh": 12.0,
                "estimate10_kwh": 5.6,
                "load_kwh": 8.0,
            }
        ],
        daily_load_kwh=8.0,
        dampen_scale=0.55,
    )
    today = hz["days"][0]
    assert abs(today["planned_kwh"] - 12.0 * 0.55) < 1e-6
    assert today["dampened_kwh"] != today["planned_kwh"]
    assert today["p10_kwh"] < today["planned_kwh"]


def test_picker_excludes_1600_2000():
    win = pack.best_charge_window(
        [
            slot("12:00", 0.23, day="today"),
            slot("16:00", 0.05, day="today"),
            slot("16:30", 0.05, day="today"),
            slot("19:30", 0.04, day="today"),
            slot("21:00", 0.18, day="today"),
        ],
        max_kwh=4.0,
        p_charge_kw=3.6,
        prefer_negative=False,
        now=_now(11, 0),
        exclude_peak=True,
        default_day="today",
    )
    assert win is not None
    assert win["start"] != "16:00"
    assert win["start"] != "19:30"
    assert win["start"] in ("12:00", "21:00")


def test_picker_does_not_join_midnight():
    win = pack.best_charge_window(
        [
            slot("23:00", -0.02, day="today"),
            slot("23:30", -0.02, day="today"),
            slot("00:00", -0.02, day="tomorrow"),
            slot("00:30", -0.02, day="tomorrow"),
        ],
        max_kwh=10.0,
        p_charge_kw=3.6,
        prefer_negative=True,
        now=_now(22, 0),
    )
    assert win is not None
    assert win["day"] in ("today", "tomorrow")
    if win["day"] == "today":
        assert win["end"] <= "23:30" or win["start"] == "23:00"
    else:
        assert win["start"] == "00:00"


def test_wait_when_planned_pv_covers():
    """SOC 23% + planned remaining covers overnight — do not buy 23p now."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=8.0,
        load_remaining_today_kwh=4.0,
        hours_left_today=10.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("12:00", 0.232, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", -0.02, day="tomorrow") for h in range(0, 6)],
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    # 16 + 8 - 4 - 4 = 16 kWh morning vs day_floor 5.76 → cover_ok
    assert out["cover_ok"] is True
    assert out["prefer_charge"] is True
    assert out["window_day"] == "tomorrow"
    assert out["fill_bridge"] is True
    assert out["reason"] == "wait_fill_tomorrow_cheap"


def test_do_not_fill_100_at_mediocre_today():
    """Today 23p passes 15p-vs-peak but tomorrow is ≤0 — only cover-slice now."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=6.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.0,
        planned_pv_remaining_kwh=2.0,
        load_remaining_today_kwh=6.0,
        hours_left_today=10.0,
        p10_deficit_kwh=24.0,
        import_remaining_today=[slot("12:00", 0.232, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", -0.01, day="tomorrow") for h in range(0, 6)],
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    # 6 + 2 - 6 - 6 = -4 → large cover gap; today is NOT best (tomorrow ≤0)
    assert out["cover_ok"] is False
    assert out["prefer_charge"] is True
    assert out["fill_bridge"] is False
    assert out["window_day"] == "today"
    assert out["charge_kwh"] < 20.0
    assert out["reason"] in (
        "cover_until_next_cheap",
        "bms_floor_before_cheap",
        "bms_floor_overnight",
    )


def test_agile_incomplete_does_not_fill_bridge():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=7.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.0,
        planned_pv_remaining_kwh=4.7,
        load_remaining_today_kwh=8.0,
        hours_left_today=10.0,
        p10_deficit_kwh=36.0,
        import_remaining_today=[slot("12:00", 0.232, day="today")],
        import_tomorrow=[],
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    assert out["tomorrow_known"] is False
    assert out["fill_bridge"] is False
    assert out["charge_kwh"] < 36.0


def test_fill_when_today_is_best_cheap():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=10.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=3.0,
        load_remaining_today_kwh=4.0,
        hours_left_today=8.0,
        p10_deficit_kwh=12.0,
        import_remaining_today=[slot("02:00", -0.05, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.12, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(1, 0),
        p_charge_kw=3.6,
    )
    assert out["fill_bridge"] is True
    assert out["window_day"] == "today"
    assert abs(out["charge_kwh"] - 22.0) < 1e-6
    assert out["reason"] == "fill_at_best_cheap"


def test_15p_spread_does_not_fill_100():
    """Today 23p and tomorrow 25p both clear 15p-vs-peak — wait, do not fill."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=8.0,
        load_remaining_today_kwh=4.0,
        hours_left_today=10.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("12:00", 0.232, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.25, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    assert out["cover_ok"] is True
    assert out["fill_bridge"] is False
    assert out["prefer_charge"] is False
    assert out["charge_kwh"] == 0.0
    assert out["reason"] == "wait_planned_pv_covers"


def test_15p_spread_covers_shortage_only():
    """15p-vs-peak when the floor is at risk — cover-slice, not p10 fill."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=6.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.0,
        planned_pv_remaining_kwh=2.0,
        load_remaining_today_kwh=6.0,
        hours_left_today=10.0,
        p10_deficit_kwh=24.0,
        import_remaining_today=[slot("12:00", 0.232, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.25, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    assert out["cover_ok"] is False
    assert out["prefer_charge"] is True
    assert out["fill_bridge"] is False
    assert out["window_day"] == "today"
    assert out["charge_kwh"] < 20.0
    assert out["reason"] in (
        "cover_until_next_cheap",
        "bms_floor_before_cheap",
        "bms_floor_overnight",
    )


def test_fill_at_zero_even_if_agile_incomplete():
    """Paid-to-import today still fills the bridge when tomorrow is unpublished."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=10.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=3.0,
        load_remaining_today_kwh=4.0,
        hours_left_today=8.0,
        p10_deficit_kwh=12.0,
        import_remaining_today=[slot("02:00", -0.02, day="today")],
        import_tomorrow=[],
        peak_import_gbp=0.40,
        now=_now(1, 0),
        p_charge_kw=3.6,
    )
    assert out["tomorrow_known"] is False
    assert out["fill_bridge"] is True
    assert out["window_day"] == "today"
    assert abs(out["charge_kwh"] - 22.0) < 1e-6
    assert out["reason"] == "fill_at_best_cheap"


def test_no_buy_off_weather_bridge():
    """D29 fill stays off the weather-bridge when the 15% BMS trough is safe."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=False,
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=2.0,
        planned_pv_remaining_kwh=8.0,
        load_remaining_today_kwh=2.0,
        hours_left_today=10.0,
        p10_deficit_kwh=10.0,
        import_remaining_today=[slot("12:00", 0.10, day="today")],
        now=_now(11, 0),
    )
    assert out["prefer_charge"] is False
    assert out["charge_kwh"] == 0.0
    assert out["bms_emergency"] is False
    assert out["fill_bridge"] is False


def test_fill_off_bridge_when_negative():
    """≤0 always charges, even when D28 is off."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=False,
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=2.0,
        planned_pv_remaining_kwh=8.0,
        load_remaining_today_kwh=2.0,
        hours_left_today=10.0,
        p10_deficit_kwh=0.0,
        import_remaining_today=[],
        import_tomorrow=[slot(f"{h:02d}:00", -0.02, day="tomorrow") for h in range(12, 16)],
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    assert out["fill_bridge"] is True
    assert out["prefer_charge"] is True
    assert out["window_day"] == "tomorrow"
    assert abs(out["charge_kwh"] - 12.0) < 1e-6


def test_picker_fill_uses_cluster_not_cheapest_hh():
    """Live bug: −1.43p HH must not beat a 3h ≤0 cluster when filling."""
    slots = [
        slot("12:30", -0.002, "13:00", "tomorrow"),
        slot("13:00", -0.004, "13:30", "tomorrow"),
        slot("13:30", -0.0143, "14:00", "tomorrow"),
        slot("14:00", -0.008, "14:30", "tomorrow"),
        slot("14:30", -0.006, "15:00", "tomorrow"),
        slot("15:00", -0.003, "15:30", "tomorrow"),
    ]
    win = pack.best_charge_window(
        slots,
        max_kwh=17.9,
        p_charge_kw=8.0,
        charge_eff=0.95,
        prefer_negative=True,
        fill_to_need=True,
        now=_now(17, 0),
        default_day="tomorrow",
    )
    assert win is not None
    assert win["start"] in ("12:30", "13:00")
    assert win["end"] >= "14:30"
    assert win["kwh"] >= 15.0
    assert win["kwh"] <= 17.9 + 0.05


def test_picker_cheap_surround_when_zero_short():
    """If ≤0 cluster cannot meet need, grow into adjacent 15p-eligible slots."""
    slots = [
        slot("12:00", 0.22, "12:30", "tomorrow"),
        slot("12:30", 0.20, "13:00", "tomorrow"),
        slot("13:00", -0.01, "13:30", "tomorrow"),
        slot("13:30", -0.02, "14:00", "tomorrow"),
        slot("14:00", 0.21, "14:30", "tomorrow"),
        slot("16:00", 0.05, "16:30", "tomorrow"),
    ]
    win = pack.best_charge_window(
        slots,
        max_kwh=12.0,
        p_charge_kw=8.0,
        charge_eff=0.95,
        prefer_negative=True,
        fill_to_need=True,
        now=_now(17, 0),
        default_day="tomorrow",
        peak_import_gbp=0.40,
    )
    assert win is not None
    assert win["min_rate"] <= 0
    assert win["kwh"] > 7.0
    assert win["end"] <= "15:00"
    assert win["start"] != "16:00"
    assert win["end"] != "16:30"


def test_apply_d19_uses_d29_on_bridge():
    pb = {
        "weather_bridge_active": True,
        "p10_horizon_ok": False,
        "p10_deficit_kwh": 20.0,
        "horizon_ok": True,
        "horizon_reason": "horizon_covers_load",
        "horizon_deficit_kwh": 0.2,
        "sellable_surplus_kwh": 0.0,
        "spill_tomorrow_kwh": 0.0,
        "energy_now_kwh": 16.0,
        "overnight_use_kwh": 4.0,
        "overnight_floor_kwh": 11.2,
        "headroom_now_kwh": 16.0,
        "load_remaining_today_kwh": 4.0,
    }
    out = {
        "pv_balance": pb,
        "prefer_negative_arbitrage": False,
        "arbitrage_mode": False,
        "any_surplus_clears": False,
        "prefer_export_surplus": False,
        "any_reserve_clears": False,
        "load_forecast": {
            "remaining_today_kwh": 4.0,
            "hours_left_today": 10.0,
            "overnight_kwh_est": 4.0,
        },
        "tomorrow_refill": {"includes_negative": True, "negative_hours": 3.0},
    }
    surplus.apply_d19_d25_to_surplus(
        out,
        import_remaining_today=[slot("12:00", 0.232, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", -0.02, day="tomorrow") for h in range(0, 6)],
        planned_pv_remaining_kwh=8.0,
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        now=_now(11, 0),
        p_charge_kw=3.6,
        assumed_peak_import_gbp=0.40,
    )
    agile = out["agile_buy"]
    assert agile["window_day"] == "tomorrow"
    assert agile["fill_bridge"] is True
    assert out["prefer_charge_horizon_hole"] is True
    assert out["horizon_hole_charge"]["day"] == "tomorrow"


def test_s7_wait_wording():
    plan = {"mode": "hold", "why": "", "export": {}, "charge": {}, "meta": {}}
    ctx = {
        "battery": {"spare_exportable_kwh": 0.2},
        "surplus": {
            "weather_bridge_active": True,
            "horizon_reserve_active": True,
            "prefer_hold_for_horizon_deficit": True,
            "agile_buy": {
                "reason": "wait_planned_pv_covers",
                "cover_ok": True,
                "prefer_charge": False,
            },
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
    assert "planned PV covers" in why
    assert "not buying now" in why


def _half_hours(day: str, until_h: int = 16, rate_for=None) -> list:
    rows = []
    for h in range(until_h):
        for m in (0, 30):
            start = f"{h:02d}:{m:02d}"
            rate = 0.30 if rate_for is None else rate_for(start)
            rows.append(slot(start, rate, day=day))
    return rows


def _saturday_lunch(start: str) -> float:
    return {
        "11:00": 0.056,
        "11:30": 0.045,
        "12:00": 0.036,
        "12:30": 0.025,
        "13:00": 0.032,
        "13:30": 0.018,
        "14:00": 0.054,
    }.get(start, 0.30)


def _friday_night_bridge(**overrides):
    """Fri 25 Sep 20:41: battery lasts until a 37p 'next cheap'; Sat lunch is <5p."""
    now = datetime(2026, 9, 25, 20, 41, tzinfo=TZ)
    kw = dict(
        weather_bridge_active=True,
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=2.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=0.4,
        hours_left_today=3.3,
        p10_deficit_kwh=105.0,
        import_remaining_today=[slot("21:00", 0.37, day="today")],
        import_tomorrow=_half_hours("tomorrow", rate_for=_saturday_lunch),
        peak_import_gbp=0.522,
        now=now,
        p_charge_kw=8.0,
    )
    kw.update(overrides)
    return surplus.evaluate_agile_buy_bridge(**kw)


def test_material_shortfall_fills_tomorrow_below_5p():
    out = _friday_night_bridge()
    assert out["cover_ok"] is True
    assert out["prefer_charge"] is True
    assert out["fill_bridge"] is True
    assert out["shortfall_fill"] is True
    assert out["window_day"] == "tomorrow"
    assert out["reason"] == "fill_shortfall_below_5p"
    assert abs(out["charge_kwh"] - 12.0) < 0.05
    assert out["reason"] != "wait_planned_pv_covers"


def test_small_deficit_does_not_fill_below_5p():
    out = _friday_night_bridge(p10_deficit_kwh=0.2)
    assert out["shortfall_fill"] is False
    assert out["fill_bridge"] is False
    assert out["prefer_charge"] is False
    assert out["reason"] == "wait_planned_pv_covers"


def test_bridge_off_does_not_fill_below_5p():
    out = _friday_night_bridge(weather_bridge_active=False, p10_deficit_kwh=105.0)
    assert out["shortfall_fill"] is False
    assert out["fill_bridge"] is False
    assert out["reason"] == "no_weather_bridge"


def test_eight_pence_is_not_a_shortfall_fill():
    out = _friday_night_bridge(
        import_tomorrow=_half_hours("tomorrow", rate_for=lambda _s: 0.082)
    )
    assert out["shortfall_fill"] is False
    assert out["fill_bridge"] is False
    assert out["reason"] == "wait_planned_pv_covers"


def test_exact_5p_is_not_a_shortfall_fill():
    out = _friday_night_bridge(
        import_tomorrow=_half_hours(
            "tomorrow", rate_for=lambda s: 0.05 if s == "13:30" else 0.30
        )
    )
    assert out["shortfall_fill"] is False
    assert out["fill_bridge"] is False
    assert out["reason"] == "wait_planned_pv_covers"


def test_zero_still_beats_positive_below_5p():
    """A same-horizon ≤0 cluster wins; 1.8p must not become the 100% fill."""
    now = datetime(2026, 9, 25, 11, 0, tzinfo=TZ)
    tomorrow = []
    for h in range(0, 8):
        for m in (0, 30):
            tomorrow.append(slot(f"{h:02d}:{m:02d}", -0.02, day="tomorrow"))
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=2.0,
        planned_pv_remaining_kwh=6.0,
        load_remaining_today_kwh=2.0,
        hours_left_today=10.0,
        p10_deficit_kwh=80.0,
        import_remaining_today=[
            slot("11:30", 0.018, day="today"),
            slot("12:00", 0.025, day="today"),
            slot("12:30", 0.22, day="today"),
        ],
        import_tomorrow=tomorrow,
        peak_import_gbp=0.52,
        now=now,
        p_charge_kw=8.0,
    )
    assert out["shortfall_fill"] is False
    assert out["fill_bridge"] is True
    assert out["window_day"] == "tomorrow"
    assert out["reason"] == "wait_fill_tomorrow_cheap"


def test_zero_beats_sub5_even_when_cover_is_needed():
    """Low pack, today 1.8p, tomorrow −2p: do not fill at 1.8p."""
    out = _friday_night_bridge(
        energy_now_kwh=6.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=2.0,
        overnight_use_kwh=4.0,
        import_remaining_today=[
            slot("21:00", 0.018, day="today"),
            slot("21:30", 0.025, day="today"),
        ],
        import_tomorrow=[slot(f"{h:02d}:00", -0.02, day="tomorrow") for h in range(11, 15)],
    )
    assert out["shortfall_fill"] is False
    assert out["pending_tomorrow_fill"] is True or out["window_day"] == "tomorrow"
    assert out["reason"] != "fill_shortfall_below_5p"


def test_cheapest_zero_beats_a_dearer_today_zero():
    """−0.5p today vs −4p tomorrow on a material hole: charge the −4p."""
    out = _friday_night_bridge(
        import_remaining_today=[
            slot("21:00", -0.005, day="today"),
            slot("21:30", -0.005, day="today"),
        ],
        import_tomorrow=[slot(f"{h:02d}:00", -0.04, day="tomorrow") for h in range(11, 15)],
    )
    assert out["shortfall_fill"] is False
    assert out["fill_bridge"] is True
    assert out["window_day"] == "tomorrow"
    assert out["reason"] == "wait_fill_tomorrow_cheap"
    assert out["later_cheaper_zero"] is True


def test_slightly_cheaper_sub5_tomorrow_wins():
    """No ≤0. Today 2.0p vs tomorrow 1.2p — cheapest wins, not a 1.5p cushion."""
    out = _friday_night_bridge(
        import_remaining_today=[slot("21:00", 0.020, day="today")],
        import_tomorrow=[slot("12:00", 0.012, day="tomorrow"), slot("12:30", 0.012, day="tomorrow")],
    )
    assert out["shortfall_fill"] is True
    assert out["window_day"] == "tomorrow"
    assert out["reason"] == "fill_shortfall_below_5p"


def test_picker_below_5p_is_the_whole_cluster():
    rows = _half_hours("tomorrow", rate_for=_saturday_lunch)
    win = pack.best_charge_window(
        rows,
        max_kwh=16.0,
        p_charge_kw=8.0,
        prefer_negative=False,
        max_rate=0.05,
        fill_to_need=True,
        now=datetime(2026, 9, 25, 20, 41, tzinfo=TZ),
        exclude_peak=True,
        qualifying_only=False,
        default_day="tomorrow",
    )
    assert win is not None
    assert win["start"] == "11:30"
    assert win["end"] == "14:00"
    assert win["slots"] == 5
    assert float(win["kwh"]) > 8.0
    assert float(win["min_rate"]) < 0.05
    assert float(win["avg_rate"]) < 0.05


def test_unstarted_export_is_not_live_window():
    """Future-armed sell is not in_export_window — extra_solcast may disarm it."""
    now = _now(11, 0)
    live = surplus.armed_export_window_now(
        enabled=True,
        valid_date="2026-08-18",
        start="18:00:00",
        end="18:30:00",
        now=now,
    )
    assert live is False
    skip = surplus.extra_live_window_skip_reason(
        in_export_window=False, in_charge_window=False
    )
    assert skip is None


if __name__ == "__main__":
    tests = [
        test_planned_pv_has_no_p10_blend,
        test_horizon_planned_is_unblended,
        test_picker_excludes_1600_2000,
        test_picker_does_not_join_midnight,
        test_wait_when_planned_pv_covers,
        test_do_not_fill_100_at_mediocre_today,
        test_agile_incomplete_does_not_fill_bridge,
        test_fill_when_today_is_best_cheap,
        test_15p_spread_does_not_fill_100,
        test_15p_spread_covers_shortage_only,
        test_fill_at_zero_even_if_agile_incomplete,
        test_no_buy_off_weather_bridge,
        test_fill_off_bridge_when_negative,
        test_picker_fill_uses_cluster_not_cheapest_hh,
        test_picker_cheap_surround_when_zero_short,
        test_apply_d19_uses_d29_on_bridge,
        test_s7_wait_wording,
        test_material_shortfall_fills_tomorrow_below_5p,
        test_small_deficit_does_not_fill_below_5p,
        test_bridge_off_does_not_fill_below_5p,
        test_eight_pence_is_not_a_shortfall_fill,
        test_exact_5p_is_not_a_shortfall_fill,
        test_zero_still_beats_positive_below_5p,
        test_zero_beats_sub5_even_when_cover_is_needed,
        test_cheapest_zero_beats_a_dearer_today_zero,
        test_slightly_cheaper_sub5_tomorrow_wins,
        test_picker_below_5p_is_the_whole_cluster,
        test_unstarted_export_is_not_live_window,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"OK  {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(failed)
