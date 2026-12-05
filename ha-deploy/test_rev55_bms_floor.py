"""Rev 55 / D30: never plan a trough below the 20% drain floor.

Hardware BMS still force-charges ~15% → 30% at the live tariff. These tests
check the planner drain floor, not the 38% sell keep or the 15 sell-floor helper.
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


surplus = _load("live_surplus", HERE / "live_surplus.py")
pack = _load("live_packager", HERE / "live_packager.py")
act = _load("live_actuator", HERE / "live_actuator.py")
val = _load("live_validator", HERE / "live_validator.py")


class _FakeHass:
    def __init__(self, states: dict[str, str] | None = None):
        self.states = dict(states or {})
        self.calls: list[tuple[str, dict]] = []

    def get_state(self, entity_id: str, attribute=None):
        return self.states.get(entity_id)

    def call_service(self, service: str, **kwargs):
        self.calls.append((service, kwargs))
        eid = kwargs.get("entity_id")
        if service.endswith("turn_on") and eid:
            self.states[eid] = "on"
        elif service.endswith("turn_off") and eid:
            self.states[eid] = "off"
        elif service.endswith("set_value") and eid:
            self.states[eid] = str(kwargs.get("value", ""))
        elif service.endswith("set_datetime") and eid:
            if "time" in kwargs:
                self.states[eid] = kwargs["time"]
            if "date" in kwargs:
                self.states[eid] = kwargs["date"]
        elif service.endswith("select_option") and eid:
            self.states[eid] = kwargs.get("option")


def slot(start: str, rate: float, end: str | None = None, day: str | None = None) -> dict:
    if end is None:
        h, m = [int(x) for x in start.split(":")]
        mins = h * 60 + m + 30
        end = f"{mins // 60:02d}:{mins % 60:02d}"
    out = {"gbp_per_kwh": rate, "start": start, "end": end}
    if day:
        out["day"] = day
    return out


def _now(hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 8, 18, hh, mm, tzinfo=TZ)


def _zeros(day: str, hours=range(0, 6)) -> list[dict]:
    return [slot(f"{h:02d}:00", -0.02, day=day) for h in hours]


def test_helper_below_20_is_clamped():
    assert surplus.clamp_hard_min_soc_pct(10.0) == 20.0
    assert surplus.clamp_hard_min_soc_pct(5.0) == 20.0
    assert surplus.clamp_hard_min_soc_pct(18.0) == 20.0
    assert surplus.clamp_hard_min_soc_pct(22.0) == 22.0
    assert surplus.clamp_hard_min_soc_pct(None) == 20.0


def test_high_soc_does_not_emergency_buy():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=20.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=5.0,
        planned_pv_remaining_kwh=1.0,
        load_remaining_today_kwh=1.0,
        hours_left_today=5.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("22:30", 0.23, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.30, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(19, 16),
        p_charge_kw=7.7,
    )
    assert out["bms_emergency"] is False
    assert out["prefer_charge"] is False
    assert out["reason"] == "wait_planned_pv_covers"


def test_tonight_cover_enlarged_to_survive_overnight():
    """18% now, 22:30 cover, no later recharge — buy enough for morning ≥18%."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=5.8,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=5.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=0.9,
        hours_left_today=4.7,
        p10_deficit_kwh=40.0,
        import_remaining_today=[slot("22:30", 0.23, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.32, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(19, 16),
        p_charge_kw=7.7,
    )
    assert out["prefer_charge"] is True
    assert out["fill_bridge"] is False
    assert out["bms_emergency"] is True
    assert out["window_day"] == "today"
    # Morning trough without buy ≈ 5.8 − 0.9 − 5.0 = −0.1; need ≈ 6.4 kWh.
    assert out["charge_kwh"] >= 5.5
    assert out["charge_kwh"] < 12.0  # not a 30% / 100% fill
    assert out["reason"] in (
        "cover_until_next_cheap",
        "bms_floor_overnight",
        "bms_floor_before_cheap",
    )


def test_later_recharge_sizes_only_until_that_slot():
    """Tomorrow 00:00 is ≤0 — only need to reach midnight above 15%+buffer."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=5.8,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=5.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=0.9,
        hours_left_today=4.7,
        p10_deficit_kwh=40.0,
        import_remaining_today=[slot("22:30", 0.23, day="today")],
        import_tomorrow=_zeros("tomorrow", hours=range(0, 12)),
        peak_import_gbp=0.40,
        now=_now(19, 16),
        p_charge_kw=7.7,
    )
    assert out["prefer_charge"] is True
    assert out["fill_bridge"] is False
    assert out["pending_tomorrow_fill"] is True
    # Trough to 00:00 ≈ 5.8 − 0.9 = 4.9; need ≈ 1.4 kWh, not the 5 kWh overnight.
    assert out["charge_kwh"] < 3.0
    assert out["charge_kwh"] >= 0.5


def test_too_late_for_cheap_slot_buys_sooner():
    """Next cheap is after we would already be below 15%."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=5.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=5.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=2.0,
        hours_left_today=5.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[
            slot("20:00", 0.36, day="today"),
            slot("22:30", 0.10, day="today"),
        ],
        import_tomorrow=[slot(f"{h:02d}:00", 0.32, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(19, 0),
        p_charge_kw=7.7,
    )
    assert out["bms_too_late"] is True
    assert out["bms_emergency"] is True
    assert out["allow_any_rate"] is True
    assert out["window_day"] == "today"
    assert out["reason"] == "bms_floor_before_cheap"
    assert out["fill_bridge"] is False


def test_already_at_trip_is_too_late():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=4.7,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.0,
        hours_left_today=4.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("22:30", 0.10, day="today")],
        import_tomorrow=[],
        peak_import_gbp=0.40,
        now=_now(19, 30),
        p_charge_kw=7.7,
    )
    assert out["bms_too_late"] is True
    assert out["prefer_charge"] is True
    assert out["reason"] == "bms_floor_before_cheap"


def test_off_weather_bridge_still_buys_to_avoid_bms():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=False,
        energy_now_kwh=5.5,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=5.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.0,
        hours_left_today=5.0,
        p10_deficit_kwh=0.0,
        import_remaining_today=[slot("22:00", 0.22, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.33, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(19, 0),
        p_charge_kw=7.7,
    )
    assert out["prefer_charge"] is True
    assert out["bms_emergency"] is True
    assert out["fill_bridge"] is False
    assert out["reason"] in ("bms_floor_overnight", "bms_floor_before_cheap")
    assert out["charge_kwh"] >= 1.0


def test_cover_needed_no_slot_still_bms_buys():
    """No 15p/≤0 slot — still buy at the remaining rate rather than trip BMS."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=5.5,
        capacity_kwh=32.0,
        hard_min_soc_pct=10.0,  # clamped to 15
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=5.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.5,
        hours_left_today=5.0,
        p10_deficit_kwh=10.0,
        import_remaining_today=[slot("22:00", 0.35, day="today")],
        import_tomorrow=[],
        peak_import_gbp=0.40,
        now=_now(19, 0),
        p_charge_kw=7.7,
    )
    assert out["prefer_charge"] is True
    assert out["bms_emergency"] is True
    assert out["allow_any_rate"] is True
    assert out["reason"] in ("bms_floor_overnight", "bms_floor_before_cheap")


def test_fill_not_overridden_when_already_big_enough():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=10.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=3.0,
        load_remaining_today_kwh=4.0,
        hours_left_today=8.0,
        p10_deficit_kwh=12.0,
        import_remaining_today=[slot("02:00", -0.02, day="today")],
        import_tomorrow=[],
        peak_import_gbp=0.40,
        now=_now(1, 0),
        p_charge_kw=3.6,
    )
    assert out["fill_bridge"] is True
    assert out["bms_emergency"] is False
    assert abs(out["charge_kwh"] - 22.0) < 1e-6


def test_d18_keep_covers_drain_until_refill():
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=10.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "max_charge_power_kw": 7.7,
            "negative_refill_potential_kwh": 20.0,
        },
        horizon_ok=True,
        weather_bridge_active=False,
        p10_after_refill_ok=True,
        export_remaining=[slot("18:00", 0.26, day="today")],
        p_export_kw=3.6,
        drain_until_refill_kwh=3.0,
    )
    # trip 6.4 + drain 3.0 = 9.4 kWh (29.4%), not 18% of 32.
    assert arb["arbitrage_keep_kwh"] >= 9.4 - 1e-6
    assert 16.0 - arb["sellable_arbitrage_kwh"] >= 9.4 - 1e-6


def test_keep_soc_uses_surplus_d18_keep():
    """Actuator must write drain-adjusted D18 keep, not the 23% helper default."""
    plan = {"mode": "export_and_charge", "export": {"enabled": True, "kwh": 16.0}, "meta": {}}
    ctx = {
        "battery": {
            "hard_min_soc_pct": 20,
            "energy_kwh": 28.8,
            "capacity_kwh": 32.0,
        },
        "surplus": {
            "prefer_negative_arbitrage": True,
            "arbitrage": {"prefer_negative_arbitrage": True, "arbitrage_keep_soc_pct": 35.27},
            "pv_balance": {"arbitrage_keep_soc_pct": 35.27, "weather_bridge_active": True},
            "weather_bridge_active": True,
        },
    }
    assert act._keep_soc(plan, ctx) >= 35


def test_export_min_soc_pin_allows_raise_not_lower():
    """Live export pin must not keep a 23% helper when plan keep is 35%."""
    src = Path(__file__).with_name("live_actuator.py").read_text(encoding="utf-8")
    assert "Never deepen a live sell" in src
    assert "if min_soc < cur_min:" in src
    assert "if min_soc > cur_min:" not in src.split("Never deepen a live sell", 1)[1][:400]


def test_keep_soc_never_below_20():
    plan = {"mode": "export", "export": {"enabled": True, "kwh": 8.0}, "meta": {}}
    ctx = {
        "battery": {
            "hard_min_soc_pct": 10,
            "arbitrage_keep_soc_pct": 13,
            "post_export_target_soc_pct": 13,
            "energy_kwh": 16.0,
            "capacity_kwh": 32.0,
        },
        "surplus": {},
    }
    assert act._keep_soc(plan, ctx) >= 20


def test_v4_never_ends_below_20():
    plan = {
        "mode": "export",
        "export": {"enabled": True, "start": "18:00", "end": "20:00", "kwh": 12.0},
        "charge": {"enabled": False},
        "meta": {},
    }
    ctx = {
        "battery": {
            "capacity_kwh": 32.0,
            "energy_kwh": 16.0,
            "soc_pct": 50.0,
            "hard_min_soc_pct": 10.0,
            "overnight_use_soc_pct": 20.0,
            "post_export_buffer_soc_pct": 3.0,
            "effective_target_kwh": 4.0,
            "spare_exportable_kwh": 12.0,
            "arbitrage_mode": True,
            "arbitrage_keep_kwh": 4.16,
        },
        "surplus": {"prefer_negative_arbitrage": True},
        "constraints": {"max_export_power_kw": 5.0},
    }
    out, errors, rules = val.v4_end_soc(plan, ctx)
    assert "V4:FORCE_HOLD" not in rules
    end = (out.get("meta") or {}).get("v4", {}).get("end_energy_kwh")
    assert end is not None
    assert end + 1e-6 >= 32.0 * 0.20
    assert float(out["export"]["kwh"]) <= 16.0 - 32.0 * 0.20 + 1e-6


def test_dummy_horizon_after_1605_still_protects_overnight():
    """Unpublished Agile after 16:05 is not a midnight recharge — keep overnight drain."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=8.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=5.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.0,
        hours_left_today=7.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("22:00", 0.22, day="today")],
        import_tomorrow=[],
        peak_import_gbp=0.40,
        now=_now(17, 0),
        p_charge_kw=7.7,
    )
    # Dummy 00:00 would project 8 − 1 − 0 = 7 (cover_ok). Real morning is 2.
    assert out["tomorrow_known"] is False
    assert out["prefer_charge"] is True
    assert out["bms_emergency"] is True
    assert out["charge_kwh"] >= 3.0
    assert out["projected_kwh"] < 5.0


def test_d18_keep_includes_overnight_until_late_refill():
    """Refill at 04:00 — keep must cover remaining today + overnight, not just rem."""
    assert surplus.drain_until_refill_starts_kwh(
        remaining_today_kwh=2.0,
        overnight_after_midnight_kwh=5.0,
        overnight_use_kwh=6.4,
        first_refill_start_m=0,
    ) == 2.0
    assert surplus.drain_until_refill_starts_kwh(
        remaining_today_kwh=2.0,
        overnight_after_midnight_kwh=5.0,
        overnight_use_kwh=6.4,
        first_refill_start_m=4 * 60,
    ) == 7.0
    assert surplus.drain_until_refill_starts_kwh(
        remaining_today_kwh=7.5,
        overnight_after_midnight_kwh=5.1,
        overnight_use_kwh=5.1,
        first_refill_start_m=12 * 60,
        planned_pv_remaining_kwh=0.9,
    ) == 11.7
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 3.0,
            "max_charge_power_kw": 7.7,
            "negative_refill_potential_kwh": 20.0,
        },
        horizon_ok=True,
        weather_bridge_active=False,
        p10_after_refill_ok=True,
        export_remaining=[slot("18:00", 0.26, day="today")],
        p_export_kw=3.6,
        drain_until_refill_kwh=surplus.drain_until_refill_starts_kwh(
            remaining_today_kwh=2.0,
            overnight_after_midnight_kwh=5.0,
            first_refill_start_m=4 * 60,
        ),
    )
    # trip 6.4 + drain 7.0 = 13.4 kWh
    assert arb["arbitrage_keep_kwh"] >= 13.4 - 1e-6
    assert 16.0 - arb["sellable_arbitrage_kwh"] >= 13.4 - 1e-6


def test_apply_d19_off_bridge_still_sets_hole():
    sur = {
        "pv_balance": {
            "horizon_ok": True,
            "horizon_reason": "horizon_covers_load",
            "horizon_deficit_kwh": 0.0,
            "weather_bridge_active": False,
            "energy_now_kwh": 5.5,
            "headroom_now_kwh": 26.5,
            "p10_deficit_kwh": 0.0,
        },
        "load_forecast": {
            "remaining_today_kwh": 1.0,
            "hours_left_today": 5.0,
            "overnight_after_midnight_kwh": 5.0,
            "overnight_kwh_est": 5.0,
        },
        "capacity_kwh": 32.0,
        "hard_min_soc_pct": 15.0,
        "post_export_buffer_soc_pct": 3.0,
    }
    out = surplus.apply_d19_d25_to_surplus(
        sur,
        energy_now_kwh=5.5,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        planned_pv_remaining_kwh=0.0,
        import_remaining_today=[slot("22:00", 0.22, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.33, day="tomorrow") for h in range(0, 12)],
        now=_now(19, 0),
        p_charge_kw=7.7,
        assumed_peak_import_gbp=0.40,
    )
    assert out["agile_buy"]["bms_emergency"] is True
    assert out["prefer_charge_horizon_hole"] is True
    assert float(out["horizon_hole_charge"]["charge_kwh"]) >= 1.0


def test_d18_17sep_style_keep_is_until_cheap_not_overnight_43():
    """49% / 7.5 left today / 5.1 overnight / noon ≤0 — keep is drain+floor.

    Evening load still counts (cannot treat overnight 5.1 as the only reserve).
    Remaining 0.9 kWh PV nets out of drain. Spare above that keep is sellable.
    """
    drain = surplus.drain_until_refill_starts_kwh(
        remaining_today_kwh=7.5,
        overnight_after_midnight_kwh=5.1,
        overnight_use_kwh=5.1,
        first_refill_start_m=12 * 60,
        planned_pv_remaining_kwh=0.9,
    )
    assert abs(drain - 11.7) < 1e-6
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=15.68,  # 49% of 32
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 2.5,
            "max_charge_power_kw": 7.9,
            "negative_refill_potential_kwh": 18.0,
        },
        horizon_ok=False,
        weather_bridge_active=True,
        p10_after_refill_ok=False,
        export_remaining=[slot("17:00", 0.227, day="today"), slot("17:30", 0.22, day="today")],
        p_export_kw=7.9,
        drain_until_refill_kwh=drain,
    )
    # trip 6.4 + drain 11.7 = 18.1 kWh (56%) > energy 15.68 → no sellable.
    # Honest: the pack does not have surplus above until-noon + 20% floor.
    assert arb["arbitrage_keep_kwh"] >= 18.0
    assert arb["sellable_arbitrage_kwh"] < 0.5
    assert arb["prefer_negative_arbitrage"] is False


def test_live_hold_waits_for_tomorrow_zero():
    """22:58 / 24% / quiet house — smear would soonest-buy; live holds for 01:30."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=7.68,  # 24%
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.4,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.2,
        hours_left_today=1.0,
        p10_deficit_kwh=40.0,
        import_remaining_today=[slot("23:00", 0.049, day="today")],
        import_tomorrow=[
            slot("00:00", 0.04, day="tomorrow"),
            slot("01:00", 0.001, day="tomorrow"),
            slot("01:30", -0.037, day="tomorrow"),
            slot("02:00", -0.013, day="tomorrow"),
        ],
        peak_import_gbp=0.43,
        now=_now(22, 58),
        p_charge_kw=7.7,
        live_drain_kw=0.35,
    )
    assert out["live_hold"] is True
    assert out["bms_too_late"] is False
    assert out["bms_emergency"] is False
    assert out["reason"] == "wait_fill_tomorrow_cheap"
    assert out["window_day"] == "tomorrow"
    assert out["fill_bridge"] is True


def test_live_hold_does_not_steal_today_18p():
    """Today 18p must not become the charge window when live holds for ≤0."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=7.68,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.4,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.2,
        hours_left_today=1.0,
        p10_deficit_kwh=40.0,
        import_remaining_today=[slot("23:00", 0.18, day="today")],
        import_tomorrow=[slot("01:30", -0.02, day="tomorrow")],
        peak_import_gbp=0.43,
        now=_now(22, 58),
        p_charge_kw=7.7,
        live_drain_kw=0.35,
    )
    assert out["live_hold"] is True
    assert out["window_day"] == "tomorrow"
    assert out["reason"] != "bms_floor_before_cheap"


def test_live_breach_still_soonest_buys():
    """1.2 kW live drain from 24% trips 20% before 01:30 — soonest stays."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=7.68,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.4,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.2,
        hours_left_today=1.0,
        p10_deficit_kwh=40.0,
        import_remaining_today=[slot("23:00", 0.049, day="today")],
        import_tomorrow=[slot("01:30", -0.037, day="tomorrow")],
        peak_import_gbp=0.43,
        now=_now(22, 58),
        p_charge_kw=7.7,
        live_drain_kw=1.20,
    )
    assert out["live_hold"] is False
    assert out["bms_too_late"] is True
    assert out["reason"] == "bms_floor_before_cheap"
    assert out["window_day"] == "today"


def test_already_at_20_still_soonest_with_live():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=6.4,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=0.5,
        hours_left_today=1.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("23:00", 0.05, day="today")],
        import_tomorrow=[slot("01:30", -0.02, day="tomorrow")],
        peak_import_gbp=0.40,
        now=_now(22, 58),
        p_charge_kw=7.7,
        live_drain_kw=0.20,
    )
    assert out["bms_too_late"] is True
    assert out["live_hold"] is False
    assert out["reason"] == "bms_floor_before_cheap"


def test_smear_without_live_still_soonest():
    """No live sample — fat overnight smear still soonest-buys (fail closed)."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=7.04,  # 22%
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.4,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=1.2,
        hours_left_today=1.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("23:00", 0.049, day="today")],
        import_tomorrow=[slot("01:30", -0.02, day="tomorrow")],
        peak_import_gbp=0.43,
        now=_now(23, 0),
        p_charge_kw=7.7,
    )
    assert out["live_hold"] is False
    assert out["prefer_charge"] is True
    assert out["window_day"] == "today"
    assert out["reason"] in (
        "bms_floor_before_cheap",
        "bms_floor_overnight",
        "cover_until_next_cheap",
    )


def test_continuing_house_takes_max_of_2h_and_instant():
    out = surplus.continuing_house_drain_kw(house_load_w=588.4, instant_load_w=420.0)
    assert out["live_drain_kw"] == 0.5884
    assert out["source"] == "house_w"
    spike = surplus.continuing_house_drain_kw(house_load_w=588.4, instant_load_w=3800.0)
    assert spike["live_drain_kw"] == 3.8
    assert spike["source"] == "instant_w"


def test_19sep_house_hold_waits_for_today_zero():
    """19 Sep 20:01 — 26%, house 0.59 kW, ≤0 at 23:00. Do not buy 18p now."""
    today = [
        slot("20:00", 0.18438, day="today"),
        slot("20:30", 0.15876, day="today"),
        slot("21:00", 0.19173, day="today"),
        slot("21:30", 0.14973, day="today"),
        slot("22:00", 0.14049, day="today"),
        slot("22:30", 0.08043, day="today"),
        slot("23:00", -0.00042, day="today"),
        slot("23:30", -0.00042, day="today"),
    ]
    tom = [slot(f"{h:02d}:00", -0.03, day="tomorrow") for h in range(0, 16)]
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=8.32,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.81,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=0.0,
        hours_left_today=3.98,
        p10_deficit_kwh=71.32,
        import_remaining_today=today,
        import_tomorrow=tom,
        peak_import_gbp=0.43,
        now=_now(20, 1),
        p_charge_kw=7.875,
        live_drain_kw=0.5884,
    )
    assert out["live_hold"] is True
    assert out["extend_cheap"] is False
    assert out["bms_too_late"] is False
    assert out["allow_any_rate"] is False
    assert out["reason"] != "bms_floor_before_cheap"
    assert out["reason"] != "cover_until_next_cheap"
    assert out["window_day"] != "today" or out["fill_bridge"] is True
    assert float(out["charge_kwh"] or 0) < 10.0 or out["window_day"] == "tomorrow"


def test_19sep_live_hold_does_not_15p_lead():
    """Same 20:01 rates, tomorrow not cheaper — fill stays on 23:00 ≤0, no 15p lead."""
    today = [
        slot("20:00", 0.18438, day="today"),
        slot("20:30", 0.15876, day="today"),
        slot("21:00", 0.19173, day="today"),
        slot("21:30", 0.14973, day="today"),
        slot("22:00", 0.14049, day="today"),
        slot("22:30", 0.08043, day="today"),
        slot("23:00", -0.00042, day="today"),
        slot("23:30", -0.00042, day="today"),
    ]
    tom = [slot(f"{h:02d}:00", -0.00042, day="tomorrow") for h in range(0, 16)]
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=8.32,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.81,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=0.0,
        hours_left_today=3.98,
        p10_deficit_kwh=71.32,
        import_remaining_today=today,
        import_tomorrow=tom,
        peak_import_gbp=0.43,
        now=datetime(2026, 9, 19, 20, 1, tzinfo=TZ),
        p_charge_kw=7.875,
        live_drain_kw=0.5884,
    )
    assert out["live_hold"] is True
    assert out["extend_cheap"] is False
    assert out["later_cheaper_zero"] is False
    assert out["fill_bridge"] is True
    assert out["window_day"] == "today"
    assert out["reason"] == "fill_at_best_cheap"
    assert out["allow_any_rate"] is False
    win = pack.best_charge_window(
        today,
        max_kwh=float(out["charge_kwh"]),
        p_charge_kw=7.875,
        charge_eff=0.95,
        prefer_negative=True,
        now=datetime(2026, 9, 19, 20, 1, tzinfo=TZ),
        exclude_peak=True,
        fill_to_need=True,
        extend_cheap=False,
        default_day="today",
    )
    assert win is not None
    assert win["start"] == "23:00"
    assert float(win["avg_rate"]) <= 0.0
    assert float(win["min_rate"]) <= 0.0


def test_actuator_disarms_expensive_live_charge_on_wait_plan():
    """20:40 wait plan must turn Force Grid off — pin must not keep 15p armed."""
    now = datetime(2026, 9, 19, 20, 40, tzinfo=TZ)
    hass = _FakeHass(
        {
            act.EXPORT_ENABLED: "off",
            act.CHARGE_ENABLED: "on",
            act.CHARGE_START: "20:00:00",
            act.CHARGE_END: "23:30:00",
            act.CHARGE_DATE: "2026-09-19",
            act.CHARGE_TARGET: "90",
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
        }
    )
    prop = {
        "ok": True,
        "export": {"arm": False},
        "charge": {
            "arm": False,
            "pending": True,
            "start": "00:00",
            "end": "16:00",
            "date": "2026-09-20",
            "target": 100,
        },
        "payload": "",
    }
    out = act.apply_overlay(hass, prop, now=now)
    assert hass.states[act.CHARGE_ENABLED] == "off"
    assert any("charge helper OFF" in a for a in out["applied"])
    assert not any("pinned live charge window" in a for a in out["applied"])


def test_too_late_does_not_inherit_100pct_fill():
    """SOC-drop burst 3.8 kW — slice only, never pull the 23.7 kWh fill onto 18p."""
    today = [
        slot("20:00", 0.18438, day="today"),
        slot("23:00", -0.00042, day="today"),
        slot("23:30", -0.00042, day="today"),
    ]
    tom = [slot(f"{h:02d}:00", -0.03, day="tomorrow") for h in range(0, 16)]
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=8.32,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.81,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=0.0,
        hours_left_today=3.98,
        p10_deficit_kwh=71.32,
        import_remaining_today=today,
        import_tomorrow=tom,
        peak_import_gbp=0.43,
        now=_now(20, 1),
        p_charge_kw=7.875,
        live_drain_kw=3.8034,
    )
    assert out["live_hold"] is False
    assert out["bms_too_late"] is True
    assert out["reason"] == "bms_floor_before_cheap"
    assert out["fill_bridge"] is False
    assert float(out["charge_kwh"]) < 16.0
    assert float(out["charge_kwh"]) >= 0.5


def test_d18_keep_uses_live_house_when_smear_low():
    """16:16 D18 — PV-credit smear ~0, live 0.6 kW × 9.2 h raises keep above 23%."""
    drain = surplus.drain_until_refill_starts_kwh(
        remaining_today_kwh=2.0,
        overnight_after_midnight_kwh=0.8,
        overnight_use_kwh=6.4,
        first_refill_start_m=90,
        planned_pv_remaining_kwh=7.8,
        live_drain_kw=0.60,
        now_m=16 * 60 + 16,
    )
    # smear = max(0, 2.0+0.8-7.8)=0; live = 0.6 * ((1440-976+90)/60) ≈ 5.54
    assert drain >= 5.0
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=29.12,  # 91%
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 2.0,
            "max_charge_power_kw": 7.7,
            "negative_refill_potential_kwh": 20.0,
            "first_negative_start_m": 90,
        },
        horizon_ok=False,
        weather_bridge_active=True,
        p10_after_refill_ok=False,
        export_remaining=[slot("17:00", 0.22, day="today")],
        p_export_kw=7.7,
        drain_until_refill_kwh=drain,
    )
    # keep ≥ 20% + 5.5 kWh ≈ 11.9 kWh (37%)
    assert arb["arbitrage_keep_kwh"] >= 11.8
    assert arb["arbitrage_keep_soc_pct"] >= 36.0
    # still sellable from 91%
    assert arb["prefer_negative_arbitrage"] is True
    assert arb["sellable_arbitrage_kwh"] >= 10.0


def test_d18_sells_spare_above_until_cheap_keep():
    """Higher SOC / smaller evening load → sell down to until-cheap keep."""
    drain = surplus.drain_until_refill_starts_kwh(
        remaining_today_kwh=2.0,
        overnight_after_midnight_kwh=5.1,
        overnight_use_kwh=5.1,
        first_refill_start_m=12 * 60,
        planned_pv_remaining_kwh=0.5,
    )
    arb = surplus.evaluate_negative_arbitrage(
        energy_now_kwh=22.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        tomorrow_refill={
            "includes_negative": True,
            "negative_hours": 2.5,
            "max_charge_power_kw": 7.9,
            "negative_refill_potential_kwh": 18.0,
        },
        horizon_ok=False,
        weather_bridge_active=True,
        p10_after_refill_ok=False,
        export_remaining=[slot("17:00", 0.227, day="today")],
        p_export_kw=7.9,
        drain_until_refill_kwh=drain,
    )
    assert arb["prefer_negative_arbitrage"] is True
    # keep ≈ 20%+drain(6.6) = 13.0; sellable ≈ 22-13 = 9
    assert arb["sellable_arbitrage_kwh"] >= 8.0
    assert arb["arbitrage_keep_soc_pct"] < 43.0


def test_unpublished_morning_cover_ok_does_not_buy_overnight_bms():
    """Tue 22 Sep 08:26 — cover to 16:05 is healthy; do not buy 30p for overnight."""
    today = [
        slot(f"{h:02d}:{m:02d}", 0.30 + (0.002 if (h, m) != (10, 0) else 0.004), day="today")
        for h in range(8, 16)
        for m in (0, 30)
    ]
    # Peak window rates so house_need_rate_ok still sees 30p as qualifying vs ~60p.
    today.append(slot("16:00", 0.60, day="today"))
    today.append(slot("16:30", 0.58, day="today"))
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=14.08,
        capacity_kwh=32.0,
        hard_min_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.4,
        planned_pv_remaining_kwh=11.77,
        load_remaining_today_kwh=17.99,
        hours_left_today=15.5,
        p10_deficit_kwh=123.97,
        import_remaining_today=today,
        import_tomorrow=[],
        peak_import_gbp=0.607,
        now=_now(8, 26),
        p_charge_kw=7.86,
        live_drain_kw=1.1545,
    )
    assert out["tomorrow_known"] is False
    assert out["cover_ok"] is True
    assert out["reason"] == "wait_planned_pv_covers"
    assert out["prefer_charge"] is False
    assert out["bms_emergency"] is False
    assert out["charge_kwh"] == 0.0
    assert out["bms_path"] == "same_as_cover_unpublished_morning"


if __name__ == "__main__":
    tests = [
        test_helper_below_20_is_clamped,
        test_high_soc_does_not_emergency_buy,
        test_tonight_cover_enlarged_to_survive_overnight,
        test_later_recharge_sizes_only_until_that_slot,
        test_too_late_for_cheap_slot_buys_sooner,
        test_already_at_trip_is_too_late,
        test_off_weather_bridge_still_buys_to_avoid_bms,
        test_cover_needed_no_slot_still_bms_buys,
        test_fill_not_overridden_when_already_big_enough,
        test_dummy_horizon_after_1605_still_protects_overnight,
        test_unpublished_morning_cover_ok_does_not_buy_overnight_bms,
        test_d18_keep_covers_drain_until_refill,
        test_d18_keep_includes_overnight_until_late_refill,
        test_d18_17sep_style_keep_is_until_cheap_not_overnight_43,
        test_d18_sells_spare_above_until_cheap_keep,
        test_live_hold_waits_for_tomorrow_zero,
        test_live_hold_does_not_steal_today_18p,
        test_live_breach_still_soonest_buys,
        test_already_at_20_still_soonest_with_live,
        test_smear_without_live_still_soonest,
        test_continuing_house_takes_max_of_2h_and_instant,
        test_19sep_house_hold_waits_for_today_zero,
        test_19sep_live_hold_does_not_15p_lead,
        test_actuator_disarms_expensive_live_charge_on_wait_plan,
        test_too_late_does_not_inherit_100pct_fill,
        test_d18_keep_uses_live_house_when_smear_low,
        test_keep_soc_uses_surplus_d18_keep,
        test_export_min_soc_pin_allows_raise_not_lower,
        test_keep_soc_never_below_20,
        test_v4_never_ends_below_20,
        test_apply_d19_off_bridge_still_sets_hole,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(failed)
