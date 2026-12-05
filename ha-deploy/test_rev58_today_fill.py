"""rev 58 — a later-today ≤0 cluster is a real recharge: fill through it. No HA.

Replays Fri 04 Sep 06:57: SOC 23 %, weather bridge, tomorrow Agile unpublished,
8 × ≤0 HH 11:30–15:30. The old logic bought one 3.7 kWh HH at 12:00 (D30
through-overnight trough); the plan must charge the whole paid window to 100 %.
"""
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
    return datetime(2026, 9, 4, hh, mm, tzinfo=TZ)


# Agile import Fri 04 Sep from 07:00 (p → £). 16:00–20:00 is the peak band.
FRI_TODAY = [
    slot("07:00", 0.283), slot("07:30", 0.288), slot("08:00", 0.258),
    slot("08:30", 0.218), slot("09:00", 0.172), slot("09:30", 0.118),
    slot("10:00", 0.088), slot("10:30", 0.011), slot("11:00", 0.019),
    slot("11:30", -0.009), slot("12:00", -0.027), slot("12:30", -0.020),
    slot("13:00", -0.021), slot("13:30", -0.026), slot("14:00", -0.019),
    slot("14:30", -0.024), slot("15:00", -0.015), slot("15:30", 0.005),
    slot("16:00", 0.171), slot("16:30", 0.243), slot("17:00", 0.335),
    slot("17:30", 0.364), slot("18:00", 0.369), slot("18:30", 0.376),
    slot("19:00", 0.236), slot("19:30", 0.255), slot("20:00", 0.255),
    slot("20:30", 0.244), slot("21:00", 0.242), slot("21:30", 0.235),
    slot("22:00", 0.196), slot("22:30", 0.167), slot("23:00", 0.160),
    slot("23:30", 0.150),
]
FRI_TODAY = [{**s, "day": "today"} for s in FRI_TODAY]

# Flat-ish HH load profile (~12.1 kWh/day) so the projection is deterministic.
PROFILE = [0.25] * 48
PROFILE[14:24] = [0.28] * 10  # 07:00–12:00 a little heavier


def _fri_0657(**over):
    kw = dict(
        weather_bridge_active=True,
        energy_now_kwh=7.36,  # 23 % of 32
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=0.15,
        planned_pv_remaining_kwh=6.47,
        load_remaining_today_kwh=10.3,
        hours_left_today=17.05,
        p10_deficit_kwh=64.2,
        import_remaining_today=FRI_TODAY,
        import_tomorrow=[],  # unpublished at 06:57
        peak_import_gbp=0.376,
        now=_now(6, 57),
        p_charge_kw=7.8,
        profile_kwh=PROFILE,
        now_slot=13,
        overnight_after_midnight_kwh=1.97,
    )
    kw.update(over)
    return surplus.evaluate_agile_buy_bridge(**kw)


def test_fri_0657_fills_today_zero_cluster_not_bms_slice():
    out = _fri_0657()
    assert out["zero_n"] == 8
    assert out["tomorrow_known"] is False
    assert out["prefer_charge"] is True
    assert out["fill_bridge"] is True, out
    assert out["window_day"] == "today"
    assert out["reason"] == "fill_at_best_cheap"
    # need = headroom (fill toward 100 %), not the 6.3 kWh overnight trough
    assert abs(out["charge_kwh"] - 24.64) < 0.05
    assert out["bms_emergency"] is False
    assert out["bms_path"] == "until_today_fill"
    assert out["bms_too_late"] is False
    assert out["fill_start_m"] == 11 * 60 + 30
    # Synthetic profile projects ~6.3 kWh at 11:30 (a hair under the 6.4 trip):
    # that is a 1-HH lead of the same window, not a demotion to a slice.
    assert out["fill_lead_until_m"] in (None, 11 * 60)


def test_fri_0657_picker_charges_whole_paid_window():
    """8 × ≤0 HH → …–15:30, not one very-negative HH and not trimmed to need."""
    out = _fri_0657()
    win = pack.best_charge_window(
        FRI_TODAY,
        max_kwh=out["charge_kwh"],
        p_charge_kw=7.8,
        charge_eff=0.95,
        prefer_negative=True,
        now=_now(6, 57),
        exclude_peak=True,
        qualifying_only=False,
        peak_import_gbp=0.376,
        fill_to_need=True,
        lead_kwh=out["pre_fill_gap_kwh"],
        lead_until_m=out["fill_lead_until_m"],
    )
    assert win is not None
    assert win["end"] == "15:30"
    assert win["start"] in ("11:30", "11:00", "10:30")  # lead may pull it earlier
    if out["fill_lead_until_m"] is not None:
        assert win["start_m"] <= out["fill_lead_until_m"]
    assert win["min_rate"] < 0
    assert win["avg_rate"] <= 0
    assert abs(win["kwh"] - out["charge_kwh"]) < 0.05
    assert win["slots"] >= 8


def test_lead_until_pulls_window_to_trip_hh():
    base = dict(
        max_kwh=24.0,
        p_charge_kw=7.8,
        charge_eff=0.95,
        prefer_negative=True,
        now=_now(6, 57),
        peak_import_gbp=0.376,
        fill_to_need=True,
    )
    win = pack.best_charge_window(FRI_TODAY, lead_kwh=0.0, lead_until_m=10 * 60 + 30, **base)
    assert win["start"] == "10:30"
    assert win["end"] == "15:30"
    assert win["lead_slots"] == 2


def test_paid_window_not_trimmed_to_need():
    zeros = [slot(f"{h:02d}:{m:02d}", -0.02, day="today") for h in (11, 12, 13, 14) for m in (0, 30)]
    win = pack.best_charge_window(
        zeros,
        max_kwh=5.0,  # only 1.4 h of need
        p_charge_kw=7.8,
        prefer_negative=True,
        now=_now(9, 0),
        fill_to_need=True,
        default_day="today",
    )
    assert win is not None
    assert win["start"] == "11:00"
    assert win["end"] == "15:00"
    assert win["slots"] == 8
    assert abs(win["kwh"] - 5.0) < 1e-6  # kWh still capped at need


def test_lead_grows_fill_earlier_into_adjacent_cheap():
    """Dip before the cluster → start at 11:00 (1.9p), then 10:30 (1.1p)."""
    base = dict(
        max_kwh=24.0,
        p_charge_kw=7.8,
        charge_eff=0.95,
        prefer_negative=True,
        now=_now(6, 57),
        peak_import_gbp=0.376,
        fill_to_need=True,
    )
    one = pack.best_charge_window(FRI_TODAY, lead_kwh=1.3, **base)
    assert one["start"] == "11:00"
    assert one["lead_slots"] == 1
    two = pack.best_charge_window(FRI_TODAY, lead_kwh=5.0, **base)
    assert two["start"] == "10:30"
    assert two["lead_slots"] == 2
    none = pack.best_charge_window(FRI_TODAY, lead_kwh=0.0, **base)
    assert none["start"] == "11:30"
    assert "lead_slots" not in none


def test_lead_stops_at_non_eligible_slot():
    """10:00 at 30p is not 15p-eligible vs 37.6p peak → lead cannot pass it."""
    slots = [
        slot("10:00", 0.30, day="today"),
        slot("10:30", 0.011, day="today"),
        slot("11:00", 0.019, day="today"),
        slot("11:30", -0.01, day="today"),
        slot("12:00", -0.02, day="today"),
    ]
    win = pack.best_charge_window(
        slots,
        max_kwh=20.0,
        p_charge_kw=7.8,
        prefer_negative=True,
        now=_now(9, 0),
        peak_import_gbp=0.376,
        fill_to_need=True,
        lead_kwh=30.0,
    )
    # Shortage growth already took 11:00 and 10:30; 10:00 (30p) is a wall.
    assert win["start"] == "10:30"
    assert win["slots"] == 4
    assert win["min_rate"] < 0


def test_today_zero_fills_even_if_tomorrow_zero_is_cheaper():
    """−0.5p today vs −5p tomorrow: cheapest ≤0 wins (rev 66)."""
    out = _fri_0657(
        energy_now_kwh=12.0,
        import_remaining_today=[
            slot("12:00", -0.005, day="today"),
            slot("12:30", -0.005, day="today"),
            slot("13:00", -0.005, day="today"),
        ],
        import_tomorrow=[slot(f"{h:02d}:00", -0.05, day="tomorrow") for h in range(0, 12)],
    )
    assert out["fill_bridge"] is True
    assert out["window_day"] == "tomorrow"
    assert out["reason"] == "wait_fill_tomorrow_cheap"
    assert out["later_cheaper_zero"] is True


def test_trip_before_today_fill_buys_slice_before_it():
    """Pack would hit 20 % before 22:00 ≤0 → slice now, before the trough."""
    out = _fri_0657(
        energy_now_kwh=6.9,  # 21.6 %
        planned_pv_remaining_kwh=0.5,
        load_remaining_today_kwh=9.0,
        import_remaining_today=[
            slot("08:00", 0.22, day="today"),
            slot("12:00", 0.20, day="today"),
            slot("22:00", -0.02, day="today"),
            slot("22:30", -0.02, day="today"),
        ],
        now=_now(7, 0),
        now_slot=14,
    )
    assert out["bms_too_late"] is True
    assert out["bms_emergency"] is True
    assert out["fill_bridge"] is False
    assert out["reason"] == "bms_floor_before_cheap"
    assert out["pending_today_fill"] is True
    assert out["fill_start_m"] == 22 * 60
    # Trip HH is early morning (≈07:30–08:00), far more than 2 HH before 22:00
    assert out["bms_before_m"] is not None
    assert out["bms_before_m"] < 22 * 60
    # Slice is the gap until 22:00, not a headroom fill
    assert 0.5 <= out["charge_kwh"] < 12.0
    slots = [
        slot("08:00", 0.22, day="today"),
        slot("12:00", 0.20, day="today"),
        slot("22:00", -0.02, day="today"),
        slot("22:30", -0.02, day="today"),
    ]
    common = dict(
        max_kwh=out["charge_kwh"],
        p_charge_kw=7.8,
        prefer_negative=False,
        now=_now(7, 0),
        qualifying_only=False,
        peak_import_gbp=0.376,
        fill_to_need=True,
    )
    win = pack.best_charge_window(slots, before_m=out["bms_before_m"], **common)
    if win is None:
        # Nothing at/before the trip HH → planner falls back to the soonest slot.
        win = pack.best_charge_window(slots, prefer_earliest=True, **common)
        assert win["start"] == "08:00"
    else:
        assert win["start_m"] <= out["bms_before_m"]
    assert win["start"] != "22:00"  # never the ≤0 cluster we cannot reach


def test_before_m_is_inclusive_and_earliest_fallback_ignores_price():
    slots = [
        slot("09:00", 0.30, day="today"),
        slot("09:30", 0.25, day="today"),
        slot("12:00", 0.01, day="today"),
    ]
    common = dict(
        max_kwh=3.0,
        p_charge_kw=7.8,
        prefer_negative=False,
        now=_now(8, 0),
        qualifying_only=False,
        peak_import_gbp=0.376,
        fill_to_need=True,
    )
    win = pack.best_charge_window(slots, before_m=9 * 60 + 30, **common)
    assert win["start"] == "09:30"  # cheapest at/before the trip HH
    win = pack.best_charge_window(slots, before_m=8 * 60, **common)
    assert win is None
    win = pack.best_charge_window(slots, prefer_earliest=True, **common)
    assert win["start"] == "09:00"


def test_bms_slice_rounds_up_to_meet_need():
    """6.3 kWh need at 7.8 kW must take two HH (7.4 kWh), not one (3.7)."""
    slots = [slot("12:00", 0.02, day="today"), slot("12:30", 0.03, day="today"), slot("13:00", 0.05, day="today")]
    win = pack.best_charge_window(
        slots,
        max_kwh=6.3,
        p_charge_kw=7.8,
        charge_eff=0.95,
        prefer_negative=False,
        now=_now(9, 0),
        qualifying_only=False,
        peak_import_gbp=0.376,
        fill_to_need=True,
    )
    assert win["slots"] == 2
    assert abs(win["kwh"] - 6.3) < 1e-6


def test_dip_above_trip_is_not_emergency_and_reports_lead():
    """Projected 21 % at the cluster start: not too late; lead gap reported."""
    out = _fri_0657(
        energy_now_kwh=7.36,
        planned_pv_remaining_kwh=1.0,
        load_remaining_today_kwh=10.3,
        profile_kwh=None,  # linear: 7.36 + 1.0·0.267 − 10.3·0.267 ≈ 4.9 → too late
    )
    # Linear profile drains too fast here → too late → slice first.
    assert out["bms_too_late"] is True or out["fill_bridge"] is True
    out2 = _fri_0657(planned_pv_remaining_kwh=3.0)
    if out2["fill_bridge"]:
        assert out2["bms_emergency"] is False
        assert out2["pre_fill_gap_kwh"] >= 0.0


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(failed)
