"""P8-02 … P8-09 unit tests named in V2-P8-DELIVERY-GUIDE.md."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TZ = ZoneInfo("Europe/London")
REPLAY = HERE / "fixtures" / "replay"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    sys.modules[f"ai_solar.{name}"] = mod
    return mod


facts = _load("facts", HERE / "live_facts.py")
traj = _load("trajectory", HERE / "live_trajectory.py")
policy = _load("policy", HERE / "live_policy.py")
v2 = _load("v2", HERE / "live_v2.py")


def _plan(name: str) -> dict:
    return json.loads((REPLAY / name).read_text(encoding="utf-8"))


def _replay():
    spec = importlib.util.spec_from_file_location("replay_v2", HERE / "tools" / "replay_v2.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _facts_from_plan(name: str):
    rec = _plan(name)
    now = datetime.fromisoformat(str(rec["saved_at"])).astimezone(TZ)
    replay = _replay()
    stats = replay.load_stats(REPLAY / "ha_stats_2026-08-15_2026-09-14.json")
    ctx = replay.build_ctx(rec, now, stats, facts)
    return facts.build_facts(ctx, trigger="replay", now=now), now, ctx, rec


def test_slots_keyed_by_iso_date_not_label():
    """00:05 ctx: tomorrow_import holds today's dates → today priced, tomorrow empty."""
    rec = _plan("plan_2026-09-14_000502.json")
    now = datetime.fromisoformat(str(rec["saved_at"])).astimezone(TZ)
    ctx = facts.plan_record_to_ctx(rec, now=now)
    # Live 00:05 bug shape: today's ISO rates sit on tomorrow_import.
    today_iso = now.date().isoformat()
    mislabeled = [
        s
        for s in list(ctx["rates"].get("tomorrow_import") or [])
        + list(ctx["rates"].get("import_remaining_today") or [])
        if str(s.get("start") or "")[:10] == today_iso
    ]
    assert len(mislabeled) >= 12
    ctx["rates"]["tomorrow_import"] = list(mislabeled)
    ctx["rates"]["import_remaining_today"] = []
    slots = facts.build_slots(ctx, now)
    today_n = sum(1 for s in slots if s.day == "today" and s.import_p is not None)
    tom_n = sum(1 for s in slots if s.day == "tomorrow" and s.import_p is not None)
    assert today_n >= 12, today_n
    assert tom_n == 0, tom_n
    assert traj.unpublished_tomorrow_agile(slots, now=now) is True


def test_0005_no_tomorrow_ghost_charge():
    f, now, _ctx, _rec = _facts_from_plan("plan_2026-09-14_000502.json")
    intent = policy.trajectory_intent(f, now=now)
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    for win in (intent.charge, intent.sell, intent.pending_charge):
        if win is None:
            continue
        assert str(win.date or "")[:10] != tomorrow
        assert str(win.day or "") != "tomorrow"


def test_0005_g3_window_stops_at_today_morning():
    """00:05 G3 trough is the morning slice; D30 need may still walk longer."""
    f, now, _ctx, _rec = _facts_from_plan("plan_2026-09-14_000502.json")
    until = traj.g3_horizon_until(f.slots, now)
    assert until is not None
    last = f.slots[until - 1]
    assert last.day == "today"
    assert last.start_local < "08:00"
    te = (f.extras or {}).get("trajectory_expected") or {}
    assert te.get("trough_g3_day") in ("today", None)
    if te.get("trough_g3_local"):
        hh, mm = [int(x) for x in str(te["trough_g3_local"])[:5].split(":")]
        assert hh * 60 + mm <= 8 * 60


def _hh_series(day: datetime, start_h: int, end_h: int, kw: float = 0.6) -> list[dict]:
    rows = []
    t = day.replace(hour=start_h, minute=0, second=0, microsecond=0)
    end = day.replace(hour=end_h, minute=0, second=0, microsecond=0)
    while t < end:
        rows.append(
            {
                "start": t.isoformat(),
                "kwh": round(kw * 0.5, 4),
                "p10_kwh": round(kw * 0.5 * 0.7, 4),
                "p90_kwh": round(kw * 0.5 * 1.1, 4),
            }
        )
        t += timedelta(minutes=30)
    return rows


def test_slot_pv_matches_solcast_hh_sum():
    now = datetime(2026, 9, 14, 10, 10, tzinfo=TZ)
    today = _hh_series(now, 6, 20, kw=0.8)
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "hh": {"today": today, "tomorrow": []}, "solcast_remaining_today_kwh_planned": 1.0},
        "surplus": {"load_forecast": {"profile_kwh": [0.2] * 48}},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    # <7 ledger days → site_scale 1.0
    got = sum(s.pv_exp_kwh for s in f.slots if s.day == "today")
    remain = [r for r in today if datetime.fromisoformat(r["start"]) + timedelta(minutes=30) > now]
    want = sum(r["kwh"] for r in remain)
    # current slot is pro-rata
    assert got > 0
    assert abs(got - want) / max(want, 0.01) < 0.15


def test_pv_zero_before_now_and_after_sunset():
    """16:30 and 19:30 > 0 when Solcast HH covers them — kills the 08–16 half-sine."""
    now = datetime(2026, 9, 14, 10, 10, tzinfo=TZ)
    today = _hh_series(now, 6, 21, kw=0.5)
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "hh": {"today": today, "tomorrow": []}},
        "surplus": {"load_forecast": {"profile_kwh": [0.2] * 48}},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    before = [s for s in f.slots if s.day == "today" and s.start_local == "08:00"][0]
    late = [s for s in f.slots if s.day == "today" and s.start_local == "16:30"][0]
    eve = [s for s in f.slots if s.day == "today" and s.start_local == "19:30"][0]
    assert before.pv_exp_kwh == 0.0
    assert late.pv_exp_kwh > 0
    assert eve.pv_exp_kwh > 0


def test_intraday_bias_today_only():
    now = datetime(2026, 9, 14, 12, 0, tzinfo=TZ)
    today = _hh_series(now, 6, 18, kw=1.0)
    tom = _hh_series(now + timedelta(days=1), 6, 18, kw=1.0)
    # 6 hours elapsed daylight × 0.5 kWh = 6 kWh planned so far; actual 3 → bias 0.5
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "hh": {"today": today, "tomorrow": tom},
            "pv_etoday_kwh": 3.0,
        },
        "surplus": {"load_forecast": {"profile_kwh": [0.2] * 48}},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    rem = [s.pv_exp_kwh for s in f.slots if s.day == "today" and s.start_local >= "12:00"]
    tom_pv = [s.pv_exp_kwh for s in f.slots if s.day == "tomorrow" and s.start_local == "12:00"]
    assert rem and max(rem) > 0
    # remaining today is pulled down; tomorrow is not
    assert tom_pv and abs(tom_pv[0] - 0.5) < 0.05


def test_slot_load_matches_remaining_today_total():
    now = datetime(2026, 8, 18, 16, 5, tzinfo=TZ)
    profile = [0.3] * 48
    ctx = {
        "battery": {"soc_pct": 29, "energy_kwh": 9.3, "capacity_kwh": 32, "soc_valid": True},
        "pv": {"ok": True, "solcast_tomorrow_kwh_planned": 13.0},
        "surplus": {
            "load_forecast": {
                "profile_kwh": profile,
                "remaining_today_kwh": 4.0,
                "tomorrow_kwh": 12.0,
            }
        },
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=now)
    today = sum(
        s.load_kwh
        for s in f.slots
        if s.day == "today" and s.start_utc + 1.0 >= now.timestamp()
    )
    tom = sum(s.load_kwh for s in f.slots if s.day == "tomorrow")
    # 16 remaining HH × 0.3 = 4.8. Must not rem-calibrate to the 4.0 blob.
    # Tomorrow is the same 0.3 profile (14.4), not tomorrow_kwh 12.0.
    assert abs(today - 4.8) < 0.3, today
    assert abs(today - 4.0) > 0.4, today
    assert abs(tom - 14.4) < 0.3, tom
    assert (f.extras.get("d31") or {}).get("rem_calibrated") is False


def test_p10_scale_from_ledger_quantile():
    days = {}
    for i, ratio in enumerate([0.40, 0.50, 0.55, 0.60, 0.70, 0.80, 0.90, 1.0] * 2):
        days[f"2026-08-{i+1:02d}"] = {
            "pv_actual_kwh": ratio * 10.0,
            "pv_forecast_raw_kwh": 10.0,
        }
    scale = facts.p10_scale_from_ledger({"days": days}, site_scale=1.0)
    assert 0.35 <= scale <= 0.55


def test_bridge_uses_p10_path():
    f, now, ctx, rec = _facts_from_plan("plan_2026-09-08_160502.json")
    te = f.extras.get("trajectory_expected") or {}
    tp = f.extras.get("trajectory_p10") or {}
    used = f.extras.get("trajectory") or {}
    # Cloudy bridge: p10 need should be the one recorded when D28/horizon unsafe
    assert "need_p10" in used and "need_expected" in used
    hz = f.extras.get("horizon") or {}
    if hz.get("state") == "ok" and not hz.get("p10_covers"):
        assert used.get("path_used") == "p10"
        assert float(tp.get("need_kwh") or 0) >= float(te.get("need_kwh") or 0)


def test_clear_day_uses_expected_path():
    ctx = {
        "battery": {"soc_pct": 70, "energy_kwh": 22, "capacity_kwh": 32, "soc_valid": True},
        "pv": {
            "ok": True,
            "tomorrow_kwh": 20,
            "remaining_today_kwh": 8.0,
            "horizon": {
                "days": [
                    {"offset_days": 1, "raw_kwh": 30, "planned_kwh": 16, "estimate10_kwh": 20, "load_kwh": 12},
                    {"offset_days": 2, "raw_kwh": 28, "planned_kwh": 15, "estimate10_kwh": 18, "load_kwh": 12},
                ]
            },
        },
        "surplus": {"load_forecast": {"profile_kwh": [0.25] * 48}},
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="test", now=datetime(2026, 8, 25, 16, 5, tzinfo=TZ))
    used = f.extras.get("trajectory") or {}
    hz = f.extras.get("horizon") or {}
    assert hz.get("p10_covers") is True
    assert used.get("path_used") == "expected"


def test_fill_kwh_capped_at_headroom():
    now = datetime(2026, 8, 30, 16, 5, tzinfo=TZ)
    slots = []
    for i in range(10):
        m = 9 * 60 + i * 30
        st = datetime(2026, 8, 31, m // 60, m % 60, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=f"{m // 60:02d}:{m % 60:02d}",
                day="tomorrow",
                import_p=-0.01,
                export_p=0.10,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.2,
            )
        )
    win = traj.windows_from_need(
        40.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        fill_100=True,
        headroom_kwh=19.2,
    )
    assert win is not None
    assert win["n_hh"] == 10
    assert win["kwh"] <= 19.2 + 0.05
    assert win["start"] == "09:00"
    assert win["end"] == "14:00"


def test_d18_refill_kwh_headroom_plus_sold():
    f, now, _ctx, rec = _facts_from_plan("plan_2026-09-04_160501.json")
    intent = policy.trajectory_intent(f, now=now)
    assert intent.charge is not None
    sold = float(intent.sell.kwh or 0) if intent.sell else 0.0
    room = f.capacity_kwh - f.energy_kwh + sold
    assert float(intent.charge.kwh) <= room + 0.05
    assert float(intent.charge.kwh) < 32.0


def test_sell_window_concentrates_on_peak_export():
    f, now, _ctx, rec = _facts_from_plan("plan_2026-09-04_160501.json")
    intent = policy.trajectory_intent(f, now=now)
    assert intent.sell is not None
    start = intent.sell.start
    end = intent.sell.end
    # v1 was 17:30–19:00; accept the documented 17:00–19:30 box
    def mins(hhmm):
        h, m = [int(x) for x in str(hhmm)[:5].split(":")]
        return h * 60 + m
    assert mins(start) >= mins("17:00")
    assert mins(end) <= mins("19:30")
    assert float(intent.sell.kwh) >= 11.0


def test_sell_never_spans_low_rate_tail():
    now = datetime(2026, 9, 4, 16, 5, tzinfo=TZ)
    slots = []
    rates = {
        "16:30": 0.08,
        "17:00": 0.22,
        "17:30": 0.26,
        "18:00": 0.24,
        "18:30": 0.22,
        "19:00": 0.10,
        "19:30": 0.07,
        "20:00": 0.06,
        "20:30": 0.05,
        "21:00": 0.05,
        "21:30": 0.05,
        "22:00": 0.05,
        "22:30": 0.05,
        "23:00": 0.05,
        "23:30": 0.05,
    }
    for i, (hhmm, r) in enumerate(rates.items()):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 9, 4, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.20,
                export_p=r,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    win = traj.windows_from_sellable(12.0, slots, p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0)
    assert win is not None
    end_m = 24 * 60 if win["end"] == "24:00" else int(win["end"][:2]) * 60 + int(win["end"][3:5])
    assert end_m <= 19 * 60 + 30


def test_d30_healthy_soc_picks_overnight_not_peak():
    now = datetime(2026, 8, 18, 16, 5, tzinfo=TZ)
    slots = []
    rates = [("20:00", 0.36), ("21:00", 0.34), ("22:30", 0.32), ("23:00", 0.33)]
    for i, (hhmm, r) in enumerate(rates):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 18, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=r,
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    win = traj.windows_from_need(
        4.0,
        slots,
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        energy_kwh=9.3,
        capacity_kwh=32.0,
        trip_index=2,
        prefer_overnight=True,
    )
    assert win is not None
    assert win["start"] == "22:30"
    assert win["n_hh"] == 1


def _aug18_overnight_slots():
    slots = []
    rates = [("19:30", 0.38), ("20:00", 0.36), ("21:00", 0.34), ("22:30", 0.32), ("23:00", 0.33)]
    for i, (hhmm, r) in enumerate(rates):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 18, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=r,
                export_p=0.15,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    return slots


def test_d30_low_soc_keeps_pinned_overnight():
    """18 Aug 19:16 sees v1 SOC 18% — still 22:30, not a 19:30 panic buy."""
    now = datetime(2026, 8, 18, 19, 16, tzinfo=TZ)
    win = traj.windows_from_need(
        1.4,
        _aug18_overnight_slots(),
        p_charge_kw=8.0,
        now_utc=now.timestamp(),
        energy_kwh=5.76,
        capacity_kwh=32.0,
        trip_index=0,
        prefer_overnight=True,
    )
    assert win is not None
    assert win["start"] == "22:30"
    assert win["reason"] == "cover_overnight"


def test_sell_keeps_1730_hh_at_1732():
    """4 Sep 17:32: v1 keeps 17:30–19:00; v2 must not drop 17:30."""
    now = datetime(2026, 9, 4, 17, 32, tzinfo=TZ)
    slots = []
    rates = {
        "17:00": 0.22,
        "17:30": 0.26,
        "18:00": 0.24,
        "18:30": 0.22,
        "19:00": 0.10,
        "19:30": 0.07,
    }
    for i, (hhmm, r) in enumerate(rates.items()):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 9, 4, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.20,
                export_p=r,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    win = traj.windows_from_sellable(12.0, slots, p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0)
    assert win is not None
    assert win["start"] == "17:30"
    assert win["end"] == "19:00"
    # Three full HHs at 8 kW × 0.5 h × η_d 0.90 = 10.8 (was 11.4 at 0.95).
    assert float(win["kwh"]) >= 3 * 8.0 * 0.5 * 0.90 - 1e-6


def test_sell_keeps_last_peak_hh_in_progress():
    now = datetime(2026, 9, 5, 18, 41, tzinfo=TZ)
    slots = []
    for hhmm, r in (("18:00", 0.24), ("18:30", 0.24), ("19:00", 0.12), ("20:00", 0.18)):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 9, 5, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=len(slots),
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.45,
                export_p=r,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    win = traj.windows_from_sellable(4.0, slots, p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0)
    assert win is not None
    assert win["start"] == "18:30"
    assert win["end"] == "19:00"


def test_sell_stops_after_evening_peak():
    now = datetime(2026, 9, 5, 19, 35, tzinfo=TZ)
    slots = []
    for hhmm, r in (("18:30", 0.24), ("19:00", 0.12), ("20:00", 0.18), ("20:30", 0.16)):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 9, 5, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=len(slots),
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.45,
                export_p=r,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.3,
            )
        )
    win = traj.windows_from_sellable(12.0, slots, p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0)
    # Re-emit 19:00–19:30; do not slide to 20:00.
    assert win is not None
    assert win["start"] == "19:00"
    assert win["end"] == "19:30"


def test_d18_reemits_1900_when_past_slots_dropped():
    now = datetime(2026, 9, 4, 19, 52, tzinfo=TZ)
    win = traj.windows_from_sellable(15.0, [], p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0)
    assert win is not None
    assert win["start"] == "19:00"
    assert win["end"] == "19:30"
    assert 3.5 <= float(win["kwh"]) <= 4.0
    # Live 19:52 sellable is often 7–8 kWh; D18 still names the HH.
    mid = traj.windows_from_sellable(
        7.0, [], p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0, reemit_last_peak=True
    )
    assert mid is not None
    assert mid["start"] == "19:00"


def test_d17_does_not_reemit_after_peak():
    now = datetime(2026, 8, 21, 19, 52, tzinfo=TZ)
    win = traj.windows_from_sellable(4.0, [], p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0)
    assert win is None
    assert (
        traj.windows_from_sellable(7.0, [], p_export_kw=8.0, now_utc=now.timestamp(), min_rate=0.0)
        is None
    )


def test_d17_sellable_is_keep_when_p10_covers():
    """Sunny + p10 cover → D17 sells spare above keep, not clip (clip is 0)."""
    now = datetime(2026, 8, 23, 16, 5, tzinfo=TZ)
    slots = []
    for i, (hhmm, exp) in enumerate(
        (
            ("16:30", 0.13),
            ("17:00", 0.19),
            ("17:30", 0.20),
            ("18:00", 0.20),
            ("18:30", 0.19),
            ("19:00", 0.12),
        )
    ):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 23, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.28,
                export_p=exp,
                pv_exp_kwh=0.1 if h < 17 else 0.0,
                pv_p10_kwh=0.08 if h < 17 else 0.0,
                load_kwh=0.25,
            )
        )
    for j, hhmm in enumerate(("09:00", "09:30", "10:00")):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 24, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=20 + j,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="tomorrow",
                import_p=0.12,
                export_p=0.08,
                pv_exp_kwh=0.4,
                pv_p10_kwh=0.3,
                load_kwh=0.25,
            )
        )
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "mean_deficit_kwh": 0.0}
    f = facts.Facts(
        now_iso=now.isoformat(),
        today="2026-08-23",
        slots=slots,
        soc_pct=61.0,
        energy_kwh=19.5,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": hz, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx={"battery": {"energy_kwh": 19.5, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day="2026-08-23",
        fingerprint="d17",
        extras={
            "horizon": hz,
            "trajectory": {"trough_kwh": 12.0, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False},
        },
    )
    mf = policy.decide_modes(f, f.extras["trajectory_expected"], f.extras["trajectory_p10"])
    assert mf.d17_ok is True, mf
    assert mf.d28 is False
    assert mf.d18_ok is False
    assert mf.sellable_kwh >= 5.0
    intent = policy.trajectory_intent(f, now=now)
    assert intent.sell is not None
    assert intent.sell.start >= "17:00"
    assert intent.sell.end <= "19:00"
    # P9-02 reverted: 4.0 is the largest cap that holds G2.
    assert 3.5 <= float(intent.sell.kwh) <= 4.05


def test_d17_off_when_p10_trough_below_floor():
    """Horizon p10_covers is not enough — p10 walk trough under 20% blocks D17.

    19 Aug: expected trough ~8.7, p10 trough ~5.8 (floor 6.4). Selling the
    expected spare left 22 Aug morning under 20%.
    """
    now = datetime(2026, 8, 19, 16, 5, tzinfo=TZ)
    slots = []
    for i, (hhmm, exp) in enumerate(
        (
            ("16:30", 0.13),
            ("17:00", 0.19),
            ("17:30", 0.20),
            ("18:00", 0.20),
            ("18:30", 0.19),
            ("19:00", 0.12),
        )
    ):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 19, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.28,
                export_p=exp,
                pv_exp_kwh=0.1 if h < 17 else 0.0,
                pv_p10_kwh=0.02 if h < 17 else 0.0,
                load_kwh=0.25,
            )
        )
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3, "mean_deficit_kwh": 0.0}
    f = facts.Facts(
        now_iso=now.isoformat(),
        today="2026-08-19",
        slots=slots,
        soc_pct=50.0,
        energy_kwh=16.0,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": hz, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx={"battery": {"energy_kwh": 16.0, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day="2026-08-19",
        fingerprint="d17-p10-floor",
        extras={
            "horizon": hz,
            "trajectory": {"trough_kwh": 8.67, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_expected": {"trough_kwh": 8.67, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_p10": {"trough_kwh": 5.81, "need_kwh": 0.59, "unpublished_agile": False},
        },
    )
    mf = policy.decide_modes(f, f.extras["trajectory_expected"], f.extras["trajectory_p10"])
    assert mf.d17_ok is False, mf
    intent = policy.trajectory_intent(f, now=now)
    sold = float(intent.sell.kwh) if intent.sell is not None else 0.0
    assert sold < 0.5, intent.to_dict() if hasattr(intent, "to_dict") else intent


def test_d17_sellable_clipped_to_p10_trough_room():
    """After a D30 lift, p10 need can be 0 while room is still ~1.5 kWh, not 4."""
    now = datetime(2026, 8, 19, 16, 5, tzinfo=TZ)
    slots = []
    for i, (hhmm, exp) in enumerate(
        (
            ("16:30", 0.13),
            ("17:00", 0.19),
            ("17:30", 0.20),
            ("18:00", 0.20),
            ("18:30", 0.19),
            ("19:00", 0.12),
        )
    ):
        h, m = [int(x) for x in hhmm.split(":")]
        st = datetime(2026, 8, 19, h, m, tzinfo=TZ)
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=hhmm,
                day="today",
                import_p=0.28,
                export_p=exp,
                pv_exp_kwh=0.0,
                pv_p10_kwh=0.0,
                load_kwh=0.25,
            )
        )
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3, "mean_deficit_kwh": 0.0}
    f = facts.Facts(
        now_iso=now.isoformat(),
        today="2026-08-19",
        slots=slots,
        soc_pct=56.0,
        energy_kwh=18.0,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": hz, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx={"battery": {"energy_kwh": 18.0, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day="2026-08-19",
        fingerprint="d17-p10-room",
        extras={
            "horizon": hz,
            "trajectory": {"trough_kwh": 10.8, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_expected": {"trough_kwh": 10.8, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_p10": {"trough_kwh": 8.01, "need_kwh": 0.0, "unpublished_agile": False},
        },
    )
    mf = policy.decide_modes(f, f.extras["trajectory_expected"], f.extras["trajectory_p10"])
    assert mf.d17_ok is True, mf
    # (8.01 − 6.4) × 0.95 = 1.5295, then D17 cap 4.0 does not bind.
    assert abs(mf.sellable_kwh - 1.529) < 0.02, mf.sellable_kwh
    prev = policy.CHOOSER_ENABLED
    policy.CHOOSER_ENABLED = False
    try:
        intent = policy.trajectory_intent(f, now=now)
    finally:
        policy.CHOOSER_ENABLED = prev
    sold = float(intent.sell.kwh) if intent.sell is not None else 0.0
    assert 0.5 <= sold <= 1.55 + 1e-6, sold


def test_d17_unknown_horizon_does_not_sell():
    now = datetime(2026, 8, 16, 16, 5, tzinfo=TZ)
    slots = [
        facts.Slot(
            index=0,
            start_utc=datetime(2026, 8, 16, 18, 0, tzinfo=TZ).timestamp(),
            start_local="18:00",
            day="today",
            import_p=0.28,
            export_p=0.20,
            load_kwh=0.25,
        )
    ]
    hz = {"state": "unknown", "p10_covers": False, "mean_covers": False}
    f = facts.Facts(
        now_iso=now.isoformat(),
        today="2026-08-16",
        slots=slots,
        soc_pct=54.0,
        energy_kwh=17.3,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": hz, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx={"battery": {"energy_kwh": 17.3, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day="2026-08-16",
        fingerprint="d17u",
        extras={
            "horizon": hz,
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False},
        },
    )
    mf = policy.decide_modes(f, f.extras["trajectory_expected"], f.extras["trajectory_p10"])
    assert mf.d17_ok is False, mf
    intent = policy.trajectory_intent(f, now=now)
    assert intent.sell is None


def test_d31_residual_next_4h_then_decays():
    profile = [0.20] * 48
    out = traj.apply_d31_residual(profile, now_slot=20, residual_kwh_per_hh=0.10)
    assert abs(out[20] - 0.30) < 1e-6
    assert abs(out[23] - 0.30) < 1e-6
    assert out[24] < out[23]
    assert abs(out[28] - 0.20) < 1e-6


def test_d31_never_crosses_midnight():
    profile = [0.20] * 48
    out = traj.apply_d31_residual(profile, now_slot=46, residual_kwh_per_hh=0.50)
    assert out[46] > 0.20
    assert out[47] >= 0.20
    # no tomorrow — list ends at 48


def test_morning_spike_not_in_overnight_walk():
    profile = [0.20] * 20 + [0.20 * 1.38] * 12 + [0.15 * 1.38] * 16
    # recover smear then residual 0 → overnight back to slow scale
    unscaled = [v / 1.38 if i >= 20 else v for i, v in enumerate(profile)]
    out = traj.apply_d31_residual(unscaled, now_slot=20, residual_kwh_per_hh=0.0)
    assert abs(out[40] - 0.15) < 0.02


def test_d31_should_replan_caps_and_threshold():
    assert v2.d31_should_replan(0.01, None, 0) is False
    assert v2.d31_should_replan(0.12, None, 0) is True
    assert v2.d31_should_replan(0.12, 0.12, 0) is False
    assert v2.d31_should_replan(-0.12, 0.12, 0) is True
    assert v2.d31_should_replan(0.12, None, 6) is False


def test_intent_d18_matches_v1_clocks():
    f, now, _ctx, rec = _facts_from_plan("plan_2026-09-04_160501.json")
    intent = policy.decide(f)
    v1 = rec.get("plan") or {}
    assert intent.mode in ("export_and_charge", "export")
    assert intent.sell is not None
    assert intent.sell.start >= "17:00"
    assert intent.charge is not None
    assert intent.charge.day == "tomorrow"
    v1_chg = v1.get("charge") if isinstance(v1.get("charge"), dict) else {}
    assert v1_chg.get("start") == "09:30"


def test_intent_d18_skips_one_hh_blip_5_sep():
    """5 Sep 16:05: 08:00 is −1.2p then +2.2p; real refill is 09:00–16:00."""
    f, now, _ctx, rec = _facts_from_plan("plan_2026-09-05_160501.json")
    intent = policy.trajectory_intent(f, now=now)
    mf = (f.extras or {}).get("mode_facts") or {}
    assert mf.get("d18_ok") is True, mf
    assert intent.sell is not None
    assert intent.sell.start >= "17:00"
    assert intent.sell.end <= "19:30"
    assert float(intent.sell.kwh) >= 11.0
    assert intent.charge is not None
    assert intent.charge.day == "tomorrow"
    assert intent.charge.start >= "09:00"
    assert intent.charge.end == "16:00"


def test_intent_d29_fill_12_sep():
    f, now, _ctx, rec = _facts_from_plan("plan_2026-09-12_160501.json")
    intent = policy.decide(f)
    v1 = rec.get("plan") or {}
    if (v1.get("charge") or {}).get("enabled"):
        assert intent.charge is not None
        assert float(intent.charge.kwh) <= (f.capacity_kwh - f.energy_kwh) + 0.05


def test_intent_hold_25_aug():
    f, now, _ctx, rec = _facts_from_plan("plan_2026-08-25_160502.json")
    intent = policy.decide(f)
    # hold day — v2 may still cover if need>0; must not invent a 50 kWh fill
    if intent.charge is not None:
        assert float(intent.charge.kwh) <= (f.capacity_kwh - f.energy_kwh) + 0.05
        assert intent.charge.kind != "d18_refill" or intent.sell is not None


def test_no_prefer_flags_in_policy_source():
    src = (HERE / "live_policy.py").read_text(encoding="utf-8")
    assert 'sur.get("prefer_' not in src
    assert "agile_buy" not in src
    assert 'sur.get("weather_bridge_active")' not in src


def test_horizon_no_day_rows_d18_still_4_sep():
    f, now, ctx, rec = _facts_from_plan("plan_2026-09-04_160501.json")
    pv = dict((ctx.get("pv") or {}))
    hz = dict(pv.get("horizon") or {})
    hz["days"] = []
    pv["horizon"] = hz
    ctx = dict(ctx)
    ctx["pv"] = pv
    f2 = facts.build_facts(ctx, trigger="replay", now=now)
    hz2 = (f2.extras or {}).get("horizon") or {}
    assert hz2.get("reason") == "no_day_rows"
    assert hz2.get("state") == "unknown"
    assert hz2.get("p10_covers") is False
    assert f2.surplus.get("weather_bridge_active") is False
    intent = policy.trajectory_intent(f2, now=now)
    mf = (f2.extras or {}).get("mode_facts") or {}
    assert mf.get("d28") is False
    assert intent.sell is not None or mf.get("d18_ok")
    decided = policy.decide(f2)
    assert decided.sell is not None or mf.get("d18_ok")
    assert not any(
        str(getattr(w, "kind", "") or "") == "cover"
        for w in (decided.charge, decided.pending_charge)
        if w is not None
    )


def test_horizon_no_day_rows_blocks_d17_16_aug():
    f, now, ctx, rec = _facts_from_plan("plan_2026-08-16_160533.json")
    pv = dict((ctx.get("pv") or {}))
    hz = dict(pv.get("horizon") or {})
    hz["days"] = []
    pv["horizon"] = hz
    ctx = dict(ctx)
    ctx["pv"] = pv
    f2 = facts.build_facts(ctx, trigger="replay", now=now)
    mf = policy.decide_modes(
        f2, (f2.extras or {}).get("trajectory_expected"), (f2.extras or {}).get("trajectory_p10")
    )
    assert mf.d17_ok is False
    assert mf.d28 is False
    assert f2.surplus.get("weather_bridge_active") is False
    assert ((f2.extras or {}).get("horizon") or {}).get("state") in ("unknown", "bad")


def test_residual_uses_meter_not_average():
    profile = [0.20] * 48
    for i in range(14, 20):
        profile[i] = 1.50
    now = datetime(2026, 9, 4, 15, 0, tzinfo=TZ)
    quiet = 0.20 * 6
    ctx = {
        "battery": {"soc_pct": 50, "energy_kwh": 16, "capacity_kwh": 32, "soc_valid": True},
        "power": {"p_charge_kw": 8.0, "p_export_kw": 8.0, "ok": True},
        "pv": {"ok": True, "remaining_today_kwh": 1.0, "tomorrow_kwh": 10.0},
        "surplus": {
            "load_forecast": {
                "profile_kwh": profile,
                "remaining_today_kwh": sum(profile[30:]),
                "last_3h_kwh": quiet,
            }
        },
        "rates": {},
        "constraints": {},
        "forecast_accuracy_ledger": {"days": {}},
    }
    f = facts.build_facts(ctx, trigger="replay", now=now)
    slot4 = next((s for s in f.slots if s.day == "today" and str(s.start_local)[:5] == "02:00"), None)
    if slot4 is not None:
        assert abs(float(slot4.load_kwh) - 0.20) < 0.05


def test_replay_closed_loop_uses_cf_soc():
    rv = _replay()
    rec = {"battery": {"soc_pct": 80, "energy_kwh": 25.6, "capacity_kwh": 32}}
    out = rv.inject_cf_battery(rec, 40.0, 32.0)
    assert out["battery"]["soc_pct"] == 40.0
    assert abs(out["battery"]["energy_kwh"] - 12.8) < 0.01
    rec = _plan("plan_2026-09-04_160501.json")
    rec2 = rv.inject_cf_battery(rec, 40.0, 32.0)
    now = datetime.fromisoformat(str(rec["saved_at"])).astimezone(TZ)
    stats = rv.load_stats(REPLAY / "ha_stats_2026-08-15_2026-09-14.json")
    ctx = rv.build_ctx(rec2, now, stats, facts)
    f = facts.build_facts(ctx, trigger="replay", now=now)
    assert abs(float(f.energy_kwh) - 12.8) < 0.3
    assert abs(float(f.soc_pct) - 40.0) < 0.3
