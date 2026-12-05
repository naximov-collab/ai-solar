"""P7 / C16: slot-path trough, D31 residual, leftover overwrite, fail-closed Agile."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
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


traj = _load("trajectory", HERE / "live_trajectory.py")
facts = _load("facts", HERE / "live_facts.py")
_load("agile_forecast", HERE / "live_agile_forecast.py")
policy = _load("policy", HERE / "live_policy.py")
writer = _load("writer", HERE / "live_writer.py")
v2 = _load("v2", HERE / "live_v2.py")

def test_d31_morning_spike_does_not_scale_overnight():
    profile = [0.20] * 48
    out = traj.apply_d31_residual(profile, now_slot=20, residual_kwh_per_hh=0.10)
    assert abs(out[20] - 0.30) < 1e-6
    far = out[28]
    assert abs(far - 0.20) < 0.02

def test_remaining_pv_not_smeared_into_evening():
    # 10:00: remaining PV must not land at 18:00.
    eve = traj.allocate_remaining_pv(8.0, now_m=10 * 60, day="today", start_m=18 * 60)
    assert eve == 0.0
    mid = traj.allocate_remaining_pv(8.0, now_m=10 * 60, day="today", start_m=12 * 60)
    assert mid > 0.0
    past = traj.allocate_remaining_pv(8.0, now_m=10 * 60, day="today", start_m=8 * 60)
    assert past == 0.0

def test_trough_need_buys_just_enough_to_hold_20():
    now = datetime(2026, 9, 8, 22, 0, tzinfo=TZ)
    slots = []
    # Night: 0.4 kWh load / HH, no PV, 10 hours → 8 kWh drain.
    for i in range(20):
        m = (22 * 60 + i * 30) % (24 * 60)
        day = "today" if 22 * 60 + i * 30 < 24 * 60 else "tomorrow"
        local = now.replace(hour=0, minute=0) if day == "tomorrow" else now
        # start_utc from a fake clock
        start = datetime(2026, 9, 8 if day == "today" else 9, m // 60, m % 60, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=start.timestamp(),
                start_local=f"{m // 60:02d}:{m % 60:02d}",
                day=day,
                import_p=0.10 if i == 16 else 0.25,  # cheap at +8h
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.4,
            )
        )
    t = traj.project(
        slots,
        energy_kwh=8.0,
        capacity_kwh=32.0,
        floor_pct=20.0,
        now=now,
        use_p10=True,
    )
    # 20 HH × 0.4 = 8.0 drain; start 8.0 → trough 0; floor 6.4; need 6.4.
    # 10p at index 16 is after the trip, so D30 covers at/before the trip HH.
    assert abs(t.need_kwh - 6.4) < 1e-6
    assert abs(t.trough_kwh - 0.0) < 1e-6
    assert t.trip_index is not None
    assert t.next_cheap_index is not None
    assert t.next_cheap_index <= t.trip_index
    assert "d30_before_trip" in t.notes
    # G4 uses the unclipped physics walk (8 − 12×0.4 = 3.2), not the floor.
    assert t.energy_6h is not None
    assert abs(t.energy_6h - 3.2) < 0.05
    assert t.trough_local is not None

def test_need_includes_overnight_after_afternoon_cheap():
    """First cheap at 14:00 must not zero overnight D30 need."""
    now = datetime(2026, 9, 8, 13, 0, tzinfo=TZ)
    slots = []
    for i in range(24):
        start = now + timedelta(minutes=30 * i)
        m = start.hour * 60 + start.minute
        cheap = (14 * 60) <= m < (15 * 60) and start.date().isoformat() == "2026-09-08"
        slots.append(
            facts.Slot(
                index=i,
                start_utc=start.timestamp(),
                start_local=f"{start.hour:02d}:{start.minute:02d}",
                day="today" if start.date().isoformat() == "2026-09-08" else "tomorrow",
                import_p=0.10 if cheap else 0.25,
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.4,
            )
        )
    t = traj.project(
        slots,
        energy_kwh=7.36,
        capacity_kwh=32.0,
        floor_pct=20.0,
        now=now,
    )
    # 24 × 0.4 = 9.6 drain; trough 7.36 - 9.6 = -2.24; need = 6.4 - (-2.24) = 8.64
    assert t.next_cheap_index == 2
    assert t.need_kwh > 6.0
    assert t.trough_kwh < 2.0

def test_unpublished_stub_tomorrow_does_not_inflate_need():
    """Full stub tomorrow (load, no import) must not size a 20 kWh today buy."""
    now = datetime(2026, 9, 8, 13, 0, tzinfo=TZ)
    slots = []
    for i in range(72):
        start = now + timedelta(minutes=30 * i)
        day = "today" if start.date().isoformat() == "2026-09-08" else "tomorrow"
        m = start.hour * 60 + start.minute
        cheap = day == "today" and (14 * 60) <= m < (15 * 60)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=start.timestamp(),
                start_local=f"{start.hour:02d}:{start.minute:02d}",
                day=day,
                import_p=0.10 if cheap else (0.25 if day == "today" else None),
                export_p=0.15 if day == "today" else None,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.35,
            )
        )
    t = traj.project(
        slots,
        energy_kwh=7.36,
        capacity_kwh=32.0,
        floor_pct=20.0,
        now=now,
    )
    assert t.unpublished_agile is True
    # Today 13:00–24:00 + tomorrow 00:00–08:00 = 38 HH × 0.35 ≈ 13.3 drain.
    # Need lifts to 6.4, not a full dummy tomorrow (~20 kWh).
    assert t.need_kwh < 15.0
    assert t.need_kwh > 4.0

def test_unpublished_agile_is_flagged():
    now = datetime(2026, 9, 8, 14, 0, tzinfo=TZ)
    slots = [
        facts.Slot(
            index=0,
            start_utc=now.timestamp(),
            start_local="14:00",
            day="today",
            import_p=0.12,
            export_p=0.15,
            pv_exp_kwh=0.5,
            pv_p10_kwh=0.3,
            load_kwh=0.3,
        )
    ]
    assert traj.unpublished_tomorrow_agile(slots, now=now) is True

def test_facts_slot_pv_zero_after_16():
    now = datetime(2026, 9, 8, 10, 0, tzinfo=TZ)
    ctx = {
        "battery": {"soc_pct": 70, "energy_kwh": 22, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "remaining_today_kwh": 8.0, "tomorrow_kwh": 20.0, "horizon": {}},
        "surplus": {
            "load_forecast": {
                "profile_kwh": [round(0.25 * 1.38, 4)] * 48,
                "inday_scale": 1.38,
                "so_far_profile_kwh": 4.0,
            }
        },
        "rates": {"import_remaining_today": [], "tomorrow_import": []},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    eve = [s for s in f.slots if s.day == "today" and s.start_local == "18:00"]
    assert eve and eve[0].pv_exp_kwh == 0.0
    noon = [s for s in f.slots if s.day == "today" and s.start_local == "12:00"]
    assert noon and noon[0].pv_exp_kwh > 0.0
    assert "trajectory" in (f.extras or {})
    # Overnight load must not keep 1.38×
    night = [s for s in f.slots if s.day == "today" and s.start_local == "22:00"]
    assert night
    assert abs(night[0].load_kwh - 0.25) < 0.02

def test_sync_never_extra_skips():
    assert v2.extra_skip_live_window("sync", {"sell": {"helper_on": True}}) is False

def test_unpublished_agile_drops_tomorrow_charge():
    """T-P7-07(c): dummy unpublished Agile must not invent a tomorrow fill."""
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "16:00",
            "19:00",
            "2026-09-09",
            kwh=8.0,
            soc_end=40,
            kind="cover",
            day="tomorrow",
        ),
        reasons=["compose tomorrow cover"],
    )
    facts_obj = type("F", (), {})()
    facts_obj.extras = {"trajectory": {"need_kwh": 4.8, "unpublished_agile": True}}
    facts_obj.energy_kwh = 10.0
    facts_obj.capacity_kwh = 32.0
    facts_obj.live_windows = {}
    facts_obj.data_quality = {"horizon": {"state": "ok"}}
    out = policy.apply_trajectory_need(intent, facts_obj)
    assert out.charge is None
    assert out.mode == "hold"
    assert any("unpublished" in r for r in out.reasons)


def test_zero_cover_is_dropped_not_left_with_stale_target():
    """A cover resized to ~0 kWh must not keep the old SOC target."""
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "04:30",
            "05:00",
            "2026-10-09",
            kwh=0.64,
            soc_end=41.0,
            kind="cover",
            avg_import=0.055,
            day="tomorrow",
        ),
        reasons=["D28 weather-bridge"],
        plan={"mode": "charge", "why": "D28 weather-bridge", "charge": {"enabled": True}},
    )
    facts_obj = type("F", (), {})()
    facts_obj.extras = {"trajectory": {"need_kwh": 0.0, "unpublished_agile": False}}
    facts_obj.energy_kwh = 12.5
    facts_obj.capacity_kwh = 32.0
    facts_obj.p_charge_kw = 8.0
    facts_obj.live_windows = {}
    facts_obj.data_quality = {"horizon": {"state": "ok"}}
    out = policy.apply_trajectory_need(intent, facts_obj)
    assert out.charge is None
    assert out.mode == "hold"
    assert out.plan["charge"]["enabled"] is False

def test_walk_soc_never_below_floor():
    """T-P7-07(d): clipped path stays ≥ 20% even when raw trough is below."""
    now = datetime(2026, 9, 8, 22, 0, tzinfo=TZ)
    slots = []
    for i in range(16):
        start = datetime(2026, 9, 8, 22, 0, tzinfo=TZ) + timedelta(minutes=30 * i)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=start.timestamp(),
                start_local=f"{start.hour:02d}:{start.minute:02d}",
                day="today" if start.date().isoformat() == "2026-09-08" else "tomorrow",
                import_p=0.25,
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.8,
            )
        )
    path, trough = traj.walk_soc(
        slots,
        energy_kwh=8.0,
        capacity_kwh=32.0,
        floor_pct=20.0,
        now_utc=now.timestamp(),
    )
    floor = 6.4
    assert trough >= floor - 1e-9
    assert all(p >= floor - 1e-9 for p in path)


class _Hass:
    def __init__(self, states=None):
        self.states = dict(states or {})
        self.calls = []

    def get_state(self, entity_id, attribute=None):
        rec = self.states.get(entity_id)
        if rec is None:
            return None
        if isinstance(rec, dict):
            return rec.get(attribute) if attribute else rec.get("state")
        return rec

    def call_service(self, domain_service, **kwargs):
        self.calls.append((domain_service, kwargs))
        eid = kwargs.get("entity_id")
        if domain_service.endswith("turn_on"):
            self.states[eid] = "on"
        elif domain_service.endswith("turn_off"):
            self.states[eid] = "off"
        elif domain_service.endswith("set_value"):
            self.states[eid] = kwargs.get("value")
        elif domain_service.endswith("set_datetime"):
            self.states[eid] = kwargs.get("time") or kwargs.get("date")


def test_wrap_pair_sell_armed_charge_pending():
    """T-P7-07(e): wrap pair — sell armed/live, charge pending, Force Grid OFF."""
    now = datetime(2026, 9, 8, 16, 10, tzinfo=TZ)
    path = HERE / "_tmp_traj_wrap_pair.json"
    if path.exists():
        path.unlink()
    hass = _Hass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_datetime.force_grid_charge_start": "23:30:00",
        "input_datetime.force_grid_charge_end": "06:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-08",
        "input_number.force_grid_charge_target_soc": "90",
        "input_boolean.export_schedule_enabled": "on",
        "input_datetime.export_start_time": "17:30:00",
        "input_datetime.export_end_time": "00:30:00",
        "input_datetime.export_schedule_valid_date": "2026-09-08",
        "input_number.export_schedule_min_soc": "23",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "90" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "10",
    })
    res = writer.apply(
        hass,
        policy.hold_intent("export count 0 — extra_cover"),
        now=now,
        state=writer.WriterState(
            sell_state="armed",
            sell_start="17:30",
            sell_end="00:30",
            sell_date="2026-09-08",
            sell_keep=23,
            charge_state="reserved",
            charge_start="23:30",
            charge_end="06:00",
            charge_date="2026-09-08",
            charge_target=90,
            charge_kind="cover",
        ),
        trigger="extra_cover",
        writes_enabled=True,
        state_path=path,
    )
    assert res["sell_state"] == "armed"
    assert res["charge_state"] == "idle"
    assert res["state"]["pending_charge_start"] == "23:30"
    assert hass.states["input_boolean.force_battery_charge"] == "off"
    assert hass.states["input_boolean.export_schedule_enabled"] == "on"

def test_extra_does_not_skip_leftover_helper_on():
    """T-P7-07(f): leftover Export ON is not a skip; sync never skips."""
    now = datetime(2026, 9, 8, 11, 0, tzinfo=TZ)
    st = writer.WriterState()
    live = {
        "sell": {
            "helper_on": True,
            "armed": True,
            "start": "17:30",
            "end": "00:30",
            "date": "2026-09-08",
        }
    }
    snap = {
        "export_on": True,
        "export_start": "17:30",
        "export_end": "00:30",
        "export_date": "2026-09-08",
    }
    assert v2.extra_skip_live_window("sync", live, st, now=now, snap=snap) is False
    assert v2.extra_skip_live_window("extra_cover", live, st, now=now, snap=snap) is False

def test_tomorrow_load_not_smeared_by_today_residual():
    now = datetime(2026, 9, 8, 10, 0, tzinfo=TZ)
    ctx = {
        "battery": {"soc_pct": 70, "energy_kwh": 22, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "remaining_today_kwh": 8.0, "tomorrow_kwh": 20.0, "horizon": {}},
        "surplus": {
            "load_forecast": {
                "profile_kwh": [round(0.25 * 1.38, 4)] * 48,
                "inday_scale": 1.38,
                "so_far_profile_kwh": 4.0,
            }
        },
        "rates": {"import_remaining_today": [], "tomorrow_import": []},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    tom_noon = [s for s in f.slots if s.day == "tomorrow" and s.start_local == "12:00"]
    assert tom_noon
    assert abs(tom_noon[0].load_kwh - 0.25) < 0.02

def test_windows_from_sellable_picks_best_remaining_cluster():
    now = datetime(2026, 9, 4, 16, 10, tzinfo=TZ)
    slots = []
    for start, rate in (("17:30", 0.26), ("18:00", 0.24), ("18:30", 0.22), ("21:00", 0.18)):
        hh, mm = [int(x) for x in start.split(":")]
        dt = datetime(2026, 9, 4, hh, mm, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=len(slots),
                start_utc=dt.timestamp(),
                start_local=start,
                day="today",
                import_p=0.20,
                export_p=rate,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.2,
            )
        )
    win = traj.windows_from_sellable(
        8.0, slots, p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0
    )
    assert win is not None
    assert win["start"] == "17:30"
    assert win["end"] == "19:00"
    assert float(win["kwh"]) > 0.5


def test_decide_owns_clocks_from_trajectory_not_builders():
    """Live decide() picks charge clocks from windows_from_need, not v1 builders."""
    now = datetime(2026, 9, 8, 10, 0, tzinfo=TZ)
    ctx = {
        "battery": {
            "soc_pct": 40.0,
            "energy_kwh": 12.8,
            "capacity_kwh": 32.0,
            "soc_valid": True,
            "spare_exportable_kwh": 0.0,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0, "ok": True},
        "pv": {"ok": True, "remaining_today_kwh": 1.0, "tomorrow_kwh": 8.0, "horizon": {}},
        "surplus": {
            "prefer_charge_horizon_hole": True,
            "weather_bridge_active": True,
            "agile_buy": {"fill_bridge": True, "window_day": "today", "charge_kwh": 18.0},
            "horizon_hole_charge": {"charge_kwh": 18.0},
            "pv_balance": {"weather_bridge_active": True},
            "load_forecast": {"profile_kwh": [0.2] * 48},
        },
        "rates": {
            "import_remaining_today": [
                {"start": "11:30", "gbp_per_kwh": -0.009},
                {"start": "12:00", "gbp_per_kwh": -0.027},
                {"start": "12:30", "gbp_per_kwh": -0.020},
                {"start": "13:00", "gbp_per_kwh": -0.021},
            ],
            "tomorrow_import": [],
            "export_remaining_today": [],
        },
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="primary_daily", now=now)
    intent = policy.decide(f)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "11:30"
    assert intent.charge.end == "13:30"
    assert intent.charge.kind == "fill_bridge"
    assert (intent.plan.get("meta") or {}).get("clocks") == "trajectory"


def _hh_slots(now, n, *, import_for, load_kwh=0.35, pv_kwh=0.0, tomorrow_import=None):
    """n remaining HH from now. import_for(start_dt, day, m) -> rate|None."""
    slots = []
    for i in range(n):
        start = now + timedelta(minutes=30 * i)
        day = "today" if start.date() == now.date() else "tomorrow"
        m = start.hour * 60 + start.minute
        if day == "tomorrow" and tomorrow_import is None:
            rate = None
        elif day == "tomorrow":
            rate = tomorrow_import(start, m)
        else:
            rate = import_for(start, day, m)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=start.timestamp(),
                start_local=f"{start.hour:02d}:{start.minute:02d}",
                day=day,
                import_p=rate,
                export_p=0.15 if rate is not None else None,
                pv_exp_kwh=float(pv_kwh),
                pv_p10_kwh=float(pv_kwh) * 0.8,
                load_kwh=float(load_kwh),
            )
        )
    return slots


def test_cover_24p_vs_51p_peak_is_cheapest_slice_not_fill_100():
    """13:00 @ 24p vs 17:00 @ 51p — cover at 13:00 sized to trough-20%."""
    now = datetime(2026, 9, 10, 13, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if 16 * 60 <= m < 20 * 60:
            return 0.514
        if m == 13 * 60:
            return 0.238
        return 0.32

    slots = _hh_slots(now, 36, import_for=_imp, load_kwh=0.40, pv_kwh=0.0)
    # 8 kWh (25%) − 36×0.40 would go far below; unpublished cut = today + tom morning.
    t = traj.project(slots, energy_kwh=8.0, capacity_kwh=32.0, floor_pct=20.0, now=now)
    assert t.need_kwh > 0.5
    assert t.next_cheap_local == "13:00"
    assert abs(float(t.next_cheap_rate) - 0.238) < 1e-9
    assert "no_cheap_slot" not in t.notes
    assert t.unpublished_agile is True
    blob = max(0.0, 32.0 * 0.20 - 8.0)  # (20% − SOC) × cap = 0
    assert t.need_kwh != blob
    # Need is trough lift, not a full-pack fill.
    assert t.need_kwh < 20.0
    win = traj.windows_from_need(
        t.need_kwh,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        fill_100=False,
        trip_index=t.trip_index,
    )
    assert win is not None
    assert win["start"] == "13:00"
    assert win["kind"] == "cover"
    assert float(win["avg_import"]) < 0.30
    assert float(win["kwh"]) <= t.need_kwh + 1e-9
    # fill_100 must refuse 24p — only ≤0 clusters.
    fill = traj.windows_from_need(
        t.need_kwh, slots, p_charge_kw=8.0, now_utc=now.timestamp(), fill_100=True,
        headroom_kwh=24.0,
    )
    assert fill is None


def test_cover_30p_attaches_when_cheapest():
    now = datetime(2026, 9, 10, 13, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if 16 * 60 <= m < 20 * 60:
            return 0.40
        if m == 13 * 60:
            return 0.30
        return 0.36

    slots = _hh_slots(now, 22, import_for=_imp, load_kwh=0.45, pv_kwh=0.0)
    t = traj.project(slots, energy_kwh=7.0, capacity_kwh=32.0, floor_pct=20.0, now=now)
    assert t.need_kwh > 0.5
    assert abs(float(t.next_cheap_rate) - 0.30) < 1e-9
    win = traj.windows_from_need(
        t.need_kwh,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        trip_index=t.trip_index,
    )
    assert win is not None
    assert win["start"] == "13:00"
    assert float(win["avg_import"]) <= 0.36 + 1e-9
    assert win["kind"] == "cover"


def test_fill_100_still_only_zero_cluster():
    now = datetime(2026, 9, 8, 10, 0, tzinfo=TZ)
    slots = []
    for start, rate in (("11:30", -0.01), ("12:00", -0.02), ("12:30", 0.24), ("13:00", 0.24)):
        hh, mm = [int(x) for x in start.split(":")]
        dt = datetime(2026, 9, 8, hh, mm, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=len(slots),
                start_utc=dt.timestamp(),
                start_local=start,
                day="today",
                import_p=rate,
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.2,
            )
        )
    fill = traj.windows_from_need(
        4.0, slots, p_charge_kw=8.0, now_utc=now.timestamp(), fill_100=True, headroom_kwh=18.0
    )
    assert fill is not None
    assert fill["start"] == "11:30"
    assert fill["end"] == "12:30"
    assert fill["kind"] == "fill_100"
    # Already at the cap, inside the cluster: keep the window through its end.
    mid = datetime(2026, 9, 8, 12, 10, tzinfo=TZ)
    held = traj.windows_from_need(
        0.0, slots, p_charge_kw=8.0, now_utc=mid.timestamp(), fill_100=True, headroom_kwh=0.0
    )
    assert held is not None
    assert held["start"] == "12:00"
    assert held["end"] == "12:30"
    assert float(held["kwh"]) >= 0.5
    cover = traj.windows_from_need(
        3.0, slots, p_charge_kw=8.0, now_utc=now.timestamp(), fill_100=False
    )
    assert cover is not None
    # Cover ranks ≤0 first (cheapest), but does not expand to a 100% fill.
    assert cover["kind"] == "cover"
    assert float(cover["kwh"]) <= 4.0 + 1e-9


def test_fill_100_leads_only_1p_adjacent():
    """6 Sep 08:30 @1p joins the fill; 08:00 @12p must not."""
    now = datetime(2026, 9, 6, 0, 5, tzinfo=TZ)
    slots = []
    for i in range(32):
        st = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=30 * i)
        m = st.hour * 60 + st.minute
        if 9 * 60 <= m < 16 * 60:
            imp = -0.02
        elif m == 8 * 60 + 30:
            imp = 0.01
        elif m == 8 * 60:
            imp = 0.12
        else:
            imp = 0.20
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=st.strftime("%H:%M"),
                day="today",
                import_p=imp,
                export_p=0.02,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    fill = traj.windows_from_need(
        20.0, slots, p_charge_kw=8.0, now_utc=now.timestamp(), fill_100=True, headroom_kwh=24.0
    )
    assert fill is not None
    assert fill["start"] == "08:30", fill
    assert fill["end"] == "16:00"
    assert float(fill["avg_import"]) <= 0.0 + 1e-9


def test_unpublished_today_24p_cover_no_invented_tomorrow_peak():
    now = datetime(2026, 9, 10, 13, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if 16 * 60 <= m < 20 * 60:
            return 0.514
        if m == 13 * 60:
            return 0.238
        return 0.28

    slots = _hh_slots(now, 72, import_for=_imp, load_kwh=0.35, pv_kwh=0.0)
    t = traj.project(slots, energy_kwh=7.36, capacity_kwh=32.0, floor_pct=20.0, now=now)
    assert t.unpublished_agile is True
    assert t.need_kwh < 15.0
    assert t.next_cheap_local == "13:00"
    tom_peak = [s for s in slots if s.day == "tomorrow" and s.start_local in ("16:00", "17:00", "18:00")]
    assert tom_peak
    assert all(s.import_p is None for s in tom_peak)
    win = traj.windows_from_need(
        t.need_kwh, slots, p_charge_kw=8.0, now_utc=now.timestamp(), trip_index=t.trip_index
    )
    assert win is not None
    assert win["day"] == "today"
    assert win["start"] == "13:00"
    assert win["start"] not in ("16:00", "17:00", "18:00")


def test_d30_trip_before_cheapest_takes_slot_at_or_before_trip():
    """Cheapest is 22:00; trough trips mid-afternoon → cover at/before trip HH."""
    now = datetime(2026, 9, 10, 13, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if m == 22 * 60:
            return 0.02
        if 16 * 60 <= m < 20 * 60:
            return 0.51
        return 0.28

    # Heavy load so the unclipped path breaks 20% well before 22:00.
    slots = _hh_slots(now, 20, import_for=_imp, load_kwh=1.2, pv_kwh=0.0)
    t = traj.project(slots, energy_kwh=8.0, capacity_kwh=32.0, floor_pct=20.0, now=now)
    assert t.need_kwh > 0.5
    assert t.trip_index is not None
    trip_slot = slots[t.trip_index]
    trip_m = int(trip_slot.start_local[:2]) * 60 + int(trip_slot.start_local[3:5])
    assert trip_m < 22 * 60
    win = traj.windows_from_need(
        t.need_kwh,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        trip_index=t.trip_index,
    )
    assert win is not None
    start_m = int(win["start"][:2]) * 60 + int(win["start"][3:5])
    assert start_m <= trip_m
    assert win["start"] != "22:00"
    assert "d30_before_trip" in t.notes or win.get("reason") == "d30_before_trip"


def test_need_zero_when_load_and_pv_hold_trough_above_20():
    now = datetime(2026, 9, 10, 11, 0, tzinfo=TZ)

    def _imp(start, day, m):
        return 0.24

    # 12.8 kWh (40%) + PV 0.6 − load 0.15 stays well above 6.4.
    slots = _hh_slots(now, 16, import_for=_imp, load_kwh=0.15, pv_kwh=0.60)
    t = traj.project(slots, energy_kwh=12.8, capacity_kwh=32.0, floor_pct=20.0, now=now)
    assert t.trough_kwh + 1e-9 >= 6.4
    assert t.need_kwh < 0.05
    win = traj.windows_from_need(
        t.need_kwh, slots, p_charge_kw=8.0, now_utc=now.timestamp(), trip_index=t.trip_index
    )
    assert win is None


def test_cover_kwh_is_trough_gap_not_soc_blob():
    """SOC 25% with overnight dip: need = 20% − trough, not (20% − SOC)×cap."""
    now = datetime(2026, 9, 10, 22, 0, tzinfo=TZ)

    def _imp(start, day, m):
        return 0.24 if m == 22 * 60 else 0.31

    # 8 kWh (25%). 20 HH × 0.20 = 4.0 drain → trough 4.0; need 6.4 − 4.0 = 2.4.
    # Blob (20 − 25) × 32 = 0 — that must not be the cover size.
    slots = _hh_slots(now, 20, import_for=_imp, load_kwh=0.20, pv_kwh=0.0)
    t = traj.project(slots, energy_kwh=8.0, capacity_kwh=32.0, floor_pct=20.0, now=now)
    blob = max(0.0, 32.0 * 0.20 - 8.0)
    assert abs(t.need_kwh - 2.4) < 0.05
    assert t.need_kwh > blob + 1.0
    win = traj.windows_from_need(
        t.need_kwh, slots, p_charge_kw=8.0, now_utc=now.timestamp(), trip_index=t.trip_index
    )
    assert win is not None
    assert win["start"] == "22:00"
    assert abs(float(win["kwh"]) - t.need_kwh) < 0.05
    assert float(win["kwh"]) < 6.0


def test_soonest_is_trip_order_not_soc():
    """SOC 24 %, trip 07:00, cheapest 04:00 → cover at 04:00, not any-rate now."""
    now = datetime(2026, 9, 10, 0, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if m == 4 * 60:
            return 0.08
        return 0.25

    slots = _hh_slots(now, 20, import_for=_imp, load_kwh=0.0915, pv_kwh=0.0)
    t = traj.project(slots, energy_kwh=7.68, capacity_kwh=32.0, floor_pct=20.0, now=now)
    cheap_i, cheap_s = traj.cheapest_published(slots, now_utc=now.timestamp(), allow_peak=False)
    assert cheap_s is not None
    assert cheap_s.start_local == "04:00"
    # 24 % SOC used to force soonest; trip is after cheapest so stay at 04:00.
    if t.trip_index is not None:
        assert not traj.trip_before_cheapest(
            slots, now_utc=now.timestamp(), trip_index=t.trip_index
        )
    win = traj.windows_from_need(
        max(t.need_kwh, 2.0),
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        trip_index=t.trip_index,
        energy_kwh=7.68,
        prefer_overnight=True,
    )
    assert win is not None
    assert win["start"] == "04:00"


def test_soonest_picks_earliest_not_cheapest():
    """D30 soonest=True must take 02:00 @28p, not 06:00 @21p (Aug 22 01:38)."""
    now = datetime(2026, 8, 22, 1, 38, tzinfo=TZ)

    def _imp(start, day, m):
        if m == 6 * 60:
            return 0.21
        return 0.28

    # Align to 02:00 so the next remaining HH is 02:00, not 01:38.
    slots = []
    for i in range(16):
        start = datetime(2026, 8, 22, 2, 0, tzinfo=TZ) + timedelta(minutes=30 * i)
        m = start.hour * 60 + start.minute
        slots.append(
            facts.Slot(
                index=i,
                start_utc=start.timestamp(),
                start_local=f"{start.hour:02d}:{start.minute:02d}",
                day="today",
                import_p=_imp(start, "today", m),
                export_p=0.11,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    cheap = traj.windows_from_need(
        1.1, slots, p_charge_kw=8.0, now_utc=now.timestamp(), energy_kwh=7.7
    )
    soon = traj.windows_from_need(
        1.1,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        energy_kwh=7.7,
        soonest=True,
    )
    assert cheap is not None and cheap["start"] == "06:00"
    assert soon is not None and soon["start"] == "02:00"
    assert soon["reason"] == "d30_soonest"


def test_soonest_keeps_started_hh():
    """04:31 must keep 04:30 while ≥10 min remain (Aug 22 D30 chase)."""
    now = datetime(2026, 8, 22, 4, 31, tzinfo=TZ)
    slots = []
    for i, hhmm in enumerate(("04:30", "05:00", "05:30", "06:00")):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 22, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.21 if hhmm == "05:30" else 0.24,
                export_p=0.11,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    dropped = traj.windows_from_need(
        1.2, slots, p_charge_kw=8.0, now_utc=now.timestamp(), energy_kwh=6.6
    )
    kept = traj.windows_from_need(
        1.2,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        energy_kwh=6.6,
        soonest=True,
    )
    assert dropped is not None and dropped["start"] != "04:30"
    assert kept is not None and kept["start"] == "04:30"


def test_overnight_yields_to_pre_peak_when_trip_is_earlier():
    """21:00+ at 5p must not skip 14:00 when the 20% trip is 19:30.

    That skip is what later bought the peak (11 Sep 17:00, 12 Oct 19:30).
    """
    now = datetime(2026, 10, 12, 13, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if m == 14 * 60:
            return 0.12
        if m == 15 * 60:
            return 0.18
        if 16 * 60 <= m < 20 * 60:
            return 0.375
        if m >= 21 * 60:
            return 0.05
        return 0.22

    slots = _hh_slots(now, 24, import_for=_imp, load_kwh=0.4, pv_kwh=0.0)
    trip_i = next(i for i, s in enumerate(slots) if s.start_local == "19:30")
    win = traj.windows_from_need(
        2.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        trip_index=trip_i,
        energy_kwh=10.0,
        prefer_overnight=True,
        d28_overnight_slice=True,
    )
    assert win is not None
    assert win["start"] == "14:00", win
    assert win["reason"] == "d30_before_trip"
    end_m = int(win["end"][:2]) * 60 + int(win["end"][3:5])
    assert end_m <= 16 * 60


def test_soonest_does_not_run_into_the_peak_while_pre_peak_remains():
    """A large soonest slice at 15:00 stops at 16:00 even if 16:00 is cheaper."""
    now = datetime(2026, 9, 11, 15, 0, tzinfo=TZ)
    slots = []
    for i, (hhmm, rate) in enumerate(
        (("15:00", 0.25), ("15:30", 0.22), ("16:00", 0.10), ("17:00", 0.60))
    ):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 9, 11, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=rate,
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    win = traj.windows_from_need(
        8.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        energy_kwh=5.0,
        soonest=True,
    )
    assert win is not None
    assert win["start"] == "15:00", win
    assert win["end"] == "16:00", win
    assert win["reason"] == "d30_soonest"


def test_soonest_holds_when_only_the_peak_remains():
    """17:05 and already under the floor: do not buy 17:00. Hold."""
    now = datetime(2026, 9, 11, 17, 5, tzinfo=TZ)
    slots = []
    for i, (hhmm, rate) in enumerate((("17:00", 0.60), ("17:30", 0.55), ("21:00", 0.08))):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 9, 11, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=rate,
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    win = traj.windows_from_need(
        1.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        energy_kwh=5.0,
        soonest=True,
    )
    assert win is None


def test_d17_does_not_open_1900_after_session_cap():
    """19:04 D17 (≤4 kWh) must not start a fresh 19:00 HH (21 Aug stack)."""
    now = datetime(2026, 8, 21, 19, 4, tzinfo=TZ)
    slots = []
    for hhmm, r in (("18:30", 0.22), ("19:00", 0.20), ("19:30", 0.12)):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 21, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=len(slots),
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.28,
                export_p=r,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    d17 = traj.windows_from_sellable(
        4.0, slots, p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0
    )
    d18 = traj.windows_from_sellable(
        12.0, slots, p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0
    )
    assert d17 is None
    assert d18 is not None and d18["start"] == "19:00"


def test_in_progress_hh_helper_uses_ten_minute_remain():
    """Started HH is live while ≥10 min remain (writer/D30); not after that."""
    start = datetime(2026, 8, 22, 4, 30, tzinfo=TZ)
    slot = facts.Slot(
        index=0,
        start_utc=start.timestamp(),
        start_local="04:30",
        day="today",
        import_p=0.21,
        export_p=0.11,
        pv_exp_kwh=0.0,
        pv_p10_kwh=0.0,
        load_kwh=0.3,
    )
    now_431 = datetime(2026, 8, 22, 4, 31, tzinfo=TZ).timestamp()
    now_455 = datetime(2026, 8, 22, 4, 55, tzinfo=TZ).timestamp()
    assert traj.slot_is_remaining(slot, now_431) is True
    assert traj.slot_is_remaining(slot, now_455) is False


def test_cover_uses_midday_dip_before_trip():
    """Midday cheaper than overnight and before the trip → take midday."""
    now = datetime(2026, 9, 8, 10, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if m == 13 * 60:
            return 0.20
        if m >= 21 * 60:
            return 0.24
        if 16 * 60 <= m < 20 * 60:
            return 0.40
        return 0.30

    slots = _hh_slots(now, 28, import_for=_imp, load_kwh=0.35, pv_kwh=0.0)
    t = traj.project(slots, energy_kwh=10.0, capacity_kwh=32.0, floor_pct=20.0, now=now)
    win = traj.windows_from_need(
        2.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        trip_index=t.trip_index,
        energy_kwh=10.0,
        prefer_overnight=True,
    )
    assert win is not None
    assert win["start"] == "13:00"
    assert win["reason"] != "cover_overnight"


def test_cover_last_hh_fractional():
    """Need 5.0 kWh at 8 kW / η 0.95 → two HH, kWh stays 5.0 not 7.6."""
    now = datetime(2026, 9, 10, 10, 0, tzinfo=TZ)

    def _imp(start, day, m):
        if m in (10 * 60, 10 * 60 + 30):
            return 0.12
        return 0.30

    slots = _hh_slots(now, 12, import_for=_imp, load_kwh=0.2, pv_kwh=0.0)
    win = traj.windows_from_need(
        5.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        energy_kwh=12.0,
        prefer_overnight=False,
    )
    assert win is not None
    hh_kwh = 8.0 * 0.5 * 0.95
    assert win["n_hh"] == 2
    assert abs(float(win["kwh"]) - 5.0) < 1e-6
    assert float(win["kwh"]) < 2 * hh_kwh - 0.5


def test_decide_attaches_today_24p_cover_when_unpublished():
    """Policy must use the walk window — no no_cheap_slot HOLD."""
    now = datetime(2026, 9, 10, 13, 0, tzinfo=TZ)
    remaining = []
    for i in range(22):
        start = now + timedelta(minutes=30 * i)
        m = start.hour * 60 + start.minute
        if start.date() != now.date():
            break
        rate = 0.238 if m == 13 * 60 else (0.514 if 16 * 60 <= m < 20 * 60 else 0.30)
        remaining.append({"start": start.strftime("%H:%M"), "gbp_per_kwh": rate})
    ctx = {
        "battery": {
            "soc_pct": 18.0,
            "energy_kwh": 5.76,
            "capacity_kwh": 32.0,
            "soc_valid": True,
            "spare_exportable_kwh": 0.0,
        },
        "power": {"p_export_kw": 8.0, "p_charge_kw": 8.0, "ok": True},
        "pv": {"ok": True, "remaining_today_kwh": 0.4, "tomorrow_kwh": 4.0, "horizon": {}},
        "surplus": {
            "prefer_charge_horizon_hole": True,
            "weather_bridge_active": True,
            "agile_buy": {"fill_bridge": False, "bms_emergency": True, "charge_kwh": 4.0},
            "horizon_hole_charge": {"bms_emergency": True, "charge_kwh": 4.0},
            "pv_balance": {"weather_bridge_active": True},
            "load_forecast": {"profile_kwh": [0.40] * 48},
        },
        "rates": {
            "import_remaining_today": remaining,
            "tomorrow_import": [],
            "export_remaining_today": [],
        },
        "constraints": {"hard_min_soc_pct": 20},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="extra_cover", now=now)
    traj_d = (f.extras or {}).get("trajectory") or {}
    assert float(traj_d.get("need_kwh") or 0) > 0.5
    assert traj_d.get("next_cheap_local") == "13:00"
    intent = policy.decide(f)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "13:00"
    assert intent.charge.kind in ("cover", "bms_slice", "hole")
    assert intent.charge.kind != "fill_bridge"
    assert float(intent.charge.kwh or 0) < 20.0
    assert any("cheapest-slot cover" in r or "D30" in r or "hole" in r for r in intent.reasons)


def _sat_slot(i, start, rate, day):
    return facts.Slot(
        index=i,
        start_utc=start.timestamp(),
        start_local=start.strftime("%H:%M"),
        day=day,
        import_p=rate,
        export_p=0.15,
        pv_exp_kwh=0.0,
        pv_p10_kwh=0.0,
        load_kwh=0.05,
    )


def test_fill_below_5p_takes_whole_cluster_when_need_is_zero():
    now = datetime(2026, 9, 26, 9, 0, tzinfo=TZ)
    slots = []
    for i in range(16):
        st = datetime(2026, 9, 26, 9, 0, tzinfo=TZ) + timedelta(minutes=30 * i)
        rate = {
            "11:00": 0.056,
            "11:30": 0.045,
            "12:00": 0.036,
            "12:30": 0.025,
            "13:00": 0.032,
            "13:30": 0.018,
            "14:00": 0.054,
        }.get(st.strftime("%H:%M"), 0.30)
        slots.append(_sat_slot(i, st, rate, "today"))
    win = traj.windows_from_need(
        0.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        fill_100=False,
        fill_below=0.05,
        headroom_kwh=16.0,
    )
    assert win is not None
    assert win["kind"] == "fill_shortfall"
    assert win["reason"] == "fill_shortfall_below_5p"
    assert win["start"] == "11:30"
    assert win["end"] == "14:00"
    assert win["n_hh"] == 5
    assert float(win["kwh"]) > 8.0
    refused = traj.windows_from_need(
        0.0, slots, p_charge_kw=8.0, now_utc=now.timestamp(), fill_100=True, headroom_kwh=16.0
    )
    assert refused is None


def test_tomorrow_under5_cluster_does_not_pack_fill():
    """Tomorrow's strictly-under-5p run is not a pack fill. Best-price fills today only."""
    now = datetime(2026, 9, 25, 20, 41, tzinfo=TZ)
    slots = []
    cursor = datetime(2026, 9, 25, 20, 30, tzinfo=TZ)
    i = 0
    while cursor < datetime(2026, 9, 26, 16, 0, tzinfo=TZ):
        day = "today" if cursor.date() == now.date() else "tomorrow"
        hh = cursor.strftime("%H:%M")
        if day == "tomorrow" and hh in ("11:30", "12:00", "12:30", "13:00", "13:30"):
            rate = {"11:30": 0.045, "12:00": 0.036, "12:30": 0.025, "13:00": 0.032, "13:30": 0.018}[hh]
        elif day == "tomorrow" and hh in ("11:00", "14:00"):
            rate = 0.056 if hh == "11:00" else 0.054
        elif day == "today" and hh == "21:00":
            rate = 0.37
        else:
            rate = 0.30
        slots.append(_sat_slot(i, cursor, rate, day))
        cursor = datetime.fromtimestamp(cursor.timestamp() + 1800, TZ)
        i += 1
    f = facts.Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=50.0,
        energy_kwh=16.0,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": {"state": "ok"}, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx={"battery": {"energy_kwh": 16.0, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="shortfall-5p",
        extras={
            "horizon": {
                "state": "ok",
                "days": 8,
                "reason": "horizon_marginal",
                "p10_covers": False,
                "mean_covers": False,
                "p10_deficit_kwh": 105.0,
            },
            "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
        },
    )
    prev = policy.CHOOSER_ENABLED
    policy.CHOOSER_ENABLED = False
    try:
        intent = policy.trajectory_intent(f, now=now)
    finally:
        policy.CHOOSER_ENABLED = prev
    assert intent.charge is None, intent.to_dict()
    assert (intent.meta or {}).get("shortfall_fill") is not True
    assert (intent.meta or {}).get("best_price_fill") is not True
    assert "D29 shortfall fill below 5p" not in (intent.reasons or [])


def _today_under5_facts(now, forecast):
    slots = []
    cursor = datetime(now.year, now.month, now.day, 9, 0, tzinfo=TZ)
    i = 0
    while cursor < datetime(now.year, now.month, now.day, 16, 0, tzinfo=TZ):
        rate = {
            "11:30": 0.045,
            "12:00": 0.036,
            "12:30": 0.025,
            "13:00": 0.032,
            "13:30": 0.018,
        }.get(cursor.strftime("%H:%M"), 0.30)
        slots.append(_sat_slot(i, cursor, rate, "today"))
        cursor = cursor + timedelta(minutes=30)
        i += 1
    ctx = {"battery": {"energy_kwh": 16.0, "capacity_kwh": 32.0}}
    if forecast is not None:
        ctx["agile_forecast"] = forecast
    return facts.Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=50.0,
        energy_kwh=16.0,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": {"state": "ok"}, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx=ctx,
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="under5-forecast",
        extras={
            "horizon": {
                "state": "ok",
                "days": 8,
                "reason": "horizon_marginal",
                "p10_covers": False,
                "mean_covers": False,
                "p10_deficit_kwh": 105.0,
            },
            "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
        },
    )


def _band(now, low_pence, n=6):
    start = now + timedelta(hours=25)
    rows = []
    for i in range(n):
        slot = start + timedelta(minutes=30 * i)
        rows.append({
            "date_time": slot.isoformat(),
            "agile_pred": low_pence,
            "agile_low": low_pence,
            "agile_high": low_pence + 4,
            "is_published": False,
        })
    return {"ok": True, "created_at": now.isoformat(), "prices": rows}


def _intent_under5(forecast):
    now = datetime(2026, 10, 13, 10, 0, tzinfo=TZ)
    prev = policy.CHOOSER_ENABLED
    policy.CHOOSER_ENABLED = False
    try:
        return policy.trajectory_intent(_today_under5_facts(now, forecast), now=now)
    finally:
        policy.CHOOSER_ENABLED = prev


def _intent_under5_priced(now, cheap, days, forecast):
    slots = []
    cursor = datetime(now.year, now.month, now.day, 9, 0, tzinfo=TZ)
    i = 0
    while cursor < datetime(now.year, now.month, now.day, 16, 0, tzinfo=TZ):
        hh = cursor.strftime("%H:%M")
        rate = cheap if hh in ("11:30", "12:00", "12:30", "13:00", "13:30") else 0.30
        slots.append(_sat_slot(i, cursor, rate, "today"))
        cursor = cursor + timedelta(minutes=30)
        i += 1
    ctx = {
        "battery": {"energy_kwh": 16.0, "capacity_kwh": 32.0},
        "pv": {"horizon": {"days": days}},
    }
    if forecast is not None:
        ctx["agile_forecast"] = forecast
    f = facts.Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=50.0,
        energy_kwh=16.0,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": {"state": "ok"}, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx=ctx,
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="best-price-stretch",
        extras={
            "horizon": {
                "state": "ok",
                "days": 8,
                "reason": "horizon_marginal",
                "p10_covers": False,
                "mean_covers": False,
                "p10_deficit_kwh": 105.0,
            },
            "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
        },
    )
    prev = policy.CHOOSER_ENABLED
    policy.CHOOSER_ENABLED = False
    try:
        return policy.trajectory_intent(f, now=now)
    finally:
        policy.CHOOSER_ENABLED = prev


def test_under5_cluster_does_not_pack_fill():
    """One cheap today cluster is not a pack fill, whatever the forecast says."""
    now = datetime(2026, 10, 13, 10, 0, tzinfo=TZ)
    for forecast in (None, {"ok": False, "reason": "stale"}, _band(now, 12.0), _band(now, 1.0), _band(now, 1.0, n=1)):
        intent = _intent_under5(forecast)
        assert intent.charge is None, intent.to_dict()
        assert (intent.meta or {}).get("shortfall_fill") is not True
        assert (intent.meta or {}).get("best_price_fill") is not True
        assert "D29 shortfall fill below 5p" not in (intent.reasons or [])


def test_best_price_sizes_a_dull_stretch_above_and_below_5p():
    """The valley buy is the dull-day gap. 3p and 7p use that size, not empty headroom."""
    now = datetime(2026, 10, 13, 10, 0, tzinfo=TZ)
    dull = [
        {"offset_days": 0, "load_kwh": 18.8, "planned_kwh": 12.8},
        {"offset_days": 1, "load_kwh": 19.1, "planned_kwh": 11.4},
        {"offset_days": 2, "load_kwh": 19.0, "planned_kwh": 18.9},
    ]
    for cheap in (0.031, 0.070):
        intent = _intent_under5_priced(now, cheap, dull, _band(now, 12.0))
        assert intent.charge is not None, intent.to_dict()
        assert intent.charge.kind == "fill_bridge"
        assert intent.charge.day == "today"
        assert (intent.meta or {}).get("best_price_fill") is True
        assert (intent.meta or {}).get("shortfall_fill") is not True
        assert "Best-price valley" in (intent.reasons or [])
        assert "D29 shortfall fill below 5p" not in (intent.reasons or [])
        assert abs(float(intent.charge.kwh or 0) - 4.1) < 0.05
    blocked = _intent_under5_priced(now, 0.031, dull, _band(now, 1.0))
    assert blocked.charge is None, blocked.to_dict()
    assert (blocked.meta or {}).get("best_price_fill") is not True


def _ladder_slot(i, start, rate, day, load):
    return facts.Slot(
        index=i,
        start_utc=start.timestamp(),
        start_local=start.strftime("%H:%M"),
        day=day,
        import_p=rate,
        export_p=0.15,
        pv_exp_kwh=0.0,
        pv_p10_kwh=0.0,
        load_kwh=load,
    )


def _ladder_facts(now, tom_rate, forecast, *, energy=6.72, heavy_pre=False):
    """21% pack. Today's valley is 13:00 at 8p. One 0.20 kWh slot after it."""
    slots = []
    i = 0
    cursor = datetime(now.year, now.month, now.day, 10, 0, tzinfo=TZ)
    end_today = datetime(now.year, now.month, now.day, 16, 0, tzinfo=TZ)
    while cursor < end_today:
        hh = cursor.strftime("%H:%M")
        rate = 0.08 if hh in ("13:00", "13:30", "14:00") else 0.25
        if heavy_pre and hh in ("10:00", "10:30", "11:00", "11:30"):
            load = 0.5
        elif hh < "13:00":
            load = 0.02
        elif hh == "14:30":
            load = 0.20
        else:
            load = 0.0
        slots.append(_ladder_slot(i, cursor, rate, "today", load))
        cursor += timedelta(minutes=30)
        i += 1
    tom = datetime(now.year, now.month, now.day, tzinfo=TZ) + timedelta(days=1)
    cursor = tom
    while cursor < tom + timedelta(hours=6):
        hh = cursor.strftime("%H:%M")
        if tom_rate is None:
            rate = None
        elif hh in ("02:00", "02:30"):
            rate = tom_rate
        else:
            rate = 0.30
        slots.append(_ladder_slot(i, cursor, rate, "tomorrow", 0.0))
        cursor += timedelta(minutes=30)
        i += 1
    ctx = {
        "battery": {"energy_kwh": energy, "capacity_kwh": 32.0},
        "pv": {"horizon": {"days": [
            {"offset_days": 0, "load_kwh": 18.0, "planned_kwh": 3.0},
        ]}},
    }
    if forecast is not None:
        ctx["agile_forecast"] = forecast
    return facts.Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=round(100.0 * energy / 32.0, 1),
        energy_kwh=energy,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": {"state": "ok"}, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx=ctx,
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="price-ladder",
        extras={
            "horizon": {
                "state": "ok",
                "days": 8,
                "p10_covers": False,
                "mean_covers": False,
                "p10_deficit_kwh": 105.0,
            },
            "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
        },
    )


def _ladder_intent(facts_row, now, *, chooser=False):
    prev = policy.CHOOSER_ENABLED
    policy.CHOOSER_ENABLED = chooser
    try:
        return policy.decide(facts_row)
    finally:
        policy.CHOOSER_ENABLED = prev


def test_price_ladder_25_when_tomorrow_is_4p_dearer():
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    intent = _ladder_intent(_ladder_facts(now, 0.12, _band(now, 1.0)), now, chooser=True)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "price_ladder"
    assert intent.charge.day == "today"
    assert intent.charge.start == "13:00"
    assert (intent.meta or {}).get("price_ladder_pct") == 25
    assert (intent.meta or {}).get("best_price_fill") is not True
    assert "Price ladder 25" in (intent.reasons or [])
    assert abs(float(intent.charge.kwh or 0) - 1.6) < 0.05
    assert "c16_need=" in " ".join(intent.reasons or [])
    assert "_keep_ladder" in " ".join(intent.reasons or [])


def test_price_ladder_30_when_the_following_day_stays_dearer():
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    intent = _ladder_intent(_ladder_facts(now, 0.12, _band(now, 12.0)), now)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "price_ladder"
    assert (intent.meta or {}).get("price_ladder_pct") == 30
    assert (intent.meta or {}).get("best_price_fill") is not True
    assert "Price ladder 30" in (intent.reasons or [])
    assert abs(float(intent.charge.kwh or 0) - 3.2) < 0.05


def test_price_ladder_stays_down_when_tomorrow_is_only_2p_dearer():
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    intent = _ladder_intent(_ladder_facts(now, 0.10, _band(now, 12.0)), now)
    assert (intent.meta or {}).get("price_ladder") is not True
    assert intent.charge is None or intent.charge.kind != "price_ladder"


def test_price_ladder_25_uses_the_forecast_before_tomorrow_is_published():
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    rows = []
    for i in range(8):
        slot = datetime(2026, 10, 16, 6, 0, tzinfo=TZ) + timedelta(minutes=30 * i)
        rows.append({
            "date_time": slot.isoformat(),
            "agile_low": 12.0,
            "agile_high": 16.0,
            "is_published": False,
        })
    for i in range(6):
        slot = datetime(2026, 10, 17, 2, 0, tzinfo=TZ) + timedelta(minutes=30 * i)
        rows.append({
            "date_time": slot.isoformat(),
            "agile_low": 1.0,
            "agile_high": 5.0,
            "is_published": False,
        })
    forecast = {"ok": True, "created_at": now.isoformat(), "prices": rows}
    intent = _ladder_intent(_ladder_facts(now, None, forecast), now)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "price_ladder"
    assert intent.charge.day == "today"
    assert (intent.meta or {}).get("price_ladder_pct") == 25
    assert abs(float(intent.charge.kwh or 0) - 1.6) < 0.05


def test_price_ladder_does_not_lift_without_a_next_price():
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    intent = _ladder_intent(_ladder_facts(now, None, {"ok": False}), now)
    assert (intent.meta or {}).get("price_ladder") is not True
    assert intent.charge is None or intent.charge.kind != "price_ladder"


def test_price_ladder_starts_early_when_the_floor_trips_before_the_valley():
    """The valley buy stays. It opens early enough to arrive before the trip."""
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    intent = _ladder_intent(
        _ladder_facts(now, 0.12, _band(now, 1.0), energy=8.0, heavy_pre=True),
        now,
    )
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "price_ladder"
    assert intent.charge.start <= "11:30", intent.charge
    assert intent.charge.end >= "13:30"
    assert (intent.meta or {}).get("best_price_fill") is not True


def _opp_facts(now, rows, *, energy, need=0.0, forecast=None):
    slots = []
    for i, (hhmm, rate, offset, load) in enumerate(rows):
        h, m = [int(x) for x in hhmm.split(":")]
        day = now.date() + timedelta(days=offset)
        start = datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)
        label = "today" if offset == 0 else "tomorrow"
        slots.append(_ladder_slot(i, start, rate, label, load))
    ctx = {"battery": {"energy_kwh": energy, "capacity_kwh": 32.0}, "pv": {"horizon": {"days": []}}}
    if forecast is not None:
        ctx["agile_forecast"] = forecast
    return facts.Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=round(100.0 * energy / 32.0, 1),
        energy_kwh=energy,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": {"state": "ok"}, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx=ctx,
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="cheap-opportunity",
        extras={
            "horizon": {"state": "ok", "days": 3, "p10_covers": True, "mean_covers": True, "p10_deficit_kwh": 0.0},
            "trajectory": {"need_kwh": need, "unpublished_agile": False, "trip_index": None},
            "trajectory_expected": {"need_kwh": need, "unpublished_agile": False, "trip_index": None},
            "trajectory_p10": {"need_kwh": need, "unpublished_agile": False, "trip_index": None},
        },
    )


def _evening(rate=0.50, load=0.70):
    rows = []
    for hh, mm in (
        (16, 0), (16, 30), (17, 0), (17, 30), (18, 0), (18, 30), (19, 0), (19, 30),
    ):
        rows.append((f"{hh:02d}:{mm:02d}", rate, 0, load))
    return rows


def test_cheap_opportunity_at_1100_covers_until_the_next_valley():
    """10:52, SOC 19%, 11:00 is the cheap slot. Buy there, not at 16:00."""
    now = datetime(2026, 10, 15, 10, 52, tzinfo=TZ)
    rows = [("11:00", 0.235, 0, 0.05)]
    for hh, mm in ((11, 30), (12, 0), (12, 30), (13, 0), (13, 30), (14, 0), (14, 30), (15, 0), (15, 30)):
        rows.append((f"{hh:02d}:{mm:02d}", 0.40, 0, 0.05))
    rows.extend(_evening())
    rows.append(("02:00", 0.32, 1, 0.0))
    intent = _ladder_intent(_opp_facts(now, rows, energy=6.08), now, chooser=True)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "11:00", intent.charge
    assert intent.charge.end == "11:30"
    assert intent.charge.kind == "price_ladder"
    assert float(intent.charge.kwh or 0) > 3.0
    assert (intent.meta or {}).get("price_ladder") is True
    assert "_keep_ladder" in " ".join(intent.reasons or [])
    assert intent.charge.start != "16:00"


def test_cheap_opportunity_extends_backward_off_the_peak():
    """A valley of one half-hour grows earlier so the kWh fits, and stops at 16:00."""
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    rows = [("10:30", 0.40, 0, 0.02), ("11:00", 0.235, 0, 0.05)]
    rows.extend(_evening(load=0.70))
    rows.append(("02:00", 0.32, 1, 0.0))
    intent = _ladder_intent(_opp_facts(now, rows, energy=6.08), now)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "10:30", intent.charge
    assert intent.charge.end == "11:30"
    assert float(intent.charge.kwh or 0) > 3.0
    assert intent.charge.start < "16:00"


def test_1530_is_a_charge_only_when_it_is_the_cheap_slot():
    """14:26. Need until 15:30 is 0. The buy still sits on 15:30 until the next valley."""
    now = datetime(2026, 10, 15, 14, 26, tzinfo=TZ)
    rows = [
        ("14:30", 0.40, 0, 0.05),
        ("15:00", 0.40, 0, 0.05),
        ("15:30", 0.22, 0, 0.05),
    ]
    rows.extend(_evening(load=0.40))
    rows.append(("02:00", 0.35, 1, 0.0))
    intent = _ladder_intent(_opp_facts(now, rows, energy=7.68, need=0.0), now, chooser=True)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "15:30", intent.charge
    assert intent.charge.end == "16:00"
    assert intent.charge.kind == "price_ladder"
    assert float(intent.charge.kwh or 0) > 1.0
    assert "_keep_ladder" in " ".join(intent.reasons or [])
    assert "dropped_empty" not in " ".join(intent.reasons or [])


def test_peak_start_holds_once_the_cheap_slot_has_passed():
    """16:05. The 5 kWh gap is real. It is not bought at 16:00."""
    now = datetime(2026, 10, 15, 16, 5, tzinfo=TZ)
    rows = list(_evening(load=0.40))
    rows.append(("01:30", 0.323, 1, 0.0))
    intent = _ladder_intent(_opp_facts(now, rows, energy=6.08, need=5.86), now, chooser=True)
    assert intent.charge is None, intent.to_dict()
    assert intent.mode == "hold"


def test_twenty_percent_gap_is_an_opportunity_not_a_ladder():
    """Tomorrow is only 2p dearer. The 20% gap still buys on today's valley."""
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    rows = [("13:00", 0.08, 0, 0.05), ("13:30", 0.25, 0, 0.05), ("14:00", 0.25, 0, 0.05)]
    rows.extend(_evening(load=0.55))
    rows.append(("02:00", 0.10, 1, 0.0))
    intent = _ladder_intent(_opp_facts(now, rows, energy=6.72, need=0.0), now, chooser=True)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "opportunity"
    assert (intent.meta or {}).get("price_ladder") is not True
    assert (intent.meta or {}).get("opportunity_fill") is True
    assert float(intent.charge.kwh or 0) >= 0.5
    assert intent.charge.start == "13:00"
    assert "_keep_opportunity" in " ".join(intent.reasons or [])


def test_a_cheaper_tomorrow_still_buys_the_20_percent_bridge():
    """Tomorrow at 5p does not cancel today's 20p valley. Target stays 20%."""
    now = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
    rows = [("11:00", 0.20, 0, 0.02)]
    rows.extend(_evening(load=0.70))
    rows.append(("02:00", 0.05, 1, 0.0))
    intent = _ladder_intent(_opp_facts(now, rows, energy=10.0, need=0.0), now, chooser=True)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "opportunity"
    assert intent.charge.start == "11:00"
    assert (intent.meta or {}).get("price_ladder") is not True
    assert (intent.meta or {}).get("opportunity_fill") is True
    assert (intent.meta or {}).get("best_price_fill") is not True
    assert float(intent.charge.kwh or 0) >= 0.5
    assert float(intent.charge.kwh or 0) < 8.0
    assert "_keep_opportunity" in " ".join(intent.reasons or [])
    assert "dropped_empty" not in " ".join(intent.reasons or [])


def test_a_passed_afternoon_valley_does_not_recover_on_a_dearer_late_slot():
    """18:49. 14:30 has gone. 22:30 is dearer than tomorrow, so the plan holds."""
    now = datetime(2026, 10, 15, 18, 49, tzinfo=TZ)
    rows = [
        ("19:00", 0.50, 0, 0.80),
        ("19:30", 0.50, 0, 0.80),
        ("20:00", 0.50, 0, 0.40),
        ("20:30", 0.40, 0, 0.20),
        ("21:00", 0.329, 0, 0.15),
        ("21:30", 0.329, 0, 0.15),
        ("22:00", 0.329, 0, 0.15),
        ("22:30", 0.329, 0, 0.15),
    ]
    rows.append(("04:30", 0.303, 1, 0.05))
    intent = _ladder_intent(_opp_facts(now, rows, energy=7.04, need=0.0), now)
    assert intent.charge is None, intent.to_dict()


def test_under_floor_includes_the_open_half_hour():
    """08:18 and already at 16%. The buy includes 08:00. It does not wait for 08:30."""
    now = datetime(2026, 10, 16, 8, 18, tzinfo=TZ)
    rows = [
        ("08:00", 0.447, 0, 0.05),
        ("08:30", 0.451, 0, 0.05),
        ("13:30", 0.275, 0, 0.05),
    ]
    rows.extend(_evening(load=0.40))
    rows.append(("02:00", 0.30, 1, 0.05))
    intent = _ladder_intent(_opp_facts(now, rows, energy=5.12, need=2.0), now)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "08:00", intent.charge
    assert float(intent.charge.kwh or 0) >= 0.5


def _morning_rows():
    """08:00–13:30 every half-hour. 13:30 is the cheap slot. Tomorrow is 1p dearer."""
    rows = []
    for mins in range(8 * 60, 14 * 60, 30):
        hhmm = f"{mins // 60:02d}:{mins % 60:02d}"
        rate = 0.20 if hhmm == "13:30" else 0.40
        rows.append((hhmm, rate, 0, 0.05))
    rows.append(("02:00", 0.21, 1, 0.05))
    return rows


def test_live_load_ceiling_raises_the_cheap_buy_and_leaves_need():
    """4 kW now, SOC still at 31%. The cheap slot buys more. project().need does not."""
    now = datetime(2026, 10, 16, 8, 0, tzinfo=TZ)
    rows = _morning_rows()
    quiet = _opp_facts(now, rows, energy=10.0, need=0.0)
    heavy = _opp_facts(now, rows, energy=10.0, need=0.0)
    facts.apply_live_load_ceiling(heavy.slots, now, 4000.0)
    need_before = traj.project(
        heavy.slots, energy_kwh=10.0, capacity_kwh=32.0, now=now
    ).need_kwh
    quiet_intent = _ladder_intent(quiet, now)
    heavy_intent = _ladder_intent(heavy, now)
    need_after = traj.project(
        heavy.slots, energy_kwh=10.0, capacity_kwh=32.0, now=now
    ).need_kwh
    assert abs(need_before - need_after) < 1e-9
    assert quiet_intent.charge is None, quiet_intent.to_dict()
    assert heavy_intent.charge is not None, heavy_intent.to_dict()
    assert heavy_intent.charge.start <= "08:30", heavy_intent.charge
    assert heavy_intent.charge.end >= "14:00", heavy_intent.charge
    assert float(heavy_intent.charge.kwh or 0) >= 2.0
    assert (heavy_intent.meta or {}).get("live_load_ceiling") is True
    assert heavy_intent.charge.start < "16:00"
    tomorrow = [s for s in heavy.slots if s.day == "tomorrow"]
    assert tomorrow
    for slot in tomorrow:
        assert abs(float(slot.load_high_kwh) - float(slot.load_kwh)) < 1e-9


def test_quiet_live_load_does_not_shrink_the_buy():
    """A live reading below the usual slot does not cut the cheap-slot buy."""
    now = datetime(2026, 10, 16, 8, 0, tzinfo=TZ)
    rows = _morning_rows()
    plain = _opp_facts(now, rows, energy=7.2, need=0.0)
    quiet = _opp_facts(now, rows, energy=7.2, need=0.0)
    facts.apply_live_load_ceiling(quiet.slots, now, 40.0)
    for slot in quiet.slots:
        assert float(slot.load_high_kwh) + 1e-9 >= float(slot.load_kwh)
    plain_intent = _ladder_intent(plain, now)
    quiet_intent = _ladder_intent(quiet, now)
    plain_kwh = 0.0 if plain_intent.charge is None else float(plain_intent.charge.kwh or 0)
    quiet_kwh = 0.0 if quiet_intent.charge is None else float(quiet_intent.charge.kwh or 0)
    assert abs(plain_kwh - quiet_kwh) < 0.05
    assert (quiet_intent.meta or {}).get("live_load_ceiling") is not True


def test_live_load_ceiling_fades_after_two_hours():
    now = datetime(2026, 10, 16, 8, 0, tzinfo=TZ)
    slots = []
    for i, mins in enumerate(range(8 * 60, 16 * 60, 30)):
        start = datetime(2026, 10, 16, mins // 60, mins % 60, tzinfo=TZ)
        slots.append(_ladder_slot(i, start, 0.30, "today", 0.20))
    start = datetime(2026, 10, 17, 2, 0, tzinfo=TZ)
    slots.append(_ladder_slot(len(slots), start, 0.30, "tomorrow", 0.20))
    facts.apply_live_load_ceiling(slots, now, 4000.0)
    assert abs(slots[0].load_high_kwh - 2.0) < 1e-6
    assert abs(slots[3].load_high_kwh - 2.0) < 1e-6
    assert slots[4].load_high_kwh < 2.0
    assert abs(slots[7].load_high_kwh - 0.20) < 1e-6
    assert abs(slots[-1].load_high_kwh - 0.20) < 1e-6


def test_above_the_floor_does_not_open_the_live_slot():
    """Still above 20%. The open half-hour stays out of the valley buy."""
    now = datetime(2026, 10, 16, 8, 18, tzinfo=TZ)
    rows = [
        ("08:00", 0.447, 0, 0.02),
        ("08:30", 0.451, 0, 0.02),
        ("13:30", 0.275, 0, 0.02),
    ]
    rows.append(("02:00", 0.40, 1, 0.02))
    intent = _ladder_intent(_opp_facts(now, rows, energy=12.0, need=0.0), now)
    if intent.charge is not None:
        assert intent.charge.start != "08:00", intent.charge


def test_1430_bridge_survives_when_the_run_cuts_need_to_zero():
    """14:26. Need until 14:30 is 0. Tomorrow is cheaper. The evening buy stays."""
    now = datetime(2026, 10, 15, 14, 26, tzinfo=TZ)
    rows = [
        ("14:30", 0.213, 0, 0.05),
        ("15:00", 0.28, 0, 0.20),
        ("15:30", 0.28, 0, 0.20),
    ]
    rows.extend(_evening(load=0.45))
    rows.append(("04:30", 0.20, 1, 0.05))
    intent = _ladder_intent(_opp_facts(now, rows, energy=7.68, need=0.0), now, chooser=True)
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.start == "14:30", intent.charge
    assert intent.charge.kind == "opportunity"
    assert float(intent.charge.kwh or 0) > 1.0
    assert "_keep_opportunity" in " ".join(intent.reasons or [])
    assert "dropped_empty" not in " ".join(intent.reasons or [])


def test_trajectory_intent_zero_beats_sub5_on_a_shortfall():
    """Material hole: tomorrow −2p fills; today's 1.8p is not the 5p rule."""
    now = datetime(2026, 9, 25, 20, 41, tzinfo=TZ)
    slots = []
    cursor = datetime(2026, 9, 25, 20, 30, tzinfo=TZ)
    i = 0
    while cursor < datetime(2026, 9, 26, 16, 0, tzinfo=TZ):
        day = "today" if cursor.date() == now.date() else "tomorrow"
        hh = cursor.strftime("%H:%M")
        if day == "today" and hh in ("21:00", "21:30"):
            rate = 0.018
        elif day == "tomorrow" and hh in ("12:00", "12:30", "13:00", "13:30"):
            rate = -0.02
        else:
            rate = 0.30
        slots.append(_sat_slot(i, cursor, rate, day))
        cursor = datetime.fromtimestamp(cursor.timestamp() + 1800, TZ)
        i += 1
    f = facts.Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=50.0,
        energy_kwh=16.0,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": {"state": "ok"}, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx={"battery": {"energy_kwh": 16.0, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="zero-beats-5p",
        extras={
            "horizon": {
                "state": "ok",
                "days": 8,
                "reason": "horizon_marginal",
                "p10_covers": False,
                "mean_covers": False,
                "p10_deficit_kwh": 105.0,
            },
            "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trip_index": None},
        },
    )
    prev = policy.CHOOSER_ENABLED
    policy.CHOOSER_ENABLED = False
    try:
        intent = policy.trajectory_intent(f, now=now)
    finally:
        policy.CHOOSER_ENABLED = False
        policy.CHOOSER_ENABLED = prev
    assert intent.charge is not None, intent.to_dict()
    assert intent.charge.kind == "fill_bridge"
    assert intent.charge.day == "tomorrow"
    assert intent.charge.start == "12:00"
    assert (intent.meta or {}).get("shortfall_fill") is not True
    assert "D29 shortfall fill below 5p" not in (intent.reasons or [])

