"""P9 objective helpers — wear, terminal value, G13/G14. No HA."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _traj():
    if "trajectory" in sys.modules and getattr(sys.modules["trajectory"], "terminal_price_gbp", None):
        return sys.modules["trajectory"]
    spec = importlib.util.spec_from_file_location("trajectory", HERE / "live_trajectory.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["trajectory"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_replay_wear_symmetric():
    t = _traj()
    v1_e, v2_e = 1.20, 0.80
    kwh = 10.0
    d0 = v2_e - v1_e
    v1w = t.apply_throughput_wear(v1_e, kwh, 0.0, wear=0.03)
    v2w = t.apply_throughput_wear(v2_e, kwh, 0.0, wear=0.03)
    assert abs((v2w - v1w) - d0) < 1e-12


def test_terminal_marginal_short_day_uses_import():
    t = _traj()
    overnight = [0.31, 0.28, 0.27, 0.40, 0.35]
    p = t.terminal_price_gbp(
        next_load_kwh=15.0,
        next_pv_kwh=5.0,
        next_import_overnight=overnight,
        next_export_peak=[0.25],
        soc_end_pct=50.0,
        mode="marginal",
    )
    expect = sum(sorted(overnight)[:4]) / 4
    assert abs(p - expect) < 1e-9


def test_terminal_clip_is_zero():
    t = _traj()
    p = t.terminal_price_gbp(
        next_load_kwh=15.0,
        next_pv_kwh=5.0,
        next_import_overnight=[0.30],
        soc_end_pct=95.0,
        mode="marginal",
    )
    assert p == 0.0


def test_g13_table_lists_low_pv_days():
    t = _traj()
    days = {
        "2026-08-16": {"pv_meter": 11.1, "v1_cost": 0.0, "v2_cost": 0.0},
        "2026-08-29": {"pv_meter": 2.9, "v1_cost": 0.00, "v2_cost": 0.00},
        "2026-09-08": {"pv_meter": 2.4, "v1_cost": 0.37, "v2_cost": 0.92},
        "2026-09-14": {"pv_meter": 0.2, "v1_cost": 0.0, "v2_cost": 0.0},
    }
    rows = t.g13_low_pv_rows(days)
    listed = {r["day"] for r in rows}
    assert listed == {"2026-08-29", "2026-09-08", "2026-09-14"}
    assert not t.g13_pass(rows)
    ok_days = {
        "2026-08-29": {"pv_meter": 2.9, "v1_cost": 0.10, "v2_cost": 0.00},
        "2026-09-08": {"pv_meter": 2.4, "v1_cost": 0.37, "v2_cost": 0.40},
        "2026-09-14": {"pv_meter": 0.2, "v1_cost": 0.0, "v2_cost": 0.0},
    }
    assert t.g13_pass(t.g13_low_pv_rows(ok_days))


def test_terminal_spill_without_peak_uses_export():
    """Morning-only tomorrow is still a spill — leftover is export×η, not 25p."""
    t = _traj()

    class _F:
        soc_pct = 61.0
        capacity_kwh = 32.0
        slots = [
            {
                "day": "tomorrow",
                "start_local": hhmm,
                "import_p": 0.12,
                "export_p": 0.08,
                "pv_exp_kwh": 0.4,
                "load_kwh": 0.25,
            }
            for hhmm in ("09:00", "09:30", "10:00")
        ]

    p = t.facts_terminal_price(_F())
    assert abs(p - 0.08 * t.DISCHARGE_ETA) < 1e-9
    assert p < 0.10


def test_g14_spread_sign():
    t = _traj()
    pos = t.day_spread_gbp(peak_export=0.20, cheap4_import=0.05, wear=0.03, eta=0.95)
    neg = t.day_spread_gbp(peak_export=0.23, cheap4_import=0.27, wear=0.03, eta=0.95)
    assert pos > 0
    assert neg < 0
    assert t.g14_disagree(spread=pos, buy_to_sell=False, held_with_sellable=True) == "spread_pos_held"
    assert t.g14_disagree(spread=neg, buy_to_sell=True, held_with_sellable=False) == "spread_neg_arb"
    assert t.g14_disagree(spread=neg, buy_to_sell=False, held_with_sellable=False) is None
    assert t.g14_disagree(spread=pos, buy_to_sell=True, held_with_sellable=False) is None


def test_d17_sell_clipped_by_trough_floor_not_constant(monkeypatch):
    spec = importlib.util.spec_from_file_location("policy", HERE / "live_policy.py")
    pol = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("trajectory", _traj())
    # dataclass needs its module in sys.modules; was order-dependent before.
    monkeypatch.setitem(sys.modules, "policy", pol)
    spec.loader.exec_module(pol)
    room = pol.d17_sell_room(10.0, 12.0, 32.0, apply_cap=False)
    # 5.6 kWh above the trough floor × η_d 0.90 (was × 0.95 = 5.32).
    assert abs(room - 5.04) < 1e-6
    assert room > 4.0
    assert pol.d17_sell_room(3.0, 12.0, 32.0, apply_cap=False) == 3.0
    assert pol.d17_sell_room(10.0, None, 32.0, apply_cap=False) == 10.0
    assert pol.d17_sell_room(10.0, 12.0, 32.0, apply_cap=True) == 4.0


def test_soonest_is_trip_order_not_soc():
    t = _traj()
    now_utc = 1_000_000.0
    slots = []
    for i in range(16):
        slots.append(
            {
                "index": i,
                "start_utc": now_utc + i * 1800,
                "start_local": f"{i // 2:02d}:{'00' if i % 2 == 0 else '30'}",
                "day": "today",
                "import_p": 0.08 if i == 8 else 0.25,  # 04:00 cheapest
                "export_p": 0.15,
            }
        )
    # Trip at 07:00 (index 14) is after cheapest 04:00 (index 8).
    assert t.trip_before_cheapest(slots, now_utc=now_utc, trip_index=14) is False
    # Trip at 03:00 (index 6) is before cheapest → soonest.
    assert t.trip_before_cheapest(slots, now_utc=now_utc, trip_index=6) is True
    assert t.trip_before_cheapest(slots, now_utc=now_utc, trip_index=None) is False
