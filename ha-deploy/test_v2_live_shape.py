"""P8-01 live-shape contract: facts must read keys the live ctx actually has."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TZ = ZoneInfo("Europe/London")
FIX = HERE / "fixtures"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    sys.modules[f"ai_solar.{name}"] = mod
    return mod


facts = _load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")
policy = _load("policy", HERE / "live_policy.py")


def _daylight_ctx() -> tuple[dict, datetime]:
    raw = json.loads((FIX / "live_context_2026-09-14T10-10.json").read_text(encoding="utf-8"))
    now = datetime.fromisoformat(str((raw.get("meta") or {}).get("generated_at")))
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    return raw, now.astimezone(TZ)


def _0005_ctx() -> tuple[dict, datetime]:
    rec = json.loads((FIX / "live_context_0005.json").read_text(encoding="utf-8"))
    now = datetime.fromisoformat(str(rec["saved_at"]))
    return facts.plan_record_to_ctx(rec, now=now), now.astimezone(TZ)


def test_validate_ctx_live_daylight_has_pv_energy():
    ctx, _now = _daylight_ctx()
    missing = facts.validate_ctx(ctx)
    assert "pv.energy" not in missing


def test_build_facts_live_daylight_pv_positive():
    ctx, now = _daylight_ctx()
    f = facts.build_facts(ctx, trigger="test", now=now)
    today_pv = sum(s.pv_exp_kwh for s in f.slots if s.day == "today")
    planned = float((ctx.get("pv") or {}).get("solcast_remaining_today_kwh_planned") or 0.0)
    assert today_pv > 0
    assert planned > 0
    assert abs(today_pv - planned) / planned <= 0.05


def test_live_slots_rate_dates_match_label():
    ctx, now = _daylight_ctx()
    f = facts.build_facts(ctx, trigger="test", now=now)
    today = now.date().isoformat()
    tom = (now.date()).isoformat()
    for s in f.slots:
        if s.import_p is None:
            continue
        # day label is calendar vs now.date(); ISO of the slot start must match.
        dt = datetime.fromtimestamp(s.start_utc, TZ)
        if s.day == "today":
            assert dt.date().isoformat() == today
        else:
            assert dt.date().isoformat() != today


def test_live_intent_kwh_sane():
    ctx, now = _daylight_ctx()
    f = facts.build_facts(ctx, trigger="test", now=now)
    intent = policy.trajectory_intent(f, now=now)
    headroom = max(0.0, f.capacity_kwh - f.energy_kwh)
    keep = max(0.0, 0.20 * f.capacity_kwh)
    if intent.charge is not None:
        assert float(intent.charge.kwh or 0) <= headroom + 0.05
    if intent.sell is not None:
        assert float(intent.sell.kwh or 0) <= max(0.0, f.energy_kwh - keep) + 0.05


def test_0005_no_window_dated_tomorrow():
    ctx, now = _0005_ctx()
    f = facts.build_facts(ctx, trigger="midnight_arm", now=now)
    intent = policy.trajectory_intent(f, now=now)
    from datetime import timedelta
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    for win in (intent.charge, intent.sell, intent.pending_charge):
        if win is None:
            continue
        assert str(win.date or "")[:10] != tomorrow
        assert str(getattr(win, "day", "") or "") != "tomorrow"


def test_pv_missing_fails_closed():
    ctx, now = _daylight_ctx()
    ctx = dict(ctx)
    ctx["pv"] = {}
    f = facts.build_facts(ctx, trigger="test", now=now)
    assert f.data_quality.get("pv") == "missing"
    intent = policy.decide(f)
    assert intent.mode == "hold"
    assert "pv_missing" in intent.reasons
