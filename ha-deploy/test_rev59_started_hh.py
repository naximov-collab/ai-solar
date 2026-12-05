"""rev 59 — the charge picker keeps a started-but-unfinished half-hour. No HA.

Replays Fri 04 Sep 11:42: plan said "Charge 11:30–15:30" (−0.9p) but the run-now
inside the 11:30 slot slid the start to 12:00 because the picker dropped the
in-progress HH. The window must start at the started HH boundary (so the
actuator sees it live and arms at once) and only the minutes left count.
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


pack = _load("live_packager", HERE / "live_packager.py")


def slot(start: str, rate: float, day: str = "today") -> dict:
    h, m = [int(x) for x in start.split(":")]
    mins = h * 60 + m + 30
    return {
        "gbp_per_kwh": rate,
        "start": start,
        "end": f"{mins // 60:02d}:{mins % 60:02d}",
        "day": day,
    }


def _now(hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 9, 4, hh, mm, tzinfo=TZ)


# Fri 04 Sep paid cluster 11:30–15:30 (8 × ≤0 HH) with the 15p-eligible edges.
FRI_PAID = [
    slot("11:00", 0.019),
    slot("11:30", -0.009), slot("12:00", -0.027), slot("12:30", -0.020),
    slot("13:00", -0.021), slot("13:30", -0.026), slot("14:00", -0.019),
    slot("14:30", -0.024), slot("15:00", -0.015), slot("15:30", 0.005),
]


def _fill(slots, now, **kw):
    return pack.best_charge_window(
        slots,
        max_kwh=24.96,
        p_charge_kw=8.0,
        charge_eff=0.95,
        prefer_negative=True,
        exclude_peak=True,
        qualifying_only=False,
        peak_import_gbp=0.40,
        fill_to_need=True,
        now=now,
        **kw,
    )


def test_fri_1142_keeps_started_1130_slot_window_is_live():
    w = _fill(FRI_PAID, _now(11, 42))
    assert w is not None
    assert (w["start"], w["end"]) == ("11:30", "15:30"), w
    assert w["slots"] == 8, w
    assert abs(w["kwh"] - 24.96) < 1e-6, w


def test_not_started_slot_unchanged():
    w = _fill(FRI_PAID, _now(11, 15))
    assert (w["start"], w["end"]) == ("11:30", "15:30"), w


def test_under_ten_minutes_left_starts_next_hh():
    w = _fill(FRI_PAID, _now(11, 52))
    assert (w["start"], w["end"]) == ("12:00", "15:30"), w
    assert w["slots"] == 7, w


def test_started_last_paid_hh_counts_only_minutes_left():
    # 15:20: 10 min of the 15:00 HH left → still buyable; rev 58 cheap-surround
    # then adds the 0.5p 15:30 HH (need unmet). kWh = 40 min at 8 kW × 0.95.
    w = _fill(FRI_PAID, _now(15, 20))
    assert (w["start"], w["end"]) == ("15:00", "16:00"), w
    assert abs(w["kwh"] - (40 / 60) * 8 * 0.95) < 0.05, w
    # 15:22: under 10 min left → the paid HH is gone; only the 0.5p HH remains
    # and prefer_negative has no ≤0 pool → None.
    assert _fill(FRI_PAID, _now(15, 22)) is None


def test_trimmed_end_stays_on_hh_grid_with_started_first_hh():
    cheap = [slot("11:30", 0.05), slot("12:00", 0.05), slot("12:30", 0.05), slot("13:00", 0.05)]
    w = pack.best_charge_window(
        cheap,
        max_kwh=4.0,
        p_charge_kw=8.0,
        charge_eff=0.95,
        prefer_negative=False,
        exclude_peak=True,
        qualifying_only=True,
        peak_import_gbp=0.40,
        fill_to_need=True,
        now=_now(11, 42),
    )
    assert w["start"] == "11:30", w
    # 4 kWh needs 31.6 min; 12 min already gone → 43.6 → rounds up to 60 → 12:30.
    assert w["end"] == "12:30", w
    assert w["end_m"] % 30 == 0, w
    assert abs(w["kwh"] - 4.0) < 1e-6, w


def test_growth_may_use_started_hh():
    # Best ≤0 cluster starts 12:00; 11:30 (1.9p, 15p-eligible) has 18 min left
    # and is short of need → the window grows back into it and is live now.
    slots = [slot("11:30", 0.019), slot("12:00", -0.02), slot("12:30", -0.02)]
    w = pack.best_charge_window(
        slots,
        max_kwh=20.0,
        p_charge_kw=8.0,
        charge_eff=0.95,
        prefer_negative=True,
        exclude_peak=True,
        qualifying_only=False,
        peak_import_gbp=0.40,
        fill_to_need=True,
        lead_kwh=1.0,
        now=_now(11, 42),
    )
    assert (w["start"], w["end"]) == ("11:30", "13:00"), w
    # 18 + 60 min at 8 kW × 0.95
    assert abs(w["kwh"] - (78 / 60) * 8 * 0.95) < 0.05, w


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("ALL OK")
