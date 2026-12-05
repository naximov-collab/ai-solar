"""Forecast-short correction: next-slot only when load/PV error is material."""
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


traj = _load("trajectory", HERE / "live_trajectory.py")
facts_m = _load("facts", HERE / "live_facts.py")
_load("rails", HERE / "live_rails.py")
policy = _load("policy", HERE / "live_policy.py")


def _slot(i: int, start: datetime, *, imp: float, load: float, pv: float, day: str):
    return facts_m.Slot(
        index=i,
        start_utc=start.timestamp(),
        start_local=start.strftime("%H:%M"),
        day=day,
        import_p=imp,
        export_p=0.02,
        pv_exp_kwh=pv,
        pv_p10_kwh=pv * 0.8,
        load_kwh=load,
    )


def _facts(*, now: datetime, energy: float, slots: list, surplus=None, ctx=None):
    return facts_m.Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=100.0 * energy / 32.0,
        energy_kwh=energy,
        capacity_kwh=32.0,
        p_charge_kw=8.0,
        p_export_kw=8.0,
        soc_valid=True,
        floor_pct=20.0,
        gates={},
        data_quality={"horizon": {"state": "ok"}, "pv": "ok"},
        live_windows={},
        surplus=surplus or {},
        ctx=ctx or {"battery": {"energy_kwh": energy, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="forecast-short",
        extras={
            "horizon": {"state": "ok", "p10_covers": False, "mean_covers": False, "days": 2},
            "trajectory": {
                "need_kwh": 4.8,
                "unpublished_agile": False,
                "trough_kwh": 5.0,
                "trip_index": None,
            },
            "trajectory_expected": {"need_kwh": 4.8, "unpublished_agile": False},
            "trajectory_p10": {"need_kwh": 4.8, "unpublished_agile": False},
        },
    )


def _ns(**kw):
    return SimpleNamespace(**kw)


def test_shortfall_last_3h_vs_profile():
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    profile = [0.15] * 48
    f = _ns(
        ctx={},
        surplus={"load_forecast": {"last_3h_kwh": 1.6, "profile_kwh": profile}},
        now_iso=now.isoformat(),
    )
    # slot 5 → profile[0:5] = 0.75; err = 0.85
    assert policy.forecast_shortfall_kwh(f) == 0.85
    assert policy.forecast_was_short(f)


def test_shortfall_missing_actuals_is_zero():
    f = _ns(ctx={"pv": {}}, surplus={"load_forecast": {}}, now_iso="2026-09-06T02:35:00+01:00")
    assert policy.forecast_shortfall_kwh(f) == 0.0
    assert not policy.forecast_was_short(f)


def test_shortfall_pv_from_site_bias_meta():
    f = _ns(
        ctx={
            "pv": {
                "pv_etoday_kwh": 13.7,
                "site_bias_meta": {"expected_so_far_kwh": 18.378, "actual_so_far_kwh": 13.7},
            }
        },
        surplus={"load_forecast": {}},
        now_iso="2026-09-12T16:05:00+01:00",
    )
    assert policy.forecast_shortfall_kwh(f) == 4.678
    assert policy.forecast_was_short(f)


def test_shortfall_night_pv_is_zero():
    f = _ns(
        ctx={"pv": {"pv_etoday_kwh": 0.0, "expected_so_far_kwh": 0.0}},
        surplus={"load_forecast": {}},
        now_iso="2026-09-06T02:35:00+01:00",
    )
    assert policy.forecast_shortfall_kwh(f) == 0.0


def test_shortfall_trough_alone_is_not_short():
    """Predicted dip without observed error must not look short."""
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    f = _facts(now=now, energy=7.1, slots=[])
    assert policy.forecast_shortfall_kwh(f) == 0.0
    assert not policy.forecast_was_short(f)


def test_book_next_slot_all_clauses():
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    profile = [0.15] * 48
    facts = _ns(
        ctx={},
        surplus={"load_forecast": {"last_3h_kwh": 1.6, "profile_kwh": profile}},
        now_iso=now.isoformat(),
    )
    fill = _ns(start="09:00", day="today")
    assert policy.book_next_slot_correction(
        facts, now, fill, energy=7.1, cap=32.0, trough_until_fill=5.5
    )


def test_book_next_slot_not_when_accurate():
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    facts = _ns(ctx={}, surplus={"load_forecast": {}}, now_iso=now.isoformat())
    fill = _ns(start="09:00", day="today")
    assert not policy.book_next_slot_correction(
        facts, now, fill, energy=7.1, cap=32.0, trough_until_fill=5.5
    )


def test_book_next_slot_not_when_cheap_is_soon():
    now = datetime(2026, 9, 6, 7, 15, tzinfo=TZ)
    profile = [0.15] * 48
    facts = _ns(
        ctx={},
        surplus={"load_forecast": {"last_3h_kwh": 2.0, "profile_kwh": profile}},
        now_iso=now.isoformat(),
    )
    fill = _ns(start="08:30", day="today")
    assert not policy.book_next_slot_correction(
        facts, now, fill, energy=7.1, cap=32.0, trough_until_fill=5.5
    )


def test_book_next_slot_not_at_or_above_25():
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    profile = [0.15] * 48
    facts = _ns(
        ctx={},
        surplus={"load_forecast": {"last_3h_kwh": 1.6, "profile_kwh": profile}},
        now_iso=now.isoformat(),
    )
    fill = _ns(start="09:00", day="today")
    assert not policy.book_next_slot_correction(
        facts, now, fill, energy=8.0, cap=32.0, trough_until_fill=5.5
    )


def test_book_next_slot_not_under_floor():
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    profile = [0.15] * 48
    facts = _ns(
        ctx={},
        surplus={"load_forecast": {"last_3h_kwh": 1.6, "profile_kwh": profile}},
        now_iso=now.isoformat(),
    )
    fill = _ns(start="09:00", day="today")
    assert not policy.book_next_slot_correction(
        facts, now, fill, energy=6.0, cap=32.0, trough_until_fill=5.0
    )


def _priced_until_fill(*, short: bool):
    """~24% SOC, expensive next HH, cheaper residual before a later dip, 09:00 fill."""
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    energy = 7.7
    slots = []
    for i in range(32):
        st = datetime(2026, 9, 6, 0, 0, tzinfo=TZ) + timedelta(minutes=30 * i)
        m = st.hour * 60 + st.minute
        if 9 * 60 <= m < 16 * 60:
            imp = -0.03
        elif 4 * 60 + 30 <= m < 5 * 60:
            imp = 0.08
        else:
            imp = 0.28
        load = 0.18 if m < 6 * 60 else 0.55
        slots.append(_slot(i, st, imp=imp, load=load, pv=0.0, day="today"))
    surplus = {}
    ctx = {"battery": {"energy_kwh": energy, "capacity_kwh": 32.0}}
    if short:
        surplus = {
            "load_forecast": {
                "last_3h_kwh": 1.8,
                "profile_kwh": [0.15] * 48,
            }
        }
    f = _facts(now=now, energy=energy, slots=slots, surplus=surplus, ctx=ctx)
    f.now_iso = now.isoformat()
    return f, now


def test_until_fill_keeps_cheapest_residual_when_forecast_ok():
    f, now = _priced_until_fill(short=False)
    policy.CHOOSER_ENABLED = False
    intent = policy.trajectory_intent(f, now=now)
    assert intent.charge is not None, intent.to_dict()
    if intent.pending_charge is None:
        assert str(intent.charge.kind or "") == "fill_bridge"
        return
    assert str(intent.charge.kind or "") == "bms_slice"
    assert float(intent.charge.kwh or 0.0) <= 0.5 + 1e-6
    start = str(intent.charge.start or "")[:5]
    assert start >= "04:30", intent.to_dict()
    assert not (intent.meta or {}).get("book_next_slot")


def test_until_fill_books_next_slot_only_when_forecast_short():
    f, now = _priced_until_fill(short=True)
    policy.CHOOSER_ENABLED = False
    intent = policy.trajectory_intent(f, now=now)
    assert intent.charge is not None, intent.to_dict()
    assert intent.pending_charge is not None
    assert str(intent.charge.kind or "") == "bms_slice"
    start = str(intent.charge.start or "")[:5]
    assert start < "04:30", intent.to_dict()
    assert (intent.meta or {}).get("book_next_slot") is True
