"""D17 sell/cover: p10 walk trough, not expected-path surplus.

19 Aug sold expected-path spare after rem-cal came off; 22 Aug morning
went under 20%. Horizon p10_covers is not the same as a p10 walk cover.
"""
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
_load("rails", HERE / "live_rails.py")
policy = _load("policy", HERE / "live_policy.py")
chooser = _load("chooser", HERE / "live_chooser.py")


def _peak_slots(day: str):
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
        y, mo, d = (int(x) for x in day.split("-"))
        st = datetime(y, mo, d, h, m, tzinfo=TZ)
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
    return slots


def _facts(now, energy, slots, extras, fingerprint):
    hz = extras.get("horizon") or {
        "state": "ok",
        "p10_covers": True,
        "mean_covers": True,
        "days": 3,
        "mean_deficit_kwh": 0.0,
    }
    return facts.Facts(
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
        fingerprint=fingerprint,
        extras=extras,
    )


def test_d17_off_when_p10_trough_below_floor():
    now = datetime(2026, 8, 19, 16, 5, tzinfo=TZ)
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3, "mean_deficit_kwh": 0.0}
    f = _facts(
        now,
        16.0,
        _peak_slots("2026-08-19"),
        {
            "horizon": hz,
            "trajectory": {"trough_kwh": 8.67, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_expected": {"trough_kwh": 8.67, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_p10": {"trough_kwh": 5.81, "need_kwh": 0.59, "unpublished_agile": False},
        },
        "d17-p10-floor",
    )
    mf = policy.decide_modes(f, f.extras["trajectory_expected"], f.extras["trajectory_p10"])
    assert mf.d17_ok is False, mf
    intent = policy.trajectory_intent(f, now=now)
    sold = float(intent.sell.kwh) if intent.sell is not None else 0.0
    assert sold < 0.5


def test_d17_sellable_clipped_to_p10_trough_room():
    now = datetime(2026, 8, 19, 16, 5, tzinfo=TZ)
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3, "mean_deficit_kwh": 0.0}
    f = _facts(
        now,
        18.0,
        _peak_slots("2026-08-19"),
        {
            "horizon": hz,
            "trajectory": {"trough_kwh": 10.8, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_expected": {"trough_kwh": 10.8, "need_kwh": 0.0, "unpublished_agile": False},
            "trajectory_p10": {"trough_kwh": 8.01, "need_kwh": 0.0, "unpublished_agile": False},
        },
        "d17-p10-room",
    )
    mf = policy.decide_modes(f, f.extras["trajectory_expected"], f.extras["trajectory_p10"])
    assert mf.d17_ok is True, mf
    assert abs(mf.sellable_kwh - 1.529) < 0.02, mf.sellable_kwh
    prev = policy.CHOOSER_ENABLED
    policy.CHOOSER_ENABLED = False
    try:
        intent = policy.trajectory_intent(f, now=now)
    finally:
        policy.CHOOSER_ENABLED = prev
    sold = float(intent.sell.kwh) if intent.sell is not None else 0.0
    assert 0.5 <= sold <= 1.55 + 1e-6, sold


def test_sell_survives_morning_uses_p10_not_expected():
    now = datetime(2026, 8, 19, 18, 0, tzinfo=TZ)
    slots = []
    for i in range(28):
        st = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        m = st.hour * 60 + st.minute
        exp = 0.22 if day == "today" and 18 * 60 <= m < 20 * 60 else 0.08
        if day == "tomorrow" and 6 * 60 <= m < 8 * 60:
            pv, p10 = 1.00, 0.05
        else:
            pv, p10 = 0.0, 0.0
        sl = facts.Slot(
            index=i,
            start_utc=st.timestamp(),
            start_local=st.strftime("%H:%M"),
            day=day,
            import_p=0.28,
            export_p=exp,
            pv_exp_kwh=pv,
            pv_p10_kwh=p10,
            load_kwh=0.30,
        )
        slots.append(sl)
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3}
    f = _facts(
        now,
        18.0,
        slots,
        {
            "horizon": hz,
            "trajectory": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 10.0},
            "trajectory_expected": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 10.0},
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 7.2},
        },
        "d17-p10-morning",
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
    intent = policy.Intent(mode="export", sell=sell, keep_soc=20.0, reasons=["D17"], ok=True)
    zeros = [0.0] * len(slots)
    sell_vec = chooser.distribute(sell, slots, traj, now.timestamp())
    _, trough_exp = chooser.free_walk(f, zeros, sell_vec, now.timestamp(), traj, use_p10=False)
    _, trough_p10 = chooser.free_walk(f, zeros, sell_vec, now.timestamp(), traj, use_p10=True)
    assert trough_exp + 1e-9 >= 6.4, trough_exp
    assert trough_p10 + 1e-9 < 6.4, trough_p10
    assert chooser.sell_survives_morning(f, intent, now) is False


def test_chooser_d17_ks_follow_p10_room_not_keep():
    now = datetime(2026, 8, 19, 18, 27, tzinfo=TZ)
    sl = facts.Slot(
        index=0,
        start_utc=now.replace(minute=30).timestamp(),
        start_local="18:30",
        day="today",
        import_p=0.28,
        export_p=0.20,
        load_kwh=0.25,
    )
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3}
    f = _facts(
        now,
        18.0,
        [sl],
        {
            "horizon": hz,
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 8.01},
        },
        "d17-p10-ks",
    )

    class _Modes:
        d19_hold = False
        d25_clip = False
        d17_ok = True
        d18_ok = False
        sellable_kwh = 8.0
        need_kwh = 0.0

    ks = chooser._sell_ks(f, _Modes())
    assert max(ks) <= 1.55 + 1e-6, ks
    assert max(ks) >= 1.0


def test_d17_cover_walk_ignores_tomorrow_morning_pv():
    """Tomorrow p10 PV must not lift the D17 cover trough (22 Aug 08–10 miss)."""
    now = datetime(2026, 8, 21, 16, 5, tzinfo=TZ)
    slots = []
    for i in range(40):
        st = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=30 * i)
        day = "today" if st.date() == now.date() else "tomorrow"
        m = st.hour * 60 + st.minute
        pv = 1.2 if day == "tomorrow" and 6 * 60 <= m < 11 * 60 else 0.0
        slots.append(
            facts.Slot(
                index=i,
                start_utc=st.timestamp(),
                start_local=st.strftime("%H:%M"),
                day=day,
                import_p=0.28,
                export_p=0.20 if day == "today" and 17 * 60 <= m < 19 * 60 else 0.08,
                pv_exp_kwh=pv,
                pv_p10_kwh=pv,
                load_kwh=0.30,
            )
        )
    hz = {"state": "ok", "p10_covers": True, "mean_covers": True, "days": 3}
    f = _facts(
        now,
        18.0,
        slots,
        {
            "horizon": hz,
            "trajectory_p10": {"need_kwh": 0.0, "unpublished_agile": False, "trough_kwh": 12.0},
        },
        "d17-cover-nopv",
    )
    tm = traj
    now_utc = now.timestamp()
    with_pv = chooser.free_walk(f, [0.0] * 40, [0.0] * 40, now_utc, tm, use_p10=True)[1]
    cover = chooser.d17_cover_trough(f, now_utc, tm)
    assert cover + 0.2 < with_pv, (cover, with_pv)
    assert chooser.d17_p10_trough(f, now_utc) <= cover + 1e-9
