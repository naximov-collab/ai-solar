"""P9-04 cost chooser — score a small candidate set with the harness objective.

D-rules filter the set; they are never scored. Walk maths stay in trajectory.
Policy calls choose() only when CHOOSER_ENABLED.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

try:
    from ai_solar.efficiency import ETA_CHARGE, ETA_DISCHARGE
except ImportError:  # pragma: no cover - test load
    try:
        from efficiency import ETA_CHARGE, ETA_DISCHARGE
    except ImportError:
        from live_efficiency import ETA_CHARGE, ETA_DISCHARGE

CHARGE_ETA = ETA_CHARGE
DISCHARGE_ETA = ETA_DISCHARGE
FLOOR_PCT = 20.0
TIE_GBP = 0.01
# D17 cover: remaining today + tomorrow through 10:30. 08:00 cut missed
# the 08:00–10:00 dip (19/21 Aug sell → 22 Aug G2). Morning PV must not
# unlock tonight's export — load-only until this cut.
D17_COVER_END_M = 11 * 60


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


def _f(val: Any, default: float | None = None) -> float | None:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _mins(hhmm: Any) -> int | None:
    raw = str(hhmm or "")[:5]
    if ":" not in raw:
        return None
    try:
        h, m = [int(x) for x in raw.split(":")]
    except (TypeError, ValueError):
        return None
    return h * 60 + m


def _win_day(win: Any) -> str:
    if win is None:
        return "today"
    if hasattr(win, "day"):
        return str(getattr(win, "day") or "today")
    return str((win or {}).get("day") or "today")


def _win_kwh(win: Any) -> float:
    if win is None:
        return 0.0
    if hasattr(win, "kwh"):
        return max(0.0, _f(getattr(win, "kwh"), 0.0) or 0.0)
    return max(0.0, _f((win or {}).get("kwh"), 0.0) or 0.0)


def _win_start_end(win: Any) -> tuple[str, str]:
    if win is None:
        return "", ""
    if hasattr(win, "start"):
        return str(getattr(win, "start") or "")[:5], str(getattr(win, "end") or "")[:5]
    return str((win or {}).get("start") or "")[:5], str((win or {}).get("end") or "")[:5]


def slot_in_window(slot: Any, win: Any, tm: Any) -> bool:
    if win is None or _win_kwh(win) < 0.05:
        return False
    start, end = _win_start_end(win)
    ws, we = _mins(start), _mins(end)
    if ws is None or we is None:
        return False
    if end in ("00:00", "24:00") and we == 0:
        we = 24 * 60
    sm = tm._slot_start_m(slot)
    day = tm._slot_day(slot)
    wday = _win_day(win)
    if we <= ws:
        return day == wday and sm >= ws
    return day == wday and ws <= sm < we


def distribute(win: Any, slots: list[Any], tm: Any, now_utc: float) -> list[float]:
    out = [0.0] * len(slots)
    kwh = _win_kwh(win)
    if kwh < 0.05:
        return out
    idx = [
        i
        for i, slot in enumerate(slots)
        if tm._slot_utc(slot) + 1.0 >= now_utc and slot_in_window(slot, win, tm)
    ]
    if not idx:
        return out
    each = kwh / len(idx)
    for i in idx:
        out[i] = each
    return out


def _moved_kwh(intent: Any) -> float:
    return _win_kwh(getattr(intent, "sell", None)) + _win_kwh(getattr(intent, "charge", None))


def free_walk(
    facts: Any,
    chg: list[float],
    sell: list[float],
    now_utc: float,
    tm: Any,
    *,
    until_index: int | None = None,
    use_p10: bool = False,
) -> tuple[float, float]:
    """Unclipped (0–cap only) walk. Floor-clip would hide BMS trips and fake leftover £."""
    slots = list(getattr(facts, "slots", None) or [])
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0.0) or 0.0)
    trough = energy
    for i, slot in enumerate(slots):
        if until_index is not None and i >= until_index:
            break
        if tm._slot_utc(slot) + 1.0 < now_utc:
            continue
        energy += tm._slot_pv(slot, p10=use_p10) - tm._slot_load(slot)
        if i < len(chg):
            energy += max(0.0, chg[i])
        if i < len(sell):
            energy -= max(0.0, sell[i])
        trough = min(trough, energy)
        energy = min(cap, max(0.0, energy))
    return energy, trough


def _tonight_until(facts: Any, tm: Any) -> int | None:
    slots = list(getattr(facts, "slots", None) or [])
    if hasattr(tm, "tonight_horizon_until"):
        return tm.tonight_horizon_until(slots)
    return None


def score_intent(facts: Any, intent: Any, now: datetime) -> dict[str, Any]:
    """Harness-shaped cost: Σ buy×import − Σ sell×export + wear − terminal."""
    tm = _imp("trajectory")
    slots = list(getattr(facts, "slots", None) or [])
    now_utc = now.timestamp()
    chg = distribute(getattr(intent, "charge", None), slots, tm, now_utc)
    sell = distribute(getattr(intent, "sell", None), slots, tm, now_utc)
    energy = 0.0
    buy = 0.0
    sold = 0.0
    for i, slot in enumerate(slots):
        if chg[i] > 0:
            ri = tm._slot_import(slot)
            if ri is None:
                ri = 0.25
            energy += chg[i] * float(ri)
            buy += chg[i]
        if sell[i] > 0:
            re = tm._slot_export(slot)
            if re is None:
                re = 0.15
            energy -= sell[i] * float(re)
            sold += sell[i]
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    until = _tonight_until(facts, tm)
    end_e, trough = free_walk(facts, chg, sell, now_utc, tm, until_index=until)
    soc_end = 100.0 * end_e / cap
    wear = tm.apply_throughput_wear(energy, buy, sold)
    term = tm.terminal_value_gbp(facts, soc_end_pct=soc_end, cap_kwh=cap)
    cost = wear - float(term.get("gbp") or 0.0)
    return {
        "cost": cost,
        "energy": energy,
        "wear": wear - energy,
        "terminal": float(term.get("gbp") or 0.0),
        "trough": trough,
        "soc_end": soc_end,
        "buy": buy,
        "sell": sold,
        "moved": buy + sold,
    }


def bms_ok(facts: Any, scored: dict[str, Any]) -> bool:
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    floor = cap * FLOOR_PCT / 100.0
    return float(scored.get("trough") or 0.0) + 1e-9 >= floor


def d17_cover_until(slots: list[Any], tm: Any) -> int | None:
    """Exclusive index: remaining today + tomorrow through 10:30."""
    last = None
    for i, slot in enumerate(slots):
        day = tm._slot_day(slot)
        if day == "today":
            last = i
            continue
        if day == "tomorrow" and tm._slot_start_m(slot) < D17_COVER_END_M:
            last = i
            continue
        break
    return None if last is None else last + 1


def d17_cover_trough(
    facts: Any,
    now_utc: float,
    tm: Any,
    chg: list[float] | None = None,
    sell: list[float] | None = None,
) -> float:
    """Unclipped D17 cover walk. Tomorrow morning PV is not cover for a sell."""
    slots = list(getattr(facts, "slots", None) or [])
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0.0) or 0.0)
    trough = energy
    until = d17_cover_until(slots, tm)
    chg = chg or []
    sell = sell or []
    for i, slot in enumerate(slots):
        if until is not None and i >= until:
            break
        if tm._slot_utc(slot) + 1.0 < now_utc:
            continue
        if tm._slot_day(slot) == "tomorrow":
            pv = 0.0
        else:
            pv = tm._slot_pv(slot, p10=True)
        energy += pv - tm._slot_load(slot)
        if i < len(chg):
            energy += max(0.0, chg[i])
        if i < len(sell):
            energy -= max(0.0, sell[i])
        trough = min(trough, energy)
        energy = min(cap, max(0.0, energy))
    return trough


def _stored_p10_trough(facts: Any) -> float | None:
    extras = getattr(facts, "extras", None) or {}
    p10 = extras.get("trajectory_p10") if isinstance(extras, dict) else None
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    if not isinstance(p10, dict):
        return None
    if p10.get("trough_kwh") is not None:
        return float(p10["trough_kwh"])
    if p10.get("trough_pct") is not None:
        return float(p10["trough_pct"]) / 100.0 * cap
    return None


def d17_p10_trough(facts: Any, now_utc: float | None = None) -> float | None:
    """Tighter of stored p10 walk and load-only morning cover."""
    tm = _imp("trajectory")
    if now_utc is None:
        iso = getattr(facts, "now_iso", None)
        try:
            now_utc = datetime.fromisoformat(str(iso)).timestamp() if iso else 0.0
        except ValueError:
            now_utc = 0.0
    walked = d17_cover_trough(facts, float(now_utc), tm)
    stored = _stored_p10_trough(facts)
    if stored is None:
        return walked
    return min(walked, stored)


def sell_survives_morning(facts: Any, intent: Any, now: datetime) -> bool:
    """A sell must still hold 20% through tomorrow morning load, not midnight.

    Tonight-only scoring (Sep 8 hold) is too short for D17. p10-with-morning-PV
    through 08:00 still unlocked 19/21 Aug sells that left 22 Aug 08:00–10:00
    under 20%. Tomorrow morning PV is not cover.
    """
    if _win_kwh(getattr(intent, "sell", None)) < 0.5:
        return True
    tm = _imp("trajectory")
    slots = list(getattr(facts, "slots", None) or [])
    now_utc = now.timestamp()
    chg = distribute(getattr(intent, "charge", None), slots, tm, now_utc)
    sell = distribute(getattr(intent, "sell", None), slots, tm, now_utc)
    trough = d17_cover_trough(facts, now_utc, tm, chg=chg, sell=sell)
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    return trough + 1e-9 >= cap * FLOOR_PCT / 100.0


def _p10_d17_room(facts: Any, sellable: float) -> float:
    """Clip D17 kWh to D17-cover trough-above-floor × η."""
    iso = getattr(facts, "now_iso", None)
    try:
        now_utc = datetime.fromisoformat(str(iso)).timestamp() if iso else 0.0
    except ValueError:
        now_utc = 0.0
    trough = d17_p10_trough(facts, now_utc)
    if trough is None:
        return sellable
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    floor = cap * FLOOR_PCT / 100.0
    return min(sellable, max(0.0, (float(trough) - floor) * DISCHARGE_ETA))


def _sell_ks(facts: Any, modes: Any) -> list[float]:
    if bool(getattr(modes, "d19_hold", False)) and not bool(getattr(modes, "d25_clip", False)):
        return [0.0]
    sellable = max(0.0, float(getattr(modes, "sellable_kwh", 0.0) or 0.0))
    if bool(getattr(modes, "d17_ok", False)) and not bool(getattr(modes, "d18_ok", False)):
        sellable = _p10_d17_room(facts, sellable)
    allow = bool(getattr(modes, "d17_ok", False) or getattr(modes, "d18_ok", False) or getattr(modes, "d25_clip", False))
    if not allow or sellable < 0.5:
        return [0.0]
    raw = {0.0, 2.0, 4.0, 6.0, 8.0, min(round(sellable, 2), sellable)}
    # P9-02: uncapped / 6 kWh D17 failed G2. Keep the 4 kWh cap except D18.
    if not bool(getattr(modes, "d18_ok", False)):
        raw = {k for k in raw if k <= 4.0 + 1e-6}
    return sorted(k for k in raw if 0.0 <= k <= sellable + 1e-6)


def _cover_ms(facts: Any, modes: Any) -> list[float]:
    tm = _imp("trajectory")
    extras = getattr(facts, "extras", None) or {}
    exp = extras.get("trajectory_expected") if isinstance(extras, dict) else None
    p10 = extras.get("trajectory_p10") if isinstance(extras, dict) else None
    exp_n = float((exp or {}).get("need_kwh") or 0.0)
    p10_n = float((p10 or {}).get("need_kwh") or getattr(modes, "need_kwh", 0.0) or 0.0)
    mode_n = float(getattr(modes, "need_kwh", 0.0) or 0.0)
    out: list[float] = [0.0]
    zeros = [0.0] * len(list(getattr(facts, "slots", None) or []))
    now_utc = 0.0
    iso = getattr(facts, "now_iso", None)
    if iso:
        try:
            now_utc = datetime.fromisoformat(str(iso)).timestamp()
        except ValueError:
            now_utc = 0.0
    _, trough = free_walk(facts, zeros, zeros, now_utc, tm, until_index=_tonight_until(facts, tm))
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    night_need = max(0.0, cap * FLOOR_PCT / 100.0 - trough)
    if bool(getattr(modes, "fill_today", False)):
        energy = float(getattr(facts, "energy_kwh", 0.0) or 0.0)
        head = max(0.0, cap - energy)
        # Head first so [:4] cannot drop the whole-window fill in favour of
        # three weather-need sizes (those became overnight cover on Sep 6).
        if head >= 0.5:
            out.append(round(head, 3))
    for n in (exp_n, mode_n, p10_n, night_need):
        if n >= 0.05 and not any(abs(n - x) < 0.05 for x in out):
            out.append(round(n, 3))
    return out[:4]


def _pairs(facts: Any, modes: Any) -> list[tuple[float, float]]:
    ks = _sell_ks(facts, modes)
    ms = _cover_ms(facts, modes)
    pairs: list[tuple[float, float]] = [(0.0, 0.0)]
    for m in ms:
        if m >= 0.05:
            pairs.append((0.0, m))
    for k in ks:
        if k < 0.5:
            continue
        pairs.append((k, 0.0))
        if len(ms) > 1 and ms[1] >= 0.05:
            pairs.append((k, ms[1]))
    seen: list[tuple[float, float]] = []
    for p in pairs:
        if not any(abs(p[0] - q[0]) < 0.05 and abs(p[1] - q[1]) < 0.05 for q in seen):
            seen.append(p)
    return seen[:11]


def _build(
    pol: Any,
    facts: Any,
    modes: Any,
    now: datetime,
    k: float,
    m: float,
    unpublished: bool,
) -> Any | None:
    sell_raw = None
    if k >= 0.5:
        sell_raw = pol._sell_win_from_slots(facts, now=now, sellable=k, min_rate=0.0)
        if not sell_raw:
            return None
    chg_raw = None
    if m >= 0.05:
        fill = bool(getattr(modes, "fill_today", False))
        chg_raw = pol._charge_win_from_need(
            facts, now=now, need=m, fill_100=False, headroom=0.0
        )
        if fill and (not chg_raw or not pol._is_le0_cluster(chg_raw)):
            chg_raw = pol._charge_win_from_need(
                facts, now=now, need=m, fill_100=True, headroom=m, day="today"
            )
        if fill and chg_raw and not pol._is_le0_cluster(chg_raw):
            return None
        if chg_raw and unpublished and str(chg_raw.get("day") or "") == "tomorrow":
            return None
        if not chg_raw:
            return None
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0.0) or 0.0)
    sell = None
    if sell_raw:
        sell = pol._sell_window_from_walk(sell_raw, facts, energy=energy, cap=cap)
        sell.keep_soc = getattr(modes, "keep_soc", FLOOR_PCT)
    charge = None
    if chg_raw:
        extras = getattr(facts, "extras", None) or {}
        traj = extras.get("trajectory") if isinstance(extras, dict) else None
        trip = traj.get("trip_index") if isinstance(traj, dict) else None
        avg = _f(chg_raw.get("avg_import"), 1.0)
        kind = "fill_bridge" if avg is not None and avg <= 0 else ("bms_slice" if trip is not None else "cover")
        charge = pol._charge_window_from_walk(
            chg_raw,
            facts,
            kind=kind,
            sold=_win_kwh(sell),
            soc_end=100.0 if kind == "fill_bridge" else None,
        )
    if sell and charge:
        mode = "export_and_charge"
    elif sell:
        mode = "export"
    elif charge:
        mode = "charge"
    else:
        mode = "hold"
    tag = f"{k:.1f}/{m:.1f}"
    meta = {
        "path": "policy",
        "architecture": "v2",
        "source": f"chooser:{tag}",
        "clocks": "trajectory",
        "composed_once": True,
        "chooser": True,
        "mode_facts": modes.to_dict() if hasattr(modes, "to_dict") else {},
    }
    reasons = list(getattr(modes, "reasons", None) or [])
    reasons.append(f"chooser {tag}")
    return pol.Intent(
        mode=mode,
        sell=sell,
        charge=charge,
        keep_soc=float(getattr(modes, "keep_soc", FLOOR_PCT) or FLOOR_PCT),
        reasons=reasons,
        ok=True,
        meta=meta,
    )


def pick_best(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Min cost; ties → fewest kWh; then the ladder."""
    if not rows:
        return None
    return min(
        rows,
        key=lambda r: (
            round(float(r["score"]["cost"]), 2),
            float(r["score"]["moved"]),
            0 if r.get("ladder") else 1,
        ),
    )


def choose(facts: Any, modes: Any, now: datetime, ladder: Any) -> Any:
    """Return the minimum-cost legal Intent, or the ladder on empty/error."""
    pol = _imp("policy")
    unpublished = bool(getattr(modes, "unpublished", False))
    dq = getattr(facts, "data_quality", None) or {}
    if str(dq.get("pv") or "") == "missing":
        return ladder
    # Tonight-only scoring cannot see tomorrow ≤0 refill income. Keep the
    # ladder D18 path; the d18_ok gate already required a real ≤0 cluster.
    # Today D29 fill is built as fill_100 / le0 in _build — do not replace
    # it with an overnight cover (Sep 6 03:30 @20p vs 09:00–16:00 @≤0).
    # Same for a D30 floor-lift that already parked the fill on pending
    # (31 Aug: chooser bms_ok rejected the afternoon fill, kept 6.7 kWh @28p).
    chg = getattr(ladder, "charge", None)
    pending = getattr(ladder, "pending_charge", None)
    if bool(getattr(modes, "d18_ok", False)) and chg is not None:
        if str(getattr(chg, "kind", "") or "") == "d18_refill":
            return ladder
    kept = ("fill_bridge", "price_ladder", "opportunity")
    if chg is not None and str(getattr(chg, "kind", "") or "") in kept:
        return ladder
    if pending is not None and str(getattr(pending, "kind", "") or "") in kept:
        return ladder
    rows: list[dict[str, Any]] = []
    ladder_score = score_intent(facts, ladder, now)
    rows.append({
        "intent": ladder,
        "score": ladder_score,
        "ladder": True,
        "tag": "ladder",
        "unsafe_sell": not sell_survives_morning(facts, ladder, now),
    })
    for k, m in _pairs(facts, modes):
        built = _build(pol, facts, modes, now, k, m, unpublished)
        if built is None:
            continue
        scored = score_intent(facts, built, now)
        if not bms_ok(facts, scored):
            continue
        if not sell_survives_morning(facts, built, now):
            continue
        rows.append({"intent": built, "score": scored, "ladder": False, "tag": f"{k:.1f}/{m:.1f}"})
    if bool(getattr(modes, "d18_ok", False)):
        # Ladder already is the D18 path when it fired; keep a hold alternative.
        pass
    safe = [r for r in rows if not r.get("unsafe_sell")]
    best = pick_best(safe)
    if best is None:
        # Never ship a sell that fails tomorrow-morning 20%. The old
        # pick_best(rows) fallback kept 21 Aug 19:04 3.8 kWh after the
        # 4 kWh cap was already delivered (stacked 7.5 → 22 Aug G2).
        if not sell_survives_morning(facts, ladder, now):
            hold = pol.hold_intent("chooser: unsafe sell dropped", facts=facts)
            if getattr(ladder, "charge", None) is not None:
                hold.charge = ladder.charge
                hold.pending_charge = getattr(ladder, "pending_charge", None)
                hold.pending_later = getattr(ladder, "pending_later", None)
                hold.mode = "charge"
                hold.reasons = list(getattr(ladder, "reasons", None) or []) + [
                    "chooser: unsafe sell dropped"
                ]
            return hold
        return ladder
    intent = best["intent"]
    meta = dict(getattr(intent, "meta", None) or {})
    meta["candidates"] = [
        {
            "tag": r["tag"],
            "cost": round(float(r["score"]["cost"]), 4),
            "moved": round(float(r["score"]["moved"]), 3),
            "ladder": bool(r.get("ladder")),
        }
        for r in rows[:12]
    ]
    meta["source"] = meta.get("source") or f"chooser:{best['tag']}"
    intent.meta = meta
    return intent
