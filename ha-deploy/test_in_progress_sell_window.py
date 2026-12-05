"""Regression: extra plan must not drop an in-progress best-rate sell slot.

2026-08-17 18:40 extra_soc cancelled 18:30-19:00 at 26.4p (halfway through)
and rewrote the overlay to 20:00-20:30 at 18.0p.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


surplus = _load("live_surplus", HERE / "live_surplus.py")


def _mins(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def test_keep_started_26p_slot_at_1840():
    """18:30-19:00 is still open at 18:40 — keep the original half-hour."""
    kept = surplus.keep_started_export_slot(
        _mins("18:30"), _mins("19:00"), _mins("18:40")
    )
    assert kept == (_mins("18:30"), _mins("19:00")), kept


def test_drop_slot_only_when_end_has_passed():
    assert (
        surplus.keep_started_export_slot(
            _mins("18:30"), _mins("19:00"), _mins("19:00")
        )
        is None
    )
    assert (
        surplus.keep_started_export_slot(
            _mins("18:30"), _mins("19:00"), _mins("18:00")
        )
        == (_mins("18:30"), _mins("19:00"))
    )


def test_1840_picker_still_prefers_26p_over_2000():
    """Same eligible set the live extra_soc saw, minus the illegal next-HH clamp."""
    now_m = _mins("18:40")
    slots = [
        ("18:30", "19:00", 0.2636),
        ("19:00", "19:30", 0.1710),
        ("19:30", "20:00", 0.1650),
        ("20:00", "20:30", 0.1802),
        ("20:30", "21:00", 0.1550),
    ]
    eligible = []
    for start, end, rate in slots:
        kept = surplus.keep_started_export_slot(_mins(start), _mins(end), now_m)
        if kept is None:
            continue
        eligible.append((kept[0], kept[1], rate))
    assert eligible[0][:2] == (_mins("18:30"), _mins("19:00"))
    best = max(eligible, key=lambda s: s[2])
    assert best[2] == 0.2636
    assert best[0] == _mins("18:30")


def test_extra_soc_skipped_inside_armed_export_window():
    assert surplus.extra_soc_skip_reason(in_export_window=True) == "in_export_window"
    assert surplus.extra_soc_skip_reason(in_export_window=False) is None


def test_armed_export_window_at_1840():
    now = __import__("datetime").datetime(2026, 8, 17, 18, 40, tzinfo=__import__("datetime").timezone.utc)
    assert surplus.armed_export_window_now(
        enabled=True,
        valid_date="2026-08-17",
        start="18:30:00",
        end="19:00:00",
        now=now,
    )
    assert not surplus.armed_export_window_now(
        enabled=True,
        valid_date="2026-08-17",
        start="20:00:00",
        end="20:30:00",
        now=now,
    )


def test_planner_no_longer_clamps_started_slot():
    src = (HERE / "live_planner.py").read_text(encoding="utf-8")
    assert "Clamp start to next full half-hour" not in src
    assert "keep_started_export_slot" in src
    assert "extra_soc skipped" in src
    lf = HERE / "live_planner_lf.py"
    if lf.exists():
        lf_src = lf.read_text(encoding="utf-8")
        assert "Clamp start to next full half-hour" not in lf_src


def test_all_extras_skipped_in_live_export_or_charge():
    assert (
        surplus.extra_live_window_skip_reason(
            in_export_window=True, in_charge_window=False
        )
        == "in_export_window"
    )
    assert (
        surplus.extra_live_window_skip_reason(
            in_export_window=False, in_charge_window=True
        )
        == "in_charge_window"
    )
    assert (
        surplus.extra_live_window_skip_reason(
            in_export_window=False, in_charge_window=False
        )
        is None
    )


def test_armed_charge_window_mid_slot():
    now = __import__("datetime").datetime(
        2026, 8, 18, 2, 40, tzinfo=__import__("zoneinfo").ZoneInfo("Europe/London")
    )
    assert surplus.armed_charge_window_now(
        enabled=True,
        valid_date="2026-08-18",
        start="02:00:00",
        end="04:00:00",
        now=now,
    )
    assert not surplus.armed_charge_window_now(
        enabled=True,
        valid_date="2026-08-18",
        start="02:00:00",
        end="04:00:00",
        now=now.replace(hour=4, minute=0),
    )


def test_v3_keeps_in_progress_export_at_1840():
    val = _load("live_validator", HERE / "live_validator.py")
    now = __import__("datetime").datetime(
        2026, 8, 17, 18, 40, tzinfo=__import__("zoneinfo").ZoneInfo("Europe/London")
    )
    plan = {
        "mode": "export",
        "export": {"enabled": True, "start": "18:30", "end": "19:00", "kwh": 3.0},
        "charge": {"enabled": False},
        "actions": [],
        "meta": {},
    }
    out, errors, rules = val.v3_window_shape(plan, {}, now=now)
    assert not any("FORCE_HOLD" in r for r in rules), (errors, rules)
    assert out["export"]["start"] == "18:30"
    assert out["export"]["end"] == "19:00"
    assert not errors


def test_v3_drops_export_only_after_end():
    val = _load("live_validator", HERE / "live_validator.py")
    now = __import__("datetime").datetime(
        2026, 8, 17, 19, 0, tzinfo=__import__("zoneinfo").ZoneInfo("Europe/London")
    )
    plan = {
        "mode": "export",
        "export": {"enabled": True, "start": "18:30", "end": "19:00", "kwh": 3.0},
        "charge": {"enabled": False},
        "actions": [],
        "meta": {},
    }
    out, errors, rules = val.v3_window_shape(plan, {}, now=now)
    assert any("FORCE_HOLD" in r for r in rules)
    assert out["export"].get("enabled") is False


def test_pin_live_export_blocks_hold_and_worse_later_slot():
    now_m = _mins("18:40")
    assert surplus.should_pin_live_window(
        armed_now=True, want_arm=False, new_start=None, new_end=None, now_m=now_m
    )
    assert surplus.should_pin_live_window(
        armed_now=True,
        want_arm=True,
        new_start="20:00",
        new_end="20:30",
        now_m=now_m,
    )
    # Rev 53: pin whenever export is live — do not rewrite start/end
    # even if the new candidate still covers now.
    assert surplus.should_pin_live_window(
        armed_now=True,
        want_arm=True,
        new_start="18:30",
        new_end="19:00",
        now_m=now_m,
    )
    assert not surplus.should_pin_live_window(
        armed_now=False, want_arm=False, new_start=None, new_end=None, now_m=now_m
    )


if __name__ == "__main__":
    test_keep_started_26p_slot_at_1840()
    test_drop_slot_only_when_end_has_passed()
    test_1840_picker_still_prefers_26p_over_2000()
    test_extra_soc_skipped_inside_armed_export_window()
    test_armed_export_window_at_1840()
    test_planner_no_longer_clamps_started_slot()
    test_all_extras_skipped_in_live_export_or_charge()
    test_armed_charge_window_mid_slot()
    test_v3_keeps_in_progress_export_at_1840()
    test_v3_drops_export_only_after_end()
    test_pin_live_export_blocks_hold_and_worse_later_slot()
    print("ok")
