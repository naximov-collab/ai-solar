"""Forecast bands postpone a buy or enlarge an already-legal window."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


af = _load("agile_forecast", "live_agile_forecast.py")
traj = _load("trajectory", "live_trajectory.py")


def _price(start, pred, low, high, published=False):
    return {
        "date_time": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "agile_pred": pred,
        "agile_low": low,
        "agile_high": high,
        "is_published": published,
    }


def _payload(rows):
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"ok": True, "created_at": created, "prices": rows}


def test_today_shape_does_not_plunge():
    now = datetime(2026, 10, 3, 11, 30, tzinfo=af.TZ)
    # Sunday midday, band 4p to 15p. Not a free window.
    start = now + timedelta(hours=25)
    rows = []
    for i in range(8):
        slot = start + timedelta(minutes=30 * i)
        rows.append(_price(slot, 9.7, 4.0, 15.3))
    view = af.assess(_payload(rows), now, window_gbp=0.244)
    assert view["plunge"] is False
    assert view["later_dearer"] is False


def test_upper_band_at_zero_is_a_plunge():
    now = datetime(2026, 10, 3, 11, 0, tzinfo=af.TZ)
    start = now + timedelta(hours=24)
    rows = [_price(start + timedelta(minutes=30 * i), -2, -8, -0.5) for i in range(4)]
    rows.append(_price(start + timedelta(hours=3), 8, 4, 12))
    view = af.assess(_payload(rows), now)
    assert view["plunge"] is True
    assert view["clock"]


def test_one_half_hour_blip_is_ignored():
    now = datetime(2026, 10, 3, 11, 0, tzinfo=af.TZ)
    start = now + timedelta(hours=26)
    rows = [_price(start, -1, -4, -1)]
    rows += [_price(start + timedelta(minutes=30 * (i + 1)), 8, 4, 12) for i in range(4)]
    view = af.assess(_payload(rows), now)
    assert view["plunge"] is False


def test_rising_forecast_marks_dearer_only_above_the_window():
    now = datetime(2026, 10, 3, 11, 0, tzinfo=af.TZ)
    start = now + timedelta(hours=24)
    rows = [_price(start + timedelta(minutes=30 * i), 18, 12, 24) for i in range(6)]
    assert af.assess(_payload(rows), now, window_gbp=0.04)["later_dearer"] is True
    assert af.should_upgrade_cover(
        avg_gbp=0.04, day="today", later_dearer=True, material_hole=True,
        plunge=False, already_fill=False,
    )
    assert not af.should_upgrade_cover(
        avg_gbp=0.08, day="today", later_dearer=True, material_hole=True,
        plunge=False, already_fill=False,
    )


def test_project_cuts_need_at_the_forecast_and_keeps_a_floor():
    now = datetime(2026, 10, 3, 18, 0, tzinfo=af.TZ)
    slots = []
    for i in range(20):
        start = now + timedelta(minutes=30 * i)
        slots.append({
            "start_utc": start.timestamp(),
            "start_local": start.strftime("%H:%M"),
            "day": "today" if start.date() == now.date() else "tomorrow",
            "import_p": 0.24,
            "export_p": 0.14,
            "pv_exp_kwh": 0.0,
            "pv_p10_kwh": 0.0,
            "load_kwh": 0.2,
        })
    cut = slots[8]["start_utc"]
    high = traj.project(
        slots, energy_kwh=20.0, capacity_kwh=32.0, now=now, forecast_cut_utc=cut,
    )
    assert high.need_kwh < 0.05
    assert any(n.startswith("forecast_plunge_cut") for n in high.notes)
    low = traj.project(
        slots, energy_kwh=4.0, capacity_kwh=32.0, now=now, forecast_cut_utc=cut,
    )
    assert low.need_kwh > 0.5


def test_stale_or_failed_fetch_changes_nothing():
    now = datetime(2026, 10, 3, 11, 0, tzinfo=af.TZ)
    assert af.assess({"ok": False}, now)["plunge"] is False
    old = (datetime.now(timezone.utc) - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    stale = af.fetch_region.__wrapped__ if hasattr(af.fetch_region, "__wrapped__") else None
    assert stale is None
    view = af.assess({"ok": True, "created_at": old, "prices": []}, now)
    # assess trusts ok from the caller; fetch_region is what drops stale.
    assert view["plunge"] is False


def test_best_valley_is_the_cheap_run_and_need_stops_there():
    now = datetime(2026, 10, 4, 3, 0, tzinfo=af.TZ)
    slots = []
    prices = [0.30] * 18 + [0.071, 0.069, 0.077, 0.072, 0.12, 0.24]
    for i, price in enumerate(prices):
        start = now.replace(hour=3, minute=0) + timedelta(minutes=30 * i)
        slots.append({
            "start_utc": start.timestamp(),
            "start_local": start.strftime("%H:%M"),
            "day": "today",
            "import_p": price,
            "export_p": 0.15,
            "pv_exp_kwh": 0.0,
            "pv_p10_kwh": 0.0,
            "load_kwh": 0.4,
        })
    run = traj.best_price_run(slots, now_utc=now.timestamp())
    assert run["start"] == "12:00"
    assert run["end"] == "14:00"
    assert run["n_hh"] == 4
    walked = traj.project(slots, energy_kwh=7.0, capacity_kwh=32.0, now=now)
    assert any(n.startswith("need_to_best_price") for n in walked.notes)
    open_ended = traj.project(slots, energy_kwh=7.0, capacity_kwh=32.0, now=now)
    # The walk stops at the valley, so the dearer hours after it are not bought.
    assert walked.need_kwh < 18 * 0.4


def test_valley_fill_needs_a_cloudy_stretch():
    pol = _load("policy", "live_policy.py")

    class Facts:
        ctx: dict

    one_day = Facts()
    one_day.ctx = {"pv": {"horizon": {"days": [
        {"offset_days": 0, "load_kwh": 18.0, "planned_kwh": 12.0},
        {"offset_days": 1, "load_kwh": 19.0, "planned_kwh": 18.8},
        {"offset_days": 2, "load_kwh": 19.0, "planned_kwh": 19.0},
    ]}}}
    assert pol._cloudy_stretch_kwh(one_day) == 0.0
    cloudy = Facts()
    cloudy.capacity_kwh = 32.0
    cloudy.energy_kwh = 13.4
    cloudy.ctx = {"pv": {"horizon": {"days": [
        {"offset_days": 0, "load_kwh": 18.8, "planned_kwh": 12.8},
        {"offset_days": 1, "load_kwh": 19.1, "planned_kwh": 11.4},
        {"offset_days": 2, "load_kwh": 19.0, "planned_kwh": 18.9},
        {"offset_days": 5, "load_kwh": 20.0, "planned_kwh": 8.0},
    ]}}}
    # 6.0 + 7.7, minus energy already above the 20% floor (13.4 - 6.4).
    assert pol._cloudy_stretch_kwh(cloudy) == 6.7
    assert pol._cloudy_stretch_kwh(Facts()) == 0.0


def test_buy_finishes_on_the_trough_and_leaves_the_sun_room():
    now = datetime(2026, 10, 5, 9, 0, tzinfo=af.TZ)
    # 11:00 is inside 1.35 of 11.7p at 13:00, and that early open filled the pack.
    prices = [0.30] * 4 + [0.150, 0.134, 0.139, 0.137, 0.117, 0.18]
    slots = []
    for i, price in enumerate(prices):
        start = now.replace(hour=9, minute=0) + timedelta(minutes=30 * i)
        slots.append({
            "start_utc": start.timestamp(),
            "start_local": start.strftime("%H:%M"),
            "day": "today",
            "import_p": price,
            "export_p": 0.08,
            "pv_exp_kwh": 0.8,
            "pv_p10_kwh": 0.4,
            "load_kwh": 0.3,
        })
    run = traj.best_price_run(slots, now_utc=now.timestamp())
    assert run["start"] == "11:00"
    assert run["end"] == "13:30"
    # 3 kWh fits in the trough half-hour. 7 kWh needs the slot before it too,
    # and still must not open at 11:00.
    one = traj.fit_buy_to_trough(slots, run, 3.0, 8.0)
    assert one["start"] == "13:00" and one["end"] == "13:30"
    two = traj.fit_buy_to_trough(slots, run, 7.0, 8.0)
    assert two["start"] == "12:30" and two["end"] == "13:30"
    # Ten half-hours of 0.8 kWh from 09:00 is the sun the grid must not buy.
    assert traj.remaining_pv_kwh(slots, now.timestamp()) == 8.0
    headroom, stretch, sun = 15.0, 20.0, 8.0
    buy = min(headroom, stretch)
    buy = min(buy, max(0.0, headroom - min(headroom, sun)))
    assert buy == 7.0
