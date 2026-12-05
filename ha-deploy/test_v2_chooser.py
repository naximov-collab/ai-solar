"""P9-04 cost chooser — constraints filter, objective scores, hold-bias ties."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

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
chooser = _load("chooser", HERE / "live_chooser.py")


def _slot(i: int, start: datetime, *, imp: float | None, exp: float | None, load: float, pv: float, day: str):
    return facts_m.Slot(
        index=i,
        start_utc=start.timestamp(),
        start_local=start.strftime("%H:%M"),
        day=day,
        import_p=imp,
        export_p=exp,
        pv_exp_kwh=pv,
        pv_p10_kwh=pv * 0.8,
        load_kwh=load,
    )


def _facts(*, now: datetime, energy: float, slots: list, hz: dict | None = None, extras: dict | None = None):
    hz = hz or {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3, "mean_deficit_kwh": 0.0}
    ex = {
        "horizon": hz,
        "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": energy, "trip_index": None},
        "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False},
        "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False},
    }
    if extras:
        ex.update(extras)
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
        data_quality={"horizon": hz, "pv": "ok"},
        live_windows={},
        surplus={},
        ctx={"battery": {"energy_kwh": energy, "capacity_kwh": 32.0}},
        trigger="test",
        cache_day=now.date().isoformat(),
        fingerprint="chooser",
        extras=ex,
    )


class _Modes:
    def __init__(self, **kw):
        self.keep_kwh = kw.get("keep_kwh", 6.4)
        self.keep_soc = kw.get("keep_soc", 20.0)
        self.sellable_kwh = kw.get("sellable_kwh", 0.0)
        self.d28 = kw.get("d28", False)
        self.d18_ok = kw.get("d18_ok", False)
        self.d19_hold = kw.get("d19_hold", False)
        self.d25_clip = kw.get("d25_clip", False)
        self.d17_ok = kw.get("d17_ok", False)
        self.d23_ok = kw.get("d23_ok", True)
        self.d26_extra = 0.0
        self.next_recharge = None
        self.need_kwh = kw.get("need_kwh", 0.0)
        self.fill_today = kw.get("fill_today", False)
        self.unpublished = kw.get("unpublished", False)
        self.reasons = list(kw.get("reasons") or [])

    def to_dict(self):
        return dict(self.__dict__)


def test_tie_prefers_fewest_kwh():
    a = {"score": {"cost": 1.00, "moved": 8.0}, "ladder": False, "tag": "8"}
    b = {"score": {"cost": 1.004, "moved": 0.0}, "ladder": False, "tag": "0"}
    c = {"score": {"cost": 1.00, "moved": 0.0}, "ladder": True, "tag": "ladder"}
    best = chooser.pick_best([a, b, c])
    assert best["tag"] == "ladder"


def test_candidates_respect_bms_floor():
    now = datetime(2026, 8, 21, 16, 10, tzinfo=TZ)
    slots = []
    t0 = datetime(2026, 8, 21, 16, 0, tzinfo=TZ)
    for i in range(16):
        st = t0.replace(hour=16) + __import__("datetime").timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        exp = 0.22 if 17 * 60 <= st.hour * 60 + st.minute < 19 * 60 + 30 else 0.10
        slots.append(_slot(i, st, imp=0.28, exp=exp, load=0.8, pv=0.0, day=day))
    f = _facts(now=now, energy=8.0, slots=slots)
    f.extras["trajectory"] = {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 8.0, "trip_index": 2}
    modes = _Modes(d17_ok=True, sellable_kwh=10.0, need_kwh=0.0)
    ladder = policy.hold_intent("ladder", facts=f)
    policy.CHOOSER_ENABLED = False
    picked = chooser.choose(f, modes, now, ladder)
    # 10 kWh from 8 kWh walks under 20% — filtered, not scored as the pick.
    if picked.sell is not None:
        scored = chooser.score_intent(f, picked, now)
        assert chooser.bms_ok(f, scored)
        assert float(picked.sell.kwh) <= 2.0 + 1e-6
    else:
        assert picked.mode == "hold"


def test_hold_wins_when_spread_negative():
    now = datetime(2026, 8, 21, 16, 10, tzinfo=TZ)
    slots = []
    for i in range(36):
        st = now.replace(minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        m = st.hour * 60 + st.minute
        exp = 0.15 if 16 * 60 <= m < 20 * 60 else 0.08
        imp = 0.27 if day == "tomorrow" and m < 7 * 60 else 0.30
        pv = 0.05 if day == "tomorrow" and 8 * 60 <= m < 16 * 60 else 0.0
        load = 0.35
        slots.append(_slot(i, st, imp=imp, exp=exp, load=load, pv=pv, day=day))
    f = _facts(now=now, energy=16.0, slots=slots)
    modes = _Modes(d17_ok=True, sellable_kwh=8.0, need_kwh=0.0, reasons=["D17 true-surplus export"])
    ladder = policy.hold_intent("ladder", facts=f)
    picked = chooser.choose(f, modes, now, ladder)
    assert picked.mode == "hold" or (picked.sell is None or float(picked.sell.kwh or 0) < 0.5)


def test_d17_sells_when_terminal_is_spill():
    now = datetime(2026, 8, 21, 16, 10, tzinfo=TZ)
    slots = []
    for i in range(36):
        st = now.replace(minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        m = st.hour * 60 + st.minute
        exp = 0.30 if 16 * 60 <= m < 20 * 60 else 0.12
        imp = 0.08 if day == "tomorrow" and m < 8 * 60 else 0.20
        pv = 0.80 if day == "tomorrow" and 8 * 60 <= m < 16 * 60 else 0.0
        load = 0.15
        slots.append(_slot(i, st, imp=imp, exp=exp, load=load, pv=pv, day=day))
    f = _facts(now=now, energy=24.0, slots=slots)
    f.extras["trajectory"] = {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 20.0, "trip_index": None}
    modes = _Modes(d17_ok=True, sellable_kwh=8.0, need_kwh=0.0, reasons=["D17 true-surplus export"])
    ladder = policy.hold_intent("ladder", facts=f)
    picked = chooser.choose(f, modes, now, ladder)
    assert picked.sell is not None, picked.to_dict()
    assert float(picked.sell.kwh) >= 2.0


def test_sell_survives_morning_uses_p10_not_expected():
    """Expected PV keeps 20% after a 4 kWh sell; p10 does not → unsafe."""
    now = datetime(2026, 8, 19, 18, 0, tzinfo=TZ)
    slots = []
    for i in range(28):
        st = now.replace(minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        m = st.hour * 60 + st.minute
        exp = 0.22 if day == "today" and 18 * 60 <= m < 20 * 60 else 0.08
        # Dawn trough after a 4 kWh sell stays ≥20% on expected (morning
        # PV lifts). p10 < load so the walk keeps falling under 20%.
        if day == "tomorrow" and 6 * 60 <= m < 8 * 60:
            pv, p10 = 1.00, 0.05
        else:
            pv, p10 = 0.0, 0.0
        sl = _slot(i, st, imp=0.28, exp=exp, load=0.30, pv=pv, day=day)
        sl.pv_p10_kwh = p10
        slots.append(sl)
    f = _facts(
        now=now,
        energy=18.0,
        slots=slots,
        extras={
            "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 10.0, "trip_index": None},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 10.0},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 7.2},
        },
    )
    sell = policy.Window(
        start="18:00",
        end="19:00",
        date="2026-08-19",
        kwh=4.0,
        kind="export",
        day="today",
        keep_soc=20.0,
    )
    intent = policy.Intent(
        mode="export",
        sell=sell,
        charge=None,
        keep_soc=20.0,
        reasons=["D17"],
        ok=True,
        meta={},
    )
    zeros = [0.0] * len(slots)
    sell_vec = chooser.distribute(sell, slots, traj, now.timestamp())
    end_exp, trough_exp = chooser.free_walk(
        f, zeros, sell_vec, now.timestamp(), traj, use_p10=False
    )
    end_p10, trough_p10 = chooser.free_walk(
        f, zeros, sell_vec, now.timestamp(), traj, use_p10=True
    )
    assert trough_exp + 1e-9 >= 6.4, trough_exp
    assert trough_p10 + 1e-9 < 6.4, trough_p10
    assert chooser.sell_survives_morning(f, intent, now) is False


def test_chooser_d17_ks_follow_p10_room_not_keep():
    now = datetime(2026, 8, 19, 18, 27, tzinfo=TZ)
    slots = [_slot(0, now.replace(minute=30), imp=0.28, exp=0.20, load=0.25, pv=0.0, day="today")]
    f = _facts(
        now=now,
        energy=18.0,
        slots=slots,
        extras={
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 8.01},
        },
    )
    modes = _Modes(d17_ok=True, sellable_kwh=8.0, need_kwh=0.0)
    ks = chooser._sell_ks(f, modes)
    assert max(ks) <= 1.55 + 1e-6, ks
    assert max(ks) >= 1.0


def _aug31_midnight_facts(*, energy: float = 5.55):
    """31 Aug 00:05 shape: SOC ~17 %, later-today ≤0 cluster, weather need ~4.9 kWh."""
    now = datetime(2026, 8, 31, 0, 5, tzinfo=TZ)
    slots = []
    for i in range(36):
        st = now.replace(hour=0, minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        m = st.hour * 60 + st.minute
        imp = -0.01 if 12 * 60 + 30 <= m < 16 * 60 else (0.24 if 3 * 60 <= m < 5 * 60 else 0.28)
        pv = 0.35 if 8 * 60 <= m < 16 * 60 else 0.0
        slots.append(_slot(i, st, imp=imp, exp=0.12, load=0.20, pv=pv, day="today"))
    f = _facts(
        now=now,
        energy=energy,
        slots=slots,
        hz={"state": "ok", "p10_covers": False, "mean_covers": False, "days": 2, "mean_deficit_kwh": 4.0},
        extras={
            "trajectory": {
                "need_kwh": 4.851,
                "unpublished_agile": False,
                "trough_kwh": 5.68,
                "trip_index": None,
            },
            "trajectory_expected": {"need_kwh": 4.851, "unpublished_agile": False},
            "trajectory_p10": {"need_kwh": 4.851, "unpublished_agile": False},
        },
    )
    return f, now


def test_until_fill_lifts_before_floor_not_weather_hole():
    """SOC ≥20% but walk-to-fill dips under → ≤2 kWh soonest, not need_kwh."""
    now = datetime(2026, 9, 6, 0, 5, tzinfo=TZ)
    slots = []
    for i in range(32):
        st = now.replace(hour=0, minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        m = st.hour * 60 + st.minute
        imp = -0.03 if 9 * 60 <= m < 16 * 60 else 0.23
        pv = 0.0
        slots.append(_slot(i, st, imp=imp, exp=0.02, load=0.35, pv=pv, day="today"))
    f = _facts(now=now, energy=7.2, slots=slots)
    f.extras["trajectory"] = {
        "need_kwh": 4.8,
        "unpublished_agile": False,
        "trough_kwh": 5.0,
        "trip_index": None,
    }
    policy.CHOOSER_ENABLED = False
    intent = policy.trajectory_intent(f, now=now)
    assert intent.charge is not None, intent.to_dict()
    live = float(intent.charge.kwh or 0.0)
    pending = intent.pending_charge
    if pending is not None:
        assert str(pending.kind or "") == "fill_bridge"
        assert str(intent.charge.kind or "") == "bms_slice"
        assert live <= 0.5 + 1e-6
        assert str(intent.charge.start or "")[:5] < "09:00"
    else:
        assert str(intent.charge.kind or "") == "fill_bridge"


def test_chooser_drops_unsafe_stacked_sell():
    """Unsafe ladder sell must not win when every candidate fails morning-survive."""
    now = datetime(2026, 8, 21, 19, 4, tzinfo=TZ)
    slots = []
    for i in range(24):
        st = now.replace(hour=19, minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        m = st.hour * 60 + st.minute
        exp = 0.20 if day == "today" and m < 20 * 60 else 0.12
        imp = 0.24 if day == "tomorrow" and m < 8 * 60 else 0.20
        slots.append(_slot(i, st, imp=imp, exp=exp, load=0.45, pv=0.0, day=day))
    f = _facts(now=now, energy=8.2, slots=slots)
    f.extras["trajectory"] = {
        "need_kwh": 0.0,
        "unpublished_agile": False,
        "trough_kwh": 5.0,
        "trip_index": None,
    }
    modes = _Modes(d17_ok=True, sellable_kwh=4.0, need_kwh=0.0, reasons=["D17"])
    ladder = policy.hold_intent("ladder", facts=f)

    class _S:
        start, end, kwh, keep_soc, day = "19:00", "19:30", 3.8, 20.0, "today"
        date = "2026-08-21"

    ladder.sell = _S()
    ladder.mode = "export"
    picked = chooser.choose(f, modes, now, ladder)
    sold = float(picked.sell.kwh or 0.0) if picked.sell is not None else 0.0
    assert sold < 0.5, picked.to_dict()


def test_until_fill_keeps_above_floor_slice_when_morning_fill_pending():
    """6 Sep 02:35 @22%: 20%+morning-fill block failed G2 (7 vs 3). 25% guard only."""
    now = datetime(2026, 9, 6, 2, 35, tzinfo=TZ)
    slots = []
    for i in range(32):
        st = now.replace(hour=0, minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        m = st.hour * 60 + st.minute
        imp = -0.03 if 9 * 60 <= m < 16 * 60 else (0.01 if 8 * 60 + 30 <= m < 9 * 60 else 0.20)
        slots.append(_slot(i, st, imp=imp, exp=0.02, load=0.35, pv=0.0, day="today"))
    f = _facts(now=now, energy=7.1, slots=slots)
    f.extras["trajectory"] = {
        "need_kwh": 4.8,
        "unpublished_agile": False,
        "trough_kwh": 5.0,
        "trip_index": None,
    }
    policy.CHOOSER_ENABLED = False
    intent = policy.trajectory_intent(f, now=now)
    assert intent.charge is not None, intent.to_dict()
    live = float(intent.charge.kwh or 0.0)
    pending = intent.pending_charge
    if pending is not None:
        assert str(pending.kind or "") == "fill_bridge"
        assert str(intent.charge.kind or "") == "bms_slice"
        assert live <= 0.5 + 1e-6
    else:
        assert str(intent.charge.kind or "") == "fill_bridge"


def test_until_fill_does_not_stack_after_overshoot():
    """31 Aug 02:35 @26%: first HH already cleared 20%; do not buy another."""
    f, now = _aug31_midnight_facts(energy=8.32)
    now = datetime(2026, 8, 31, 2, 35, tzinfo=TZ)
    f.now_iso = now.isoformat()
    policy.CHOOSER_ENABLED = False
    intent = policy.trajectory_intent(f, now=now)
    assert intent.charge is not None, intent.to_dict()
    live = float(intent.charge.kwh or 0.0)
    if intent.pending_charge is not None:
        assert str(intent.charge.kind or "") != "bms_slice"
    else:
        assert str(intent.charge.kind or "") == "fill_bridge"
        assert live >= 8.0


def test_later_today_fill_does_not_soonest_buy_weather_need():
    """D30 may lift to 20 %; the 4.9 kWh weather hole waits for the ≤0 fill."""
    f, now = _aug31_midnight_facts()
    policy.CHOOSER_ENABLED = False
    intent = policy.trajectory_intent(f, now=now)
    assert intent.charge is not None, intent.to_dict()
    live_kwh = float(intent.charge.kwh or 0.0)
    pending = intent.pending_charge
    fill = pending if pending is not None else intent.charge
    assert str(fill.kind or "") == "fill_bridge", intent.to_dict()
    start = str(fill.start or "")[:5]
    assert start >= "12:00", intent.to_dict()
    if pending is not None:
        assert live_kwh <= 1.5 + 1e-6, intent.to_dict()
        assert str(intent.charge.kind or "") == "bms_slice"
    else:
        assert live_kwh >= 8.0, intent.to_dict()


def test_chooser_keeps_pending_today_fill():
    f, now = _aug31_midnight_facts()
    policy.CHOOSER_ENABLED = False
    ladder = policy.trajectory_intent(f, now=now)
    policy.CHOOSER_ENABLED = True
    modes = policy.decide_modes(
        f, (f.extras or {}).get("trajectory_expected"), (f.extras or {}).get("trajectory_p10")
    )
    picked = chooser.choose(f, modes, now, ladder)
    fill = picked.pending_charge or picked.charge
    assert fill is not None
    assert str(fill.kind or "") == "fill_bridge"
    assert str(fill.start or "")[:5] >= "12:00"
    live = float(picked.charge.kwh or 0.0) if picked.charge is not None else 0.0
    if picked.pending_charge is not None:
        assert live <= 1.5 + 1e-6


def test_fill_today_does_not_buy_overnight():
    """D29 ≤0 fill must not become an 8 kWh overnight cover (Sep 6)."""
    now = datetime(2026, 9, 6, 0, 5, tzinfo=TZ)
    slots = []
    for i in range(32):
        st = now.replace(hour=0, minute=0, second=0, microsecond=0) + __import__("datetime").timedelta(minutes=30 * i)
        m = st.hour * 60 + st.minute
        imp = -0.03 if 9 * 60 <= m < 16 * 60 else 0.23
        pv = 0.4 if 8 * 60 <= m < 16 * 60 else 0.0
        slots.append(_slot(i, st, imp=imp, exp=0.02, load=0.3, pv=pv, day="today"))
    f = _facts(now=now, energy=8.0, slots=slots)
    f.extras["trajectory"] = {"need_kwh": 1.8, "unpublished_agile": False, "trough_kwh": 15.0, "trip_index": None}
    modes = _Modes(fill_today=True, need_kwh=1.8, d17_ok=False, sellable_kwh=0.0)
    policy.CHOOSER_ENABLED = False
    ladder = policy.hold_intent("ladder-fill", facts=f)

    class _W:
        start, end, kwh, kind, day = "09:00", "16:00", 24.0, "fill_bridge", "today"
        date = "2026-09-06"

    ladder.charge = _W()
    ladder.mode = "charge"
    picked = chooser.choose(f, modes, now, ladder)
    if picked.charge is not None:
        start = str(picked.charge.start or "")[:5]
        assert start >= "08:00", picked.to_dict() if hasattr(picked, "to_dict") else picked
        assert str(getattr(picked.charge, "kind", "") or "") in ("fill_bridge", "cover", "")


def test_unpublished_blocks_tomorrow_candidates():
    now = datetime(2026, 9, 10, 22, 0, tzinfo=TZ)
    slots = []
    for i in range(20):
        st = now + __import__("datetime").timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        imp = None if day == "tomorrow" else 0.24
        slots.append(_slot(i, st, imp=imp, exp=0.10, load=0.40, pv=0.0, day=day))
    f = _facts(
        now=now,
        energy=8.0,
        slots=slots,
        hz={"state": "ok", "p10_covers": False, "mean_covers": False, "days": 2},
        extras={
            "trajectory": {"need_kwh": 4.0, "unpublished_agile": True, "trough_kwh": 4.0, "trip_index": 4},
            "trajectory_expected": {"need_kwh": 4.0, "unpublished_agile": True},
            "trajectory_p10": {"need_kwh": 4.0, "unpublished_agile": True},
        },
    )
    modes = _Modes(need_kwh=4.0, unpublished=True, d17_ok=False, sellable_kwh=0.0)
    ladder = policy.hold_intent("ladder", facts=f)
    picked = chooser.choose(f, modes, now, ladder)
    if picked.charge is not None:
        assert str(picked.charge.day or "today") != "tomorrow"


def test_chooser_reproduces_ladder_on_sep04_d18():
    from test_v2_intent import _ctx, _now

    ctx = _ctx()
    ctx["surplus"]["prefer_negative_arbitrage"] = True
    ctx["surplus"]["arbitrage_mode"] = True
    ctx["surplus"]["sellable_arbitrage_kwh"] = 8.0
    f = facts_m.build_facts(ctx, trigger="primary_daily", now=_now())
    policy.CHOOSER_ENABLED = False
    ladder = policy.trajectory_intent(f, now=_now())
    assert ladder.sell is not None and ladder.charge is not None
    modes = policy.decide_modes(
        f,
        (f.extras or {}).get("trajectory_expected"),
        (f.extras or {}).get("trajectory_p10"),
    )
    picked = chooser.choose(f, modes, _now(), ladder)
    assert picked.sell is not None, picked.to_dict()
    assert picked.charge is not None
    assert picked.sell.start == ladder.sell.start
    assert picked.charge.kind == "d18_refill" or picked.charge.date == ladder.charge.date
