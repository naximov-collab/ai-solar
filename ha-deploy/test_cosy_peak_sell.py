"""Cosy peak export (15 Nov 2026): 16:00-19:00 battery sell on Agile Outgoing.

Run: python -m pytest ha-deploy/test_cosy_peak_sell.py
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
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
_load("efficiency", HERE / "live_efficiency.py")
_load("limits", HERE / "live_limits.py")
_load("trajectory", HERE / "live_trajectory.py")
_load("packager", HERE / "live_packager.py")
_load("validator", HERE / "live_validator.py")
policy = _load("policy", HERE / "live_policy.py")
_load("flux_policy", HERE / "live_flux_policy.py")
cosy = _load("cosy_policy", HERE / "live_cosy_policy.py")
rails = _load("rails", HERE / "live_rails.py")

CAP = 32.0
DAY = datetime(2026, 11, 16, tzinfo=TZ)


def _facts(now: datetime, soc: float, *, export_peak: float | None = 0.33, export_off: float | None = 0.19,
           load_hh: float = 0.8, pv_hh: float = 0.0, gates: dict | None = None, live: dict | None = None,
           p_export: float = 5.0):
    slots = []
    t = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
    end = (now + timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    i = 0
    while t < end:
        m = t.hour * 60 + t.minute
        b = cosy.band(m)
        exp = export_peak if 16 * 60 <= m < 19 * 60 else export_off
        if t.date() != now.date() and now.hour < 16:
            exp = None  # tomorrow's Agile Outgoing prices are published at about 16:00
        slots.append(facts_m.Slot(
            index=i, start_utc=t.timestamp(), start_local=t.strftime("%H:%M"),
            day="today" if t.date() == now.date() else "tomorrow",
            import_p=cosy.DEFAULT_IMPORT_GBP[b], export_p=exp,
            pv_exp_kwh=pv_hh if 9 * 60 <= m < 15 * 60 else 0.0, load_kwh=load_hh,
        ))
        t += timedelta(minutes=30)
        i += 1
    return SimpleNamespace(
        now_iso=now.isoformat(), today=now.date().isoformat(), slots=slots, soc_pct=soc,
        energy_kwh=CAP * soc / 100.0, capacity_kwh=CAP, p_charge_kw=5.0, p_export_kw=p_export,
        soc_valid=True, floor_pct=20.0, gates=gates if gates is not None else {"charge_enabled": True, "export_enabled": True},
        data_quality={}, ctx={}, live_windows=live or {}, trigger="test",
    )


def _at(h: int, m: int = 0) -> datetime:
    return DAY.replace(hour=h, minute=m)


def _win(intent, name: str) -> dict:
    return next(w for w in intent.meta["cosy_windows"] if w["name"] == name)


def test_morning_plan_fills_for_the_peak_and_books_a_sell():
    it = cosy.decide(_facts(_at(8), 50.0))
    assert it.sell is not None and it.sell.kind == "sell"
    assert "16:00" <= it.sell.start < it.sell.end <= "19:00"
    assert it.sell.end == "19:00"  # placed late: it ends with the profitable run
    assert it.sell.kwh >= cosy.SELL_MIN_KWH
    assert it.sell.keep_soc >= 20.0
    w13 = _win(it, "13:00")
    assert w13["boost_kwh"] > w13["need_chain_kwh"]  # filled above the house need
    # 5 kW x 3 h is all the window can add from the level the morning leaves.
    assert w13["target_kwh"] > w13["need_chain_kwh"] or w13["target_kwh"] >= w13["e_start_kwh"] + w13["max_add_kwh"] - 0.01
    assert it.meta["cosy_walk"]["peak_import_kwh"] == 0.0
    assert it.meta["cosy_walk"]["min_kwh"] >= CAP * 0.18 - 1e-6
    assert it.mode == "export_and_charge"
    assert it.reasons[0].startswith("Cosy: sell ")


def test_night_plan_prefills_so_the_battery_is_full_at_16():
    it = cosy.decide(_facts(_at(3, 30), 45.0))
    w04, w13 = _win(it, "04:00"), _win(it, "13:00")
    assert w04["boost_kwh"] > w04["need_chain_kwh"]
    assert w04["target_kwh"] > w04["need_chain_kwh"]
    assert w13["target_pct"] > 90.0
    assert it.sell is not None and it.sell.kwh > 5.0
    assert w04["feasible"] and w13["feasible"]


def test_house_cover_is_unchanged_by_the_sell():
    f = _facts(_at(8), 50.0)
    with_sell = cosy.decide(f)
    cosy.PEAK_SELL_ENABLED = False
    try:
        without = cosy.decide(_facts(_at(8), 50.0))
    finally:
        cosy.PEAK_SELL_ENABLED = True
    assert without.sell is None
    for a, b in zip(with_sell.meta["cosy_windows"], without.meta["cosy_windows"]):
        assert a["name"] == b["name"]
        assert a["need_kwh"] == b["need_kwh"]
        assert a["need_chain_kwh"] == b["need_chain_kwh"]
        assert a["feasible"] == b["feasible"]
        assert a["target_kwh"] >= b["target_kwh"] - 1e-6 or a["name"] == "22:00"


def test_flat_outgoing_price_never_sells_and_changes_nothing():
    f = _facts(_at(8), 50.0, export_peak=0.12, export_off=0.12)
    it = cosy.decide(f)
    assert it.sell is None
    assert it.meta["cosy_sell"]["why"] == "no_profitable_export_price"
    cosy.PEAK_SELL_ENABLED = False
    try:
        base = cosy.decide(_facts(_at(8), 50.0, export_peak=0.12, export_off=0.12))
    finally:
        cosy.PEAK_SELL_ENABLED = True
    assert [w["target_kwh"] for w in it.meta["cosy_windows"]] == [w["target_kwh"] for w in base.meta["cosy_windows"]]


def test_missing_export_prices_fail_closed():
    it = cosy.decide(_facts(_at(8), 50.0, export_peak=None, export_off=None))
    assert it.sell is None
    assert all(w["boost_kwh"] == w["need_chain_kwh"] for w in it.meta["cosy_windows"])


def test_export_gate_off_means_no_sell_and_no_extra_fill():
    it = cosy.decide(_facts(_at(8), 50.0, gates={"charge_enabled": True, "export_enabled": False}))
    assert it.sell is None
    assert all(w["boost_kwh"] == w["need_chain_kwh"] for w in it.meta["cosy_windows"])


def test_in_peak_sell_keeps_the_house_covered_to_22():
    now = _at(16, 10)
    f = _facts(now, 97.0)
    it = cosy.decide(f)
    s = it.meta["cosy_sell"]
    assert it.sell is not None
    # Sold energy never exceeds the export limit over the window (rails convention).
    hours = (datetime.fromisoformat(s["end"]) - now).total_seconds() / 3600.0
    assert it.sell.kwh <= 5.0 * hours * cosy.ETA_DISCHARGE + 1e-6
    # After the sell the walk still reaches 22:00 without leaning on the grid.
    walk = it.meta["cosy_walk"]
    assert walk["peak_import_kwh"] == 0.0
    assert walk["short_kwh"]["standard"] == 0.0
    assert walk["min_kwh"] >= CAP * 0.20 - 1e-6
    # Keep level = cover from the sell end to 22:00 on the 20 % floor, plus the margin.
    evening = 6 * 0.8 / cosy.ETA_DISCHARGE
    assert s["keep_kwh"] >= CAP * 0.20 + evening + cosy.SELL_MARGIN_KWH - 0.01
    res = rails.apply(it, f)
    assert res.intent.sell is not None
    assert not [n for n in res.notes if "sell" in n]


def test_low_battery_at_the_peak_does_not_sell():
    it = cosy.decide(_facts(_at(16, 10), 45.0))
    assert it.sell is None
    assert it.meta["cosy_sell"]["why"] in ("reserve_leaves_nothing_to_sell",
                                           "house_cover_to_22:00_needs_the_whole_battery")


def test_live_sell_keeps_its_start():
    now = _at(17, 40)
    live = {"sell": {"helper_on": True, "start": "16:30", "end": "19:00", "date": now.date().isoformat(), "keep_soc": 45}}
    it = cosy.decide(_facts(now, 75.0, live=live))
    assert it.sell is not None
    assert (it.sell.start, it.sell.end) == ("16:30", "19:00")


def test_only_the_profitable_half_hours_are_sold():
    f = _facts(_at(15), 95.0)
    for s in f.slots:
        t = datetime.fromtimestamp(s.start_utc, TZ)
        if t.date() == DAY.date() and t.hour == 16:
            s.export_p = 0.15  # 16:00-17:00 does not beat the refill
    it = cosy.decide(f)
    assert it.sell is not None and it.sell.start >= "17:00" and it.sell.end == "19:00"


def test_prefill_does_not_push_the_morning_sun_to_the_grid():
    now = _at(22, 5) - timedelta(days=1)
    sunny = cosy.decide(_facts(now, 40.0, pv_hh=2.5, export_peak=0.33))
    dull = cosy.decide(_facts(now, 40.0, pv_hh=0.0, export_peak=0.33))
    w_s = next(w for w in sunny.meta["cosy_windows"] if w["name"] == "04:00")
    w_d = next(w for w in dull.meta["cosy_windows"] if w["name"] == "04:00")
    assert w_s["boost_kwh"] < w_d["boost_kwh"]
