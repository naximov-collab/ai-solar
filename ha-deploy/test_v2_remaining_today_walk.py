"""v2 remaining-today walk: no overnight smear, no rem-cal to v1 totals."""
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
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    sys.modules[f"ai_solar.{name}"] = mod
    return mod


facts = _load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")


def _ctx(now, *, profile, rem, tom=12.0, inday=1.0, last_3h=None):
    lf = {
        "profile_kwh": list(profile),
        "remaining_today_kwh": rem,
        "tomorrow_kwh": tom,
        "inday_scale": inday,
    }
    if last_3h is not None:
        lf["last_3h_kwh"] = last_3h
    return {
        "battery": {"soc_pct": 40, "energy_kwh": 12.8, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "solcast_tomorrow_kwh_planned": 8.0},
        "surplus": {"load_forecast": lf},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }


def _slot(f, day, hhmm):
    return next(s for s in f.slots if s.day == day and s.start_local == hhmm)


def test_morning_inday_does_not_smear_overnight_even_with_fat_rem_blob():
    now = datetime(2026, 9, 8, 10, 0, tzinfo=TZ)
    smeared = [round(0.25 * 1.38, 4)] * 48
    # Fat remaining blob would re-stretch every remaining HH if rem-cal fired.
    f = facts.build_facts(
        _ctx(now, profile=smeared, rem=20.0, inday=1.38),
        trigger="test",
        now=now,
    )
    assert (f.extras.get("d31") or {}).get("rem_calibrated") is False
    night = _slot(f, "today", "22:00")
    assert abs(night.load_kwh - 0.25) < 0.02, night.load_kwh
    noon = _slot(f, "today", "12:00")
    assert abs(noon.load_kwh - 0.25) < 0.02, noon.load_kwh


def test_remaining_slots_are_not_recalibrated_to_v1_surplus_total():
    now = datetime(2026, 8, 18, 16, 5, tzinfo=TZ)
    f = facts.build_facts(
        _ctx(now, profile=[0.3] * 48, rem=4.0),
        trigger="test",
        now=now,
    )
    today = sum(
        s.load_kwh
        for s in f.slots
        if s.day == "today" and s.start_utc + 1.0 >= now.timestamp()
    )
    assert abs(today - 4.8) < 0.3, today
    assert abs(today - 4.0) > 0.4, today


def test_d31_lifts_next_few_hh_only_never_overnight_or_tomorrow():
    now = datetime(2026, 9, 8, 10, 0, tzinfo=TZ)
    profile = [0.20] * 48
    # last 3h actual 2.4 vs profile 1.2 → residual +0.20 / HH
    f = facts.build_facts(
        _ctx(now, profile=profile, rem=8.0, last_3h=2.4),
        trigger="test",
        now=now,
    )
    first = _slot(f, "today", "10:00")
    fourth = _slot(f, "today", "11:30")
    decayed = _slot(f, "today", "12:00")
    night = _slot(f, "today", "22:00")
    tom = _slot(f, "tomorrow", "02:00")
    assert abs(first.load_kwh - 0.40) < 1e-6, first.load_kwh
    assert abs(fourth.load_kwh - 0.40) < 1e-6, fourth.load_kwh
    assert decayed.load_kwh < fourth.load_kwh
    assert abs(night.load_kwh - 0.20) < 0.02, night.load_kwh
    assert abs(tom.load_kwh - 0.20) < 0.05, tom.load_kwh


if __name__ == "__main__":
    test_morning_inday_does_not_smear_overnight_even_with_fat_rem_blob()
    test_remaining_slots_are_not_recalibrated_to_v1_surplus_total()
    test_d31_lifts_next_few_hh_only_never_overnight_or_tomorrow()
    print("ok")
