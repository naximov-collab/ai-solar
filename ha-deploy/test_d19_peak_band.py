"""D19 expected-£ (16:00–19:00) vs remaining tonight — no HA."""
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


def slot(start: str, rate: float, end: str | None = None) -> dict:
    if end is None:
        h, m = [int(x) for x in start.split(":")]
        mins = h * 60 + m + 30
        end = f"{mins // 60:02d}:{mins % 60:02d}"
    return {"gbp_per_kwh": rate, "start": start, "end": end}


def day_curve(*, overnight=0.05, midday=0.08, peak=0.20) -> list[dict]:
    """Cheap night/midday + 6 peak HH (16:00–19:00)."""
    out = []
    for i in range(48):
        h, m = divmod(i * 30, 60)
        start = f"{h:02d}:{m:02d}"
        if 16 <= h < 19:
            r = peak if not isinstance(peak, (list, tuple)) else peak[h - 16]
            if isinstance(peak, (list, tuple)):
                idx = (h - 16) * 2 + (1 if m else 0)
                r = peak[idx] if idx < len(peak) else peak[-1]
        elif h < 8:
            r = overnight
        else:
            r = midday
        out.append(slot(start, r))
    return out


def peak_slots(rate: float) -> list[dict]:
    return [
        slot("16:00", rate),
        slot("16:30", rate),
        slot("17:00", rate),
        slot("17:30", rate),
        slot("18:00", rate),
        slot("18:30", rate),
    ]


def test_filter_peak_band():
    slots = [
        slot("15:30", 0.10),
        slot("16:00", 0.20),
        slot("16:30", 0.21),
        slot("18:30", 0.22),
        slot("19:00", 0.12),
    ]
    band = surplus.filter_slots_peak_band(slots)
    starts = [s["start"] for s in band]
    assert starts == ["16:00", "16:30", "18:30"], starts


def test_avg_ignores_24h_cheap_slots():
    today = day_curve(overnight=0.02, midday=0.06, peak=0.18)
    tom = day_curve(overnight=0.02, midday=0.06, peak=0.24)
    remaining = peak_slots(0.18)
    fwd = surplus.evaluate_forward_export(
        export_past_slots=today,
        export_today_all_slots=today,
        export_tomorrow_slots=tom,
        horizon_ok=True,
        spare_kwh=10.8,
        p_export_kw=3.6,
        export_remaining=remaining,
        min_sell_b_gbp=0.08,
    )
    assert fwd["baseline_source"] == "expected_gbp"
    assert abs(fwd["export_avg_past_gbp"] - 0.18) < 1e-6, fwd
    assert abs(fwd["export_max_tomorrow_gbp"] - 0.24) < 1e-6, fwd
    assert fwd["prefer_hold_for_better_export"] is True, fwd
    assert abs(fwd["tonight_eff_gbp"] - 0.18) < 1e-6, fwd
    assert abs(fwd["tomorrow_eff_gbp"] - 0.24) < 1e-6, fwd
    all_avg = sum(s["gbp_per_kwh"] for s in today) / len(today)
    assert all_avg < 0.12
    assert fwd["export_avg_past_gbp"] > all_avg + 0.05


def test_no_hold_when_peak_windows_similar():
    today = day_curve(peak=0.23)
    tom = day_curve(peak=0.22)
    fwd = surplus.evaluate_forward_export(
        export_past_slots=today,
        export_today_all_slots=today,
        export_tomorrow_slots=tom,
        horizon_ok=True,
        spare_kwh=10.8,
        p_export_kw=3.6,
        export_remaining=peak_slots(0.23),
        min_sell_b_gbp=0.08,
    )
    assert fwd["prefer_hold_for_better_export"] is False, fwd
    assert fwd["reason"] == "tomorrow_not_better"


def test_max_high_avg_low_does_not_hold():
    """One 40p tomorrow slot must not beat a flat 25p tonight (old max-vs-avg)."""
    tonight = peak_slots(0.25)
    tom = [
        slot("16:00", 0.20),
        slot("16:30", 0.20),
        slot("17:00", 0.20),
        slot("17:30", 0.20),
        slot("18:00", 0.20),
        slot("18:30", 0.40),
    ]
    today = day_curve(peak=0.25)
    fwd = surplus.evaluate_forward_export(
        export_past_slots=today,
        export_today_all_slots=today,
        export_tomorrow_slots=tom,
        horizon_ok=True,
        spare_kwh=10.8,
        p_export_kw=3.6,
        export_remaining=tonight,
        min_sell_b_gbp=0.08,
    )
    assert abs(fwd["export_max_tomorrow_gbp"] - 0.40) < 1e-6
    assert abs(fwd["export_avg_past_gbp"] - 0.25) < 1e-6
    # Old rule: 40p max > 25p avg → hold. New expected-£: tom ~23.3p < 25p.
    assert fwd["prefer_hold_for_better_export"] is False, fwd
    assert fwd["reason"] == "tomorrow_not_better"


def test_hold_when_tomorrow_eff_beats_by_margin():
    tonight = peak_slots(0.20)
    tom = peak_slots(0.28)
    today = day_curve(peak=0.20)
    fwd = surplus.evaluate_forward_export(
        export_past_slots=today,
        export_today_all_slots=today,
        export_tomorrow_slots=tom,
        horizon_ok=True,
        spare_kwh=10.8,
        p_export_kw=3.6,
        export_remaining=tonight,
        min_sell_b_gbp=0.08,
    )
    assert fwd["prefer_hold_for_better_export"] is True, fwd
    assert fwd["tomorrow_eff_gbp"] > fwd["tonight_eff_gbp"] + 0.015


if __name__ == "__main__":
    test_filter_peak_band()
    test_avg_ignores_24h_cheap_slots()
    test_no_hold_when_peak_windows_similar()
    test_max_high_avg_low_does_not_hold()
    test_hold_when_tomorrow_eff_beats_by_margin()
    print("D19 expected-£ tests OK")
