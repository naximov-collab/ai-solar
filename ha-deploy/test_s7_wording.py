"""§7 Option B house card — no HA."""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pe = _load("live_plain_english", HERE / "live_plain_english.py")
present = _load("live_present", HERE / "live_present.py")


def test_accuracy_rows_helper_still_works():
    lines: list[str] = []
    pe._append_accuracy_lines(
        lines,
        "Accuracy: yesterday: load 68%, PV 81% · 12 Aug: load 96%, PV 78%",
    )
    assert lines[0] == "  Accuracy:"
    assert lines[1] == "    yesterday: load 68%, PV 81%"
    assert lines[2] == "    12 Aug: load 96%, PV 78%"


def test_option_b_hold_slim():
    plan = {
        "mode": "hold",
        "plan_date": "2026-08-29",
        "why": "Hold: cloudy stretch at p10 — filling toward 100%.",
        "export": {},
        "charge": {},
        "meta": {"path": "policy", "source": "deterministic_policy", "weather_bridge_d28": True},
    }
    ctx = {
        "meta": {"generated_at": "2026-08-29T17:31:00+01:00"},
        "battery": {
            "soc_pct": 44,
            "energy_kwh": 14.1,
            "capacity_kwh": 32,
            "spare_exportable_kwh": 1.3,
            "post_export_target_soc_pct": 43,
        },
        "pv": {
            "tomorrow_label": "Sunday 30 Aug 2026",
            "pv_etoday_kwh": 2.8,
            "solcast_remaining_today_kwh_dampened": 0.2,
            "solcast_tomorrow_kwh_dampened": 11.8,
            "solcast_remaining_today_kwh_raw": 0.4,
            "solcast_tomorrow_kwh_raw": 23.2,
            "dampen_factor": 1.0,
            "site_bias": 1.0,
            "accuracy_scale": 0.515,
        },
        "surplus": {
            "weather_bridge_active": True,
            "pv_balance": {
                "sellable_surplus_kwh": 0.0,
                "weather_bridge_active": True,
                "p10_horizon_ok": False,
                "p10_deficit_kwh": 71.9,
            },
            "load_forecast": {
                "today_used_kwh": 12.3,
                "remaining_today_kwh": 4.1,
                "full_day_today_kwh": 14.2,
                "tomorrow_kwh": 12.1,
                "tomorrow_label": "Sunday 30 Aug 2026",
                "overnight_kwh_est": 7.0,
                "load_method": "weighted_hh_profile",
            },
        },
        "forecast_accuracy": {
            "line": "Accuracy: yesterday: load 68%, PV 81%",
            "load_scale": 0.85,
            "pv_scale": 0.7,
        },
        "history_signals": {
            "lifetime_meters": {"grid_etotal_from_kwh": 823.8, "grid_etotal_to_kwh": 839.8}
        },
        "rates": {"import_now_gbp_per_kwh": 0.477, "export_now_gbp_per_kwh": 0.242},
        "constraints": {"control_phase": "inverter_live", "inverter_control_enabled": True},
    }
    text = pe.plain_summary(plan, ctx)
    assert "Saturday 29 Aug · 17:31" in text
    assert "Keep for the house — no sell or charge tonight" in text
    assert "Battery ~44%" in text
    assert "Cloudy stretch ahead" in text
    assert "Only unexpected spill would be sold." in text
    assert "House" in text
    assert "left today ~4.1 kWh" in text
    assert "Sun" in text
    assert "left today ~0.2 kWh" in text
    assert "Tomorrow (Sun 30)" in text
    # Cuts
    assert "Path: Policy" not in text
    assert "GBP 0.00" not in text
    assert "Keep at least" not in text
    assert "Dampen" not in text
    assert "p10_ok" not in text
    assert "Accuracy:" not in text
    assert "lifetime" not in text.lower()
    assert "SAFETY" not in text
    assert "FORECAST CONSUMPTION" not in text
    assert "GENERATION (solar)" not in text
    assert "Method:" not in text
    assert "Learn scale" not in text
    assert "Decision expects" not in text


def test_option_b_sell_day():
    plan = {
        "mode": "export",
        "plan_date": "2026-08-29",
        "why": "Sell ~4.2 kWh at peak export.",
        "export": {
            "enabled": True,
            "start": "16:00",
            "end": "19:00",
            "kwh": 4.2,
            "revenue_gbp": 1.10,
            "soc_end_pct": 45,
        },
        "charge": {},
        "meta": {"path": "policy"},
    }
    ctx = {
        "meta": {"generated_at": "2026-08-29T16:05:00+01:00"},
        "battery": {"soc_pct": 72, "post_export_target_soc_pct": 38},
        "pv": {"solcast_remaining_today_kwh_dampened": 1.0, "tomorrow_label": "Sunday 30 Aug 2026"},
        "surplus": {
            "pv_balance": {"sellable_surplus_kwh": 5.0},
            "load_forecast": {
                "today_used_kwh": 8.0,
                "remaining_today_kwh": 4.0,
                "tomorrow_kwh": 12.0,
                "tomorrow_label": "Sunday 30 Aug 2026",
            },
        },
        "rates": {"import_now_gbp_per_kwh": 0.25, "export_now_gbp_per_kwh": 0.28},
        "constraints": {"control_phase": "inverter_live", "inverter_control_enabled": True},
    }
    text = pe.plain_summary(plan, ctx)
    assert "Sell 16:00–19:00" in text
    assert "~4.2 kWh" in text
    assert "£1.10" in text
    assert "Battery ~72% → ~45%" in text
    assert "Keep at least 38%" in text
    assert "GBP 0.00" not in text


def test_d25_split_why_kept_on_export():
    plan = {
        "mode": "export",
        "why": (
            "Sell ~2.0 kWh tonight at remaining rates at or above 22.4p; "
            "hold the rest for tomorrow's better 4–7pm peak (26.4p). "
            "Tonight's slice is tomorrow spill ~2.0 kWh."
        ),
        "export": {"enabled": True, "start": "16:00", "end": "16:30", "kwh": 2.0},
        "charge": {},
        "meta": {"split_sell_d25": True},
    }
    ctx = {
        "surplus": {"prefer_split_sell": True, "pv_balance": {"sellable_surplus_kwh": 8.0}},
        "battery": {},
        "rates": {},
    }
    why = pe.reconcile_why(plan, ctx)
    assert "Sell ~2.0 kWh tonight" in why
    assert "hold the rest" in why
    assert "Background (not a sell instruction)" not in why


def _ctx(**surplus):
    return {
        "meta": {"generated_at": "2026-10-13T09:38:00+01:00"},
        "battery": {"soc_pct": 23},
        "pv": {},
        "surplus": surplus,
        "rates": {},
        "constraints": {},
    }


def test_hold_ignores_surplus_bms_emergency():
    """09:38: hold plan, surplus still flagged a small buy. The card must not."""
    plan = {
        "mode": "hold",
        "plan_date": "2026-10-13",
        "why": "D28 weather-bridge",
        "export": {"enabled": False},
        "charge": {"enabled": False},
        "meta": {"weather_bridge_d28": True, "path": "policy"},
    }
    ctx = _ctx(
        weather_bridge_active=True,
        agile_buy={"bms_emergency": True, "charge_kwh": 1.2, "prefer_charge": True},
    )
    text = pe.plain_summary(plan, ctx)
    assert "No sell or charge tonight" in text
    assert "small buy" not in text
    assert "does not start a charge" not in text
    assert "Cloudy stretch ahead" in text


def test_floor_slice_keeps_the_small_buy_sentence():
    plan = {
        "mode": "charge",
        "why": "D30 BMS 20% floor",
        "export": {},
        "charge": {
            "enabled": True,
            "start": "21:30",
            "end": "22:00",
            "kwh": 1.2,
            "kind": "bms_slice",
            "day": "today",
        },
        "meta": {},
    }
    text = pe.plain_summary(plan, _ctx(agile_buy={}))
    assert "The 21:30–22:00 window is only a small buy" in text
    assert "does not start a charge at the price in force now" in text


def test_pack_fill_is_not_called_a_small_buy():
    plan = {
        "mode": "charge",
        "why": "Best-price valley",
        "export": {},
        "charge": {
            "enabled": True,
            "start": "02:00",
            "end": "05:00",
            "kwh": 8.0,
            "kind": "fill_bridge",
            "soc_end_pct": 93,
            "avg_rate_gbp": 0.07,
        },
        "meta": {"weather_bridge_d28": True, "bms_floor_d30": True},
    }
    ctx = _ctx(
        weather_bridge_active=True,
        agile_buy={"bms_emergency": True, "prefer_charge": True},
    )
    text = pe.plain_summary(plan, ctx)
    assert "small buy" not in text
    assert "Charging on cheap/negative import to fill toward full." in text


def test_price_ladder_names_its_rung():
    plan = {
        "mode": "charge",
        "why": "Price ladder 25",
        "export": {},
        "charge": {
            "enabled": True,
            "start": "13:00",
            "end": "13:30",
            "kwh": 1.6,
            "kind": "price_ladder",
            "soc_end_pct": 26,
            "avg_rate_gbp": 0.08,
        },
        "meta": {"price_ladder": True, "price_ladder_pct": 25, "weather_bridge_d28": True},
    }
    text = pe.plain_summary(plan, _ctx(weather_bridge_active=True))
    assert "holds nearer 25%" in text
    assert "at least 3p dearer" in text
    assert "hedges a price" in text
    assert "using more than usual" not in text
    assert "left today" not in text
    assert "Tomorrow (" not in text
    assert "small buy" not in text
    assert "fill toward full" not in text


def test_live_load_ceiling_adds_one_house_line():
    plan = {
        "mode": "charge",
        "why": "Cheap-slot fill",
        "export": {},
        "charge": {
            "enabled": True,
            "start": "08:30",
            "end": "14:00",
            "kwh": 4.4,
            "kind": "opportunity",
            "soc_end_pct": 28,
            "avg_rate_gbp": 0.30,
        },
        "meta": {"opportunity_fill": True, "live_load_ceiling": True},
    }
    text = pe.plain_summary(plan, _ctx())
    assert "Buying on today's cheap window" in text
    assert "The house is using more than usual right now" in text
    assert "keep the battery above 20%" in text


def test_price_ladder_30_names_the_dearer_days():
    plan = {
        "mode": "charge",
        "why": "Price ladder 30",
        "export": {},
        "charge": {
            "enabled": True,
            "start": "13:00",
            "end": "14:00",
            "kwh": 3.2,
            "kind": "price_ladder",
            "soc_end_pct": 31,
            "avg_rate_gbp": 0.08,
        },
        "meta": {"price_ladder": True, "price_ladder_pct": 30, "weather_bridge_d28": True},
    }
    text = pe.plain_summary(plan, _ctx(weather_bridge_active=True))
    assert "holds nearer 30%" in text
    assert "days after that still look dearer" in text
    assert "left today" not in text
    assert "Tomorrow (" not in text
    assert "fill toward full" not in text


def test_v1_plan_floor_flag_still_names_its_window():
    plan = {
        "mode": "charge",
        "why": "D30 BMS 20% floor",
        "export": {},
        "charge": {"enabled": True, "start": "19:00", "end": "19:30", "kwh": 1.0, "day": "today"},
        "meta": {"bms_floor_d30": True},
    }
    text = pe.plain_summary(plan, _ctx())
    assert "The 19:00–19:30 window is only a small buy" in text


def _card_ctx():
    return {
        "meta": {"generated_at": "2026-10-13T14:35:00+01:00"},
        "battery": {"soc_pct": 39},
        "pv": {
            "tomorrow_label": "Wednesday 14 Oct 2026",
            "pv_etoday_kwh": 7.6,
            "solcast_remaining_today_kwh_dampened": 3.8,
            "solcast_tomorrow_kwh_dampened": 8.7,
        },
        "surplus": {
            "load_forecast": {
                "today_used_kwh": 9.9,
                "remaining_today_kwh": 8.6,
                "full_day_today_kwh": 18.4,
                "tomorrow_kwh": 17.3,
                "tomorrow_label": "Wednesday 14 Oct 2026",
                "overnight_kwh_est": 7.8,
            },
        },
        "rates": {},
        "constraints": {"control_phase": "inverter_live", "inverter_control_enabled": True},
    }


def test_walk_line_prints_after_sun_and_avoids_the_explanation_regex():
    plan = {
        "mode": "hold",
        "plan_date": "2026-10-13",
        "why": "Hold",
        "export": {},
        "charge": {},
        "meta": {
            "path": "policy",
            "walk_load": {"left_today_kwh": 6.24, "tomorrow_kwh": 14.86},
        },
    }
    text = pe.plain_summary(plan, _card_ctx())
    assert "Decision expects ~6.2 kWh still today · ~14.9 kWh tomorrow" in text
    sun_at = text.index("\nSun\n")
    decision_at = text.index("Decision expects")
    assert sun_at < decision_at
    assert text.count("left today") == 2
    house_left = text.index("left today")
    sun_left = text.index("left today", house_left + 1)
    assert house_left < sun_at < sun_left < decision_at
    walk_line = next(ln for ln in text.splitlines() if "Decision expects" in ln)
    assert "left today" not in walk_line
    assert "Tomorrow (" not in walk_line


def test_walk_line_prints_one_side_when_the_other_key_is_missing():
    plan = {
        "mode": "hold",
        "why": "Hold",
        "export": {},
        "charge": {},
        "meta": {"walk_load": {"tomorrow_kwh": 14.86}},
    }
    text = pe.plain_summary(plan, _card_ctx())
    assert "Decision expects ~14.9 kWh tomorrow" in text
    assert "still today" not in text


class _Facts:
    def __init__(self, slots):
        self.slots = slots


class _Slot:
    def __init__(self, start_utc, day, load_kwh):
        self.start_utc = start_utc
        self.day = day
        self.load_kwh = load_kwh


def test_stamp_walk_load_matches_the_walk_cut():
    now = datetime(2026, 10, 13, 14, 35, tzinfo=ZoneInfo("Europe/London"))
    now_utc = now.timestamp()
    slots = [
        {"start_utc": now_utc - 1800, "day": "today", "load_kwh": 0.40},
        _Slot(now_utc - 1.1, "today", 0.10),
        {"start_utc": now_utc - 0.5, "day": "today", "load_kwh": 0.55},
        {"start_utc": now_utc + 1800, "day": "today", "load_kwh": 1.20},
        {"start_utc": now_utc + 3600, "day": "today", "load_kwh": -1.0},
        {"start_utc": now_utc + 40000, "day": "tomorrow", "load_kwh": 0.335},
        _Slot(now_utc + 41800, "tomorrow", 0.335),
        {"start_utc": now_utc + 1800, "day": "yesterday", "load_kwh": 9.0},
    ]
    plan: dict = {"meta": {}}
    present.stamp_walk_load(plan, _Facts(slots), now=now)
    # Started slots are out. The slot 0.5s before now stays. Negative load is 0.
    assert plan["meta"]["walk_load"]["left_today_kwh"] == 1.75
    assert plan["meta"]["walk_load"]["tomorrow_kwh"] == 0.67


def test_stamp_walk_load_omits_the_line_when_there_are_no_slots():
    plan: dict = {"meta": {}}
    now = datetime(2026, 10, 13, 14, 35, tzinfo=ZoneInfo("Europe/London"))
    present.stamp_walk_load(plan, _Facts([]), now=now)
    assert "walk_load" not in plan["meta"]


if __name__ == "__main__":
    test_accuracy_rows_helper_still_works()
    test_option_b_hold_slim()
    test_option_b_sell_day()
    test_d25_split_why_kept_on_export()
    test_hold_ignores_surplus_bms_emergency()
    test_floor_slice_keeps_the_small_buy_sentence()
    test_pack_fill_is_not_called_a_small_buy()
    test_v1_plan_floor_flag_still_names_its_window()
    test_walk_line_prints_after_sun_and_avoids_the_explanation_regex()
    test_walk_line_prints_one_side_when_the_other_key_is_missing()
    test_stamp_walk_load_matches_the_walk_cut()
    test_stamp_walk_load_omits_the_line_when_there_are_no_slots()
    print("§7 wording tests OK")
