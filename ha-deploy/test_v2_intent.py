"""v2 Intent — decide() composes once; no post-rail mutation."""
from __future__ import annotations

import importlib.util
import sys

import pytest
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


facts_m = _load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")
_load("packager", HERE / "live_packager.py")
_load("validator", HERE / "live_validator.py")
policy = _load("policy", HERE / "live_policy.py")


def _now():
    return datetime(2026, 9, 4, 16, 10, tzinfo=TZ)


def _slot(start: str, rate: float) -> dict:
    h, m = [int(x) for x in start.split(":")]
    end_m = h * 60 + m + 30
    return {
        "gbp_per_kwh": rate,
        "start": start,
        "end": f"{end_m // 60:02d}:{end_m % 60:02d}",
    }


def _ctx(**kw):
    ctx = {
        "battery": {
            "soc_pct": 80.0,
            "energy_kwh": 25.6,
            "capacity_kwh": 32.0,
            "spare_exportable_kwh": 8.0,
            "soc_valid": True,
            "arbitrage_keep_soc_pct": 23.0,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0, "ok": True},
        "rates": {
            "export_remaining_today": [
                _slot("17:30", 0.26),
                _slot("18:00", 0.24),
                _slot("18:30", 0.22),
            ],
            "tomorrow_import": [
                _slot("09:00", -0.01),
                _slot("09:30", -0.02),
                _slot("10:00", -0.01),
                _slot("10:30", -0.01),
                _slot("11:00", -0.01),
                _slot("11:30", -0.01),
                _slot("12:00", -0.01),
                _slot("12:30", -0.01),
                _slot("13:00", -0.01),
                _slot("13:30", -0.01),
                _slot("14:00", -0.01),
                _slot("14:30", -0.01),
            ],
            "import_remaining_today": [],
            "tomorrow_refill": {
                "refill_strength": 0.9,
                "negative_refill_potential_kwh": 20.0,
                "charge_eff": 0.95,
            },
            "export_stats_remaining": {"count": 3},
        },
        "pv": {"tomorrow_kwh": 12.0, "remaining_today_kwh": 1.0, "ok": True},
        "surplus": {
            "prefer_negative_arbitrage": False,
            "any_surplus_clears": False,
            "pv_balance": {"sellable_surplus_kwh": 8.0, "horizon_ok": True},
            "load_forecast": {"profile_kwh": [0.2] * 48},
            "agile_buy": {},
            "horizon_hole_charge": {},
        },
        "constraints": {"assumed_peak_import_gbp": 0.40, "hard_min_soc_pct": 20},
        "derived": {},
    }
    ctx.update(kw)
    return ctx


def test_missing_soc_end_pct_is_derived_from_kwh():
    ctx = _ctx()
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    plan = {
        "mode": "charge",
        "export": {"enabled": False},
        "charge": {
            "enabled": True,
            "start": "11:30",
            "end": "13:30",
            "kwh": 8.0,
            "day": "today",
        },
        "meta": {},
    }
    intent = policy.intent_from_plan(plan, f)
    assert intent.charge is not None
    assert intent.charge.soc_end is not None
    # 80% + 8 kWh / 32 → 105% clipped to 100, else ~105→100. 25.6+8=33.6>32 → 100
    assert float(intent.charge.soc_end) >= 90


def test_hold_when_no_path():
    ctx = _ctx()
    ctx["battery"]["soc_pct"] = 90.0
    ctx["battery"]["energy_kwh"] = 28.8
    ctx["battery"]["spare_exportable_kwh"] = 0.0
    ctx["rates"]["export_remaining_today"] = []
    ctx["rates"]["tomorrow_import"] = [_slot(f"{h:02d}:00", 0.20) for h in range(12)]
    ctx["rates"]["tomorrow_refill"]["refill_strength"] = 0.0
    ctx["surplus"]["pv_balance"]["sellable_surplus_kwh"] = 0.0
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    intent = policy.decide(f)
    assert intent.mode == "hold"
    assert intent.keep_soc >= 20
    assert intent.ok
    assert intent.fingerprint


def test_d18_no_le0_cluster_does_not_invent_refill():
    """D18 constrain: prefer_arb without a real ≤0 cluster must not mint refill."""
    ctx = _ctx()
    ctx["surplus"]["prefer_negative_arbitrage"] = True
    ctx["surplus"]["arbitrage_mode"] = True
    ctx["surplus"]["sellable_arbitrage_kwh"] = 8.0
    ctx["rates"]["tomorrow_import"] = [
        _slot("09:00", 0.12),
        _slot("09:30", 0.11),
        _slot("10:00", 0.10),
        _slot("10:30", 0.09),
    ]
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    intent = policy.decide(f)
    assert intent.charge is None or intent.charge.kind != "d18_refill", intent.to_dict()
    assert "d18_refill" not in str(intent.charge.kind if intent.charge else "")


def test_d18_sell_and_tomorrow_charge():
    ctx = _ctx()
    ctx["surplus"]["prefer_negative_arbitrage"] = True
    ctx["surplus"]["arbitrage_mode"] = True
    ctx["surplus"]["sellable_arbitrage_kwh"] = 8.0
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    intent = policy.decide(f)
    assert intent.sell is not None, intent.reasons
    assert intent.sell.start == "17:30"
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.date == "2026-09-05"
    assert intent.charge.kind == "d18_refill"
    assert intent.mode == "export_and_charge"
    assert intent.keep_soc >= 20


def test_d18_keep_is_until_cheap_not_soc_end():
    """export.soc_end_pct is planned pack-after-kWh, not D18 until-cheap keep."""
    ctx = _ctx()
    ctx["surplus"]["prefer_negative_arbitrage"] = True
    ctx["surplus"]["arbitrage_mode"] = True
    ctx["surplus"]["sellable_arbitrage_kwh"] = 8.0
    ctx["battery"]["arbitrage_mode"] = True
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    intent = policy.decide(f)
    assert intent.sell is not None, intent.reasons
    assert float(intent.sell.kwh or 0) > 0
    planned_end = 100.0 * max(0.0, 25.6 - float(intent.sell.kwh)) / 32.0
    assert planned_end > 30
    assert intent.keep_soc >= 20, intent.to_dict()
    assert intent.sell.keep_soc == intent.keep_soc
    # Until-cheap keep (+1 kWh closed-loop buffer) is below pack-after-sell.
    assert intent.keep_soc < planned_end - 1


def test_weather_clip_keep_ignores_soc_end():
    ctx = _ctx()
    ctx["surplus"]["weather_bridge_active"] = True
    ctx["surplus"]["prefer_negative_arbitrage"] = False
    ctx["surplus"]["pv_balance"] = {
        "weather_bridge_active": True,
        "sellable_surplus_kwh": 2.0,
        "overnight_floor_kwh": 6.4,
        "weather_bridge": {"sellable_clip_kwh": 2.0},
    }
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    extras = dict(f.extras or {})
    extras["horizon"] = {
        "state": "ok",
        "p10_covers": False,
        "mean_covers": False,
        "days": 3,
    }
    extras["sellable_clip_kwh"] = 2.0
    extras["overnight_floor_kwh"] = 6.4
    f.extras = extras
    plan = {
        "mode": "export",
        "export": {
            "enabled": True,
            "start": "17:30",
            "end": "18:00",
            "kwh": 8.0,
            "soc_end_pct": 55.0,
        },
        "charge": {"enabled": False},
        "meta": {},
    }
    intent = policy.intent_from_plan(plan, f)
    # 25.6 − 2 clip, floored at 6.4 overnight → 23.6 kWh / 32 = 73.75%
    assert intent.keep_soc == pytest.approx(73.75, abs=0.1)


def test_today_le0_fill_toward_100():
    ctx = _ctx()
    ctx["battery"]["soc_pct"] = 40.0
    ctx["battery"]["energy_kwh"] = 12.8
    ctx["surplus"]["prefer_charge_horizon_hole"] = True
    ctx["surplus"]["weather_bridge_active"] = True
    ctx["surplus"]["agile_buy"] = {
        "fill_bridge": True,
        "window_day": "today",
        "charge_kwh": 18.0,
    }
    ctx["surplus"]["horizon_hole_charge"] = {"charge_kwh": 18.0}
    ctx["rates"]["export_remaining_today"] = []
    ctx["rates"]["tomorrow_import"] = [_slot(f"{h:02d}:00", 0.12) for h in range(12)]
    ctx["rates"]["import_remaining_today"] = [
        _slot("17:00", 0.02),  # after 16:10 — wait, 17:00 is in peak 16-20
        _slot("11:30", -0.009),
        _slot("12:00", -0.027),
        _slot("12:30", -0.020),
        _slot("13:00", -0.021),
        _slot("13:30", -0.026),
        _slot("14:00", -0.019),
        _slot("14:30", -0.024),
        _slot("15:00", -0.015),
    ]
    # 16:10 is after the fill window — use morning now
    now = datetime(2026, 9, 4, 10, 0, tzinfo=TZ)
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=now)
    intent = policy.decide(f)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "fill_bridge"
    assert float(intent.charge.soc_end or 0) >= 90
    # whole paid cluster, not one HH
    assert intent.charge.start != intent.charge.end


def test_pending_tomorrow_fill_becomes_charge_window():
    ctx = _ctx()
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    plan = {
        "mode": "hold",
        "why": "cover slice today, fill tomorrow",
        "export": {"enabled": False},
        "charge": {"enabled": False},
        "meta": {
            "pending_tomorrow_fill": {
                "start": "09:00",
                "end": "12:00",
                "kwh": 8.0,
                "avg_rate": -0.01,
                "date": "2026-09-05",
                "target": 100,
            }
        },
    }
    intent = policy.intent_from_plan(plan, f)
    assert intent.charge is not None
    assert intent.charge.start == "09:00"
    assert intent.charge.end == "12:00"
    assert intent.charge.date == "2026-09-05"
    assert intent.charge.kind == "fill_bridge"
    assert intent.mode == "charge"
    assert "pending_tomorrow_fill" in intent.reasons


def test_today_cover_keeps_tomorrow_pending_beside():
    """D29: a today cover-slice must not drop the tomorrow ≤0 fill."""
    ctx = _ctx()
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    plan = {
        "mode": "charge",
        "why": "today cover + tomorrow fill",
        "export": {"enabled": False},
        "charge": {
            "enabled": True,
            "start": "20:00",
            "end": "21:00",
            "kwh": 3.0,
            "soc_end_pct": 40,
            "avg_rate_gbp": 0.12,
            "day": "today",
        },
        "meta": {
            "pending_tomorrow_fill": {
                "start": "09:00",
                "end": "12:00",
                "kwh": 8.0,
                "avg_rate": -0.01,
                "date": "2026-09-05",
                "target": 100,
            }
        },
    }
    intent = policy.intent_from_plan(plan, f)
    assert intent.charge is not None
    assert intent.charge.start == "20:00"
    assert intent.pending_charge is not None
    assert intent.pending_charge.start == "09:00"
    assert intent.pending_charge.date == "2026-09-05"
    assert intent.pending_charge.kind == "fill_bridge"
    assert "pending_tomorrow_fill" in intent.reasons


def test_today_fill_wins_charge_over_lifted_tomorrow():
    """HOLD + tomorrow fill + later-today fill: today must be the charge slot."""
    ctx = _ctx()
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    plan = {
        "mode": "hold",
        "why": "cover wait — fills only",
        "export": {"enabled": False},
        "charge": {"enabled": False},
        "meta": {
            "pending_tomorrow_fill": {
                "start": "09:00",
                "end": "12:00",
                "kwh": 8.0,
                "avg_rate": -0.01,
                "date": "2026-09-05",
                "target": 100,
            },
            "pending_today_fill": {
                "start": "22:00",
                "end": "23:30",
                "kwh": 8.0,
                "avg_rate": -0.02,
                "date": "2026-09-04",
                "target": 100,
            },
        },
    }
    intent = policy.intent_from_plan(plan, f)
    assert intent.charge is not None
    assert intent.charge.start == "22:00"
    assert intent.charge.date == "2026-09-04"
    assert intent.pending_charge is not None
    assert intent.pending_charge.start == "09:00"
    assert intent.pending_charge.date == "2026-09-05"
    assert intent.mode == "charge"


def test_morning_today_fill_wins_charge_over_bms_at_0010():
    """D29 00:00–06:00 is already in-window at 00:10 — it must occupy charge, not sit behind D30."""
    ctx = _ctx()
    f = facts_m.build_facts(
        ctx, trigger="midnight_arm", now=datetime(2026, 9, 8, 0, 10, tzinfo=TZ)
    )
    plan = {
        "mode": "charge",
        "why": "D30 slice before cheap",
        "export": {"enabled": False},
        "charge": {
            "enabled": True,
            "start": "14:00",
            "end": "15:30",
            "kwh": 7.88,
            "soc_end_pct": 63.6,
            "avg_rate_gbp": 0.083,
            "day": "today",
            "date": "2026-09-08",
        },
        "meta": {
            "bms_floor_d30": True,
            "pending_today_fill": {
                "start": "00:00",
                "end": "06:00",
                "kwh": 8.0,
                "avg_rate": -0.02,
                "date": "2026-09-08",
                "target": 100,
            },
        },
    }
    intent = policy.intent_from_plan(plan, f)
    assert intent.charge is not None
    assert intent.charge.start == "00:00"
    assert intent.charge.end == "06:00"
    assert intent.charge.kind == "fill_bridge"
    assert intent.pending_charge is not None
    assert intent.pending_charge.start == "14:00"
    assert intent.pending_charge.kind == "bms_slice"


def test_bms_slice_keeps_today_fill_pending():
    """D30 slice + later-today ≤0 fill must both survive on the Intent."""
    ctx = _ctx()
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=datetime(2026, 9, 4, 7, 10, tzinfo=TZ))
    plan = {
        "mode": "charge",
        "why": "D30 slice before cheap",
        "export": {"enabled": False},
        "charge": {
            "enabled": True,
            "start": "08:00",
            "end": "08:30",
            "kwh": 2.0,
            "soc_end_pct": 28,
            "avg_rate_gbp": 0.22,
            "day": "today",
        },
        "meta": {
            "bms_floor_d30": True,
            "pending_today_fill": {
                "start": "22:00",
                "end": "23:30",
                "kwh": 8.0,
                "avg_rate": -0.02,
                "date": "2026-09-04",
                "target": 100,
            },
        },
    }
    intent = policy.intent_from_plan(plan, f)
    assert intent.charge is not None
    assert intent.charge.start == "08:00"
    assert intent.charge.kind == "bms_slice"
    assert intent.pending_charge is not None
    assert intent.pending_charge.start == "22:00"
    assert intent.pending_charge.kind == "fill_bridge"
    assert "pending_today_fill" in intent.reasons


def test_stamp_today_fill_from_start_m_flag():
    ctx = _ctx()
    ctx["surplus"]["agile_buy"] = {
        "pending_today_fill": True,
        "fill_start_m": 22 * 60,
        "charge_kwh": 8.0,
    }
    ctx["rates"]["import_remaining_today"] = [
        _slot("22:00", -0.02),
        _slot("22:30", -0.02),
        _slot("23:00", -0.01),
    ]
    now = datetime(2026, 9, 4, 7, 10, tzinfo=TZ)
    plan = {
        "mode": "charge",
        "export": {"enabled": False},
        "charge": {
            "enabled": True,
            "start": "08:00",
            "end": "08:30",
            "kwh": 2.0,
            "soc_end_pct": 28,
            "day": "today",
        },
        "meta": {"bms_floor_d30": True, "pending_today_fill": {"start_m": 22 * 60}},
    }
    out = policy.stamp_pending_today_fill(plan, ctx, now=now)
    fill = (out.get("meta") or {}).get("pending_today_fill")
    assert isinstance(fill, dict), out
    assert fill.get("start") == "22:00"
    assert float(fill.get("avg_rate") or 1) <= 0


def test_builders_still_stamp_pending_tomorrow_fill():
    """v1 hole-charge can return before the pending stamp; v2 still promotes."""
    ctx = _ctx()
    ctx["pv"]["horizon"] = {
        "days": [
            {
                "offset_days": 1,
                "raw_kwh": 6.0,
                "planned_kwh": 6.0,
                "estimate10_kwh": 3.0,
                "load_kwh": 18.0,
            },
            {
                "offset_days": 2,
                "raw_kwh": 5.0,
                "planned_kwh": 5.0,
                "estimate10_kwh": 2.0,
                "load_kwh": 18.0,
            },
        ]
    }
    ctx["surplus"]["weather_bridge_active"] = True
    ctx["surplus"]["prefer_charge_horizon_hole"] = False
    ctx["surplus"]["agile_buy"] = {
        "pending_tomorrow_fill": True,
        "charge_kwh": 8.0,
        "fill_bridge": False,
    }
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())

    def _hold_intent(_c):
        return policy.hold_intent("cover wait — no today charge", facts=f)

    intent = policy.decide(f, compose=_hold_intent)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "fill_bridge"
    assert intent.charge.date > f.today
    assert intent.mode == "charge"
    assert "pending_tomorrow_fill" in intent.reasons


def test_decide_today_cover_stamps_tomorrow_pending():
    """Builders that return a today cover must still keep tomorrow ≤0 beside it."""
    ctx = _ctx()
    ctx["pv"]["horizon"] = {
        "days": [
            {
                "offset_days": 1,
                "raw_kwh": 6.0,
                "planned_kwh": 6.0,
                "estimate10_kwh": 3.0,
                "load_kwh": 18.0,
            },
            {
                "offset_days": 2,
                "raw_kwh": 5.0,
                "planned_kwh": 5.0,
                "estimate10_kwh": 2.0,
                "load_kwh": 18.0,
            },
        ]
    }
    ctx["surplus"]["weather_bridge_active"] = True
    ctx["surplus"]["prefer_charge_horizon_hole"] = False
    ctx["surplus"]["agile_buy"] = {
        "pending_tomorrow_fill": True,
        "charge_kwh": 8.0,
        "fill_bridge": False,
    }
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())

    def _cover_intent(_c):
        return policy.Intent(
            mode="charge",
            charge=policy.Window(
                "20:00",
                "21:00",
                str(f.today)[:10],
                kwh=3.0,
                soc_end=40,
                kind="cover",
                day="today",
            ),
            keep_soc=20,
            reasons=["today cover-slice"],
            ok=True,
        )

    intent = policy.decide(f, compose=_cover_intent)
    assert intent.charge is not None
    assert intent.charge.start == "20:00"
    assert intent.pending_charge is not None, intent.to_dict()
    assert intent.pending_charge.date > f.today
    assert intent.pending_charge.kind == "fill_bridge"
    assert "pending_tomorrow_fill" in intent.reasons


def test_decide_today_fill_beats_lifted_tomorrow():
    """Builders HOLD + both fill flags: today fill is charge, tomorrow pending."""
    ctx = _ctx()
    ctx["pv"]["horizon"] = {
        "days": [
            {
                "offset_days": 1,
                "raw_kwh": 6.0,
                "planned_kwh": 6.0,
                "estimate10_kwh": 3.0,
                "load_kwh": 18.0,
            },
            {
                "offset_days": 2,
                "raw_kwh": 5.0,
                "planned_kwh": 5.0,
                "estimate10_kwh": 2.0,
                "load_kwh": 18.0,
            },
        ]
    }
    ctx["surplus"]["weather_bridge_active"] = True
    ctx["surplus"]["prefer_charge_horizon_hole"] = False
    ctx["surplus"]["agile_buy"] = {
        "pending_tomorrow_fill": True,
        "pending_today_fill": True,
        "charge_kwh": 8.0,
        "fill_start_m": 22 * 60,
        "fill_bridge": False,
    }
    ctx["rates"]["import_remaining_today"] = [
        _slot("22:00", -0.02),
        _slot("22:30", -0.02),
        _slot("23:00", -0.01),
    ]
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())

    def _hold_intent(_c):
        return policy.hold_intent("cover wait — no today charge", facts=f)

    intent = policy.decide(f, compose=_hold_intent)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.date == str(f.today)[:10]
    assert intent.charge.start == "22:00"
    assert intent.pending_charge is not None, intent.to_dict()
    assert intent.pending_charge.date > str(f.today)[:10]
    assert intent.pending_charge.kind == "fill_bridge"


def test_pending_stamp_skips_positive_tomorrow():
    ctx = _ctx()
    ctx["pv"]["horizon"] = {
        "days": [
            {
                "offset_days": 1,
                "raw_kwh": 6.0,
                "planned_kwh": 6.0,
                "estimate10_kwh": 3.0,
                "load_kwh": 18.0,
            }
        ]
    }
    ctx["surplus"]["weather_bridge_active"] = True
    ctx["surplus"]["agile_buy"] = {"pending_tomorrow_fill": True, "charge_kwh": 8.0}
    ctx["rates"]["tomorrow_import"] = [
        _slot("09:00", 0.12),
        _slot("09:30", 0.11),
        _slot("10:00", 0.10),
        _slot("10:30", 0.09),
    ]
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())

    def _hold_intent(_c):
        return policy.hold_intent("cover wait", facts=f)

    intent = policy.decide(f, compose=_hold_intent)
    assert intent.charge is None
    assert intent.mode == "hold"


def test_intent_fingerprint_stable():
    ctx = _ctx()
    f = facts_m.build_facts(ctx, trigger="extra_cover", now=_now())
    a = policy.decide(f)
    b = policy.decide(f)
    assert a.fingerprint == b.fingerprint


def test_dst_clip_wrap_charge_keeps_after_fold():
    f = facts_m.build_facts(_ctx(), now=datetime(2026, 10, 24, 16, 10, tzinfo=TZ))
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-10-24", kwh=8.0, soc_end=90, kind="cover", day="today"
        ),
        keep_soc=20,
        reasons=["dst wrap"],
        plan={"mode": "charge", "charge": {"start": "23:30", "end": "06:00", "date": "2026-10-24"}},
    )
    policy.apply_dst_clip(intent, f)
    assert intent.charge is not None
    assert intent.charge.start == "02:00"
    assert intent.charge.end == "06:00"
    assert intent.charge.date == "2026-10-25"
    assert intent.charge.day == "tomorrow"
    sunday = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "23:30", "06:00", "2026-10-25", kwh=8.0, soc_end=90, kind="cover"
        ),
        keep_soc=20,
        reasons=["sunday night"],
        plan={"mode": "charge"},
    )
    policy.apply_dst_clip(sunday, f)
    assert sunday.charge.start == "23:30"
    assert sunday.charge.date == "2026-10-25"


def test_dst_clip_keeps_wrap_sell_that_misses_fold():
    f = facts_m.build_facts(_ctx(), now=datetime(2026, 10, 25, 16, 10, tzinfo=TZ))
    intent = policy.Intent(
        mode="export",
        sell=policy.Window(
            "17:30", "00:30", "2026-10-25", kwh=4.0, keep_soc=23, kind="sell"
        ),
        keep_soc=23,
        reasons=["dst wrap sell"],
        plan={"mode": "export"},
    )
    policy.apply_dst_clip(intent, f)
    assert intent.sell is not None
    assert intent.sell.start == "17:30"
    assert intent.sell.end == "00:30"


def test_96_slot_grid():
    f = facts_m.build_facts(_ctx(), now=_now())
    assert len(f.slots) == 96
    assert f.slots[0].start_local == "00:00"
    assert f.slots[48].day == "tomorrow"
    assert f.cache_day == "2026-09-04"


def test_d17_sell_clipped_by_trough_floor_not_constant():
    room = policy.d17_sell_room(10.0, 12.0, 32.0, apply_cap=False)
    # 5.6 kWh above the trough floor × η_d 0.90 (was 5.32 at 0.95).
    assert room == pytest.approx(5.04)
    assert room > 4.0
    assert policy.d17_sell_room(10.0, 12.0, 32.0, apply_cap=True) == pytest.approx(4.0)


def test_live_decide_does_not_call_intent_from_plan():
    src = Path(policy.__file__).read_text(encoding="utf-8")
    start = src.index("\ndef decide(")
    rest = src[start + 1 :]
    end = rest.find("\ndef ")
    body = rest[:end] if end > 0 else rest
    assert "intent_from_plan" not in body
    assert "trajectory_compose" not in body
    assert "trajectory_intent" in body
    assert "_attach_walk_side_slots" in body
