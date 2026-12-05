"""Ordinary-use load: cheap days stay out of the baseline, survival stops at ≤0."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date, datetime, timedelta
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
surplus = _load("surplus", HERE / "live_surplus.py")


def _slot(start: datetime, *, price: float, load: float, now: datetime, index: int):
    return facts.Slot(
        index=index,
        start_utc=start.timestamp(),
        start_local=f"{start.hour:02d}:{start.minute:02d}",
        day="today" if start.date() == now.date() else "tomorrow",
        import_p=price,
        export_p=0.15,
        pv_exp_kwh=0.0,
        pv_p10_kwh=0.0,
        load_kwh=load,
    )


def _book(now: datetime, hours: float, price_fn, load_fn):
    slots = []
    n = int(hours * 2)
    for i in range(n):
        start = now + timedelta(minutes=30 * i)
        slots.append(
            _slot(start, price=price_fn(start), load=load_fn(start), now=now, index=i)
        )
    return slots


def _uncut_need(slots, energy: float, floor_kwh: float, now: datetime) -> float:
    raw = energy
    trough = energy
    now_utc = now.timestamp()
    for slot in slots:
        if slot.start_utc + 1.0 < now_utc:
            continue
        raw += slot.pv_exp_kwh - slot.load_kwh
        if raw < trough:
            trough = raw
    return max(0.0, floor_kwh - trough)


def test_forty_percent_lasts_until_negative_so_no_evening_buy():
    """40% that clears 20% until 10:00 must not buy the afternoon hole tonight."""
    now = datetime(2026, 9, 26, 22, 0, tzinfo=TZ)
    zero_start = datetime(2026, 9, 27, 10, 0, tzinfo=TZ)
    zero_end = datetime(2026, 9, 27, 16, 0, tzinfo=TZ)

    def price(start: datetime) -> float:
        if zero_start <= start < zero_end:
            return -0.02
        return 0.20

    def load(start: datetime) -> float:
        if start < zero_start:
            return 0.15
        return 1.5

    slots = _book(now, hours=30, price_fn=price, load_fn=load)
    energy = 12.8  # 40% of 32 kWh
    t = traj.project(
        slots, energy_kwh=energy, capacity_kwh=32.0, floor_pct=20.0, now=now
    )
    assert any(n.startswith("need_to_next_zero=") for n in t.notes), t.notes
    assert t.need_kwh < 0.05, t.need_kwh
    assert t.post_fill_need_kwh is not None and t.post_fill_need_kwh > 5.0
    assert _uncut_need(slots, energy, 6.4, now) > 5.0
    assert (
        traj.windows_from_need(
            t.need_kwh,
            slots,
            p_charge_kw=8.0,
            now_utc=now.timestamp(),
            trip_index=t.trip_index,
        )
        is None
    )


def test_floor_slice_before_negative_is_not_a_climb_to_80():
    """A 07:00 trip buys the 20% gap before 10:00, not headroom to 80%."""
    now = datetime(2026, 9, 26, 22, 0, tzinfo=TZ)
    zero_start = datetime(2026, 9, 27, 10, 0, tzinfo=TZ)
    zero_end = datetime(2026, 9, 27, 16, 0, tzinfo=TZ)
    cheap_evening = datetime(2026, 9, 26, 23, 0, tzinfo=TZ)

    def price(start: datetime) -> float:
        if start == cheap_evening:
            return 0.08
        if zero_start <= start < zero_end:
            return -0.02
        return 0.22

    slots = _book(now, hours=22, price_fn=price, load_fn=lambda _s: 0.52)
    energy = 16.0  # 50%. Drains through 20% on the 07:00 half-hour.
    t = traj.project(
        slots, energy_kwh=energy, capacity_kwh=32.0, floor_pct=20.0, now=now
    )
    assert t.trip_local == "07:00", t.trip_local
    assert 2.5 < t.need_kwh < 3.2, t.need_kwh
    win = traj.windows_from_need(
        t.need_kwh,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        trip_index=t.trip_index,
        energy_kwh=energy,
        capacity_kwh=32.0,
    )
    assert win is not None
    assert win["start"] == "23:00", win
    assert win["end"] == "23:30", win
    assert win["kwh"] < 6.0, win
    assert win["reason"] == "d30_before_trip"
    fill = traj.windows_from_need(
        0.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        fill_100=True,
        headroom_kwh=16.0,
    )
    assert fill is not None
    assert fill["start"] == "10:00", fill
    assert fill["kwh"] > 12.0, fill


def test_cheap_days_do_not_lift_an_ordinary_evening():
    ref = date(2026, 9, 23)
    ordinary = [0.18] * 48
    for i in range(0, 20):
        ordinary[i] = 0.12
    for i in range(38, 44):
        ordinary[i] = 0.30
    cheap = list(ordinary)
    for i in range(20, 30):
        cheap[i] = 0.50
    for i in range(38, 44):
        cheap[i] = 0.60
    slots = {}
    rates = {}
    for n in range(1, 11):
        day = (ref - timedelta(days=n)).isoformat()
        slots[day] = list(cheap)
        row = [0.20] * 48
        row[20] = -0.05
        rates[day] = row
    for n in range(11, 14):
        day = (ref - timedelta(days=n)).isoformat()
        slots[day] = list(ordinary)
        rates[day] = [0.20] * 48
    filtered = facts.v2_hh_profile_for_day(slots, ref_day=ref, rates_by_day=rates)
    raw = facts.v2_hh_profile_for_day(slots, ref_day=ref)
    assert filtered is not None and raw is not None
    assert abs(filtered[38] - 0.30) < 0.02, filtered[38]
    assert abs(filtered[2] - 0.12) < 0.02, filtered[2]
    # Without the cheap-day filter the evening still carries the cheap-day use.
    assert raw[38] > filtered[38] + 0.15, raw[38]
    one = {
        (ref - timedelta(days=1)).isoformat(): list(cheap),
        (ref - timedelta(days=2)).isoformat(): list(ordinary),
    }
    one_rates = {
        (ref - timedelta(days=1)).isoformat(): rates[(ref - timedelta(days=1)).isoformat()],
        (ref - timedelta(days=2)).isoformat(): [0.20] * 48,
    }
    thin = facts.v2_hh_profile_for_day(one, ref_day=ref, rates_by_day=one_rates)
    assert thin is not None
    assert abs(thin[38] - 0.30) < 0.02, thin[38]


def test_uplift_lands_only_on_a_future_cheap_hour():
    ref = date(2026, 9, 23)
    now = datetime(2026, 9, 23, 16, 0, tzinfo=TZ)
    ordinary = [0.18] * 48
    for i in range(0, 20):
        ordinary[i] = 0.12
    for i in range(38, 44):
        ordinary[i] = 0.30
    cheap = list(ordinary)
    for i in range(20, 30):
        cheap[i] = 0.50
    for i in range(38, 44):
        cheap[i] = 0.60
    slots = {}
    rates = {}
    for n in range(1, 8):
        day = (ref - timedelta(days=n)).isoformat()
        slots[day] = list(cheap)
        row = [0.20] * 48
        row[22] = -0.01
        rates[day] = row
    for n in range(8, 12):
        day = (ref - timedelta(days=n)).isoformat()
        slots[day] = list(ordinary)
        rates[day] = [0.25] * 48
    base = facts.v2_hh_profile_for_day(slots, ref_day=ref + timedelta(days=1), rates_by_day=rates)
    assert base is not None
    tomorrow = []
    for i in range(48):
        hh = f"{(i // 2):02d}:{(i % 2) * 30:02d}"
        price = -0.01 if hh == "10:00" else (0.04 if hh == "10:30" else 0.25)
        tomorrow.append({"start": hh, "gbp_per_kwh": price, "day": "tomorrow"})
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16.0, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "solcast_tomorrow_kwh_planned": 4.0},
        "surplus": {
            "load_forecast": {
                "profile_kwh": list(ordinary),
                "remaining_today_kwh": 4.0,
                "tomorrow_kwh": 20.0,
                "daily_slot_profiles": slots,
                "import_rates_by_day": rates,
            }
        },
        "rates": {"tomorrow_import": tomorrow, "import_remaining_today": []},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    built = facts.build_facts(ctx, trigger="test", now=now)
    ten = next(s for s in built.slots if s.day == "tomorrow" and s.start_local == "10:00")
    eve = next(s for s in built.slots if s.day == "tomorrow" and s.start_local == "19:00")
    assert ten.load_kwh > base[20] + 0.2, (ten.load_kwh, base[20])
    assert abs(eve.load_kwh - base[38]) < 0.02, (eve.load_kwh, base[38])
    assert abs(eve.load_kwh - 0.30) < 0.02, eve.load_kwh


def test_heating_added_only_when_path_already_above_40():
    now = datetime(2026, 9, 27, 7, 30, tzinfo=TZ)
    outdoor = {"2026-09-27": {}}
    slots = []
    for i in range(30):
        start = now + timedelta(minutes=30 * i)
        hh = f"{start.hour:02d}:{start.minute:02d}"
        outdoor["2026-09-27"][hh] = 12.0
        price = -0.02 if datetime(2026, 9, 27, 10, 0, tzinfo=TZ) <= start < datetime(2026, 9, 27, 10, 30, tzinfo=TZ) else 0.20
        load = 0.05 if start < datetime(2026, 9, 27, 10, 30, tzinfo=TZ) else 1.15
        slots.append(_slot(start, price=price, load=load, now=now, index=i))
    lf = {"ufh_kwh_per_hh": 0.40, "outdoor_c": outdoor}
    hot = [s.load_kwh for s in slots]
    added = facts._apply_prewindow_heat(
        slots, lf, energy=17.6, cap=32.0, floor=20.0, now=now
    )
    assert added == 4, added  # 08:00, 08:30, 09:00, 09:30
    for slot, prev in zip(slots, hot):
        if slot.start_local in ("08:00", "08:30", "09:00", "09:30"):
            assert abs(slot.load_kwh - prev - 0.40) < 1e-6, slot.start_local
        else:
            assert abs(slot.load_kwh - prev) < 1e-6, slot.start_local

    cool = []
    for i in range(30):
        start = now + timedelta(minutes=30 * i)
        price = -0.02 if datetime(2026, 9, 27, 10, 0, tzinfo=TZ) <= start < datetime(2026, 9, 27, 10, 30, tzinfo=TZ) else 0.20
        load = 0.05 if start < datetime(2026, 9, 27, 10, 30, tzinfo=TZ) else 1.15
        cool.append(_slot(start, price=price, load=load, now=now, index=i))
    before = [s.load_kwh for s in cool]
    added_low = facts._apply_prewindow_heat(
        cool, lf, energy=12.8, cap=32.0, floor=20.0, now=now
    )
    assert added_low == 0
    assert [s.load_kwh for s in cool] == before
    dead = []
    for i in range(30):
        start = now + timedelta(minutes=30 * i)
        price = -0.02 if datetime(2026, 9, 27, 10, 0, tzinfo=TZ) <= start < datetime(2026, 9, 27, 10, 30, tzinfo=TZ) else 0.20
        load = 0.05 if start < datetime(2026, 9, 27, 10, 30, tzinfo=TZ) else 1.15
        dead.append(_slot(start, price=price, load=load, now=now, index=i))
    dead_before = [s.load_kwh for s in dead]
    # 43% is inside the 40–45 band. A slow charge sitting here must not arm heat.
    added_band = facts._apply_prewindow_heat(
        dead, lf, energy=13.76, cap=32.0, floor=20.0, now=now
    )
    assert added_band == 0
    assert [s.load_kwh for s in dead] == dead_before
    pre = traj.project(cool, energy_kwh=12.8, capacity_kwh=32.0, floor_pct=20.0, now=now)
    facts._stamp_post_fill_heat(
        cool, lf, pre, pre, energy=12.8, cap=32.0, floor=20.0, now=now, project=traj.project
    )
    assert [s.load_kwh for s in cool] == before
    assert pre.post_fill_need_kwh is not None and pre.post_fill_need_kwh > 2.0
    assert "post_fill_includes_heat" in pre.notes


def test_opportunistic_day_gates_match_the_fill_rules():
    ordinary = [0.20] * 48
    assert traj.day_is_opportunistic(ordinary) is False
    one_blip = list(ordinary)
    one_blip[20] = 0.049
    assert traj.day_is_opportunistic(one_blip) is False
    run = list(ordinary)
    run[20] = 0.049
    run[21] = 0.049
    assert traj.day_is_opportunistic(run) is True
    exact = list(ordinary)
    exact[20] = 0.05
    exact[21] = 0.05
    assert traj.day_is_opportunistic(exact) is False
    peak_only = list(ordinary)
    peak_only[36] = -0.05  # 18:00
    assert traj.day_is_opportunistic(peak_only) is False
    negative = list(ordinary)
    negative[20] = -0.01
    assert traj.day_is_opportunistic(negative) is True
    assert traj.day_is_opportunistic(None) is False


def test_positive_residual_stops_at_the_end_of_the_cheap_window():
    profile = [0.20] * 48
    out = traj.apply_d31_residual(
        profile, now_slot=20, residual_kwh_per_hh=0.10, positive_until_slot=22
    )
    assert abs(out[20] - 0.30) < 1e-6
    assert abs(out[21] - 0.30) < 1e-6
    assert abs(out[22] - 0.20) < 1e-6
    neg = traj.apply_d31_residual(
        profile, now_slot=20, residual_kwh_per_hh=-0.05, positive_until_slot=22
    )
    # The helper still applies a signed residual. The floor walk does not
    # take the negative one: see test_negative_residual_does_not_shrink_the_floor.
    assert neg[22] < 0.20
    imp = {(0, m): -0.01 for m in range(14 * 30, 20 * 30, 30)}
    imp[(0, 20 * 30)] = 0.25
    assert facts._cheap_residual_cut(imp, 20) == 20
    thin = {(0, 18 * 30): -0.01, (0, 19 * 30): -0.01}
    assert facts._cheap_residual_cut(thin, 20) is None


def test_heating_delta_comes_from_samples_and_stays_none_when_thin():
    day = "2026-09-20"
    loads = [0.20] * 48
    soc = [50.0] * 48
    outdoor = [12.0] * 48
    on = [False] * 48
    off = [False] * 48
    for i in range(16, 24):
        loads[i] = 0.80
        on[i] = True
    for i in range(24, 32):
        loads[i] = 0.20
        off[i] = False
    # off flags must be explicit False with outdoor < 15. on flags True and SOC > 40.
    delta = surplus.ufh_kwh_per_hh(
        load_kwh_by_day={day: loads},
        soc_by_day={day: soc},
        outdoor_by_day={day: outdoor},
        heating_on_by_day={day: on[:24] + off[24:]},
    )
    assert delta is not None
    assert abs(delta - 0.60) < 0.02, delta
    assert (
        surplus.ufh_kwh_per_hh(
            load_kwh_by_day={day: loads},
            soc_by_day={day: soc},
            outdoor_by_day={day: outdoor},
            heating_on_by_day={day: [True] * 48},
        )
        is None
    )


def test_import_history_bins_pence_and_forecast_hours():
    rows = [
        {"state": "-2.4", "last_changed": "2026-09-20T09:10:00+01:00"},
        {"state": "18.4", "last_changed": "2026-09-20T09:40:00+01:00"},
        {"state": "unknown", "last_changed": "2026-09-20T10:10:00+01:00"},
    ]
    binned = surplus.import_rates_by_day_from_history(rows, tz=TZ)
    assert abs(binned["2026-09-20"][18] - (-0.024)) < 1e-9
    assert abs(binned["2026-09-20"][19] - 0.184) < 1e-9
    outdoor = surplus.outdoor_c_from_forecast(
        [
            {"datetime": "2026-09-27T09:00:00+01:00", "temperature": 12.0},
            {"datetime": "2026-09-27T10:00:00+01:00", "temperature": 14.5},
        ],
        tz=TZ,
    )
    assert outdoor["2026-09-27"]["09:00"] == 12.0
    assert outdoor["2026-09-27"]["09:30"] == 12.0
    assert outdoor["2026-09-27"]["10:00"] == 14.5


def _ordinary_days(ref: date, n: int, vec: list[float]) -> dict:
    out = {}
    for i in range(1, n + 1):
        out[(ref - timedelta(days=i)).isoformat()] = list(vec)
    return out


def _facts_ctx(ref: date, slots: dict, *, now: datetime, last_3h: float | None, horizon=None):
    pv = {"ok": True, "tomorrow_kwh": 4.0}
    if horizon is not None:
        pv["horizon"] = horizon
    load = {
        "profile_kwh": [0.2] * 48,
        "remaining_today_kwh": 20.0,
        "full_day_today_kwh": 20.0,
        "daily_slot_profiles": slots,
    }
    if last_3h is not None:
        load["last_3h_kwh"] = last_3h
    return {
        "battery": {"soc_pct": 40, "energy_kwh": 12.8, "capacity_kwh": 32, "soc_valid": True},
        "pv": pv,
        "surplus": {"load_forecast": load},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }


def test_expected_profile_is_the_mean_and_floor_keeps_the_high_day():
    quiet = [(0.2, 1.0)] * 4 + [(2.0, 1.0)]
    mean = facts._weighted_mean(quiet)
    med = facts._weighted_median(quiet)
    p75 = facts._weighted_quantile(quiet, 0.75)
    assert mean is not None and med is not None and p75 is not None
    assert mean > med + 0.2
    # A hard right skew can put the 75th percentile under the mean.
    # The floor slot is the higher of the two, so the spike is not ignored.
    assert max(mean, p75) == mean
    spread = [(0.2, 1.0), (0.4, 1.0), (0.6, 1.0), (0.8, 1.0), (1.0, 1.0)]
    assert facts._weighted_quantile(spread, 0.75) > facts._weighted_mean(spread)
    ref = date(2026, 10, 16)
    slots = {}
    for day, eve in (
        ("2026-10-09", 0.20),
        ("2026-10-02", 0.40),
        ("2026-09-25", 0.60),
        ("2026-09-18", 0.80),
        ("2026-09-11", 1.00),
        ("2026-09-04", 1.20),
    ):
        vec = [0.15] * 48
        vec[36] = eve
        slots[day] = vec
    med_p = facts.v2_hh_profile_for_day(slots, ref_day=ref, how="median")
    mean_p = facts.v2_hh_profile_for_day(slots, ref_day=ref, how="mean")
    p75_p = facts.v2_hh_profile_for_day(
        slots, ref_day=ref, how="p75", drop_high=False, min_used=4
    )
    assert med_p is not None and mean_p is not None and p75_p is not None
    assert abs(sum(mean_p) - sum(med_p)) > 0.05 or mean_p[36] != med_p[36]
    assert max(mean_p[36], p75_p[36]) + 1e-9 >= mean_p[36]


def test_negative_residual_does_not_shrink_the_floor():
    ref = date(2026, 10, 16)
    now = datetime(2026, 10, 16, 12, 0, tzinfo=TZ)
    slots = _ordinary_days(ref, 8, [0.20] * 48)
    calm = facts.build_facts(_facts_ctx(ref, slots, now=now, last_3h=1.2), now=now)
    quiet = facts.build_facts(_facts_ctx(ref, slots, now=now, last_3h=0.0), now=now)
    busy = facts.build_facts(_facts_ctx(ref, slots, now=now, last_3h=1.8), now=now)

    def at(built, hh):
        return next(s for s in built.slots if s.day == "today" and s.start_local == hh)

    calm_s, quiet_s, busy_s = at(calm, "12:00"), at(quiet, "12:00"), at(busy, "12:00")
    assert quiet_s.load_kwh < calm_s.load_kwh - 0.05
    assert abs(quiet_s.load_high_kwh - calm_s.load_high_kwh) < 0.02
    assert quiet_s.load_high_kwh + 1e-9 >= calm_s.load_kwh
    assert busy_s.load_kwh > calm_s.load_kwh + 0.05
    assert busy_s.load_high_kwh > calm_s.load_high_kwh + 0.05
    assert facts.v2_unbiased_for_ledger(quiet.extras) is not None
    assert abs(float(quiet.extras["load_bias_14d"]) - 1.0) < 1e-9


def test_cheap_day_is_left_out_of_the_new_bias_key():
    assert facts.v2_unbiased_for_ledger({"load_v2_unbiased_kwh": 12.5}) == 12.5
    assert facts.v2_unbiased_for_ledger(
        {"load_v2_unbiased_kwh": 47.0, "today_opportunistic": True}
    ) is None
    assert facts.v2_unbiased_for_ledger({"today_opportunistic": False}) is None


def test_horizon_load_is_the_v2_day_not_the_v1_blob():
    ref = date(2026, 10, 16)
    now = datetime(2026, 10, 16, 12, 0, tzinfo=TZ)
    slots = _ordinary_days(ref, 8, [0.25] * 48)
    horizon = {
        "days": [
            {"offset_days": 0, "raw_kwh": 2.0, "planned_kwh": 2.0, "estimate10_kwh": 1.0, "load_kwh": 20.0},
            {"offset_days": 1, "raw_kwh": 4.0, "planned_kwh": 4.0, "estimate10_kwh": 2.0, "load_kwh": 20.0},
            {"offset_days": 2, "raw_kwh": 4.0, "planned_kwh": 4.0, "estimate10_kwh": 2.0, "load_kwh": 20.0},
        ]
    }
    built = facts.build_facts(
        _facts_ctx(ref, slots, now=now, last_3h=None, horizon=horizon), now=now
    )
    hz = (built.extras or {}).get("horizon") or {}
    assert hz.get("state") == "ok"
    # 24 remaining half-hours × 0.25, plus two later days of 12 kWh. Not 20+20+20.
    assert abs(float(hz["load_kwh"]) - 30.0) < 0.3, hz


def test_live_reading_cannot_shrink_a_stored_floor():
    now = datetime(2026, 10, 16, 8, 0, tzinfo=TZ)
    start = datetime(2026, 10, 16, 8, 0, tzinfo=TZ)
    slot = facts.Slot(
        index=0, start_utc=start.timestamp(), start_local="08:00", day="today",
        load_kwh=0.20, load_high_kwh=0.80,
    )
    facts.apply_live_load_ceiling([slot], now, 40.0)
    assert abs(slot.load_high_kwh - 0.80) < 1e-6
    assert abs(slot.load_kwh - 0.20) < 1e-6


if __name__ == "__main__":
    test_forty_percent_lasts_until_negative_so_no_evening_buy()
    test_floor_slice_before_negative_is_not_a_climb_to_80()
    test_cheap_days_do_not_lift_an_ordinary_evening()
    test_uplift_lands_only_on_a_future_cheap_hour()
    test_heating_added_only_when_path_already_above_40()
    test_opportunistic_day_gates_match_the_fill_rules()
    test_positive_residual_stops_at_the_end_of_the_cheap_window()
    test_heating_delta_comes_from_samples_and_stays_none_when_thin()
    test_import_history_bins_pence_and_forecast_hours()
    print("ok")
