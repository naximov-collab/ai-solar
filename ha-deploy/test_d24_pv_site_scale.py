"""D24 PV site scale — 14-day replace-not-stack (no HA)."""
from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fa = _load("live_forecast_accuracy", HERE / "live_forecast_accuracy.py")
pe = _load("live_plain_english", HERE / "live_plain_english.py")


def test_replace_not_stack_tomorrow():
    """Intra-day 0.7 × learn 0.55 must NOT become clip-to-0.70 → 14 kWh."""
    pv = fa.apply_pv_accuracy_scale(
        {
            "solcast_tomorrow_kwh_raw": 20.0,
            "dampen_factor": 1.0,
            "site_bias": 0.7,
            "site_bias_meta": {
                "bias": 0.7,
                "applied": True,
                "expected_so_far_kwh": 10.0,
            },
            "pv_etoday_kwh": 7.0,
            "solcast_today_kwh_raw": 20.0,
            "solcast_remaining_today_kwh_raw": 10.0,
        },
        0.55,
    )
    assert pv["solcast_tomorrow_kwh_dampened"] == 11.0
    assert pv["solcast_tomorrow_kwh_planned"] == 11.0
    assert pv["scale_applied"] == 0.55
    # Remaining: fwd 0.55 × clip(7.0 / (10.0×0.55), 0.75, 1.15)
    # 7/5.5 ≈ 1.273 → 1.15 → rem = 10 × 0.55 × 1.15 = 6.325
    assert pv["solcast_remaining_today_kwh_dampened"] == 6.325
    assert pv["intraday_remaining_bias"] == 1.15
    assert pv["site_bias"] == 0.7  # packager intra left intact


def test_unapplied_intra_does_not_touch_remaining():
    pv = fa.apply_pv_accuracy_scale(
        {
            "solcast_tomorrow_kwh_raw": 20.0,
            "solcast_remaining_today_kwh_raw": 10.0,
            "dampen_factor": 1.0,
            "site_bias": 0.7,
            "site_bias_meta": {"bias": 0.7, "applied": False},
        },
        0.55,
    )
    assert pv["solcast_tomorrow_kwh_dampened"] == 11.0
    assert pv["solcast_remaining_today_kwh_dampened"] == 5.5
    assert "intraday_remaining_bias" not in pv


def test_solcast_dampen_only_when_below_one():
    pv = fa.apply_pv_accuracy_scale(
        {"solcast_tomorrow_kwh_raw": 20.0, "dampen_factor": 0.90},
        0.50,
    )
    # 0.90 × 0.50 = 0.45
    assert pv["solcast_tomorrow_kwh_dampened"] == 9.0
    pv2 = fa.apply_pv_accuracy_scale(
        {"solcast_tomorrow_kwh_raw": 20.0, "dampen_factor": 1.0},
        0.50,
    )
    assert pv2["solcast_tomorrow_kwh_dampened"] == 10.0


def test_p10_blend_kept():
    pv = fa.apply_pv_accuracy_scale(
        {
            "solcast_tomorrow_kwh_raw": 20.0,
            "estimate10_tomorrow_kwh": 8.0,
            "dampen_factor": 1.0,
        },
        1.0,
    )
    # damp=20, p10=8 < 20 → 0.75*20 + 0.25*8 = 17.0
    assert pv["solcast_tomorrow_kwh_dampened"] == 17.0


def _seed_days(n: int, *, ratio: float, today: date) -> dict:
    led = fa.empty_ledger()
    for i in range(n):
        d = today - timedelta(days=n - i)
        rec = fa._day(led, d.isoformat())
        rec["pv_forecast_raw_kwh"] = 30.0
        rec["pv_forecast_dampened_kwh"] = 21.0
        rec["pv_actual_kwh"] = round(30.0 * ratio, 2)
        rec["load_forecast_kwh"] = 12.0
        rec["load_forecast_raw_kwh"] = 12.0
        rec["load_actual_kwh"] = 11.0
    fa.settle_actuals(led, load_by_day={}, pv_by_day={}, today=today)
    return led


def test_pv_scale_needs_seven_days():
    today = date(2026, 8, 16)
    led6 = _seed_days(6, ratio=0.55, today=today)
    roll6 = fa.compute_rolling(led6, today=today)
    assert roll6["pv_scale"] == 1.0
    assert roll6["pv_ratio_n"] == 6

    led7 = _seed_days(7, ratio=0.55, today=today)
    roll7 = fa.compute_rolling(led7, today=today)
    assert roll7["pv_ratio_n"] == 7
    assert roll7["pv_scale"] == 0.55


def test_pv_scale_fourteen_day_mean_and_clip():
    today = date(2026, 8, 16)
    led = _seed_days(14, ratio=0.45, today=today)
    roll = fa.compute_rolling(led, today=today)
    # mean 0.45 clipped to floor 0.50
    assert roll["pv_ratio_n"] == 14
    assert roll["pv_scale"] == 0.50
    assert roll["days_n"] == 5  # card still 5

    led2 = _seed_days(14, ratio=0.574, today=today)
    roll2 = fa.compute_rolling(led2, today=today)
    assert roll2["pv_scale"] == 0.574


def test_load_scale_still_five_day():
    today = date(2026, 8, 16)
    led = _seed_days(14, ratio=0.55, today=today)
    # last 5 load actual/raw = 11/12 ≈ 0.917
    roll = fa.compute_rolling(led, today=today)
    assert roll["load_ratio_n"] == 5
    assert abs(roll["load_scale"] - 0.917) < 0.002


def test_format_line_includes_kwh():
    today = date(2026, 8, 16)
    led = _seed_days(3, ratio=0.55, today=today)
    line = fa.format_accuracy_line(led, today=today)
    assert "yesterday" in line
    assert "damp" in line and "raw" in line
    assert "16.5" in line  # 30 * 0.55
    assert "21.0 damp" in line
    assert "30.0 raw" in line


def test_s7_applied_says_pv_site():
    lines: list[str] = []
    pe._append_accuracy_lines(
        lines,
        "Accuracy: yesterday: load 68%, PV 66% (13.6 / 20.7 damp / 31.4 raw) "
        "· 14 Aug: load 96%, PV 77% (20.3 / 26.4 damp / 35.2 raw)",
    )
    assert lines[0] == "  Accuracy:"
    assert "13.6 / 20.7 damp / 31.4 raw" in lines[1]
    assert "14 Aug" in lines[2]


if __name__ == "__main__":
    test_replace_not_stack_tomorrow()
    test_unapplied_intra_does_not_touch_remaining()
    test_solcast_dampen_only_when_below_one()
    test_p10_blend_kept()
    test_pv_scale_needs_seven_days()
    test_pv_scale_fourteen_day_mean_and_clip()
    test_load_scale_still_five_day()
    test_format_line_includes_kwh()
    test_s7_applied_says_pv_site()
    print("D24 PV site scale tests OK")
