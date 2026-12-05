"""Cosy policy: pure decide(facts) -> Intent for Octopus Cosy import.

Cosy (COSY-22-12-08, region J, Nov 2026, inc VAT):
  04:00-07:00, 13:00-16:00, 22:00-24:00  cheap     14.27p
  16:00-19:00                            peak      43.66p
  otherwise                              standard  29.10p

Plan (owner, approved 12 Nov 2026 12:19 GMT; sizing clarified 12:21):
  * Every cheap window charges just enough for the battery to run the house until the
    NEXT cheap window, with a load-forecast margin:
        04:00-07:00 -> covers 07:00-13:00
        13:00-16:00 -> covers 16:00-22:00 (the 16:00-19:00 peak is a HARD requirement:
                       heavy-day load x PEAK_LOAD_FACTOR + PEAK_MARGIN_KWH, never less
                       than the Flux peak top-up would book)
        22:00-24:00 -> covers 00:00-04:00
    When the next window cannot add enough on its own (5 kW x 3 h), the earlier window
    pre-fills the difference (e.g. 22:00 pre-fills for a heavy morning, 04:00-07:00
    pre-fills for the 13:00 top-up so the peak is always covered).
  * Inside a cheap window the battery never discharges: the window's target is at
    least the predicted SOC at its start, stop mode "Time window", so it charges to the
    target and then holds; the house runs on the grid at the cheap rate.
  * 13:00-16:00: hold (flux_floor day hold at the live SOC) from 13:00, then a late
    half-hour top-up (flux_backup) ending 16:00, one spare half-hour early, re-planned
    raise-only every slot (v2 extra_backup / writer raise_live_backup_target).
  * Outside the cheap windows no window: idle caps 18 %, slot 5 = max(10, min(18, SOC)),
    exactly as on Flux. Nothing ever grid-charges 16:00-19:00.
  * Peak export (15 Nov 2026): 16:00-19:00 the battery sells to the grid in the
    half-hours whose published export price beats the cheap refill:
        margin = export x eta_d - cheap / eta_c - wear  >=  SELL_MIN_MARGIN_GBP
    (Agile Outgoing in winter: ~33p x 0.9 - 14.27p / 0.92 - 3p = ~11p per battery kWh;
    a flat 12p Outgoing or a summer 15p peak never qualifies, so the rule switches
    itself off). The sell keeps the level the house needs from the sell end to 22:00
    (heavy load to 19:00, cautious load after, 20 % floor, SELL_MARGIN_KWH), is placed
    as late as the export power allows (so it ends with the window), and stops at that
    keep SOC. On a day with a profitable peak the 13:00-16:00 window fills towards
    100 % and earlier cheap windows pre-fill for it (all the same 14.27p), but never
    so far that the sun of that stretch would be pushed to the grid. House cover and
    its SHORT flags are computed without the sell, exactly as before. Off when the HA
    export gate is off or an export price is missing.
  * Window kinds are the Flux kinds (flux_cheap 04:00/22:00, flux_floor + flux_backup
    13:00-16:00), so writer, rails and the HA helper automations are unchanged.

Reuses flux_policy's walk helpers (build_steps, load carry, live top-up raise-only).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


_fx = _imp("flux_policy")
_lim = _imp("limits")
_pol = _imp("policy")

TZ = _fx.TZ
ETA_CHARGE = _fx.ETA_CHARGE
ETA_DISCHARGE = _fx.ETA_DISCHARGE
ETA_PV = _fx.ETA_PV

CHEAP_WINDOWS_M = ((4 * 60, 7 * 60), (13 * 60, 16 * 60), (22 * 60, 24 * 60))
PEAK_START_M, PEAK_END_M = 16 * 60, 19 * 60
TOPUP_START_M, TOPUP_END_M = 13 * 60, 16 * 60
# The 22:00 window is written as 22:00-00:00 (HH grid; the writer splits midnight into 22:00-23:59).
EVENING_END_HHMM = "00:00"

IDLE_FLOOR_PCT = float(getattr(_lim, "FLUX_FLOOR_PCT", 18))
PEAK_FLOOR_PCT = float(getattr(_lim, "FLUX_PEAK_FLOOR_PCT", 18))
SIZING_FLOOR_PCT = float(getattr(_lim, "FLUX_EVENING_HOLD_PCT", 20))  # every cover walk keeps >= 20 %

# Cover-walk settings per window (load = cautious P75 load_high, carry included).
PEAK_LOAD_FACTOR = 1.25      # heavy-day load for 16:00-22:00 (peak is a hard requirement)
PEAK_MARGIN_KWH = 2.0
PEAK_PV_FACTOR = 0.5
MORNING_MARGIN_KWH = 1.0
MORNING_PV_FACTOR = 0.5      # 07:00-13:00: count half the PV forecast
NIGHT_MARGIN_KWH = 1.0
TOPUP_SPARE_HH = 1           # top-up starts one half-hour earlier than strictly needed
TOPUP_NEW_LEAD_M = 30        # no new top-up after 15:30 (a live one is raised to 15:55)
TOPUP_LIVE_LEAD_M = 5
HORIZON_H = 30
# A window is only counted on for this share of its 5 kW x hours when the window before
# it decides whether to pre-fill (charge power / grid limits, late start): the peak stays covered.
CHAIN_ADD_FRACTION = 0.8

KIND_CHEAP = "flux_cheap"
KIND_BACKUP = "flux_backup"
KIND_FLOOR = "flux_floor"
KIND_SELL = "sell"

# Peak export (see module docstring).
PEAK_SELL_ENABLED = True
SELL_MIN_MARGIN_GBP = 0.01       # per battery kWh, after losses and wear
SELL_MIN_KWH = 1.0               # battery kWh worth opening a sell window for
SELL_MARGIN_KWH = 1.0            # kept on top of the cover to 22:00
SELL_EVENING_LOAD_FACTOR = 1.0   # 19:00-22:00 (standard rate if short); peak part uses PEAK_LOAD_FACTOR
NEXT_CHEAP_AFTER_PEAK_M = 22 * 60
# Battery wear per kWh discharged. Fallback only: trajectory.WEAR_GBP_PER_KWH is used.
# Fallback wear rate: 3p per kWh discharged, from typical cycle life of a 32 kWh pack.
WEAR_FALLBACK_GBP = 0.03

# Used when a published rate is missing (Octopus API, COSY-22-12-08 region J, 12 Nov 2026).
DEFAULT_IMPORT_GBP = {"cheap": 0.142724, "standard": 0.291035, "peak": 0.436553}
_TOL = 1e-3


def band(minute_of_day: int) -> str:
    m = int(minute_of_day) % (24 * 60)
    for a, b in CHEAP_WINDOWS_M:
        if a <= m < b:
            return "cheap"
    if PEAK_START_M <= m < PEAK_END_M:
        return "peak"
    return "standard"


def _at(day: date, minute: int) -> datetime:
    if minute >= 24 * 60:
        return _fx._at(day + timedelta(days=1), minute - 24 * 60)
    return _fx._at(day, minute)


def _hh(t: datetime) -> datetime:
    return t.replace(minute=(t.minute // 30) * 30, second=0, microsecond=0)


@dataclass
class CWin:
    start: datetime
    end: datetime
    covers_to: datetime   # start of the next cheap window
    name: str             # "04:00" | "13:00" | "22:00"
    need_kwh: float = 0.0  # level needed at `end` for its own cover walk
    need_chain_kwh: float = 0.0  # incl. pre-fill for the next window
    e_start_kwh: float = 0.0
    target_kwh: float = 0.0
    boost_kwh: float = 0.0      # level wanted at `end` incl. energy to sell at the peak (soft)
    max_add_kwh: float = 0.0
    feasible: bool = True


def upcoming_windows(now: datetime, horizon_h: float = HORIZON_H) -> list[CWin]:
    """Cheap windows still open or ahead within the horizon, in time order."""
    out: list[CWin] = []
    starts: list[tuple[datetime, datetime, str]] = []
    for dd in range(0, 3):
        d = now.date() + timedelta(days=dd)
        for a, b in CHEAP_WINDOWS_M:
            starts.append((_at(d, a), _at(d, b), f"{a // 60:02d}:00"))
    starts.sort()
    for i, (s, e, nm) in enumerate(starts):
        if e <= now or s > now + timedelta(hours=horizon_h):
            continue
        nxt = starts[i + 1][0] if i + 1 < len(starts) else e + timedelta(hours=6)
        out.append(CWin(start=s, end=e, covers_to=nxt, name=nm))
    return out


def _scaled(steps: list, *, load_f: float = 1.0, pv_f: float = 1.0) -> list:
    return [_fx.Step(s.t, s.frac, s.load * load_f, s.pv * pv_f, s.imp, s.exp) for s in steps]


def _cover_steps(facts: Any, w: CWin, *, load_ok: bool, pv_ok: bool) -> tuple[list, float]:
    """Steps of the cover walk after window w and the margin it needs."""
    steps = _fx.build_steps(facts, w.end, w.covers_to, load_ok=load_ok)
    if w.name == "13:00":
        st = _scaled(steps, load_f=PEAK_LOAD_FACTOR, pv_f=PEAK_PV_FACTOR if pv_ok else 0.0)
        return st, PEAK_MARGIN_KWH
    if w.name == "04:00":
        return _scaled(steps, pv_f=MORNING_PV_FACTOR if pv_ok else 0.0), MORNING_MARGIN_KWH
    return _scaled(steps, pv_f=0.0), NIGHT_MARGIN_KWH


def walk(steps: list, e0: float, *, cap: float, floor_kwh: float,
         windows: list[tuple[datetime, datetime, float]] | None = None,
         p_kw: float = 0.0,
         sell: tuple[datetime, datetime, float, float] | None = None) -> dict[str, Any]:
    """Battery walk. Outside a window the house draws from the battery (/eta_d) down to
    the idle floor (peak: the slot 5 floor), the grid supplies the rest (short, by band).
    Inside a window the grid supplies the house; the battery charges at P x eta_c up to
    the window target and then holds; PV surplus always charges (x eta_pv) to 100 %.
    sell =(start, end, battery kWh, keep kWh): spread evenly over [start, end), never
    taking the battery below keep."""
    sold = 0.0
    sell_hh = max(1e-9, (sell[1] - sell[0]).total_seconds() / 1800.0) if sell else 0.0
    e = float(e0)
    mn = e
    peak_floor = min(float(floor_kwh), cap * PEAK_FLOOR_PCT / 100.0)
    short = {"cheap": 0.0, "standard": 0.0, "peak": 0.0}
    grid_c = 0.0
    spill = 0.0
    path: list[tuple[datetime, float]] = []
    for st in steps:
        net = st.load - st.pv
        win = None
        for ws, we, tg in windows or []:
            if ws <= st.t < we:
                win = (ws, we, tg)
                break
        if win is not None:
            if e < win[2] - _TOL:
                add = min(max(0.0, p_kw) * 0.5 * st.frac * ETA_CHARGE, win[2] - e)
                e += add
                grid_c += add / ETA_CHARGE
            if net < 0:
                e += -net * ETA_PV
        elif net >= 0:
            b = band(st.t.hour * 60 + st.t.minute)
            fl = peak_floor if b == "peak" else floor_kwh
            draw = net / ETA_DISCHARGE
            room = max(0.0, e - fl)
            if draw <= room + 1e-12:
                e -= draw
            else:
                short[b] += (draw - room) * ETA_DISCHARGE
                e = min(e, fl) if e > fl else e
        else:
            e += -net * ETA_PV
        if sell is not None and win is None and sell[0] <= st.t < sell[1] and sold < sell[2] - _TOL:
            x = min(sell[2] - sold, sell[2] * st.frac / sell_hh, max(0.0, e - sell[3]))
            e -= x
            sold += x
        if e > cap:
            spill += (e - cap) / ETA_PV
            e = cap
        mn = min(mn, e)
        path.append((st.t + timedelta(minutes=30 * st.frac), e))
    return {"end_kwh": e, "min_kwh": mn, "short": short, "grid_charge_kwh": grid_c,
            "spill_kwh": spill, "path": path, "sold_kwh": sold}


def _e_at(path: list[tuple[datetime, float]], t: datetime, e0: float) -> float:
    e = e0
    for pt, pe in path:
        if pt <= t + timedelta(seconds=1):
            e = pe
        else:
            break
    return e


def need_at(steps: list, *, cap: float, sizing_floor_kwh: float, margin_kwh: float,
            end_min_kwh: float = 0.0) -> tuple[float, bool]:
    """(level, feasible): lowest start level whose walk never dips below the sizing floor
    (20 %) and ends >= end_min_kwh, plus the margin; capped at cap."""
    def ok(e0: float) -> bool:
        w = walk(steps, e0, cap=cap, floor_kwh=sizing_floor_kwh)
        return sum(w["short"].values()) <= _TOL and w["end_kwh"] >= end_min_kwh - _TOL
    lo = sizing_floor_kwh
    if ok(lo):
        return min(cap, lo + margin_kwh), True
    if not ok(cap):
        return cap, False
    hi = cap
    while hi - lo > 0.001:
        mid = (lo + hi) / 2.0
        if ok(mid):
            hi = mid
        else:
            lo = mid
    return min(cap, hi + margin_kwh), True


def _ceil_kwh(name: str, cap: float) -> float:
    """Every Cosy window may go to 100 %: a 13:00 top-up above the flux_backup ceiling
    (90 %) is booked as flux_cheap (ceiling 100) instead (topup_kind)."""
    return cap * _lim.charge_ceiling_pct(KIND_CHEAP) / 100.0


def topup_kind(soc_end_pct: float) -> str:
    """flux_backup (raise-only replans) up to its 90 % ceiling; above it flux_cheap (100 %)."""
    return KIND_BACKUP if float(soc_end_pct) <= _lim.charge_ceiling_pct(KIND_BACKUP) else KIND_CHEAP


def _pct_up(kwh: float, cap: float) -> int:
    return int(math.ceil(100.0 * float(kwh) / float(cap) - 1e-9))


def _pct_down(kwh: float, cap: float) -> int:
    return int(math.floor(100.0 * float(kwh) / float(cap) + 1e-9))


def flux_peak_amount(facts: Any, now: datetime, *, cap: float, p_kw: float, pv_ok: bool,
                     load_ok: bool) -> float | None:
    """Level (kWh at 16:00) the Flux peak-only top-up would book today (18 % floor,
    cautious load, +0.5 kWh), or None outside 13:00-16:00. The Cosy top-up never books less."""
    now_m = now.hour * 60 + now.minute
    if not (TOPUP_START_M - 6 * 60 <= now_m < TOPUP_END_M):
        return None
    try:
        p_start, p_end = _at(now.date(), PEAK_START_M), _at(now.date(), PEAK_END_M)
        steps = _fx.build_steps(facts, p_start, p_end, load_ok=load_ok)
        if not pv_ok:
            for s in steps:
                s.pv = 0.0
        need = _fx.required_start_kwh(steps, cap_kwh=cap, floor_kwh=cap * IDLE_FLOOR_PCT / 100.0)
        if need is None:
            return cap * _lim.charge_ceiling_pct(KIND_BACKUP) / 100.0
        return need + _fx.BACKUP_MARGIN_KWH
    except Exception:  # noqa: BLE001 - advisory floor only
        return None


def _wear() -> float:
    try:
        return float(getattr(_imp("trajectory"), "WEAR_GBP_PER_KWH", WEAR_FALLBACK_GBP))
    except Exception:  # noqa: BLE001 - trajectory is optional here
        return WEAR_FALLBACK_GBP


def profitable_run(facts: Any, day: date, *, wear: float | None = None) -> list[tuple[datetime, float, float]]:
    """[(half-hour start, export GBP, margin GBP per battery kWh)]: the best unbroken run of
    16:00-19:00 half-hours on `day` whose export price beats the cheap refill after
    losses and wear. Empty when no price is published or none qualifies."""
    wear = _wear() if wear is None else float(wear)
    refill = _fx._avg_rate(facts, _at(day, NEXT_CHEAP_AFTER_PEAK_M), _at(day, 24 * 60), "import_p",
                           DEFAULT_IMPORT_GBP["cheap"])
    rows: list[tuple[datetime, float, float]] = []
    for s in getattr(facts, "slots", None) or []:
        try:
            st = _fx._local(s.start_utc)
        except (TypeError, ValueError, AttributeError):
            continue
        m = st.hour * 60 + st.minute
        if st.date() != day or not (PEAK_START_M <= m < PEAK_END_M) or getattr(s, "export_p", None) is None:
            continue
        exp = float(s.export_p)
        rows.append((st, exp, exp * ETA_DISCHARGE - refill / ETA_CHARGE - wear))
    rows.sort(key=lambda r: r[0])
    best: list[tuple[datetime, float, float]] = []
    cur: list[tuple[datetime, float, float]] = []
    for r in rows:
        if r[2] < SELL_MIN_MARGIN_GBP:
            cur = []
            continue
        if cur and r[0] - cur[-1][0] != timedelta(minutes=30):
            cur = []
        cur = cur + [r]
        if sum(x[2] for x in cur) >= sum(x[2] for x in best):
            best = cur
    return best


def sell_room_kwh(facts: Any, day: date, p_exp_kw: float) -> float:
    """Battery kWh the export limit can sell in the profitable peak run of `day`
    (rails convention: P x h x eta_d)."""
    if not PEAK_SELL_ENABLED or p_exp_kw <= 0:
        return 0.0
    return len(profitable_run(facts, day)) * 0.5 * float(p_exp_kw) * ETA_DISCHARGE


def _keep_after_sell(facts: Any, end: datetime, *, cap: float, load_ok: bool, pv_ok: bool) -> tuple[float, bool]:
    """Level needed at the sell end for the house to reach 22:00 on the 20 % floor."""
    day = end.date()
    p_end = _at(day, PEAK_END_M)
    steps = _fx.build_steps(facts, end, _at(day, NEXT_CHEAP_AFTER_PEAK_M), load_ok=load_ok)
    pv_f = PEAK_PV_FACTOR if pv_ok else 0.0
    steps = [_fx.Step(s.t, s.frac, s.load * (PEAK_LOAD_FACTOR if s.t < p_end else SELL_EVENING_LOAD_FACTOR),
                      s.pv * pv_f, s.imp, s.exp) for s in steps]
    return need_at(steps, cap=cap, sizing_floor_kwh=cap * SIZING_FLOOR_PCT / 100.0, margin_kwh=SELL_MARGIN_KWH)


def live_sell(facts: Any, now: datetime) -> tuple[datetime, datetime] | None:
    """(start, end) of a sell window that is live now inside the peak today, or None."""
    pin = (getattr(facts, "live_windows", None) or {}).get("sell") or {}
    if not isinstance(pin, dict):
        pin = vars(pin) if hasattr(pin, "__dict__") else {}
    if not pin.get("helper_on"):
        return None
    if pin.get("date") and str(pin.get("date"))[:10] != now.date().isoformat():
        return None
    try:
        sh, sm = (int(x) for x in str(pin.get("start") or "")[:5].split(":"))
        eh, em = (int(x) for x in str(pin.get("end") or "")[:5].split(":"))
    except (TypeError, ValueError):
        return None
    s_m, e_m = sh * 60 + sm, eh * 60 + em
    if not (PEAK_START_M <= s_m < e_m <= PEAK_END_M):
        return None
    start, end = _at(now.date(), s_m), _at(now.date(), e_m)
    return (start, end) if start <= now < end else None


def plan_peak_sell(facts: Any, now: datetime, *, cap: float, path: list[tuple[datetime, float]],
                   load_ok: bool, pv_ok: bool, gates: dict[str, Any] | None) -> dict[str, Any]:
    """The 16:00-19:00 battery export for today (module docstring). `path` is the no-sell
    walk from now with the planned charge windows."""
    today = now.date()
    out: dict[str, Any] = {"enabled": False}
    if not PEAK_SELL_ENABLED:
        out["why"] = "peak_sell_switched_off"
        return out
    p_start, p_end = _at(today, PEAK_START_M), _at(today, PEAK_END_M)
    if now >= p_end:
        out["why"] = "after_19:00_no_sell"
        return out
    run = [r for r in profitable_run(facts, today) if r[0] + timedelta(minutes=30) > now]
    if not run:
        out["why"] = "no_profitable_export_price"
        return out
    live = live_sell(facts, now)
    r_start = max(run[0][0], _hh(now))
    r_end = run[-1][0] + timedelta(minutes=30)
    if live is not None:
        r_end = max(live[1], _hh(now) + timedelta(minutes=30))
    keep, feasible = _keep_after_sell(facts, r_end, cap=cap, load_ok=load_ok, pv_ok=pv_ok)
    e0 = float(facts.energy_kwh or 0.0)
    base = max(p_start, now)
    e_b = e0 if base <= now else _e_at(path, base, e0)
    pv_f = PEAK_PV_FACTOR if pv_ok else 0.0
    house = sum(max(0.0, s.load * PEAK_LOAD_FACTOR - s.pv * pv_f)
                for s in _fx.build_steps(facts, base, r_end, load_ok=load_ok)) / ETA_DISCHARGE
    room = e_b - house - keep
    p_exp = float(getattr(facts, "p_export_kw", 0.0) or 0.0)
    per_hh = 0.5 * p_exp * ETA_DISCHARGE
    n = int(math.ceil(max(0.0, room) / per_hh - 1e-9)) if per_hh > 0 else 0
    start = max(r_start, r_end - timedelta(minutes=30 * max(1, n)))
    if live is not None:
        start = live[0]
    hours = max(0.0, (r_end - max(start, now)).total_seconds() / 3600.0)
    kwh = max(0.0, min(room, p_exp * hours * ETA_DISCHARGE))
    rows = [r for r in run if max(start, _hh(now)) <= r[0] < r_end] or run
    exp_avg = sum(r[1] for r in rows) / len(rows)
    margin = sum(r[2] for r in rows) / len(rows)
    out.update({
        "start": start, "end": r_end, "from": max(start, now), "e_start_kwh": round(e_b, 3),
        "house_to_end_batt_kwh": round(house, 3), "keep_kwh": round(keep, 3),
        "keep_soc_pct": min(100, _pct_up(keep, cap)), "p_export_kw": p_exp, "kwh": round(kwh, 3),
        "export_gbp": round(exp_avg, 5), "margin_gbp_per_batt_kwh": round(margin, 4),
        "value_gbp": round(kwh * margin, 3), "live": live is not None,
        "soc_end_pct": round(100.0 * max(keep, e_b - house - kwh) / cap, 1),
        "run": f"{_fx._hhmm(run[0][0])}-{_fx._hhmm(run[-1][0] + timedelta(minutes=30))}",
    })
    if (gates or {}).get("export_enabled") is False:
        out["why"] = "export_gate_off"
    elif p_exp <= 0:
        out["why"] = "export_power_unknown"
    elif not feasible:
        out["why"] = "house_cover_to_22:00_needs_the_whole_battery"
    elif kwh < SELL_MIN_KWH:
        out["why"] = "reserve_leaves_nothing_to_sell"
    else:
        out["enabled"] = True
        out["why"] = "peak_export"
    return out


def plan_windows(facts: Any, now: datetime, *, cap: float, p_kw: float, pv_ok: bool,
                 load_ok: bool, p_exp_kw: float = 0.0,
                 sell: tuple[datetime, datetime, float, float] | None = None) -> list[CWin]:
    """Targets for the upcoming cheap windows (backward chain for pre-fill, forward walk
    for the level each window starts from). p_exp_kw > 0 adds the soft peak-export fill
    (boost_kwh); `sell` is the sell planned for today, so later windows start from the
    level left after it."""
    sizing_floor = cap * SIZING_FLOOR_PCT / 100.0
    idle_floor = cap * IDLE_FLOOR_PCT / 100.0
    wins = upcoming_windows(now)
    for w in wins:
        hours = max(0.0, (w.end - max(w.start, now)).total_seconds() / 3600.0)
        w.max_add_kwh = p_kw * hours * ETA_CHARGE
    # Backward: what each window must leave at its end.
    nxt_req = 0.0
    soft_req = 0.0
    for i in range(len(wins) - 1, -1, -1):
        w = wins[i]
        steps, margin = _cover_steps(facts, w, load_ok=load_ok, pv_ok=pv_ok)
        need, feas = need_at(steps, cap=cap, sizing_floor_kwh=sizing_floor, margin_kwh=margin)
        if w.name == "13:00" and w.start.date() == now.date():
            fx = flux_peak_amount(facts, now, cap=cap, p_kw=p_kw, pv_ok=pv_ok, load_ok=load_ok)
            if fx is not None:
                need = max(need, min(cap, fx))
        w.need_kwh = need
        chain = need
        if i + 1 < len(wins) and nxt_req > 0:
            pre, feas2 = need_at(steps, cap=cap, sizing_floor_kwh=sizing_floor, margin_kwh=0.0,
                                 end_min_kwh=nxt_req)
            chain = max(chain, pre)
            feas = feas and feas2
        w.need_chain_kwh = min(_ceil_kwh(w.name, cap), chain)
        w.feasible = feas and chain <= _ceil_kwh(w.name, cap) + _TOL
        # Soft fill for the peak export: never part of feasibility or the house cover.
        boost = w.need_chain_kwh
        if w.name == "13:00" and p_exp_kw > 0:
            boost = min(_ceil_kwh(w.name, cap), boost + sell_room_kwh(facts, w.start.date(), p_exp_kw))
        elif soft_req > nxt_req + _TOL:
            pre, _f = need_at(steps, cap=cap, sizing_floor_kwh=sizing_floor, margin_kwh=0.0,
                              end_min_kwh=soft_req)
            boost = max(boost, min(_ceil_kwh(w.name, cap), pre))
            if boost > w.need_chain_kwh + _TOL and pv_ok:
                # Do not pre-fill so far that the sun of this stretch is pushed to the grid.
                raw = _fx.build_steps(facts, w.end, w.covers_to, load_ok=load_ok)
                sp = walk(raw, boost, cap=cap, floor_kwh=sizing_floor)["spill_kwh"]
                boost = max(w.need_chain_kwh, boost - sp * ETA_PV)
        w.boost_kwh = boost
        soft_req = max(0.0, boost - CHAIN_ADD_FRACTION * w.max_add_kwh) if boost > w.need_chain_kwh + _TOL else 0.0
        # What this window needs at its start (holds, so start level + max add >= target).
        nxt_req = max(0.0, w.need_chain_kwh - CHAIN_ADD_FRACTION * w.max_add_kwh)
    # Forward: predicted start level and final target.
    e_now = float(facts.energy_kwh or 0.0)
    if not wins:
        return wins
    end_t = wins[-1].end
    steps_all = _fx.build_steps(facts, now, end_t, load_ok=load_ok)
    if not pv_ok:
        for s in steps_all:
            s.pv = 0.0
    planned: list[tuple[datetime, datetime, float]] = []
    for w in wins:
        if w.start <= now:
            w.e_start_kwh = e_now
        else:
            lead = [s for s in steps_all if s.t < w.start]
            w.e_start_kwh = walk(lead, e_now, cap=cap, floor_kwh=idle_floor, windows=planned,
                                 p_kw=p_kw, sell=sell)["end_kwh"]
        reach = min(_ceil_kwh(w.name, cap), w.e_start_kwh + w.max_add_kwh)
        w.target_kwh = max(min(max(w.need_chain_kwh, w.boost_kwh), reach),
                           min(w.e_start_kwh, _ceil_kwh(w.name, cap)))
        if w.need_chain_kwh > reach + _TOL:
            w.feasible = False
        planned.append((w.start, w.end, w.target_kwh))
    return wins


def plan_topup(facts: Any, now: datetime, w: CWin, *, cap: float, p_kw: float,
               live: dict[str, Any] | None) -> dict[str, Any]:
    """Today's 13:00-16:00 window: hold from 13:00 (or now) and a late half-hour top-up
    ending 16:00 to w.target_kwh; flux_policy.backup_raise_only shape."""
    today = now.date()
    end = _at(today, TOPUP_END_M)
    out: dict[str, Any] = {"needed": False, "end": end, "target_kwh": round(w.target_kwh, 3)}
    now_m = now.hour * 60 + now.minute
    lead_m = TOPUP_LIVE_LEAD_M if live else TOPUP_NEW_LEAD_M
    earliest = max(_at(today, TOPUP_START_M), _hh(now))
    hold_from = earliest
    out["hold_start"] = hold_from
    e_s = w.e_start_kwh
    add = w.target_kwh - e_s
    if add < 0.1 or now_m >= TOPUP_END_M - lead_m:
        out["why"] = "target_already_met" if add < 0.1 else "too_late_for_new_top_up"
        out["e_start_kwh"] = round(e_s, 3)
        out["kwh"] = 0.0
        return out
    start = end
    for n in range(1, 7):
        cand = end - timedelta(minutes=30 * n)
        if cand < earliest:
            break
        start = cand
        avail = p_kw * max(0.0, (end - max(start, now)).total_seconds() / 3600.0) * ETA_CHARGE
        if add <= avail + _TOL:
            break
    start = max(earliest, start - timedelta(minutes=30 * TOPUP_SPARE_HH))
    avail = p_kw * max(0.0, (end - max(start, now)).total_seconds() / 3600.0) * ETA_CHARGE
    avg = _fx._avg_rate(facts, start, end, "import_p", DEFAULT_IMPORT_GBP["cheap"])
    out.update({
        "needed": True, "start": start, "e_start_kwh": round(e_s, 3),
        "kwh": round(max(0.0, min(add, avail)), 3), "avg_import": avg,
        "soc_end_pct": min(_lim.charge_ceiling_pct(KIND_CHEAP), _pct_up(w.target_kwh, cap)),
        "why": "cover_16_to_22",
    })
    return out


RECHECK_KINDS = (KIND_FLOOR, KIND_BACKUP, KIND_CHEAP)
RECHECK_UNTIL_M = 15 * 60 + 30   # no new top-up after 15:30 (v2 cosy_recheck: last 15:25)
RECHECK_DUE_M = 35               # a hold becomes a charge when its top-up is due before the next recheck


def live_afternoon(facts: Any, now: datetime) -> dict[str, Any] | None:
    """The owned live 13:00-16:00 window today, whatever its kind (flux_floor hold,
    flux_backup top-up or flux_cheap charge), or None (v2 cosy_recheck, 12 Nov 2026)."""
    pin = (getattr(facts, "live_windows", None) or {}).get("charge") or {}
    if not pin.get("helper_on"):
        return None
    kind = str(pin.get("owned_kind") or "")
    if kind not in RECHECK_KINDS:
        return None
    today = now.date()
    if pin.get("date") and str(pin.get("date"))[:10] != today.isoformat():
        return None
    try:
        sh, sm = (int(x) for x in str(pin.get("start") or "")[:5].split(":"))
        eh, em = (int(x) for x in str(pin.get("end") or "")[:5].split(":"))
    except (TypeError, ValueError):
        return None
    s_m, e_m = sh * 60 + sm, eh * 60 + em
    if not (TOPUP_START_M <= s_m < e_m <= TOPUP_END_M):
        return None
    start, end = _at(today, s_m), _at(today, e_m)
    if not (start <= now < end):
        return None
    try:
        target = float(pin.get("target"))
    except (TypeError, ValueError):
        target = None
    return {"start": start, "end": end, "kind": kind, "target_pct": target}


def recheck_live(facts: Any, now: datetime, w: CWin, live: dict[str, Any], *, cap: float,
                 p_kw: float) -> tuple[list[tuple[datetime, Any]], dict[str, Any]]:
    """Raise-only replan of the live 13:00-16:00 window (v2 cosy_recheck at :28/:58).

    The live start is kept (the writer pins it). A live charge (flux_backup/flux_cheap)
    keeps its target or is raised to the level needed at 16:00; a live hold (flux_floor)
    becomes a charge from its start to 16:00 when a top-up is now needed and due before
    the next recheck (or before the hold ends), else it stays and any later top-up is
    booked after it. Never lowers a target; nothing is booked after 16:00.
    """
    today = now.date()
    end16 = _at(today, TOPUP_END_M)
    e0 = float(facts.energy_kwh or 0.0)
    live_pct = live.get("target_pct")
    now_m = now.hour * 60 + now.minute
    out: list[tuple[datetime, Any]] = []
    if live["kind"] in (KIND_BACKUP, KIND_CHEAP):
        new_pct = float(min(_lim.charge_ceiling_pct(KIND_CHEAP), _pct_up(w.target_kwh, cap)))
        cur = float(live_pct) if live_pct is not None else 0.0
        if now_m < TOPUP_END_M - TOPUP_LIVE_LEAD_M and new_pct > cur + 0.5:
            soc_end, action = new_pct, "raised"
        else:
            soc_end, action = cur, "kept_live_target"
        kind = KIND_CHEAP if (live["kind"] == KIND_CHEAP or soc_end > _lim.charge_ceiling_pct(KIND_BACKUP)) else KIND_BACKUP
        kwh = max(0.0, cap * soc_end / 100.0 - e0)
        avg = _fx._avg_rate(facts, live["start"], end16, "import_p", DEFAULT_IMPORT_GBP["cheap"])
        out.append((live["start"], _window(live["start"], end16, kwh, soc_end, kind, avg, today)))
        meta = {"recheck": action, "live_kind": live["kind"], "live_target_pct": live_pct,
                "new_target_pct": new_pct, "soc_end_pct": soc_end, "kind": kind}
        return out, meta
    bk = plan_topup(facts, now, w, cap=cap, p_kw=p_kw, live=None)
    hold_pct = float(live_pct) if live_pct is not None else max(
        IDLE_FLOOR_PCT, min(_lim.charge_ceiling_pct(KIND_FLOOR), _pct_down(w.e_start_kwh, cap)))
    meta = {"recheck": "hold_kept", "live_kind": KIND_FLOOR, "live_target_pct": live_pct,
            "topup": {k: _iso(v) for k, v in bk.items()}}
    if bk.get("needed") and now_m < RECHECK_UNTIL_M and (
            bk["start"] <= now + timedelta(minutes=RECHECK_DUE_M) or bk["start"] < live["end"]):
        soc_end = max(hold_pct, float(min(_lim.charge_ceiling_pct(KIND_CHEAP),
                                          bk.get("soc_end_pct") or _pct_up(bk["target_kwh"], cap))))
        kind = topup_kind(soc_end)
        if kind == KIND_BACKUP:
            soc_end = min(soc_end, _lim.charge_ceiling_pct(KIND_BACKUP))
        kwh = max(0.0, cap * soc_end / 100.0 - e0)
        out.append((live["start"], _window(live["start"], end16, kwh, soc_end, kind,
                                           bk.get("avg_import") or DEFAULT_IMPORT_GBP["cheap"], today)))
        meta.update({"recheck": "hold_to_charge", "soc_end_pct": soc_end, "kind": kind})
        return out, meta
    out.append((live["start"], _window(live["start"], live["end"], 0.0, hold_pct, KIND_FLOOR,
                                       DEFAULT_IMPORT_GBP["cheap"], today)))
    if bk.get("needed") and bk["start"] >= live["end"]:
        soc_end = min(_lim.charge_ceiling_pct(KIND_CHEAP), float(bk.get("soc_end_pct") or _pct_up(bk["target_kwh"], cap)))
        kind = topup_kind(soc_end)
        if kind == KIND_BACKUP:
            soc_end = min(soc_end, _lim.charge_ceiling_pct(KIND_BACKUP))
        out.append((bk["start"], _window(bk["start"], bk["end"], bk["kwh"], soc_end, kind,
                                         bk.get("avg_import") or DEFAULT_IMPORT_GBP["cheap"], today)))
        meta.update({"recheck": "hold_then_topup", "soc_end_pct": soc_end, "kind": kind})
    return out, meta


def rates_check(facts: Any, day: date) -> dict[str, Any]:
    """Published import rates by Cosy band for one day, and whether they look like Cosy."""
    vals: dict[str, list[float]] = {"cheap": [], "standard": [], "peak": []}
    for s in getattr(facts, "slots", None) or []:
        try:
            st = _fx._local(s.start_utc)
        except (TypeError, ValueError, AttributeError):
            continue
        if st.date() != day or getattr(s, "import_p", None) is None:
            continue
        vals[band(st.hour * 60 + st.minute)].append(float(s.import_p))
    out: dict[str, Any] = {k: (round(sum(v) / len(v), 5) if v else None) for k, v in vals.items()}
    c, d, p = out["cheap"], out["standard"], out["peak"]
    flat = bool(vals["cheap"]) and (max(vals["cheap"]) - min(vals["cheap"]) <= 0.005)
    out["looks_cosy"] = None if None in (c, d, p) else bool(c < d < p and flat)
    return out


def _window(start: datetime, end: datetime, kwh: float, soc_end: float, kind: str, avg: float,
            today: date, *, end_hhmm: str | None = None) -> Any:
    w = _fx._window(start, end, kwh, soc_end, kind, avg, today)
    if end_hhmm:
        w.end = end_hhmm
    return w


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def decide(facts: Any, *, tariff: dict[str, Any] | None = None) -> Any:
    if not getattr(facts, "soc_valid", True):
        return _pol.hold_intent(
            (facts.ctx or {}).get("battery", {}).get("soc_deferred_reason") or "soc_unusable",
            facts=facts, ok=True,
        )
    tariff = dict(tariff or {})
    now = _fx._now(facts)
    today = now.date()
    cap = float(facts.capacity_kwh or 32.0)
    p_kw = float(facts.p_charge_kw or 0.0)
    keep_pct = max(float(getattr(_pol, "DRAIN_FLOOR_PCT", 20.0)), float(facts.floor_pct or 20.0))
    reasons: list[str] = []
    pv_ok = str((facts.data_quality or {}).get("pv") or "") != "missing"
    if not pv_ok:
        reasons.append("pv_missing_assume_no_sun")
    load_ok = sum(float(getattr(s, "load_kwh", 0.0) or 0.0) for s in (facts.slots or [])) >= 1.0
    if not load_ok:
        reasons.append(f"load_missing_flat_{_fx.FALLBACK_LOAD_KWH_HH}kwh_hh")
    gate_off = (facts.gates or {}).get("charge_enabled") is False
    carry = _fx.load_carry(facts, now) if load_ok else {"carry_hh": 0.0, "why": "load_missing"}
    facts_in = facts
    facts = _fx._with_carry(facts, now, carry)
    if float(carry.get("carry_hh") or 0.0) > 0:
        reasons.append(f"load carry +{2 * carry['carry_hh']:.2f} kW to 19:00 (metered {carry.get('span')})")

    export_ok = (facts.gates or {}).get("export_enabled") is not False
    p_exp = float(getattr(facts, "p_export_kw", 0.0) or 0.0) if export_ok else 0.0
    idle_floor = cap * IDLE_FLOOR_PCT / 100.0
    e_now = float(facts.energy_kwh or 0.0)

    def _steps_to(end_t: datetime) -> list:
        st = _fx.build_steps(facts, now, end_t, load_ok=load_ok)
        if not pv_ok:
            for s in st:
                s.pv = 0.0
        return st

    wins = plan_windows(facts, now, cap=cap, p_kw=p_kw, pv_ok=pv_ok, load_ok=load_ok, p_exp_kw=p_exp)
    # Peak export: sized on the no-sell walk, then the windows after it are re-planned
    # from the level the sell leaves.
    base_end = max([w.end for w in wins] + [_at(today, PEAK_END_M)])
    base = walk(_steps_to(base_end), e_now, cap=cap, floor_kwh=idle_floor,
                windows=[(w.start, w.end, w.target_kwh) for w in wins] if not gate_off else [], p_kw=p_kw)
    sell = plan_peak_sell(facts, now, cap=cap, path=base["path"], load_ok=load_ok, pv_ok=pv_ok,
                          gates=facts.gates or {})
    sell_t = None
    if sell.get("enabled"):
        sell_t = (sell["from"], sell["end"], float(sell["kwh"]), float(sell["keep_kwh"]))
        wins = plan_windows(facts, now, cap=cap, p_kw=p_kw, pv_ok=pv_ok, load_ok=load_ok,
                            p_exp_kw=p_exp, sell=sell_t)
    live_bk = _fx.live_backup(facts_in, now)
    out_wins: list[tuple[datetime, Any]] = []
    topup_meta: dict[str, Any] = {}
    for w in wins:
        if w.name == "13:00":
            if w.start.date() != today and w.start > now + timedelta(hours=20):
                continue
            if w.start.date() != today:
                # Tomorrow's 13:00 window: hold the whole window for now; the top-up is sized
                # on the day (each plan from 05:00 rechecks it).
                soc = max(IDLE_FLOOR_PCT, min(_lim.charge_ceiling_pct(KIND_FLOOR), _pct_down(w.e_start_kwh, cap)))
                out_wins.append((w.start, _window(w.start, w.end, 0.0, soc, KIND_FLOOR,
                                                  DEFAULT_IMPORT_GBP["cheap"], today)))
                continue
            live_af = live_afternoon(facts_in, now)
            if live_af is not None:
                wins_live, topup_meta = recheck_live(facts, now, w, live_af, cap=cap, p_kw=p_kw)
                out_wins.extend(wins_live)
                reasons.append(f"13:00-16:00 recheck ({topup_meta.get('recheck')}, raise-only)")
                continue
            bk = plan_topup(facts, now, w, cap=cap, p_kw=p_kw, live=live_bk)
            bk = _fx.backup_raise_only(bk, live_bk, facts, now, cap=cap,
                                       ceil_kwh=_ceil_kwh("13:00", cap)) if live_bk else bk
            topup_meta = bk
            hold_s = bk.get("hold_start") or max(w.start, _hh(now))
            hold_e = bk["start"] if bk.get("needed") else w.end
            if hold_s < hold_e and not live_bk:
                soc = max(IDLE_FLOOR_PCT, min(_lim.charge_ceiling_pct(KIND_FLOOR), _pct_down(w.e_start_kwh, cap)))
                out_wins.append((hold_s, _window(hold_s, hold_e, 0.0, soc, KIND_FLOOR,
                                                 DEFAULT_IMPORT_GBP["cheap"], today)))
            if bk.get("needed"):
                soc_end = min(_lim.charge_ceiling_pct(KIND_CHEAP),
                              float(bk.get("soc_end_pct") or _pct_up(bk["target_kwh"], cap)))
                kind = KIND_BACKUP if live_bk else topup_kind(soc_end)
                if kind == KIND_BACKUP:
                    soc_end = min(soc_end, _lim.charge_ceiling_pct(KIND_BACKUP))
                out_wins.append((bk["start"], _window(bk["start"], bk["end"], bk["kwh"], soc_end, kind,
                                                      bk.get("avg_import") or DEFAULT_IMPORT_GBP["cheap"], today)))
                reasons.append(f"top-up {_fx._hhmm(bk['start'])}-16:00 to {soc_end:.0f}% "
                               f"(covers 16:00-22:00, peak hard; {bk.get('why')})")
            continue
        start = max(w.start, _hh(now)) if w.start <= now else w.start
        soc_end = min(_lim.charge_ceiling_pct(KIND_CHEAP),
                      max(_pct_up(w.target_kwh, cap) if w.target_kwh > w.e_start_kwh + 0.1 else _pct_down(w.target_kwh, cap),
                          int(IDLE_FLOOR_PCT)))
        kwh = max(0.0, w.target_kwh - w.e_start_kwh)
        avg = _fx._avg_rate(facts, w.start, w.end, "import_p", DEFAULT_IMPORT_GBP["cheap"])
        end_hhmm = EVENING_END_HHMM if w.name == "22:00" else None
        out_wins.append((start, _window(start, w.end, kwh, soc_end, KIND_CHEAP, avg,
                                        today, end_hhmm=end_hhmm)))
        cover = {"04:00": "07:00-13:00", "22:00": "00:00-04:00"}.get(w.name, "")
        reasons.append(f"cheap {w.name}-{'00:00' if w.name == '22:00' else _fx._hhmm(w.end)} "
                       f"{w.start.date().isoformat()} to {soc_end}% ({kwh:.1f} kWh, covers {cover}"
                       + (", pre-fill" if w.need_chain_kwh > w.need_kwh + 0.05 else "")
                       + ("" if w.feasible else ", SHORT: cannot fully cover") + ")")
    if gate_off and out_wins:
        reasons.append("charge_gate_off")
        out_wins = []
    out_wins.sort(key=lambda x: x[0])
    first = out_wins[0][1] if out_wins else None
    second = out_wins[1][1] if len(out_wins) > 1 else None

    # Final walk with the planned windows and the sell: peak import must be zero.
    end_t = wins[-1].end if wins else now + timedelta(hours=24)
    final = walk(_steps_to(end_t), e_now, cap=cap, floor_kwh=idle_floor,
                 windows=[(w.start, w.end, w.target_kwh) for w in wins] if not gate_off else [], p_kw=p_kw,
                 sell=sell_t)
    sell_win = None
    if sell_t is not None:
        sell_win = _pol.Window(
            start=_fx._hhmm(sell["start"]), end=_fx._hhmm(sell["end"]), date=today.isoformat(),
            kwh=round(float(sell["kwh"]), 3), soc_end=float(sell["soc_end_pct"]),
            keep_soc=float(max(keep_pct, sell["keep_soc_pct"])), kind=KIND_SELL,
            avg_import=round(float(sell["export_gbp"]), 5), day="today",
        )
        reasons.append(f"sell {sell_win.start}-{sell_win.end} {sell['kwh']:.1f} kWh at "
                       f"{100 * sell['export_gbp']:.1f}p, keep {sell_win.keep_soc:.0f}% for the house to 22:00 "
                       f"(+GBP {sell['value_gbp']:.2f} after refill and wear)")
    else:
        reasons.append(f"no_peak_sell:{sell.get('why')}")
    peak_short = round(final["short"]["peak"], 3)
    if peak_short > 0.05:
        reasons.append(f"WARNING peak import {peak_short:.2f} kWh predicted")
    rt = rates_check(facts, today)
    if rt.get("looks_cosy") is False:
        reasons.append("published rates do not look like Cosy; Cosy clock windows used")
    reasons.insert(0, _headline(out_wins, gate_off, today, sell_win))
    meta = {
        "strategy": "cosy",
        "source": "cosy_policy",
        "path": "policy",
        "architecture": "v2",
        "tariff": dict(tariff),
        "cosy_rates_today": rt,
        "cosy_rates_tomorrow": rates_check(facts, today + timedelta(days=1)),
        "cosy_windows": [{
            "name": w.name, "start": w.start.isoformat(), "end": w.end.isoformat(),
            "covers_to": w.covers_to.isoformat(), "need_kwh": round(w.need_kwh, 3),
            "need_chain_kwh": round(w.need_chain_kwh, 3), "e_start_kwh": round(w.e_start_kwh, 3),
            "target_kwh": round(w.target_kwh, 3), "target_pct": round(100.0 * w.target_kwh / cap, 1),
            "boost_kwh": round(w.boost_kwh, 3),
            "max_add_kwh": round(w.max_add_kwh, 3), "feasible": w.feasible,
        } for w in wins],
        "cosy_topup": {k: _iso(v) for k, v in topup_meta.items()},
        "cosy_sell": {k: _iso(v) for k, v in sell.items()},
        "cosy_recheck_live": bool(topup_meta.get("recheck")),
        "cosy_walk": {"short_kwh": {k: round(v, 3) for k, v in final["short"].items()},
                      "peak_import_kwh": peak_short, "min_kwh": round(final["min_kwh"], 3),
                      "grid_charge_kwh": round(final["grid_charge_kwh"], 3)},
        "flux_load_carry": {k: _iso(v) for k, v in carry.items()},
        "flux_walk_load": _fx.walk_load(facts, now, load_ok=load_ok),
        "flux_limits": {"floor_pct": IDLE_FLOOR_PCT, "peak_floor_pct": PEAK_FLOOR_PCT,
                        "sizing_floor_pct": SIZING_FLOOR_PCT, "capacity_kwh": cap, "p_charge_kw": p_kw},
    }
    intent = _pol.Intent(mode="hold", sell=sell_win, charge=first, pending_charge=second,
                         keep_soc=keep_pct, reasons=reasons, ok=True, meta=meta)
    _pol._sync_mode(intent)
    intent.plan = _pol.plan_from_intent(intent)
    _pol.apply_dst_clip(intent, facts_in)
    _pol._reattach_live_windows(intent, facts_in)
    if topup_meta.get("recheck") and intent.charge is not None and intent.charge.kind in (KIND_BACKUP, KIND_CHEAP):
        intent.charge.end = _fx._hhmm(_at(today, TOPUP_END_M))  # recheck charge runs to 16:00 (writer: raise only)
    _pol._respect_charge_ceiling(intent)
    _pol._sync_mode(intent)
    intent.plan = _pol.plan_from_intent(intent)
    intent.plan["summary"] = " | ".join(reasons)[:240]
    intent.fingerprint = _pol.intent_fingerprint(intent)
    intent.plan.setdefault("meta", {})["intent_fingerprint"] = intent.fingerprint
    return intent


def _headline(out_wins: list, gate_off: bool, today: date, sell_win: Any = None) -> str:
    base = _headline_charge(out_wins, gate_off, today)
    if sell_win is not None:
        return (f"Cosy: sell {sell_win.start}-{sell_win.end} at the peak export price, keeping "
                f"{sell_win.keep_soc:.0f}% for the house until 22:00; " + base[len("Cosy: "):])
    return base


def _headline_charge(out_wins: list, gate_off: bool, today: date) -> str:
    if gate_off:
        return "Cosy: grid charging is switched off, so no charge is planned"
    parts = []
    for _t, w in out_wins[:3]:
        if w.kind == KIND_FLOOR:
            parts.append(f"hold {w.start}-{w.end} (house on the cheap rate)")
        elif w.kind == KIND_BACKUP:
            parts.append(f"top up {w.start}-16:00 to {w.soc_end:.0f}% for 16:00-22:00")
        else:
            end = "00:00" if w.end == EVENING_END_HHMM else w.end
            when = "" if w.date == today.isoformat() else " tomorrow"
            parts.append(f"charge {w.start}-{end}{when} to {w.soc_end:.0f}%")
    if not parts:
        return "Cosy: no grid charge needed; the battery covers the house until the next cheap window"
    return "Cosy: " + ", then ".join(parts) + "; no grid import 16:00-19:00"
