"""Rev 53: cover-first, clip sold, pin live sell, fill ceiling, extras.

Closes the second-pass gap list (findings 1–26). No HA.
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
fa = _load("live_forecast_accuracy", HERE / "live_forecast_accuracy.py")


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


# --- 1 later-today ≤0 must not skip a cover hole ---
def test_cover_first_beats_later_today_zero():
    """11:00 floor risk + 22:00 −2p must cover now, not stamp a 100% fill."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=6.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=1.0,
        load_remaining_today_kwh=8.0,
        hours_left_today=13.0,
        p10_deficit_kwh=24.0,
        import_remaining_today=[
            slot("12:00", 0.22, day="today"),
            slot("22:00", -0.02, day="today"),
        ],
        import_tomorrow=_zeros("tomorrow"),
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    assert out["cover_ok"] is False
    assert out["reason"] in (
        "cover_until_next_cheap",
        "bms_floor_before_cheap",
        "bms_floor_overnight",
    )
    assert out["fill_bridge"] is False
    assert out["pending_tomorrow_fill"] is True
    assert out["window_day"] == "today"
    assert out["charge_kwh"] < 20.0


# --- 2 window_day tomorrow when only tomorrow slots exist ---
def test_cover_window_day_tomorrow_when_today_empty():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=6.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=1.0,
        load_remaining_today_kwh=8.0,
        hours_left_today=4.0,
        p10_deficit_kwh=24.0,
        import_remaining_today=[],
        import_tomorrow=_zeros("tomorrow") + [slot("12:00", 0.22, day="tomorrow")],
        peak_import_gbp=0.40,
        now=_now(20, 0),
        p_charge_kw=3.6,
    )
    assert out["cover_ok"] is False
    assert out["window_day"] == "tomorrow"
    assert out["prefer_charge"] is True


# --- 3 overnight drain is never the 20% SOC helper ---
def test_cover_does_not_stack_38pct_overnight_helper():
    """day_floor ~18% + remaining-today; 20% SOC helper is not extra drain."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=10.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.4,  # 20% of 32 — must not be used as drain
        planned_pv_remaining_kwh=2.0,
        load_remaining_today_kwh=4.0,
        hours_left_today=10.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[],
        import_tomorrow=_zeros("tomorrow", hours=range(2, 14)),
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
        overnight_after_midnight_kwh=2.0,
    )
    # Recharge at 02:00: 10 + 2 - 4 - 2 = 6. D30 day_floor is 23% (7.36).
    # If 6.4 helper leaked in: 10+2-4-6.4=1.6 (much lower trough).
    # Midnight 00:00 zeros would zero after_mid (real recharge) and hide a leak.
    assert out["project_path"] == "through_overnight"
    assert abs(out["projected_kwh"] - 6.0) < 0.05
    assert abs(out["day_floor_kwh"] - 7.36) < 0.02
    assert out["cover_ok"] is False


# --- 4 clip sold, not Hold-for-tomorrow-export ---
def test_clip_on_bridge_is_export_not_d19_hold():
    pb = surplus.compute_pv_balance(
        energy_now_kwh=31.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        overnight_use_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        pv_remaining_today_kwh=4.0,
        pv_tomorrow_kwh=8.0,
        load_forecast={
            "remaining_today_kwh": 1.0,
            "tomorrow_kwh": 8.0,
            "full_day_today_kwh": 12.0,
        },
        soc_spare_kwh=18.0,
        pv_horizon={
            "horizon_ok": True,
            "horizon_reason": "horizon_covers_load",
            "total_deficit_kwh": 0.0,
            "p10_horizon_ok": False,
            "p10_horizon_reason": "cloudy_or_deficit_ahead",
            "p10_deficit_kwh": 10.0,
            "days": [
                {"offset_days": 0, "p10_kwh": 8.0, "dampened_kwh": 8.0, "load_kwh": 1.0},
                {"offset_days": 1, "p10_kwh": 20.0, "dampened_kwh": 28.0, "load_kwh": 8.0},
            ],
        },
    )
    assert pb["weather_bridge_active"] is True
    assert float(pb["spill_clip_kwh"]) >= 0.5
    out = {
        "pv_balance": pb,
        "prefer_negative_arbitrage": False,
        "arbitrage_mode": False,
        "any_surplus_clears": False,
        "prefer_export_surplus": False,
        "any_reserve_clears": False,
        "load_forecast": {
            "remaining_today_kwh": 1.0,
            "hours_left_today": 8.0,
            "overnight_kwh_est": 3.0,
        },
    }
    surplus.apply_d19_d25_to_surplus(
        out,
        export_past=[slot("16:00", 0.20)],
        export_today_all=[slot("16:00", 0.20)],
        export_tomorrow=[slot("16:00", 0.30)],
        export_remaining=[slot("18:00", 0.22)],
        p_export_kw=3.6,
        now=_now(14, 0),
        assumed_peak_import_gbp=0.40,
        energy_now_kwh=31.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
    )
    assert out["recommended_mode_hint"] == "export_surplus_today"
    assert out["prefer_export_surplus"] is True
    assert out["prefer_hold_for_better_export"] is False


# --- 5 clip is p10 tomorrow + today overfill ---
def test_clip_is_p10_not_dampened_mean():
    pb = surplus.compute_pv_balance(
        energy_now_kwh=31.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        overnight_use_soc_pct=20.0,
        post_export_buffer_soc_pct=3.0,
        pv_remaining_today_kwh=8.0,
        pv_tomorrow_kwh=28.0,
        load_forecast={
            "remaining_today_kwh": 1.0,
            "tomorrow_kwh": 8.0,
            "full_day_today_kwh": 12.0,
        },
        soc_spare_kwh=18.0,
        pv_horizon={
            "horizon_ok": True,
            "p10_horizon_ok": False,
            "p10_deficit_kwh": 8.0,
            "days": [
                {"offset_days": 0, "p10_kwh": 4.0, "dampened_kwh": 8.0, "load_kwh": 1.0},
                {"offset_days": 1, "p10_kwh": 10.0, "dampened_kwh": 28.0, "load_kwh": 8.0},
            ],
        },
    )
    # mean spill uses 28 PV; p10 spill uses 10. Clip must follow p10.
    assert pb["spill_clip_kwh"] == pb["p10_spill_tomorrow_kwh"] + pb["p10_today_overfill_kwh"]
    assert pb["spill_clip_kwh"] + 1e-9 < pb["spill_tomorrow_kwh"]
    assert pb["p10_today_overfill_kwh"] >= 0.0


# --- 6 live Agile peak, not the 40p helper ---
def test_live_agile_peak_beats_helper():
    peak = surplus.live_agile_peak_import_gbp(
        [slot("16:00", 0.33, day="today"), slot("17:00", 0.41, day="today")],
        [slot("16:30", 0.38, day="tomorrow")],
        now=_now(11, 0),
        fallback=0.40,
    )
    assert abs(peak - 0.41) < 1e-9
    empty = surplus.live_agile_peak_import_gbp([], [], now=_now(11, 0), fallback=0.40)
    assert abs(empty - 0.40) < 1e-9


# --- 7 / 23 pin live export + suppress swm:2 ---
class FakeHass:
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


def test_live_export_suppresses_swm2_and_keeps_window():
    now = _now(18, 40)
    hass = FakeHass(
        {
            act.EXPORT_ENABLED: "on",
            act.EXPORT_START: "18:30:00",
            act.EXPORT_END: "19:00:00",
            act.EXPORT_DATE: "2026-08-18",
            act.EXPORT_MIN_SOC: "13",
            act.CHARGE_ENABLED: "off",
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
        }
    )
    prop = {
        "ok": True,
        "export": {
            "arm": False,
            "start": "20:00",
            "end": "20:30",
            "min_soc": 38,
            "date": "2026-08-18",
        },
        "charge": {"arm": False},
        "payload": "v2#swm:2",
    }
    out = act.apply_overlay(hass, prop, now=now)
    assert hass.states[act.EXPORT_ENABLED] == "on"
    assert hass.states[act.EXPORT_START] == "18:30:00"
    assert hass.states[act.EXPORT_END] == "19:00:00"
    assert any("suppressed swm:2" in a for a in out["applied"])
    settings_writes = [
        c for c in hass.calls if c[1].get("entity_id") == act.DEFAULT_SETTINGS_ENTITY
    ]
    assert not settings_writes


# --- 10 / 26 extras skip only live, pin charge only live ---
def test_reserved_future_charge_not_skipped_or_pinned():
    assert (
        surplus.extra_live_window_skip_reason(
            in_export_window=False,
            in_charge_window=False,
            charge_pending_today=True,
        )
        is None
    )
    now = _now(0, 10)
    hass = FakeHass(
        {
            act.EXPORT_ENABLED: "off",
            act.CHARGE_ENABLED: "on",
            act.CHARGE_START: "02:00:00",
            act.CHARGE_END: "05:00:00",
            act.CHARGE_DATE: "2026-08-18",
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
        }
    )
    prop = {"ok": True, "export": {"arm": False}, "charge": {"arm": False}, "payload": ""}
    act.apply_overlay(hass, prop, now=now)
    assert hass.states[act.CHARGE_ENABLED] == "off"


# --- 11 HH profile projection ---
def test_later_today_cover_uses_hh_profile_not_clock_frac():
    profile = [0.1] * 48
    # 11:00 = slot 22; 14:00 = slot 28 → 6 slots × 0.1 = 0.6 kWh
    # clock-frac of remaining 4.0 over 13h until 14:00/13 ≈ 0.92
    out = surplus.project_energy_until_cheap(
        energy_now_kwh=10.0,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=4.0,
        overnight_use_kwh=6.0,
        hours_left_today=13.0,
        next_day="today",
        next_start_m=14 * 60,
        now_m=11 * 60,
        profile_kwh=profile,
        now_slot=22,
    )
    assert out["path"] == "later_today_hh"
    assert abs(out["projected_kwh"] - (10.0 - 0.6)) < 0.05


# --- 12 D29 cover intra clip 0.50–1.00; card stays 0.75–1.15 ---
def test_cover_intra_clip_tighter_than_card():
    assert fa.INTRA_COVER_CLIP == (0.50, 1.00)
    src = (HERE / "live_forecast_accuracy.py").read_text(encoding="utf-8")
    assert "solcast_remaining_today_kwh_planned_cover" in src
    planner = (HERE / "live_planner.py").read_text(encoding="utf-8")
    assert "solcast_remaining_today_kwh_planned_cover" in planner


# --- 13 prefer_negative empty zeros → None ---
def test_prefer_negative_no_cheapest12_fallback():
    win = pack.best_charge_window(
        [slot("02:00", 0.08, day="tomorrow"), slot("03:00", 0.09, day="tomorrow")],
        max_kwh=6.0,
        p_charge_kw=3.6,
        prefer_negative=True,
        now=_now(16, 10),
        default_day="tomorrow",
    )
    assert win is None


# --- 14 ≤0 always fills headroom (even if p10 already covered) ---
def test_fill_zero_when_p10_deficit_zero():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=10.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=2.0,
        planned_pv_remaining_kwh=8.0,
        load_remaining_today_kwh=2.0,
        hours_left_today=8.0,
        p10_deficit_kwh=0.0,
        import_remaining_today=[slot("02:00", -0.05, day="today")],
        import_tomorrow=[slot(f"{h:02d}:00", 0.12, day="tomorrow") for h in range(0, 12)],
        peak_import_gbp=0.40,
        now=_now(1, 0),
        p_charge_kw=3.6,
    )
    assert out["fill_bridge"] is True
    assert abs(out["charge_kwh"] - 22.0) < 1e-6


# --- 15 V15 fill_bridge requires ≤0 ---
def test_v15_fill_bridge_rejects_15p_spread():
    plan = {
        "mode": "charge",
        "charge": {"enabled": True, "start": "02:00", "end": "04:00", "kwh": 6.0},
        "export": {},
        "actions": [{"type": "charge"}],
        "meta": {},
    }
    ctx = {
        "surplus": {
            "agile_buy": {"fill_bridge": True},
            "horizon_hole_charge": {"intent": "house_need"},
        },
        "rates": {
            "import_remaining_today": [slot("02:00", 0.23, day="today")],
        },
        "constraints": {"assumed_peak_import_gbp": 0.40, "min_charge_spread_gbp": 0.15},
        "battery": {"soc_pct": 40.0},
    }
    out, errors, rules = val.v15_charge_eligibility(plan, ctx)
    assert any("V15:FORCE_OFF" in r for r in rules)
    assert out["meta"]["v15"]["fill_bridge"] is True


def test_v15_cover_still_allows_15p_spread():
    plan = {
        "mode": "charge",
        "charge": {"enabled": True, "start": "12:00", "end": "13:00", "kwh": 2.0},
        "export": {},
        "actions": [{"type": "charge"}],
        "meta": {},
    }
    ctx = {
        "surplus": {
            "agile_buy": {"fill_bridge": False},
            "horizon_hole_charge": {"intent": "house_need"},
        },
        "rates": {
            "import_remaining_today": [slot("12:00", 0.23, day="today")],
        },
        "constraints": {"assumed_peak_import_gbp": 0.40, "min_charge_spread_gbp": 0.15},
        "battery": {"soc_pct": 20.0},
    }
    out, errors, rules = val.v15_charge_eligibility(plan, ctx)
    assert not any("V15:FORCE_OFF" in r for r in rules)


# --- 16 first pack includes today when rem load passed ---
def test_first_pack_includes_today_remaining():
    out = pack.build_pv_pack(
        solcast_today=14.0,
        solcast_tomorrow=10.0,
        solcast_remaining=6.0,
        estimate10_today=6.0,
        estimate10_tomorrow=4.0,
        estimate10_remaining=2.5,
        dampen_factor=1.0,
        site_bias=1.0,
        remaining_today_load_kwh=5.0,
        daily_load_kwh=12.0,
    )
    hz = out["horizon"]
    assert hz["includes_today_remaining"] is True
    assert hz["days"][0]["offset_days"] == 0
    assert abs(float(hz["days"][0]["load_kwh"]) - 5.0) < 1e-9


# --- 17 / 18 ceiling 100 on fill; clip-end min_soc ---
def test_fill_bridge_ceiling_100_else_90():
    fill_ctx = {"constraints": {}, "surplus": {"agile_buy": {"fill_bridge": True}}}
    hold_ctx = {"constraints": {}, "surplus": {"agile_buy": {"fill_bridge": False}}}
    assert act._charge_ceiling(fill_ctx) == 100
    assert act._charge_ceiling(hold_ctx) == 90


def test_weather_bridge_min_soc_is_clip_end():
    plan = {"meta": {}}
    ctx = {
        "battery": {"energy_kwh": 24.0, "capacity_kwh": 32.0, "arbitrage_mode": False},
        "surplus": {
            "weather_bridge_active": True,
            "pv_balance": {"spill_clip_kwh": 3.2, "energy_now_kwh": 24.0},
        },
    }
    keep = act._keep_soc(plan, ctx)
    # (24 - 3.2) / 32 = 65%
    assert keep == 65


def test_clip_min_soc_floors_at_overnight_keep():
    """p10 clip larger than energy-above-floor must not sell through the keep."""
    plan = {"meta": {}}
    ctx = {
        "battery": {"energy_kwh": 13.0, "capacity_kwh": 32.0, "arbitrage_mode": False},
        "surplus": {
            "weather_bridge_active": True,
            "pv_balance": {
                "spill_clip_kwh": 5.0,
                "overnight_floor_kwh": 12.16,
                "energy_now_kwh": 13.0,
                "weather_bridge": {"sellable_clip_kwh": 0.84},
            },
        },
    }
    keep = act._keep_soc(plan, ctx)
    assert keep == 38


def test_cover_skips_non_qualifying_today_uses_tomorrow():
    """30p today vs 41p peak is not 15p-eligible — cover tomorrow, keep ≤0 fill."""
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=6.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=1.0,
        load_remaining_today_kwh=8.0,
        hours_left_today=10.0,
        p10_deficit_kwh=24.0,
        import_remaining_today=[slot("12:00", 0.30, day="today")],
        import_tomorrow=_zeros("tomorrow", hours=range(0, 12)),
        peak_import_gbp=0.41,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    assert out["cover_ok"] is False
    # 6 + 1 − 8 kWh remaining would trip 15% before tomorrow 00:00 —
    # D30 buys the remaining today 30p rather than wait for the BMS dump.
    assert out["bms_too_late"] is True
    assert out["reason"] == "bms_floor_before_cheap"
    assert out["fill_bridge"] is False
    assert out["window_day"] == "today"
    assert out["allow_any_rate"] is True
    assert out["pending_tomorrow_fill"] is True
    assert out["prefer_charge"] is True


# --- 19 holiday blends after-midnight overnight ---
def test_holiday_blends_after_midnight_overnight():
    lf = {
        "remaining_today_kwh": 8.0,
        "overnight_kwh_est": 5.0,
        "overnight_after_midnight_kwh": 3.0,
        "assumed_daily_load_kwh": 12.0,
        "full_day_today_kwh": 12.0,
        "tomorrow_kwh": 12.0,
    }
    start = datetime(2026, 8, 24, 0, 0, tzinfo=TZ)
    end = datetime(2026, 8, 28, 18, 0, tzinfo=TZ)
    out = surplus.apply_holiday_load(
        lf,
        enabled=True,
        start=start,
        end=end,
        ref_date=datetime(2026, 8, 24).date(),
        now=datetime(2026, 8, 24, 20, 0, tzinfo=TZ),
    )
    assert out["holiday_applied"] is True
    assert out["overnight_after_midnight_kwh"] < 3.0
    assert "holiday_raw_overnight_after_midnight_kwh" in out


def test_holiday_overnight_wins_over_occupied_hh_profile():
    """D29 must not overwrite holiday 40% drain with occupied HH slots."""
    profile = [0.25] * 48
    lf = {
        "remaining_today_kwh": 8.0,
        "overnight_kwh_est": 5.0,
        "overnight_after_midnight_kwh": 3.5,
        "assumed_daily_load_kwh": 12.0,
        "full_day_today_kwh": 12.0,
        "tomorrow_kwh": 12.0,
        "profile_kwh": profile,
        "now_slot": 40,
    }
    start = datetime(2026, 8, 24, 0, 0, tzinfo=TZ)
    end = datetime(2026, 8, 28, 18, 0, tzinfo=TZ)
    hol = surplus.apply_holiday_load(
        lf,
        enabled=True,
        start=start,
        end=end,
        ref_date=datetime(2026, 8, 24).date(),
        now=datetime(2026, 8, 24, 20, 0, tzinfo=TZ),
    )
    assert hol["overnight_after_midnight_kwh"] < 3.5
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=12.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=6.4,
        planned_pv_remaining_kwh=0.0,
        load_remaining_today_kwh=float(hol["remaining_today_kwh"]),
        hours_left_today=4.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[],
        import_tomorrow=_zeros("tomorrow", hours=range(0, 12)),
        peak_import_gbp=0.40,
        now=datetime(2026, 8, 24, 20, 0, tzinfo=TZ),
        p_charge_kw=3.6,
        profile_kwh=hol.get("profile_kwh"),
        now_slot=40,
        overnight_after_midnight_kwh=hol.get("overnight_after_midnight_kwh"),
    )
    # Occupied HH 00–cheap would be ~1.5–3 kWh; holiday drain is smaller.
    # through_overnight uses remaining + holiday after-midnight, not 0.25*14.
    assert out["project_path"] == "through_overnight"
    occupied_am = 0.25 * 14
    assert out["projected_kwh"] > 12.0 - float(hol["remaining_today_kwh"]) - occupied_am + 0.2


# --- 20 / 21 / 22 fail-closed defaults ---
def test_weather_bridge_missing_p10_fails_closed():
    """HA drops falsey p10_horizon_ok — other p10 fields still mean fail-closed."""
    br = surplus.evaluate_weather_bridge(
        horizon={"horizon_ok": True, "p10_deficit_kwh": 8.5}
    )
    assert br["p10_horizon_ok"] is False
    assert br["weather_bridge_active"] is True
    assert br["p10_after_refill_ok"] is False


def test_mean_only_horizon_does_not_invent_weather_bridge():
    br = surplus.evaluate_weather_bridge(
        horizon={"horizon_ok": True, "horizon_reason": "horizon_covers_load"}
    )
    assert br["p10_horizon_ok"] is True
    assert br["weather_bridge_active"] is False


def test_horizon_marginal_after_refill_is_not_ok():
    br = surplus.evaluate_weather_bridge(
        horizon={
            "p10_horizon_ok": False,
            "p10_deficit_kwh": 4.0,
            "p10_after_refill_ok": True,
            "p10_after_refill_reason": "horizon_marginal",
        }
    )
    assert br["p10_after_refill_ok"] is False


def test_planned_pv_none_is_zero_not_dampened():
    out = surplus.evaluate_agile_buy_bridge(
        weather_bridge_active=True,
        energy_now_kwh=16.0,
        capacity_kwh=32.0,
        hard_min_soc_pct=15.0,
        post_export_buffer_soc_pct=3.0,
        overnight_use_kwh=4.0,
        planned_pv_remaining_kwh=None,
        load_remaining_today_kwh=4.0,
        hours_left_today=10.0,
        p10_deficit_kwh=20.0,
        import_remaining_today=[slot("12:00", 0.23, day="today")],
        import_tomorrow=_zeros("tomorrow"),
        peak_import_gbp=0.40,
        now=_now(11, 0),
        p_charge_kw=3.6,
    )
    assert out["planned_pv_remaining_kwh"] == 0.0


# --- planner source contracts for extras / 00:05 / first pack ---
def test_planner_source_contracts():
    src = (HERE / "live_planner.py").read_text(encoding="utf-8")
    assert 'trigger="midnight_arm"' in src or 'trigger="midnight_arm"' in src
    assert "midnight_arm" in src
    assert "extra_cover" in src
    assert "force_grid_charge_end" in src
    assert "site_bias=1.0" in src
    assert "remaining_today_load_kwh=rem_load_early" in src
    assert "pending_tomorrow_fill" in src
    assert "agile_pending = bool(agile.get(\"pending_tomorrow_fill\"))" in src
    assert "charge_pending_today=False" in src
    assert "_stamp_pending_tomorrow_fill" in src
    assert "Stamp tomorrow" in src or "today cover pick cannot drop" in src
    act_src = (HERE / "live_actuator.py").read_text(encoding="utf-8")
    assert "suppressed swm:2 during live export" in act_src
    assert "pin_export = bool(export_live)" in act_src


if __name__ == "__main__":
    tests = [
        test_cover_first_beats_later_today_zero,
        test_cover_window_day_tomorrow_when_today_empty,
        test_cover_does_not_stack_38pct_overnight_helper,
        test_clip_on_bridge_is_export_not_d19_hold,
        test_clip_is_p10_not_dampened_mean,
        test_live_agile_peak_beats_helper,
        test_live_export_suppresses_swm2_and_keeps_window,
        test_reserved_future_charge_not_skipped_or_pinned,
        test_later_today_cover_uses_hh_profile_not_clock_frac,
        test_cover_intra_clip_tighter_than_card,
        test_prefer_negative_no_cheapest12_fallback,
        test_fill_zero_when_p10_deficit_zero,
        test_v15_fill_bridge_rejects_15p_spread,
        test_v15_cover_still_allows_15p_spread,
        test_first_pack_includes_today_remaining,
        test_fill_bridge_ceiling_100_else_90,
        test_weather_bridge_min_soc_is_clip_end,
        test_clip_min_soc_floors_at_overnight_keep,
        test_cover_skips_non_qualifying_today_uses_tomorrow,
        test_holiday_blends_after_midnight_overnight,
        test_holiday_overnight_wins_over_occupied_hh_profile,
        test_weather_bridge_missing_p10_fails_closed,
        test_mean_only_horizon_does_not_invent_weather_bridge,
        test_horizon_marginal_after_refill_is_not_ok,
        test_planned_pv_none_is_zero_not_dampened,
        test_planner_source_contracts,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"OK  {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(failed)
