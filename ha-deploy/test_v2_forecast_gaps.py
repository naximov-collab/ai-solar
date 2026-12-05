"""v2 forecast-accuracy gaps: 16:05 remaining, median shape, PV buckets, spread lean."""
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


facts = _load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")
surplus = _load("surplus", HERE / "live_surplus.py")
fa = _load("forecast_accuracy", HERE / "live_forecast_accuracy.py")
v2 = _load("v2", HERE / "live_v2.py")


def _flat(daily: float) -> list[float]:
    return [daily / 48.0] * 48


def _peaked(*, evening: float, night: float) -> list[float]:
    out = []
    for i in range(48):
        m = i * 30
        out.append(evening if 17 * 60 <= m < 22 * 60 else night)
    return out


def test_weighted_median_ignores_high_outlier():
    pairs = [(2.0, 1.0), (2.1, 1.0), (2.2, 1.0), (21.9, 1.0)]
    med = facts._weighted_median(pairs)
    assert med is not None and 2.0 <= med <= 2.2


def test_v2_profile_drops_both_tails_and_tightens_weekday():
    slots = {}
    ref = date(2026, 9, 15)  # Tuesday
    for i in range(40):
        d = ref - timedelta(days=i + 1)
        # Same weekday (Tue) is a peaked evening; other days are flat 0.2
        if d.weekday() == 1:
            slots[d.isoformat()] = _peaked(evening=0.8, night=0.15)
        else:
            slots[d.isoformat()] = _flat(9.6)
    # Inject a 21.9 kWh monster on a recent Wednesday — v1 mean would lift every slot
    slots[(ref - timedelta(days=8)).isoformat()] = _flat(21.9)
    prof = facts.v2_hh_profile_for_day(slots, ref_day=ref)
    assert prof is not None
    eve = sum(prof[i] for i in range(34, 44))  # 17:00–22:00
    night = sum(prof[i] for i in range(0, 12))  # 00:00–06:00
    assert eve > night
    assert sum(prof) < 18.0


def test_same_weekday_only_when_enough_samples():
    assert facts._day_type_weight_v2(2, 1, same_wd_n=5) == 0.0
    assert facts._day_type_weight_v2(1, 1, same_wd_n=5) == 1.0
    assert facts._day_type_weight_v2(2, 1, same_wd_n=2) == 0.6
    assert facts._day_type_weight_v2(5, 1, same_wd_n=2) == 0.2


def test_build_slots_uses_v2_median_when_daily_slots_present():
    now = datetime(2026, 9, 15, 16, 5, tzinfo=TZ)
    slots = {}
    ref = now.date()
    for i in range(40):
        d = ref - timedelta(days=i + 1)
        if d.weekday() == ref.weekday():
            slots[d.isoformat()] = _peaked(evening=0.7, night=0.12)
        else:
            slots[d.isoformat()] = _flat(10.0)
    ctx = {
        "battery": {"soc_pct": 40, "energy_kwh": 12.8, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "solcast_tomorrow_kwh_planned": 8.0},
        "surplus": {
            "load_forecast": {
                "profile_kwh": [0.3] * 48,
                "remaining_today_kwh": 4.0,
                "tomorrow_kwh": 12.0,
                "daily_slot_profiles": slots,
            }
        },
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="primary_daily", now=now)
    assert f.extras.get("load_shape") == "v2_weighted_mean"
    assert (f.extras.get("d31") or {}).get("rem_calibrated") is False
    today = sum(
        s.load_kwh
        for s in f.slots
        if s.day == "today" and s.start_utc + 1.0 >= now.timestamp()
    )
    tom = sum(s.load_kwh for s in f.slots if s.day == "tomorrow")
    # Shape × slow, not rem-calibrated to the v1 surplus 4.0 blob.
    assert today > 5.5, today
    assert abs(today - 4.0) > 1.0, today
    # Wednesday samples are the flat 10 kWh days. Tomorrow is not scaled
    # up to the v1 tomorrow_kwh blob (12.0), which includes cheap-day use.
    assert abs(tom - 10.0) < 1.0, tom
    eve = sum(
        s.load_kwh
        for s in f.slots
        if s.day == "today" and "17:00" <= s.start_local < "22:00"
    )
    late = sum(
        s.load_kwh
        for s in f.slots
        if s.day == "today" and s.start_local >= "22:00"
    )
    assert eve > late


def test_surplus_passthrough_does_not_change_v1_weights():
    assert surplus._day_type_weight(1, 2) == 0.7
    assert surplus._day_type_weight(1, 5) == 0.5
    lf = surplus.estimate_load_forecast(
        overnight_use_soc_pct=20.0,
        capacity_kwh=32.0,
        assumed_daily_load_kwh=12.0,
        load_power_w_now=None,
        hours_left_today=8.0,
        today_used_kwh=4.0,
        daily_slot_profiles={
            (date(2026, 9, 1) + timedelta(days=i)).isoformat(): _flat(12.0)
            for i in range(10)
        },
        ref_date=date(2026, 9, 15),
    )
    assert lf["assumed_daily_load_kwh"] == 12.0
    assert isinstance(lf.get("daily_slot_profiles"), dict)
    assert len(lf["daily_slot_profiles"]) == 10


def test_bucket_scale_learns_afternoon_shade():
    days = {}
    for i in range(10):
        days[f"2026-08-{i+1:02d}"] = {
            "pv_bucket_raw": {"morning": 4.0, "midday": 6.0, "afternoon": 5.0},
            "pv_bucket_actual": {"morning": 3.8, "midday": 5.7, "afternoon": 1.5},
        }
    info = facts.site_scale_by_bucket({"days": days}, daily_scale=0.55)
    assert abs(info["scales"]["afternoon"] - 0.50) < 0.02  # clipped to 0.50
    assert info["scales"]["morning"] > 0.85
    thin = facts.site_scale_by_bucket({"days": {}}, daily_scale=0.55)
    assert thin["scales"]["morning"] == 0.55


def test_spread_lean_only_hits_expected():
    assert facts.pv_spread_lean(10.0, 9.0, 10.5) == 1.0
    assert abs(facts.pv_spread_lean(10.0, 4.0, 16.0) - 0.90) < 1e-9
    now = datetime(2026, 8, 18, 12, 0, tzinfo=TZ)
    today_hh = []
    for h in range(6, 20):
        for m in (0, 30):
            dt = datetime(2026, 8, 18, h, m, tzinfo=TZ)
            today_hh.append(
                {
                    "start": dt.isoformat(),
                    "kwh": 0.5,
                    "p10_kwh": 0.2,
                    "p90_kwh": 0.9,
                }
            )
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "hh": {"today": today_hh, "tomorrow": []}, "pv_etoday_kwh": 3.0},
        "surplus": {"load_forecast": {"profile_kwh": [0.2] * 48}},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    noon = next(s for s in f.slots if s.day == "today" and s.start_local == "12:00")
    assert noon.pv_exp_kwh < 0.5
    assert noon.pv_p10_kwh <= noon.pv_exp_kwh


def test_bucket_applied_to_tomorrow_hh():
    now = datetime(2026, 8, 18, 16, 5, tzinfo=TZ)
    tom = []
    for h, kwh in ((8, 1.0), (12, 1.0), (16, 1.0)):
        tom.append({"start": datetime(2026, 8, 19, h, 0, tzinfo=TZ).isoformat(), "kwh": kwh})
    days = {}
    for i in range(10):
        days[f"2026-08-{i+1:02d}"] = {
            "pv_actual_kwh": 8.0,
            "pv_forecast_raw_kwh": 16.0,
            "pv_bucket_raw": {"morning": 4.0, "midday": 6.0, "afternoon": 6.0},
            "pv_bucket_actual": {"morning": 3.6, "midday": 5.4, "afternoon": 1.8},
        }
    ctx = {
        "battery": {"soc_pct": 40, "energy_kwh": 12.8, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "hh": {"today": [], "tomorrow": tom}},
        "surplus": {"load_forecast": {"profile_kwh": [0.2] * 48}},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": days},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    morning = next(s for s in f.slots if s.day == "tomorrow" and s.start_local == "08:00")
    afternoon = next(s for s in f.slots if s.day == "tomorrow" and s.start_local == "16:00")
    assert morning.pv_exp_kwh > afternoon.pv_exp_kwh


def test_hourly_buckets_and_record_used():
    rows = [
        {"start": "2026-08-16T08:00:00+01:00", "change": 1.2},
        {"start": "2026-08-16T12:00:00+01:00", "change": 2.0},
        {"start": "2026-08-16T16:00:00+01:00", "change": 0.4},
    ]
    hourly = fa.hourly_kwh_by_day(rows, today=date(2026, 8, 17))
    led = {"days": {"2026-08-16": {"date": "2026-08-16"}}}
    n = fa.settle_pv_buckets(led, hourly, today=date(2026, 8, 17))
    assert n == 1
    act = led["days"]["2026-08-16"]["pv_bucket_actual"]
    assert act["morning"] == 1.2
    assert act["midday"] == 2.0
    assert act["afternoon"] == 0.4


def test_no_day_rows_is_unknown_not_fake_d28():
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 12.0,
            "horizon": {"days": []},
        },
        "surplus": {
            "weather_bridge_active": True,
            "load_forecast": {"profile_kwh": [0.2] * 48, "remaining_today_kwh": 4.0},
        },
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    hz = facts.compute_owned_horizon(ctx, site_scale=1.0)
    assert hz["reason"] == "no_day_rows"
    assert hz["state"] == "unknown"
    assert hz["p10_covers"] is False
    f = facts.build_facts(ctx, trigger="replay", now=datetime(2026, 9, 4, 16, 5, tzinfo=TZ))
    assert f.surplus.get("weather_bridge_active") is False
    assert ((f.extras or {}).get("horizon") or {}).get("state") == "unknown"


def test_morning_trigger_not_skipped():
    live = {"sell": None, "charge": {"helper_on": True, "armed": True}}
    owned = type("S", (), {"sell_state": "", "charge_state": "live"})()
    assert not v2.extra_skip_live_window("extra_solcast", live)
    assert v2.extra_skip_live_window("extra_solcast", live, owned)
    assert not v2.extra_skip_live_window("extra_solcast_morning", live, owned)
    assert not v2.fingerprint_skip(type("H", (), {})(), "extra_solcast_morning", "abc", "hold")


if __name__ == "__main__":
    test_weighted_median_ignores_high_outlier()
    test_v2_profile_drops_both_tails_and_tightens_weekday()
    test_same_weekday_only_when_enough_samples()
    test_build_slots_uses_v2_median_when_daily_slots_present()
    test_surplus_passthrough_does_not_change_v1_weights()
    test_bucket_scale_learns_afternoon_shade()
    test_spread_lean_only_hits_expected()
    test_bucket_applied_to_tomorrow_hh()
    test_hourly_buckets_and_record_used()
    test_no_day_rows_is_unknown_not_fake_d28()
    test_morning_trigger_not_skipped()
    print("ok")
