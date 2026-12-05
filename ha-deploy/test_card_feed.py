"""Display-only solar card. Uses the 15 Oct plan archives when the share is mounted."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ai_solar_card.card_feed import build_card, build_days, visible_text

TZ = ZoneInfo("Europe/London")
HIST = Path(r"\\192.0.2.10\app_configs\a0d7b954_appdaemon\ai_solar\history")


def _load(name):
    return json.loads((HIST / name).read_text(encoding="utf-8"))


def _snap(**over):
    base = {
        "intent": {"charge": {"enabled": False}, "export": {"enabled": False}},
        "writer": {
            "charge_state": "idle",
            "sell_state": "idle",
            "last_apply_iso": "2026-10-15T14:26:00+01:00",
        },
        "charge_state": "idle",
        "writer_ok": True,
        "soc": 24,
        "energy": 7.68,
        "p_charge_kw": 8,
        "commands_on": True,
        "charge_on": True,
        "export_on": True,
        "phase": "inverter_live",
        "architecture": "v2",
        "holiday": False,
        "plan_valid": True,
        "soc_deferred": False,
        "plan_clock": "16:05:00",
        "weather_bridge": True,
    }
    base.update(over)
    return base


def test_hold_at_1426_does_not_invent_a_buy():
    record = _load("plan_2026-10-15_142640_v2.json")
    now = datetime(2026, 10, 15, 14, 26, tzinfo=TZ)
    card = build_card(_snap(), record, "plan_2026-10-15_142640_v2.json", "ok", now)
    text = visible_text(card)
    assert card["active_rule"] == "hold"
    assert card["holding"] is True
    assert card["state"] == "ok"
    assert "15:30" not in text
    assert "tonight" not in text.lower()
    assert "~" not in text
    assert "spill" not in text.lower()
    assert "hedge" not in text.lower()
    assert "No sell or charge" not in text
    assert sum(1 for r in card["rules"] if r["state"] == "active") == 0
    assert any(r["state"] == "always" for r in card["rules"])
    houses = [d["house"] for d in card["days"]]
    # The table follows the walk (4.29 today, 9.7 tomorrow), not the larger daily blob.
    assert houses[0] == "4.3"
    assert houses[1] == "9.7"
    assert houses[2] == "9.7"
    assert len(card["days"]) == 3
    assert card["days"][0]["sun"] != "1.6"


def test_pending_buy_is_named_today():
    record = _load("plan_2026-10-15_142640_v2.json")
    now = datetime(2026, 10, 15, 14, 26, tzinfo=TZ)
    snap = _snap(
        writer={
            "charge_state": "reserved",
            "sell_state": "idle",
            "pending_charge_start": "15:30",
            "pending_charge_end": "16:00",
            "pending_charge_date": "2026-10-15",
            "pending_charge_target": 39,
            "last_apply_iso": "2026-10-15T14:26:00+01:00",
        },
        charge_state="reserved",
    )
    card = build_card(snap, record, "plan.json", "ok", now)
    blob = " ".join(ev["when"] + " " + ev["text"] for ev in card["next_events"])
    assert "Today 15:30–16:00" in blob
    assert "Thursday" not in blob
    assert "No sell or charge" not in visible_text(card)


def test_cover_is_the_20_percent_rule_and_one_sun():
    record = _load("plan_2026-10-15_150709_v2.json")
    now = datetime(2026, 10, 15, 15, 7, tzinfo=TZ)
    charge = record["plan"]["charge"]
    snap = _snap(
        intent={"charge": charge, "export": {"enabled": False}},
        writer={
            "charge_state": "live",
            "charge_end": "15:30",
            "sell_state": "idle",
            "last_apply_iso": "2026-10-15T15:07:00+01:00",
        },
        charge_state="live",
        soc=19,
        energy=6.08,
        battery_w=-8000,
    )
    card = build_card(snap, record, "plan_2026-10-15_150709_v2.json", "ok", now)
    assert card["active_rule"] == "just_enough"
    assert sum(1 for r in card["rules"] if r["state"] == "active") == 1
    assert card["shown_kwh"] == 0.3
    assert card["shown_kwh"] <= card["slot_fits"]
    assert card["shown_kwh"] <= card["room_to_93"]
    assert "Charging from the grid until 15:30" in card["now_text"]
    suns = {d["sun"] for d in card["days"]}
    assert len(card["days"]) == 3
    assert len(suns) == 3


def test_oversized_plan_kwh_is_clamped_to_the_slot():
    now = datetime(2026, 10, 15, 14, 26, tzinfo=TZ)
    record = {
        "saved_at": now.isoformat(),
        "plan": {"charge": {"enabled": False}, "meta": {}},
        "intent": {"reasons": [], "meta": {}},
        "facts_summary": {
            "battery": {"capacity_kwh": 32, "energy_kwh": 7.68, "soc_pct": 24},
            "pv": {"horizon": {"days": []}},
            "load": {},
            "surplus_flags": {},
        },
    }
    snap = _snap(
        intent={
            "charge": {
                "enabled": True,
                "start": "15:30",
                "end": "16:00",
                "day": "today",
                "date": "2026-10-15",
                "kwh": 18.7,
                "kind": "fill_bridge",
                "avg_rate_gbp": 0.277,
                "soc_end_pct": 80,
            },
            "export": {"enabled": False},
        }
    )
    card = build_card(snap, record, "x.json", "ok", now)
    # 8 kW × 0.5 h × η_c 0.92 = 3.68 → 3.7 (was 3.8 at the old 0.95).
    assert card["slot_fits"] == 3.7
    assert card["shown_kwh"] == 3.7
    assert "Plan asked for 18.7 kWh" in visible_text(card)


def test_commands_off_is_advice_only():
    now = datetime(2026, 10, 15, 14, 26, tzinfo=TZ)
    record = {"plan": {}, "intent": {"reasons": [], "meta": {}}, "facts_summary": {"battery": {}, "pv": {}, "load": {}}}
    card = build_card(_snap(commands_on=False), record, None, "ok", now)
    assert card["state"] == "advice"
    assert card["status_text"].startswith("Advice only")


def test_duplicate_today_row_uses_remaining_load():
    days = build_days(
        {
            "facts_summary": {
                "load": {"remaining_today_kwh": 11.15},
                "pv": {
                    "horizon": {
                        "days": [
                            {"offset_days": 0, "load_kwh": 11.15, "planned_kwh": 1.8, "label": "today remaining"},
                            {"offset_days": 0, "load_kwh": 17.45, "planned_kwh": 1.8, "label": "today remaining"},
                            {"offset_days": 1, "load_kwh": 17.17, "planned_kwh": 7.5, "label": "Friday 16 Oct"},
                        ]
                    }
                },
            }
        }
    )
    assert len(days) == 2
    assert days[0]["house"] == 11.2 or days[0]["house"] == 11.1
    assert days[0]["label"] == "Rest of today"
    assert days[1]["label"] == "Tomorrow"


def test_peak_window_is_not_called_a_charge():
    now = datetime(2026, 10, 15, 16, 16, tzinfo=TZ)
    record = {
        "saved_at": now.isoformat(),
        "plan": {"charge": {"enabled": False}, "meta": {}},
        "intent": {"reasons": [], "meta": {}},
        "facts_summary": {
            "battery": {"capacity_kwh": 32, "energy_kwh": 5.76, "soc_pct": 18},
            "pv": {"horizon": {"days": []}},
            "load": {},
        },
    }
    snap = _snap(
        writer={
            "charge_state": "live",
            "charge_start": "16:00",
            "charge_end": "17:00",
            "sell_state": "idle",
            "last_apply_iso": "2026-10-15T16:16:00+01:00",
        },
        charge_state="live",
        soc=18,
        energy=5.76,
        battery_w=371,
    )
    card = build_card(snap, record, "x.json", "ok", now)
    assert "Charging from the grid" not in card["now_text"]
    assert "16:00–17:00" in card["now_text"]
    assert "cannot charge" in card["now_text"]
    assert "not taking a charge" in card["now_text"]


def test_a_few_hundred_watts_is_not_a_grid_charge():
    now = datetime(2026, 10, 15, 15, 40, tzinfo=TZ)
    record = {
        "saved_at": now.isoformat(),
        "plan": {"charge": {"enabled": False}, "meta": {}},
        "intent": {"reasons": [], "meta": {}},
        "facts_summary": {"battery": {}, "pv": {"horizon": {"days": []}}, "load": {}},
    }
    snap = _snap(
        writer={
            "charge_state": "live",
            "charge_start": "15:30",
            "charge_end": "16:00",
            "sell_state": "idle",
            "last_apply_iso": "2026-10-15T15:40:00+01:00",
        },
        charge_state="live",
        battery_w=370,
    )
    card = build_card(snap, record, "x.json", "ok", now)
    assert card["now_text"] == "Command is on. The battery is not taking a charge."


def test_walk_house_figures_and_the_heavier_floor_check():
    now = datetime(2026, 10, 16, 14, 12, tzinfo=TZ)
    record = {
        "saved_at": now.isoformat(),
        "plan": {
            "charge": {
                "enabled": True,
                "start": "14:30",
                "end": "15:00",
                "kwh": 3.639,
                "soc_end_pct": 50.4,
                "kind": "opportunity",
                "avg_rate_gbp": 0.2948,
            },
            "meta": {
                "opportunity_fill": True,
                "live_load_ceiling": True,
                "weather_bridge_d28": True,
                "walk_load": {"left_today_kwh": 5.86, "tomorrow_kwh": 13.41},
            },
        },
        "intent": {"reasons": ["D28 weather-bridge", "Cheap-slot fill"], "meta": {}},
        "facts_summary": {
            "battery": {"capacity_kwh": 32, "energy_kwh": 12.8, "soc_pct": 40},
            "load": {"remaining_today_kwh": 9.1},
            "pv": {
                "horizon": {
                    "days": [
                        {"offset_days": 0, "load_kwh": 9.1, "planned_kwh": 3.3, "label": "today remaining"},
                        {"offset_days": 1, "load_kwh": 16.5, "planned_kwh": 11.3, "label": "Saturday 17 Oct"},
                        {"offset_days": 2, "load_kwh": 16.4, "planned_kwh": 7.6, "label": "Sunday 18 Oct"},
                    ]
                }
            },
        },
    }
    snap = _snap(
        intent={
            "charge": {
                "enabled": True,
                "start": "14:30",
                "end": "15:00",
                "date": "2026-10-16",
                "day": "today",
                "kwh": 3.639,
                "kind": "opportunity",
                "avg_rate_gbp": 0.2948,
                "soc_end_pct": 50.4,
            },
            "export": {"enabled": False},
        },
        writer={
            "charge_state": "reserved",
            "charge_start": "14:30",
            "charge_end": "15:00",
            "sell_state": "idle",
            "last_apply_iso": "2026-10-16T14:05:00+01:00",
        },
        soc=40,
        energy=12.8,
    )
    card = build_card(snap, record, "plan.json", "ok", now)
    houses = [d["house"] for d in card["days"]]
    assert houses == ["5.9", "13.4", "13.4"]
    assert card["active_rule"] == "cheap_slot"
    active = next(r for r in card["rules"] if r["state"] == "active")
    assert "heavier house figure" in active["text"]
    assert "using more than usual" in active["text"]
    assert "Short in total" not in card["sums_text"]
    assert card["days"][0]["sun"] == "3.3"


def test_planner_off_is_a_note():
    now = datetime(2026, 10, 15, 14, 26, tzinfo=TZ)
    record = {"plan": {}, "intent": {"reasons": [], "meta": {}}, "facts_summary": {"battery": {}, "pv": {}, "load": {}}}
    card = build_card(_snap(planner_on=False), record, None, "ok", now)
    assert card["state"] == "note"
    assert "planner is switched off" in card["status_text"]
