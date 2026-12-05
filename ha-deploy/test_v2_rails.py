"""v2 rails — invariants only; F-01 refuse when Intent would change."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date, datetime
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


facts_m = _load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")
policy = _load("policy", HERE / "live_policy.py")
rails = _load("rails", HERE / "live_rails.py")


def _facts():
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "power": {"p_charge_kw": 8.0, "p_export_kw": 8.0},
        "rates": {},
        "pv": {},
        "surplus": {},
        "constraints": {},
        "derived": {},
    }
    return facts_m.build_facts(ctx, now=datetime(2026, 9, 4, 12, 0, tzinfo=TZ))


def test_pass_through_hold():
    f = _facts()
    intent = policy.hold_intent("hold", facts=f)
    r = rails.apply(intent, f)
    assert r.ok
    assert not r.changed
    assert not r.refuse_actuate


def test_f01_refuse_when_keep_below_floor():
    f = _facts()
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("17:30", "19:00", "2026-09-04", kwh=4.0, kind="sell"),
        keep_soc=10,
        reasons=["sell"],
        plan={"mode": "export"},
    )
    r = rails.apply(intent, f)
    assert r.changed
    assert r.refuse_actuate
    assert r.ok is False
    assert any("F-01" in n for n in r.notes)


def test_charge_in_peak_rejected():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "16:00", "18:00", "2026-09-04", kwh=8.0, soc_end=90, kind="cover"
        ),
        keep_soc=20,
        reasons=["peak fill"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.charge is None


def test_fill_bridge_allows_100():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "09:00",
            "12:00",
            "2026-09-04",
            kwh=8.0,
            soc_end=93,
            kind="fill_bridge",
            avg_import=-0.01,
        ),
        keep_soc=20,
        reasons=["fill"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.ok, r.notes
    assert not r.refuse_actuate
    assert r.intent.charge.soc_end == 93


def test_d18_refill_allows_100_without_avg():
    """Missing slot avg must not F-01-refuse a D18 100% refill (and its sell)."""
    f = _facts()
    intent = policy.Intent(
        mode="export_and_charge",
        sell=policy.Window("17:30", "19:00", "2026-09-04", kwh=4.0, keep_soc=23, kind="sell"),
        charge=policy.Window(
            "09:00",
            "12:00",
            "2026-09-05",
            kwh=8.0,
            soc_end=93,
            kind="d18_refill",
        ),
        keep_soc=23,
        reasons=["d18"],
        plan={"mode": "export_and_charge"},
    )
    r = rails.apply(intent, f)
    assert not r.refuse_actuate, r.notes
    assert r.intent.charge.soc_end == 93


def test_cover_charge_ceiling_90():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "09:00",
            "11:00",
            "2026-09-04",
            kwh=6.0,
            soc_end=100,
            kind="cover",
            avg_import=0.12,
        ),
        keep_soc=20,
        reasons=["cover"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.charge.soc_end == 90


def test_dst_fold_rejected():
    f = _facts()
    # last Sunday Oct 2026 is 25 Oct
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "01:00", "02:30", "2026-10-25", kwh=4.0, soc_end=40, kind="hole"
        ),
        keep_soc=20,
        reasons=["dst"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert any("DST" in n for n in r.notes)


def test_dst_wrap_sell_that_misses_fold_is_kept():
    """17:30–00:30 does not overlap 01:00–02:00 — do not blanket-reject wraps."""
    f = _facts()
    intent = policy.Intent(
        mode="export",
        sell=policy.Window(
            "17:30", "00:30", "2026-10-25", kwh=4.0, keep_soc=23, kind="sell"
        ),
        keep_soc=23,
        reasons=["dst wrap sell"],
        plan={"mode": "export"},
    )
    r = rails.apply(intent, f)
    assert r.intent.sell is not None
    assert r.intent.sell.start == "17:30"
    assert not any("DST" in n for n in r.notes)


def test_dst_saturday_wrap_hits_sunday_fold():
    """23:30–06:00 dated Sat 24 Oct runs through the repeated 01:00 on Sun 25 Oct."""
    assert rails.dst_fold_day("23:30", "06:00", date(2026, 10, 24)) == date(2026, 10, 25)
    assert rails.dst_fold_day("23:30", "05:00", date(2026, 10, 24)) == date(2026, 10, 25)
    # Sunday night into Monday is the next night, not the fold.
    assert rails.dst_fold_day("23:30", "06:00", date(2026, 10, 25)) is None
    assert rails.dst_fold_day("17:30", "00:30", date(2026, 10, 24)) is None
    assert rails.dst_fold_day("01:00", "02:30", date(2026, 10, 25)) == date(2026, 10, 25)


def test_dst_clip_then_rails_keeps_after_fold_piece():
    """Saturday wrap clips to Sunday 02:00–end, and that piece passes the rail."""
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-10-24", kwh=8.0, soc_end=90, kind="cover"
        ),
        keep_soc=20,
        reasons=["dst wrap charge"],
        plan={"mode": "charge", "charge": {"start": "23:30", "end": "06:00"}},
    )
    policy.apply_dst_clip(intent, f)
    assert intent.charge is not None
    assert intent.charge.start == "02:00"
    assert intent.charge.end == "06:00"
    assert intent.charge.date == "2026-10-25"
    r = rails.apply(intent, f)
    assert r.intent.charge is not None
    assert r.intent.charge.start == "02:00"
    assert r.intent.charge.end == "06:00"
    assert r.intent.charge.date == "2026-10-25"
    assert not any("DST" in n for n in r.notes)
    assert not r.refuse_actuate


def test_dst_sunday_night_wrap_is_kept():
    """23:30–06:00 dated the fold Sunday is Sunday night, after the repeated hour."""
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-10-25", kwh=8.0, soc_end=90, kind="cover"
        ),
        keep_soc=20,
        reasons=["sunday night"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is not None
    assert r.intent.charge.start == "23:30"
    assert not any("DST" in n for n in r.notes)
    assert not r.refuse_actuate


def test_dst_wrap_charge_that_hits_fold_is_rejected():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-10-24", kwh=8.0, soc_end=90, kind="cover"
        ),
        keep_soc=20,
        reasons=["dst wrap charge"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is None
    assert any("DST" in n for n in r.notes)


def test_sell_charge_overlap_refuses():
    f = _facts()
    intent = policy.Intent(
        mode="export_and_charge",
        sell=policy.Window("21:00", "22:00", "2026-09-04", kwh=3.0, kind="sell"),
        charge=policy.Window(
            "20:30", "22:00", "2026-09-04", kwh=4.0, soc_end=40, kind="hole"
        ),
        keep_soc=20,
        reasons=["overlap"],
        plan={"mode": "export_and_charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.charge is None
    assert any("overlap" in n for n in r.notes)


def test_wrap_charge_starting_in_peak_rejected():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "18:00", "06:00", "2026-09-04", kwh=8.0, soc_end=40, kind="hole"
        ),
        keep_soc=20,
        reasons=["wrap peak"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.charge is None
    assert any("16:00–20:00" in n for n in r.notes)


def test_wrap_overnight_charge_passes_when_kwh_fits():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-09-04", kwh=20.0, soc_end=40, kind="hole"
        ),
        keep_soc=20,
        reasons=["wrap"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.ok, r.notes
    assert not r.refuse_actuate
    assert r.intent.charge.start == "23:30"


def test_wrap_overnight_kwh_is_capped():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-09-04", kwh=80.0, soc_end=40, kind="hole"
        ),
        keep_soc=20,
        reasons=["wrap"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate  # kWh clamp is a material change
    assert r.intent.charge is not None
    # 6.5 h × 8 kW × 0.95 = 49.4
    assert r.intent.charge.kwh <= 49.4 + 0.01


def test_wrap_sell_yesterday_still_live_after_midnight():
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T01:15:00+01:00"
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("22:00", "06:00", "2026-09-07", kwh=8.0, kind="sell"),
        keep_soc=23,
        reasons=["wrap live"],
        plan={"mode": "export"},
    )
    r = rails.apply(intent, f)
    assert r.intent.sell is not None, r.notes
    assert r.intent.sell.start == "22:00"
    assert not r.refuse_actuate


def test_past_non_wrap_charge_stripped():
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T07:15:00+01:00"
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("20:00", "21:00", "2026-09-07", kwh=3.0, soc_end=40, kind="cover"),
        keep_soc=20,
        reasons=["stale cover"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is None
    assert r.refuse_actuate
    assert any("past" in n for n in r.notes)


def test_wrap_charge_yesterday_still_live_after_midnight():
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T01:15:00+01:00"
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("23:30", "06:00", "2026-09-07", kwh=8.0, soc_end=90, kind="cover"),
        keep_soc=20,
        reasons=["wrap live"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is not None, r.notes
    assert r.intent.charge.start == "23:30"
    assert not r.refuse_actuate


def test_yesterday_i16_restamp_charge_is_not_past():
    """I16 00:00–06:00 dated yesterday is still the morning fill at 00:10."""
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T00:10:00+01:00"
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "00:00", "06:00", "2026-09-07", kwh=8.0, soc_end=100, kind="fill_bridge"
        ),
        keep_soc=20,
        reasons=["i16 restamp"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is not None, r.notes
    assert r.intent.charge.start == "00:00"
    assert r.intent.charge.end == "06:00"
    assert not r.refuse_actuate
    leftover = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "00:00", "16:00", "2026-09-07", kwh=8.0, soc_end=90, kind="cover"
        ),
        keep_soc=20,
        reasons=["leftover all-day"],
        plan={"mode": "charge"},
    )
    dropped = rails.apply(leftover, f)
    assert dropped.intent.charge is None
    assert dropped.refuse_actuate
    assert any("past" in n for n in dropped.notes)


def test_yesterday_i16_restamp_sell_is_not_past():
    """I16 00:00–00:30 dated yesterday is still the morning sell at 00:10."""
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T00:10:00+01:00"
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("00:00", "00:30", "2026-09-07", kwh=2.0, kind="sell"),
        keep_soc=23,
        reasons=["i16 restamp"],
        plan={"mode": "export"},
    )
    r = rails.apply(intent, f)
    assert r.intent.sell is not None, r.notes
    assert r.intent.sell.start == "00:00"
    assert not r.refuse_actuate


def test_two_day_old_wrap_charge_is_past_after_midnight():
    """A wrap older than yesterday is dead even in the morning piece."""
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T00:10:00+01:00"
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("23:30", "06:00", "2026-09-06", kwh=8.0, soc_end=90, kind="cover"),
        keep_soc=20,
        reasons=["stale wrap"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is None
    assert r.refuse_actuate
    assert any("past" in n for n in r.notes)


def test_two_day_old_wrap_sell_is_past_after_midnight():
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T00:10:00+01:00"
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("17:30", "00:30", "2026-09-06", kwh=8.0, kind="sell"),
        keep_soc=23,
        reasons=["stale wrap"],
        plan={"mode": "export"},
    )
    r = rails.apply(intent, f)
    assert r.intent.sell is None
    assert r.refuse_actuate
    assert any("past" in n for n in r.notes)


def test_yesterday_wrap_sell_is_past_next_evening():
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T17:35:00+01:00"
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("17:30", "00:30", "2026-09-07", kwh=8.0, kind="sell"),
        keep_soc=23,
        reasons=["leftover wrap"],
        plan={"mode": "export"},
    )
    r = rails.apply(intent, f)
    assert r.intent.sell is None
    assert r.refuse_actuate
    assert any("past" in n for n in r.notes)


def test_yesterday_wrap_charge_is_past_next_evening():
    f = _facts()
    f.today = "2026-09-08"
    f.now_iso = "2026-09-08T23:35:00+01:00"
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("23:30", "06:00", "2026-09-07", kwh=8.0, soc_end=90, kind="cover"),
        keep_soc=20,
        reasons=["leftover wrap"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is None
    assert r.refuse_actuate
    assert any("past" in n for n in r.notes)


def test_bms_slice_may_touch_peak():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "16:00", "16:30", "2026-09-04", kwh=2.0, soc_end=28, kind="bms_slice"
        ),
        keep_soc=20,
        reasons=["D30 too late"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is not None, r.notes
    assert r.intent.charge.kind == "bms_slice"
    assert not r.refuse_actuate


def test_dateless_wrap_charge_overlaps_dated_wrap_sell():
    """C10: null/empty charge date must not miss a dated wrap sell."""
    f = _facts()
    sell = policy.Window("17:30", "00:30", "2026-09-07", kwh=8.0, kind="sell")
    dated = policy.Window(
        "23:30", "06:00", "2026-09-07", kwh=8.0, soc_end=90, kind="cover"
    )
    empty = policy.Window("23:30", "06:00", "", kwh=8.0, soc_end=90, kind="cover")
    assert rails._windows_overlap(sell, dated)
    assert rails._windows_overlap(sell, empty)
    intent = policy.Intent(
        mode="export_and_charge",
        sell=sell,
        charge=empty,
        keep_soc=23,
        reasons=["dateless wrap"],
        plan={"mode": "export_and_charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.charge is None
    assert any("overlap" in n for n in r.notes)


def test_wrap_sell_overlaps_tomorrow_charge():
    f = _facts()
    intent = policy.Intent(
        mode="export_and_charge",
        sell=policy.Window("22:00", "06:00", "2026-09-04", kwh=8.0, kind="sell"),
        charge=policy.Window(
            "00:30", "04:30", "2026-09-05", kwh=8.0, soc_end=40, kind="d18_refill"
        ),
        keep_soc=20,
        reasons=["wrap overlap"],
        plan={"mode": "export_and_charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.charge is None
    assert any("overlap" in n for n in r.notes)


def test_tonight_wrap_sell_does_not_overlap_tomorrow_wrap_charge():
    """Sell 17:30–00:30 tonight ends 00:30 tomorrow; tomorrow's 23:30–06:00 is the next night."""
    sell = policy.Window("17:30", "00:30", "2026-09-07", kwh=8.0, kind="sell")
    charge = policy.Window(
        "23:30", "06:00", "2026-09-08", kwh=8.0, soc_end=100, kind="fill_bridge"
    )
    assert not rails._windows_overlap(sell, charge)
    f = _facts()
    intent = policy.Intent(
        mode="export_and_charge",
        sell=sell,
        charge=charge,
        keep_soc=23,
        reasons=["independent nights"],
        plan={"mode": "export_and_charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.sell is not None
    assert r.intent.charge is not None
    assert not r.refuse_actuate


def test_i16_yesterday_overlaps_today_i16_and_wrap_morning():
    """I16 00:00–end dated yesterday occupies *this* morning — C10 must fire."""
    today = "2026-09-08"
    chg = policy.Window(
        "00:00", "06:00", "2026-09-07", kwh=8.0, soc_end=100, kind="fill_bridge"
    )
    sell_today = policy.Window("00:00", "00:30", today, kwh=2.0, kind="sell")
    assert rails._windows_overlap(sell_today, chg, today=today)
    wrap_yday = policy.Window("17:30", "00:30", "2026-09-07", kwh=2.0, kind="sell")
    assert rails._windows_overlap(wrap_yday, chg, today=today)
    wrap_tonight = policy.Window("17:30", "00:30", today, kwh=2.0, kind="sell")
    assert not rails._windows_overlap(wrap_tonight, chg, today=today)
    leftover = policy.Window(
        "00:00", "16:00", "2026-09-07", kwh=8.0, soc_end=90, kind="cover"
    )
    assert not rails._windows_overlap(sell_today, leftover, today=today)
    f = _facts()
    f.today = today
    f.now_iso = "2026-09-08T00:10:00+01:00"
    intent = policy.Intent(
        mode="export_and_charge",
        sell=sell_today,
        charge=chg,
        keep_soc=23,
        reasons=["i16 both sides"],
        plan={"mode": "export_and_charge"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.charge is None
    assert any("overlap" in n for n in r.notes)


def test_tonight_wrap_charge_does_not_overlap_tomorrow_wrap_sell():
    """Charge 23:30–06:00 tonight ends 06:00 tomorrow; tomorrow's 17:30–00:30 is later."""
    sell = policy.Window("17:30", "00:30", "2026-09-08", kwh=8.0, kind="sell")
    charge = policy.Window(
        "23:30", "06:00", "2026-09-07", kwh=8.0, soc_end=90, kind="d18_refill"
    )
    assert not rails._windows_overlap(sell, charge)


def test_wrap_cover_ceiling_is_90_kind_only():
    """Cover kind never gets 100 even if slots are ≤0. Ceiling trusts kind."""
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-09-04", kwh=8.0, soc_end=100, kind="cover"
        ),
        keep_soc=20,
        reasons=["wrap cover"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is not None
    assert r.intent.charge.soc_end == 90
    assert r.refuse_actuate


def test_wrap_fill_bridge_keeps_100():
    f = _facts()
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-09-04", kwh=8.0, soc_end=93, kind="fill_bridge"
        ),
        keep_soc=20,
        reasons=["wrap fill"],
        plan={"mode": "charge"},
    )
    r = rails.apply(intent, f)
    assert r.intent.charge is not None
    assert r.intent.charge.soc_end == 93
    assert not r.refuse_actuate


def test_hh_grid_required():
    f = _facts()
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("17:10", "19:00", "2026-09-04", kwh=3.0, kind="sell"),
        keep_soc=23,
        reasons=["bad hh"],
        plan={"mode": "export"},
    )
    r = rails.apply(intent, f)
    assert r.refuse_actuate
    assert r.intent.sell is None
