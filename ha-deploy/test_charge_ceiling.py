"""Policy and rails share one SOC ceiling (limits.py); sizing never overshoots it."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    sys.modules[f"ai_solar.{name}"] = mod
    return mod


limits = _load("limits", HERE / "live_limits.py")
_load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")
_load("packager", HERE / "live_packager.py")
_load("validator", HERE / "live_validator.py")
policy = _load("policy", HERE / "live_policy.py")
rails = _load("rails", HERE / "live_rails.py")


def _facts(energy: float, cap: float = 32.0):
    return SimpleNamespace(
        capacity_kwh=cap,
        energy_kwh=energy,
        soc_pct=100.0 * energy / cap,
        today="2026-10-20",
        now_iso="2026-10-20T05:00:00+01:00",
        p_charge_kw=7.95,
        p_export_kw=7.95,
        gates={},
        ctx={},
    )


def test_policy_and_rails_read_one_ceiling():
    assert policy.CHARGE_CEILING == rails.CHARGE_CEILING == limits.CHARGE_CEILING_PCT == 90
    assert policy.FILL_CEILING == rails.FILL_CEILING == limits.FILL_CEILING_PCT == 93
    for kind in ("opportunity", "cover", "hole", "bms_slice", "price_ladder"):
        assert limits.charge_ceiling_pct(kind) == 90
    for kind in ("fill_bridge", "d18_refill"):
        assert limits.charge_ceiling_pct(kind) == 93


def test_opportunity_sized_to_90_not_93():
    # 20 Oct 05:00: 67% + 7.43 kWh came out at 90.2% and rails refused (F-01).
    f = _facts(21.44)
    win = {"start": "20:00", "end": "23:00", "day": "today", "kwh": 7.43, "avg_import": 0.348}
    w = policy._charge_window_from_walk(win, f, kind="opportunity")
    assert w.soc_end <= 90.0
    assert w.kwh <= 32.0 * 0.90 - 21.44 + 1e-9
    assert 100.0 * (21.44 + w.kwh) / 32.0 <= 90.0 + 1e-9
    intent = policy.Intent(mode="charge", charge=w, keep_soc=20.0)
    r = rails.apply(intent, f)
    assert r.ok and not r.refuse_actuate, r.notes


def test_exact_90_does_not_round_over():
    for energy in (21.44, 22.0123, 25.55555, 28.79999):
        room = limits.room_to_ceiling_kwh(energy, 32.0, "opportunity")
        assert limits.soc_end_pct(energy, room, 32.0, "opportunity") <= 90.0
        assert 100.0 * (energy + round(room, 3)) / 32.0 <= 90.0 + 1e-9


def test_fill_bridge_still_reaches_93():
    f = _facts(21.44)
    win = {"start": "12:00", "end": "14:00", "day": "today", "kwh": 9.0, "avg_import": -0.01}
    w = policy._charge_window_from_walk(win, f, kind="fill_bridge")
    assert 90.0 < w.soc_end <= 93.0
    r = rails.apply(policy.Intent(mode="charge", charge=w, keep_soc=20.0), f)
    assert r.ok, r.notes


def test_backstop_clamps_stray_target():
    w = policy.Window(start="20:00", end="23:00", date="2026-10-20", kwh=7.4, soc_end=91.0,
                      kind="opportunity", day="today")
    intent = policy.Intent(mode="charge", charge=w, keep_soc=20.0)
    policy._respect_charge_ceiling(intent)
    assert intent.charge.soc_end == 90.0
