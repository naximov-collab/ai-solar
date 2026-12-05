"""Flux policy: pure decide(facts) -> Intent for Octopus Flux import.

Flux has three fixed local-time bands (region J, Oct 2026, inc VAT):
  02:00-05:00 cheap 16.34p | 16:00-19:00 peak 37.78p | otherwise day 27.06p
Export (Flux export): 4.77p | 30.64p | 11.23p.

Rules (owner, 20 Oct 2026, corrected the same evening):
  1. Grid charge in the cheap window 02:00-05:00. Fill the battery so it is as
     near 100% as possible at 16:00 (peak start), unless the day's sun would
     do it: the 05:00 target is the highest level whose walk 05:00-16:00 spills
     no PV (bisection; spill is monotone in the start level). Kind
     "flux_cheap", ceiling 100% (limits.py). Agile kinds keep 90/93.
  2. A daytime backup charge only to cover the 16:00-19:00 peak, in the day
     band, always ending by 16:00. Never inside 16:00-19:00.
  3. Peak export 16:00-19:00 from the battery, only when the export tariff is
     Flux export. The sell keeps enough for the house from 19:00 to the next
     02:00 on the cautious load (P75 floor path, load_high_kwh) at
     ETA_DISCHARGE, plus the 20% floor and a 1 kWh margin. Never after 19:00.
     Sized by the export power limit x 3 h x ETA_DISCHARGE (rails cap).
     Slot 5 (16:00-19:00, cap max(10, min(18, floor SOC))) and the clock times are not touched.
  4. Sustained extra load (21 Oct): when the meter shows the house running
     above the forecast over the last completed hours (two or more), that
     excess is carried at a flat rate until 19:00 instead of fading after 2 h.
     It is bounded by the P75 of the excess seen over the last 3 h and by
     CARRY_CAP_HH, so a one-off spike cannot buy a top-up. Only the walk
     moves; the expected-load figures are not rewritten.
  5. 20% floor (21 Oct; 22 Oct: the owner moved slot 5 to 16:00-19:00 and slot 6
     to start at 19:00): nothing may grid-charge 16:00-19:00 (slot 5 cap = peak floor
     18, never above SOC (floor), min 10; the owner 25 Oct),
     so the backup covers the peak to 19:00 (floor + margin at 19:00). From
     19:00, if the walk crosses the floor before the 02:00 charge, a
     "flux_floor" window holds the battery at floor+1 until 02:00: the slot
     cap is set to that level with stop mode "Time window", so the battery
     stops discharging and the house imports directly; the inverter only
     charges if the SOC is already below it. A crossing before 16:00 extends
     the backup (or holds the floor until 16:00 when no backup is due).
     Last night the battery fell to 12-13% at caps 10 and the inverter's own
     low-battery recharge pulled it back to 30% at ~6.8 kW, three times.

Prices behind the rules (region J, inc VAT):
  * A cheap kWh delivered to the house costs 16.34 / (eta_c * eta_d) = 19.7p,
    below the day rate and the peak, so storing it is always worth it.
  * A day-rate kWh through the battery costs 27.06 / 0.828 = 32.7p: it beats a
    37.78p peak import but loses to a 27.06p direct import after 19:00, so the
    backup covers the peak only. The price check uses published rates.
  * A peak export earns 30.64p x eta_d against 16.34 / eta_c refill + wear.

The Intent has the same shape as policy.decide(): rails and present need no
change; the writer only lets flux_cheap targets reach 100%.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, replace as dc_replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


_eff = _imp("efficiency")
_lim = _imp("limits")
_pol = _imp("policy")

ETA_CHARGE = _eff.ETA_CHARGE
ETA_DISCHARGE = _eff.ETA_DISCHARGE
ETA_ROUND_TRIP = _eff.ETA_ROUND_TRIP
# PV -> battery is not measured (the PV counter under-reads ~5%). Use the grid
# charge figure: it can only make the cheap charge a little larger, never short.
ETA_PV = ETA_CHARGE
# Measured 0.94-0.95 at 3-6 kW export (inverter-eff REPORT 3b). Option value only.
ETA_EXPORT_HIGH_POWER = 0.94

TZ = ZoneInfo("Europe/London")
CHEAP_START_M, CHEAP_END_M = 2 * 60, 5 * 60
PEAK_START_M, PEAK_END_M = 16 * 60, 19 * 60
# Backup lives in the day band and must end before the peak. Rails also block
# any charge touching 16:00-19:00 (slot 5 cap 10), so 16:00 is the hard end.
BACKUP_EARLIEST_M = CHEAP_END_M
BACKUP_END_M = PEAK_START_M
CHEAP_MARGIN_KWH = 1.0  # used for the meta "need to next 02:00" figure
SPILL_TOL_KWH = 0.05  # PV spill 05:00-16:00 we accept before charging less
SELL_RESERVE_MARGIN_KWH = 1.0
SELL_MIN_KWH = 0.5
BACKUP_MARGIN_KWH = 0.5
BACKUP_MIN_KWH = 0.5  # AC kWh of peak import worth acting on
# A running top-up (live flux_backup) is re-planned raise-only until 15:55;
# without one, no new top-up is booked after 15:30.
BACKUP_LIVE_LEAD_M = 5
BACKUP_NEW_LEAD_M = 30
FALLBACK_LOAD_KWH_HH = 0.3  # October median 14 kWh/day
KIND_CHEAP = "flux_cheap"
KIND_BACKUP = "flux_backup"
KIND_SELL = "sell"
KIND_FLOOR = "flux_floor"
# No grid charge may touch 16:00-19:00 (slot 5, 16:00-19:00 since 22 Oct; c5 holds the
# peak cap max(10, min(18, floor SOC)): never above SOC, the owner 25 Oct). Slot 6 starts at 19:00, so an evening hold can start at 19:00.
NO_CHARGE_END_M = PEAK_END_M
PEAK_FLOOR_PCT = float(getattr(_lim, "FLUX_PEAK_FLOOR_PCT", 18))  # 16:00-19:00 slot 5 cap
FLUX_FLOOR_PCT = float(getattr(_lim, "FLUX_FLOOR_PCT", 18))  # hold + idle caps outside the peak
EVENING_HOLD_PCT = float(getattr(_lim, "FLUX_EVENING_HOLD_PCT", 20))  # 19:00 -> 02:00 hold draws down to this (owner 2 Nov 2026)
FLOOR_MARGIN_PCT = 0.0  # 24 Oct 2026: holds sit exactly on the 18 % idle cap (was floor 20 + 1)
FLOOR_MIN_SHORT_KWH = 0.2  # AC kWh below the floor worth a hold window
# Sustained-load carry (rule 4).
CARRY_UNTIL_M = PEAK_END_M
CARRY_MIN_HH = 0.15  # kWh per half-hour (0.3 kW) above forecast before carrying
CARRY_CAP_HH = 1.25  # kWh per half-hour (2.5 kW) at most
CARRY_MIN_HOURS = 2.0  # completed metered hours needed for one reading
CARRY_HISTORY_S = 3 * 3600
_EXCESS_SEEN: list[tuple[float, float, float]] = []  # (epoch, kWh/HH) per decide, last 3 h
# Used only when a published rate is missing (Octopus API, region J, 20 Oct 2026).
DEFAULT_IMPORT_GBP = {"cheap": 0.163388, "day": 0.270612, "peak": 0.377835}
DEFAULT_EXPORT_GBP = {"cheap": 0.047689, "day": 0.112329, "peak": 0.306353}
_TOL = 1e-3


def band(minute_of_day: int) -> str:
    if CHEAP_START_M <= minute_of_day < CHEAP_END_M:
        return "cheap"
    if PEAK_START_M <= minute_of_day < PEAK_END_M:
        return "peak"
    return "day"


@dataclass
class Step:
    t: datetime  # local start
    frac: float  # share of the half-hour inside the walk
    load: float  # AC kWh
    pv: float  # AC kWh
    imp: float | None = None
    exp: float | None = None


@dataclass
class Walk:
    end_kwh: float
    min_kwh: float
    short: list[tuple[datetime, float]]  # (step start, AC kWh the floor could not cover)
    spill_kwh: float
    grid_charge_ac_kwh: float
    path: list[tuple[datetime, float]]

    def short_kwh(self, lo: datetime | None = None, hi: datetime | None = None) -> float:
        return sum(k for t, k in self.short if (lo is None or t >= lo) and (hi is None or t < hi))


def _local(ts: float) -> datetime:
    return datetime.fromtimestamp(float(ts), TZ)


def _at(day: date, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=TZ)


def _now(facts: Any) -> datetime:
    try:
        n = datetime.fromisoformat(str(facts.now_iso))
        return (n.replace(tzinfo=TZ) if n.tzinfo is None else n).astimezone(TZ)
    except (TypeError, ValueError, AttributeError):
        return datetime.now(TZ)


def _slot_load(s: Any) -> float:
    base = float(getattr(s, "load_kwh", 0.0) or 0.0)
    high = getattr(s, "load_high_kwh", None)
    try:
        return max(base, float(high)) if high is not None else base
    except (TypeError, ValueError):
        return base


def build_steps(facts: Any, start: datetime, end: datetime, *, load_ok: bool = True) -> list[Step]:
    """Half-hour steps from facts.slots covering [start, end).

    PV for the current half-hour is already pro-rated by facts.build_slots;
    load is pro-rated here. Past the slot horizon (tomorrow 24:00) the walk
    repeats the load from the same clock a day earlier, with no PV (night).
    """
    out: list[Step] = []
    now_f = _now(facts)
    by_clock: dict[tuple[int, int], float] = {}
    last_end = start
    for s in getattr(facts, "slots", None) or []:
        try:
            st = _local(s.start_utc)
        except (TypeError, ValueError, AttributeError):
            continue
        en = st + timedelta(minutes=30)
        load = _slot_load(s) if load_ok else FALLBACK_LOAD_KWH_HH
        by_clock[(st.hour, st.minute)] = load
        if en <= start or st >= end:
            continue
        lo, hi = max(st, start), min(en, end)
        frac = max(0.0, min(1.0, (hi - lo).total_seconds() / 1800.0))
        pv = float(getattr(s, "pv_exp_kwh", 0.0) or 0.0)
        # build_slots already pro-rated the half-hour that holds facts.now.
        if not (st <= now_f < en and lo == now_f):
            pv *= frac
        out.append(Step(lo, frac, load * frac, pv, getattr(s, "import_p", None), getattr(s, "export_p", None)))
        last_end = max(last_end, hi)
    t = last_end
    while t < end:
        load = by_clock.get((t.hour, t.minute), FALLBACK_LOAD_KWH_HH)
        out.append(Step(t, 1.0, load, 0.0, None, None))
        t = t + timedelta(minutes=30)
    out.sort(key=lambda x: x.t)
    return out


def peak_floor_kwh(cap_kwh: float) -> float:
    """16:00-19:00 the inverter stops the battery at the slot 5 cap
    min(PEAK_FLOOR_PCT, SOC): a battery already below 18 % just holds where it is (no grid
    charge, simulate never adds energy below the floor); the grid supplies the house."""
    return float(cap_kwh) * PEAK_FLOOR_PCT / 100.0


def simulate(
    steps: list[Step],
    start_kwh: float,
    *,
    cap_kwh: float,
    floor_kwh: float,
    p_charge_kw: float = 0.0,
    charge: tuple[datetime, datetime, float] | None = None,
) -> Walk:
    """Battery walk with measured efficiencies.

    House draw comes from the battery (/eta_d) down to the floor; below it the
    grid supplies (recorded as short). PV surplus charges (x eta_pv) to 100%,
    the rest spills. Inside a charge window (start, end, target) the grid
    feeds the house and the battery charges at P x eta_c to the target; at
    the target the writer closes the window and the walk discharges again.
    """
    e = float(start_kwh)
    mn = e
    peak_floor = min(float(floor_kwh), peak_floor_kwh(cap_kwh))
    short: list[tuple[datetime, float]] = []
    spill = 0.0
    grid_c = 0.0
    path: list[tuple[datetime, float]] = []
    for st in steps:
        net = st.load - st.pv
        in_chg = charge is not None and charge[0] <= st.t < charge[1] and e < charge[2] - _TOL
        if in_chg:
            add = min(max(0.0, p_charge_kw) * 0.5 * st.frac * ETA_CHARGE, charge[2] - e)
            e += add
            grid_c += add / ETA_CHARGE
            if net < 0:
                e += -net * ETA_PV
        elif net >= 0:
            draw = net / ETA_DISCHARGE
            fl = peak_floor if band(st.t.hour * 60 + st.t.minute) == "peak" else floor_kwh
            room = max(0.0, e - fl)
            if draw <= room + 1e-12:
                e -= draw
            else:
                short.append((st.t, (draw - room) * ETA_DISCHARGE))
                e = min(e, fl) if e > fl else e
        else:
            e += -net * ETA_PV
        if e > cap_kwh:
            spill += (e - cap_kwh) / ETA_PV
            e = cap_kwh
        mn = min(mn, e)
        path.append((st.t + timedelta(minutes=30 * st.frac), e))
    return Walk(e, mn, short, spill, grid_c, path)


def required_start_kwh(
    steps: list[Step],
    *,
    cap_kwh: float,
    floor_kwh: float,
    lo_t: datetime | None = None,
    hi_t: datetime | None = None,
) -> float | None:
    """Lowest start level whose walk never leans on the grid in [lo_t, hi_t).

    The walk is monotone in the start level, so bisection is exact to 1 Wh.
    None when even a full battery would not do it.
    """
    def ok(e0: float) -> bool:
        w = simulate(steps, e0, cap_kwh=cap_kwh, floor_kwh=floor_kwh)
        return w.short_kwh(lo_t, hi_t) <= _TOL

    lo0 = floor_kwh
    if steps and band(steps[0].t.hour * 60 + steps[0].t.minute) == "peak":
        lo0 = min(floor_kwh, peak_floor_kwh(cap_kwh))  # a walk from 16:00 may start at the peak floor
    if ok(lo0):
        return lo0
    if not ok(cap_kwh):
        return None
    lo, hi = lo0, cap_kwh
    while hi - lo > 0.001:
        mid = (lo + hi) / 2.0
        if ok(mid):
            hi = mid
        else:
            lo = mid
    return hi


def _avg_rate(facts: Any, start: datetime, end: datetime, key: str, default: float) -> float:
    vals = []
    for s in getattr(facts, "slots", None) or []:
        try:
            st = _local(s.start_utc)
        except (TypeError, ValueError, AttributeError):
            continue
        if start <= st < end:
            v = getattr(s, key, None)
            if v is not None:
                vals.append(float(v))
    return sum(vals) / len(vals) if vals else float(default)


def rates_check(facts: Any, day: date) -> dict[str, Any]:
    """Published import rates by band for one day, and whether they look like Flux."""
    out: dict[str, Any] = {}
    for name, (a, b) in (("cheap", (CHEAP_START_M, CHEAP_END_M)), ("peak", (PEAK_START_M, PEAK_END_M)),
                         ("day", (10 * 60, 12 * 60))):
        vals = []
        for s in getattr(facts, "slots", None) or []:
            try:
                st = _local(s.start_utc)
            except (TypeError, ValueError, AttributeError):
                continue
            m = st.hour * 60 + st.minute
            if st.date() == day and a <= m < b and getattr(s, "import_p", None) is not None:
                vals.append(float(s.import_p))
        out[name] = round(sum(vals) / len(vals), 5) if vals else None
    c, d, p = out.get("cheap"), out.get("day"), out.get("peak")
    out["looks_flux"] = None if None in (c, d, p) else bool(c < d < p)
    return out


def _hhmm(t: datetime) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def _pct_up(kwh: float, cap: float) -> int:
    return int(math.ceil(100.0 * float(kwh) / float(cap) - 1e-9))


def _window(start: datetime, end: datetime, kwh: float, soc_end: float, kind: str,
            avg: float, today: date) -> Any:
    return _pol.Window(
        start=_hhmm(start), end=_hhmm(end), date=start.date().isoformat(),
        kwh=round(max(0.0, kwh), 3), soc_end=float(soc_end), kind=kind,
        avg_import=round(float(avg), 5), day="today" if start.date() == today else "tomorrow",
    )


def _max_target_no_spill(steps: list[Step], lo: float, hi: float, *, cap: float,
                         floor_kwh: float) -> float:
    """Highest 05:00 level in [lo, hi] whose walk spills <= SPILL_TOL_KWH of PV."""
    def spill(e0: float) -> float:
        return simulate(steps, e0, cap_kwh=cap, floor_kwh=floor_kwh).spill_kwh
    if hi <= lo or spill(hi) <= SPILL_TOL_KWH:
        return max(lo, hi)
    if spill(lo) > SPILL_TOL_KWH:
        return lo
    a, b = lo, hi
    while b - a > 0.001:
        mid = (a + b) / 2.0
        if spill(mid) <= SPILL_TOL_KWH:
            a = mid
        else:
            b = mid
    return a


def reset_load_history() -> None:
    _EXCESS_SEEN.clear()


def _p75(vals: list[float]) -> float:
    v = sorted(vals)
    if not v:
        return 0.0
    k = 0.75 * (len(v) - 1)
    lo = int(math.floor(k))
    hi = min(len(v) - 1, lo + 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def measured_excess(facts: Any, now: datetime) -> dict[str, Any]:
    """House use above forecast, kWh per half-hour, over the completed metered hours.

    Preferred meter figure: load_forecast.recorded_3h (v2), the newest <= 3
    complete hours actually recorded, with its own start/end. Only those hours
    are compared with the forecast (23 Oct 2026: at 15:00 the 14:00 hour was
    not yet in the cached statistics, so 2.8 kWh was read as 13:00-15:00
    against a true 4.5 kWh, and the top-up was sized at 35 % not ~42 %).
    Fallback: last_3h_kwh, assumed to span [ceil_hour(now-3h), floor_hour(now)).
    The forecast is summed over the same span from facts.slots, so quiet night
    hours outside the span do not dilute the reading.
    """
    lf = (((getattr(facts, "ctx", None) or {}).get("surplus") or {}).get("load_forecast") or {})
    out: dict[str, Any] = {"excess_hh": None}
    rec = lf.get("recorded_3h") if isinstance(lf.get("recorded_3h"), dict) else None
    span = None
    if rec is not None:
        try:
            r0 = datetime.fromisoformat(str(rec["start"]))
            r1 = datetime.fromisoformat(str(rec["end"]))
            r0 = (r0.replace(tzinfo=TZ) if r0.tzinfo is None else r0).astimezone(TZ)
            r1 = (r1.replace(tzinfo=TZ) if r1.tzinfo is None else r1).astimezone(TZ)
            if r0 < r1 <= now + timedelta(minutes=1):
                span = (float(rec["kwh"]), r0, r1, "recorded_3h")
        except (KeyError, TypeError, ValueError):
            span = None
    if span is None:
        try:
            actual = float(lf.get("last_3h_kwh"))
        except (TypeError, ValueError):
            out["why"] = "no_meter"
            return out
        cut = now - timedelta(hours=3)
        s0 = cut.replace(minute=0, second=0, microsecond=0)
        if s0 < cut:
            s0 += timedelta(hours=1)
        s1 = now.replace(minute=0, second=0, microsecond=0)
        span = (actual, s0, s1, "last_3h")
    actual, s0, s1, meter = span
    hours = (s1 - s0).total_seconds() / 3600.0
    out.update({"span": f"{_hhmm(s0)}-{_hhmm(s1)}", "hours": hours, "actual_kwh": round(actual, 3),
                "meter": meter})
    if hours < CARRY_MIN_HOURS - _TOL:
        out["why"] = "span_too_short"
        return out
    fc = 0.0
    seen = 0
    for sl in getattr(facts, "slots", None) or []:
        try:
            st = _local(sl.start_utc)
        except (TypeError, ValueError, AttributeError):
            continue
        if s0 <= st < s1:
            fc += float(getattr(sl, "load_kwh", 0.0) or 0.0)
            seen += 1
    if seen < int(round(hours * 2)):
        out["why"] = "forecast_gap"
        return out
    out["forecast_kwh"] = round(fc, 3)
    out["excess_hh"] = round((actual - fc) / (hours * 2.0), 4)
    out["level_hh"] = round(actual / (hours * 2.0), 4)
    return out


def load_carry(facts: Any, now: datetime, *, record: bool = True) -> dict[str, Any]:
    """Excess (kWh/HH) to carry in today's walk until 19:00 (rule 4), or 0.

    The carry is P75-bounded over the last 3 h of plans, capped at
    CARRY_CAP_HH, and a slot is never raised above the measured house level
    (level_hh, also P75-bounded): a quiet forecast hour cannot inflate an
    already-busy forecast afternoon, and one spike cannot over-buy.
    """
    m = measured_excess(facts, now)
    x = m.get("excess_hh")
    ts = now.timestamp()
    if record and x is not None:
        if not _EXCESS_SEEN or abs(_EXCESS_SEEN[-1][0] - ts) > 60:
            _EXCESS_SEEN.append((ts, float(x), float(m.get("level_hh") or 0.0)))
        _EXCESS_SEEN[:] = [r for r in _EXCESS_SEEN if ts - r[0] <= CARRY_HISTORY_S and r[0] <= ts + 1]
    out = {**m, "carry_hh": 0.0, "until": None}
    if x is None:
        return out
    if x < CARRY_MIN_HH:
        out["why"] = "below_threshold"
        return out
    rows = [r for r in _EXCESS_SEEN if ts - r[0] <= CARRY_HISTORY_S] or [(ts, float(x), float(m.get("level_hh") or 0.0))]
    vals = [r[1] for r in rows]
    bound = _p75(vals) if len(vals) >= 2 else float(x)
    carry = max(0.0, min(float(x), bound, CARRY_CAP_HH))
    lv = float(m.get("level_hh") or 0.0)
    level = min(lv, _p75([r[2] for r in rows]) if len(rows) >= 2 else lv)
    if carry < CARRY_MIN_HH:
        out["why"] = "p75_below_threshold"
        return out
    until = _at(now.date(), CARRY_UNTIL_M)
    if now >= until:
        out["why"] = "after_19:00"
        return out
    out.update({"carry_hh": round(carry, 4), "level_cap_hh": round(level, 4), "until": until,
                "p75_hh": round(bound, 4), "samples": len(vals), "why": "sustained_excess"})
    return out


def _with_carry(facts: Any, now: datetime, carry: dict[str, Any]) -> Any:
    """Copy of facts whose walk load (load_high_kwh) carries the excess to 19:00."""
    c = float(carry.get("carry_hh") or 0.0)
    lvl = float(carry.get("level_cap_hh") or 0.0)
    until = carry.get("until")
    if c <= 0 or until is None:
        return facts
    out = copy.copy(facts)
    slots = []
    slot0 = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
    for sl in getattr(facts, "slots", None) or []:
        n = dc_replace(sl)
        try:
            st = _local(sl.start_utc)
        except (TypeError, ValueError, AttributeError):
            slots.append(n)
            continue
        if slot0 <= st < until:
            n.load_high_kwh = round(max(_slot_load(sl), min(float(sl.load_kwh or 0.0) + c, lvl)), 4)
        slots.append(n)
    out.slots = slots
    return out


def plan_cheap(facts: Any, now: datetime, *, cap: float, floor_kwh: float, ceil_kwh: float,
               p_kw: float, pv_ok: bool, load_ok: bool) -> dict[str, Any]:
    """02:00-05:00 charge: time-bound, the whole window to the ceiling (100 %).

    the owner 25 Oct 2026: "2-5 charge should be time bound, not % bound to enable max SOC
    charge at cheap rate". The target is the ceiling (as much as the window can add),
    never lowered for a sunny day (was: highest 05:00 level whose walk to 16:00 wastes
    no PV); the writer runs it in "Time window" mode, so it ends at 05:00 by the clock.
    `pv_offset_target_kwh` keeps the old sunny-day figure for display only.
    """
    today = now.date()
    now_m = now.hour * 60 + now.minute
    d = today if now_m < CHEAP_END_M else today + timedelta(days=1)
    w_start, w_end = _at(d, CHEAP_START_M), _at(d, CHEAP_END_M)
    p16 = _at(d, PEAK_START_M)
    next_start = _at(d + timedelta(days=1), CHEAP_START_M)
    if now >= w_start:
        e_start = float(facts.energy_kwh or 0.0)
        hours = max(0.0, (w_end - now).total_seconds() / 3600.0)
    else:
        lead = build_steps(facts, now, w_start, load_ok=load_ok)
        if not pv_ok:
            for st in lead:
                st.pv = 0.0
        e_start = simulate(lead, float(facts.energy_kwh or 0.0), cap_kwh=cap, floor_kwh=floor_kwh).end_kwh
        hours = (w_end - w_start).total_seconds() / 3600.0
    after = build_steps(facts, w_end, next_start, load_ok=load_ok)
    if not pv_ok:
        for st in after:
            st.pv = 0.0
    to16 = [s for s in after if s.t < p16]
    max_batt = p_kw * hours * ETA_CHARGE
    reach = min(ceil_kwh, e_start + max_batt)
    lo = max(e_start, floor_kwh)
    pv_target = _max_target_no_spill(to16, lo, reach, cap=cap, floor_kwh=floor_kwh) if reach > lo else e_start
    target = max(e_start, reach)  # time-bound: as full as the window can make it
    need = required_start_kwh(after, cap_kwh=cap, floor_kwh=floor_kwh)
    kwh = max(0.0, min(target - e_start, max_batt))
    e05 = e_start + kwh
    avg = _avg_rate(facts, w_start, w_end, "import_p", DEFAULT_IMPORT_GBP["cheap"])
    sim = simulate(after, e05, cap_kwh=cap, floor_kwh=floor_kwh)
    e16 = e05
    for t, e in sim.path:
        if t <= p16:
            e16 = e
    sim16 = simulate(to16, e05, cap_kwh=cap, floor_kwh=floor_kwh)
    return {
        "date": d, "start": w_start, "end": w_end, "next_start": next_start,
        "e_start_kwh": round(e_start, 3), "need_05_kwh": None if need is None else round(need, 3),
        "feasible_under_cap": need is not None, "target_kwh": round(target, 3), "kwh": round(kwh, 3),
        "max_batt_kwh": round(max_batt, 3), "avg_import": avg,
        "sized_by": "window_power" if reach < ceil_kwh - _TOL else "ceiling",
        "pv_offset_target_kwh": round(pv_target, 3), "time_bound": True, "hours": round(hours, 3),
        "e16_kwh": round(e16, 3), "soc16_pct": round(100.0 * e16 / cap, 1),
        "spill_to16_kwh": round(sim16.spill_kwh, 3),
        "after_short_kwh": round(sim.short_kwh(), 3), "after_spill_kwh": round(sim.spill_kwh, 3),
        "after_min_kwh": round(sim.min_kwh, 3), "after_steps": after,
        "e_at_05_kwh": round(e05, 3),
    }


def live_backup(facts: Any, now: datetime) -> dict[str, Any] | None:
    """The running top-up (WriterState kind flux_backup, helper on, ends 16:00), or None."""
    pin = (getattr(facts, "live_windows", None) or {}).get("charge") or {}
    if not pin.get("helper_on") or str(pin.get("owned_kind") or "") != KIND_BACKUP:
        return None
    today = now.date()
    end = _at(today, BACKUP_END_M)
    if str(pin.get("end") or "")[:5] != _hhmm(end):
        return None
    if pin.get("date") and str(pin.get("date"))[:10] != today.isoformat():
        return None
    try:
        h, m = (int(x) for x in str(pin.get("start") or "")[:5].split(":"))
        target = float(pin.get("target"))
    except (TypeError, ValueError):
        return None
    start = _at(today, h * 60 + m)
    if not (start <= now < end) or start < _at(today, BACKUP_EARLIEST_M):
        return None
    return {"start": start, "end": end, "target_pct": target}


def backup_raise_only(backup: dict[str, Any], live: dict[str, Any] | None, facts: Any, now: datetime,
                      *, cap: float, ceil_kwh: float) -> dict[str, Any]:
    """A running top-up may only be raised, never cut, and is held to 16:00.

    The live window (start..16:00) stays; its target is max(live, new plan).
    A plan that would book less, nothing, or is past 15:55 keeps the live target.
    """
    if live is None:
        return backup
    b = dict(backup)
    live_pct = float(live["target_pct"])
    live_kwh = min(ceil_kwh, cap * live_pct / 100.0)
    new_kwh = float(b.get("target_kwh") or 0.0) if b.get("needed") else 0.0
    b["why_plan"] = b.get("why")
    b["live_target_pct"] = live_pct
    if new_kwh > live_kwh + _TOL:
        b["raise_only"] = "raised"
        b["soc_end_pct"] = max(live_pct, float(_pct_up(new_kwh, cap)))
        b["why"] = "live_top_up_raised"
    else:
        b["raise_only"] = "kept_live_target"
        b["target_kwh"] = round(live_kwh, 3)
        b["soc_end_pct"] = live_pct
        b["why"] = "live_top_up_hold"
    e0 = float(facts.energy_kwh or 0.0)
    tgt = max(live_kwh, new_kwh)
    b.update({
        "needed": True, "start": live["start"], "end": live["end"],
        "e_start_kwh": round(e0, 3), "kwh": round(max(0.0, tgt - e0), 3),
        "avg_import": b.get("avg_import") or _avg_rate(facts, live["start"], live["end"], "import_p",
                                                       DEFAULT_IMPORT_GBP["day"]),
    })
    return b


def plan_backup(facts: Any, now: datetime, *, cap: float, floor_kwh: float, ceil_kwh: float,
                p_kw: float, pv_ok: bool, load_ok: bool, live: dict[str, Any] | None = None) -> dict[str, Any]:
    """Day-band top-up, ending by 16:00, that keeps the battery covering
    today's 16:00-19:00 peak with the floor (+ margin) left at 19:00.

    Nothing may grid-charge 16:00-19:00 (slot 5), so a peak crossing can only
    be prevented before 16:00. In the peak the battery may run down to the
    slot 5 cap (PEAK_FLOOR_PCT, 18%); below it the house imports at the peak
    rate, so the top-up is sized to the peak floor + BACKUP_MARGIN_KWH. From 19:00 slot 6 can hold the floor, so the
    top-up no longer covers 19:00-20:00. Priced: day / eta_rt must beat the
    peak import.
    """
    today = now.date()
    now_m = now.hour * 60 + now.minute
    out: dict[str, Any] = {"needed": False}
    lead = BACKUP_LIVE_LEAD_M if live else BACKUP_NEW_LEAD_M
    if not (BACKUP_EARLIEST_M <= now_m < BACKUP_END_M - lead):
        out["why"] = "outside_day_band"
        return out
    p_start, p_end = _at(today, PEAK_START_M), _at(today, PEAK_END_M)
    to_end = build_steps(facts, now, p_end, load_ok=load_ok)
    if not pv_ok:
        for st in to_end:
            st.pv = 0.0
    e0 = float(facts.energy_kwh or 0.0)
    base = simulate(to_end, e0, cap_kwh=cap, floor_kwh=floor_kwh)
    e16 = e0
    for t, e in base.path:
        if t <= p_start:
            e16 = e
    peak_short = base.short_kwh(p_start, p_end)
    out["peak_short_ac_kwh"] = round(peak_short, 3)
    out["e16_today_kwh"] = round(e16, 3)
    out["soc16_today_pct"] = round(100.0 * e16 / cap, 1)
    if peak_short < BACKUP_MIN_KWH:
        out["why"] = "peak_covered"
        return out
    peak_steps = [s for s in to_end if s.t >= p_start]
    need16 = required_start_kwh(peak_steps, cap_kwh=cap, floor_kwh=floor_kwh)
    target = ceil_kwh if need16 is None else min(ceil_kwh, need16 + BACKUP_MARGIN_KWH)
    end = _at(today, BACKUP_END_M)
    earliest = max(_at(today, BACKUP_EARLIEST_M),
                   now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0))
    start = end
    e_s = e0
    for n in range(1, 23):
        cand = end - timedelta(minutes=30 * n)
        if cand < earliest:
            break
        start = cand
        lead = [s for s in to_end if s.t < start]
        e_s = simulate(lead, e0, cap_kwh=cap, floor_kwh=floor_kwh).end_kwh
        avail = p_kw * max(0.0, (end - max(start, now)).total_seconds() / 3600.0) * ETA_CHARGE
        if target - e_s <= avail + _TOL:
            break
    if start >= end:
        out["why"] = "no_day_slot_left"
        return out
    avail = p_kw * max(0.0, (end - max(start, now)).total_seconds() / 3600.0) * ETA_CHARGE
    kwh = max(0.0, min(target - e_s, avail))
    day_p = _avg_rate(facts, start, end, "import_p", DEFAULT_IMPORT_GBP["day"])
    peak_p = _avg_rate(facts, p_start, p_end, "import_p", DEFAULT_IMPORT_GBP["peak"])
    via_batt = day_p / ETA_ROUND_TRIP
    out.update({
        "start": start, "end": end, "target_kwh": round(target, 3), "kwh": round(kwh, 3),
        "e_start_kwh": round(e_s, 3), "need_16_kwh": None if need16 is None else round(need16, 3),
        "avg_import": day_p, "peak_import": peak_p, "via_battery_gbp": round(via_batt, 5),
    })
    if kwh < 0.1:
        out["why"] = "target_already_met"
        return out
    if via_batt >= peak_p:
        out["why"] = "backup_not_worth_it"
        return out
    out["needed"] = True
    out["why"] = "peak_short"
    return out


def soc_checkpoints(walk: Walk, now: datetime, cap: float, *, backup: tuple | None,
                    nxt: datetime) -> dict[str, Any]:
    """Display only: the walk's battery level at the times the card names.

    The walk is the same one plan_floor uses (today's backup charge included,
    18 % Flux floor, no hold windows), so a hold shows as the floor here. Keys are
    battery kWh; a time already past is omitted. Never read by a decision.
    """
    def e_at(t: datetime) -> float | None:
        if t <= now:
            return None
        e = None
        for pt, pe in walk.path:
            if pt <= t + timedelta(seconds=1):
                e = pe
            else:
                break
        return None if e is None else round(e, 3)

    today = now.date()
    marks: dict[str, datetime] = {}
    if backup is not None:
        marks["backup_start"] = backup[0]
    for key, m in (("16:00", PEAK_START_M), ("19:00", PEAK_END_M)):
        t = _at(today, m)
        if t < nxt:
            marks[key] = t
    marks["02:00"] = nxt
    out: dict[str, Any] = {"cap_kwh": round(cap, 3), "next_cheap_start": nxt.isoformat()}
    for key, t in marks.items():
        e = e_at(t)
        if e is not None:
            out[key] = e
    out["min_kwh"] = round(walk.min_kwh, 3)
    return out


def walk_load(facts: Any, now: datetime, *, load_ok: bool) -> dict[str, Any]:
    """Display only: house kWh the Flux walk uses (cautious load, carry included)
    for the rest of today and for tomorrow. Same steps as every decision walk."""
    today = now.date()
    mid = _at(today + timedelta(days=1), 0)
    mid2 = _at(today + timedelta(days=2), 0)
    left = sum(s.load for s in build_steps(facts, now, mid, load_ok=load_ok))
    tom = sum(s.load for s in build_steps(facts, mid, mid2, load_ok=load_ok))
    return {"left_today_kwh": round(left, 2), "tomorrow_kwh": round(tom, 2), "source": "flux_walk"}


def plan_floor(facts: Any, now: datetime, *, cap: float, floor_kwh: float, floor_pct: float,
               pv_ok: bool, load_ok: bool, backup: dict[str, Any] | None = None) -> dict[str, Any]:
    """Rule 5: keep the battery off the floor until the next 02:00 charge.

    Walks now -> next 02:00 (with today's backup charge, if any) and finds
    where the battery would lean on the grid outside 16:00-19:00.
      * day (before 16:00): returns the HH the floor is first crossed, for
        decide() to pull the backup earlier or hold until 16:00;
      * evening (19:00 -> 02:00): a hold window every Flux night from 19:00
        (the slot 6 start; now, if later) to 02:00 at the SOC the battery has
        at 19:00, never below the Flux floor (18 %) (owner 25 Oct 2026; was: only
        when the floor is crossed, held at 18 %). soc_end = predicted 19:00 SOC
        (display); the writer sets the cap from the live SOC.
    """
    today = now.date()
    now_m = now.hour * 60 + now.minute
    out: dict[str, Any] = {"day": None, "evening": None}
    if CHEAP_START_M <= now_m < CHEAP_END_M:
        out["why"] = "inside_cheap_window"
        return out
    nxt = _at(today if now_m < CHEAP_START_M else today + timedelta(days=1), CHEAP_START_M)
    steps = build_steps(facts, now, nxt, load_ok=load_ok)
    if not pv_ok:
        for st in steps:
            st.pv = 0.0
    chg = None
    if backup and backup.get("needed"):
        chg = (backup["start"], backup["end"], backup["e_start_kwh"] + backup["kwh"])
    walk = simulate(steps, float(facts.energy_kwh or 0.0), cap_kwh=cap, floor_kwh=floor_kwh,
                    p_charge_kw=float(facts.p_charge_kw or 0.0), charge=chg)
    day_end = _at(today, PEAK_START_M) if now_m >= CHEAP_END_M else None
    ev_start = _at(today, NO_CHARGE_END_M) if now_m >= CHEAP_END_M else _at(today - timedelta(days=1), NO_CHARGE_END_M)
    day_short = [(t, k) for t, k in walk.short if day_end is not None and t < day_end and k > 1e-6]
    in_peak = sum(k for t, k in walk.short if day_end is not None and day_end <= t < ev_start)
    ev_short = [(t, k) for t, k in walk.short if t >= ev_start and k > 1e-6]
    out["soc_path"] = soc_checkpoints(walk, now, cap, backup=chg, nxt=nxt)
    out["short_day_ac_kwh"] = round(sum(k for _, k in day_short), 3)
    out["short_16_19_ac_kwh"] = round(in_peak, 3)
    out["short_evening_ac_kwh"] = round(sum(k for _, k in ev_short), 3)
    target = min(100.0, float(floor_pct) + FLOOR_MARGIN_PCT)
    slot0 = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
    if day_short and out["short_day_ac_kwh"] >= FLOOR_MIN_SHORT_KWH:
        first = day_short[0][0]
        st = max(slot0, first.replace(minute=(first.minute // 30) * 30) - timedelta(minutes=30))
        out["day"] = {"start": st, "end": day_end, "first_short": first, "soc_end": target}
    # Evening hold (owner 25 Oct 2026): every Flux night 19:00 -> 02:00 the battery holds
    # whatever SOC it has at 19:00 (never below 18 %), instead of running down to the floor.
    # The writer sets the cap from the live SOC when the hold goes live; soc_end here is
    # the predicted 19:00 SOC, for display only.
    if True:
        first = ev_short[0][0] if ev_short else None
        st = max(ev_start, slot0)
        # Keep a hold that is already running on its own start, so a replan
        # inside it composes the same window instead of parking a new one.
        lv = (getattr(facts, "live_windows", None) or {}).get("charge")
        lv = lv if isinstance(lv, dict) else (vars(lv) if lv is not None and hasattr(lv, "__dict__") else {})
        if lv.get("start") and str(lv.get("end") or "")[:5] == _hhmm(nxt) and lv.get("helper_on"):
            try:
                lh, lm = (int(x) for x in str(lv["start"])[:5].split(":"))
                lst = datetime.combine(now.date() if lh * 60 + lm <= now_m else now.date() - timedelta(days=1),
                                       datetime.min.time(), tzinfo=TZ).replace(hour=lh, minute=lm)
                if ev_start <= lst <= st:
                    st = lst
            except (TypeError, ValueError):
                pass
        if st < nxt:
            # A hold holds where it is (cap = live SOC, never above it); it only
            # grid-charges when SOC is below 18 (slot 1 from 00:00 if time6on is off).
            e_st = float(facts.energy_kwh or 0.0)
            for t, e in walk.path:
                if t <= st:
                    e_st = e
            ev_end = min(EVENING_HOLD_PCT, max(float(floor_pct), float(math.floor(100.0 * e_st / cap + 1e-6))))
            out["evening"] = {"start": st, "end": nxt, "first_short": first, "soc_end": ev_end,
                              "import_kwh": out["short_evening_ac_kwh"]}
    out["why"] = "floor_hold" if (out["day"] or out["evening"]) else "floor_ok"
    return out


def plan_peak_sell(facts: Any, now: datetime, *, cap: float, floor_kwh: float, pv_ok: bool,
                   load_ok: bool, tariff: dict[str, Any] | None, gates: dict[str, Any] | None,
                   backup: dict[str, Any] | None = None) -> dict[str, Any]:
    """Today's 16:00-19:00 battery export, keeping the house covered to 02:00.

    keep = floor + sum(cautious load 19:00 -> next 02:00, net of PV) / eta_d
           + SELL_RESERVE_MARGIN_KWH                      (never below the floor)
    sell = min(E(16:00 or now) - house draw in the sell window - keep,
               p_export x hours x eta_d)                 (battery kWh)
    Enabled only when the export tariff is Flux export, the export gate is
    not off, the margin is positive and the sell is at least SELL_MIN_KWH.
    """
    today = now.date()
    out: dict[str, Any] = {"enabled": False}
    p_start, p_end = _at(today, PEAK_START_M), _at(today, PEAK_END_M)
    next02 = _at(today + timedelta(days=1), CHEAP_START_M)
    exp_fam = str((tariff or {}).get("export_family") or "unknown")
    out["export_family"] = exp_fam
    out["export_code"] = (tariff or {}).get("export_code")
    if now >= p_end:
        out["why"] = "after_19:00_no_sell"
        return out
    start = max(p_start, now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0))
    # Battery level at the sell start (today's walk, with today's backup if any).
    lead = build_steps(facts, now, start, load_ok=load_ok) if start > now else []
    if not pv_ok:
        for st in lead:
            st.pv = 0.0
    chg = None
    if backup and backup.get("needed"):
        chg = (backup["start"], backup["end"], backup["e_start_kwh"] + backup["kwh"])
    e0 = float(facts.energy_kwh or 0.0)
    e_s = simulate(lead, e0, cap_kwh=cap, floor_kwh=floor_kwh, p_charge_kw=float(facts.p_charge_kw or 0.0),
                   charge=chg).end_kwh if lead else e0
    in_win = build_steps(facts, start, p_end, load_ok=load_ok)
    after = build_steps(facts, p_end, next02, load_ok=load_ok)
    if not pv_ok:
        for st in in_win + after:
            st.pv = 0.0
    house_in = sum(max(0.0, s.load - s.pv) for s in in_win) / ETA_DISCHARGE
    house_after = sum(max(0.0, s.load - s.pv) for s in after) / ETA_DISCHARGE
    keep = floor_kwh + house_after + SELL_RESERVE_MARGIN_KWH
    keep = min(cap, max(floor_kwh, keep))
    keep_pct = int(math.ceil(100.0 * keep / cap - 1e-9))
    p_exp = float(getattr(facts, "p_export_kw", 0.0) or 0.0)
    hours = max(0.0, (p_end - max(start, now)).total_seconds() / 3600.0)
    power_cap = p_exp * hours * ETA_DISCHARGE
    room = max(0.0, e_s - house_in - keep)
    kwh = max(0.0, min(room, power_cap))
    exp_peak = _avg_rate(facts, p_start, p_end, "export_p", DEFAULT_EXPORT_GBP["peak"])
    # Audit C7: the published rate of the cheap charge that refills what is sold.
    cheap_p = _avg_rate(facts, next02, next02 + timedelta(minutes=CHEAP_END_M - CHEAP_START_M),
                        "import_p", DEFAULT_IMPORT_GBP["cheap"])
    wear = float(getattr(_imp("trajectory"), "WEAR_GBP_PER_KWH", 0.03))
    margin = exp_peak * ETA_DISCHARGE - cheap_p / ETA_CHARGE - wear
    out.update({
        "start": start, "end": p_end, "e_start_kwh": round(e_s, 3),
        "house_in_window_batt_kwh": round(house_in, 3), "house_19_to_02_batt_kwh": round(house_after, 3),
        "keep_kwh": round(keep, 3), "keep_soc_pct": keep_pct, "power_cap_batt_kwh": round(power_cap, 3),
        "p_export_kw": p_exp, "kwh": round(kwh, 3), "export_peak_gbp": round(exp_peak, 5),
        "margin_gbp_per_batt_kwh": round(margin, 4), "value_gbp": round(kwh * margin, 3),
        "soc_end_pct": round(100.0 * max(keep, e_s - house_in - kwh) / cap, 1),
    })
    if exp_fam != "flux":
        out["why"] = f"export_not_flux({out['export_code']})"
        return out
    if (gates or {}).get("export_enabled") is False:
        out["why"] = "export_gate_off"
        return out
    if p_exp <= 0:
        out["why"] = "export_power_unknown"
        return out
    if margin <= 0:
        out["why"] = "export_not_worth_it"
        return out
    if kwh < SELL_MIN_KWH:
        out["why"] = "reserve_leaves_nothing_to_sell"
        return out
    out["enabled"] = True
    out["why"] = "peak_export"
    return out


def _headline(cheap_win: Any, backup_win: Any, gate_off: bool, today: date, sell_win: Any = None) -> str:
    """First reason: the plain-English 'why' the card shows."""
    base = _headline_charge(cheap_win, backup_win, gate_off, today)
    if sell_win is not None:
        return (f"Flux: sell {sell_win.start}-{sell_win.end} at the peak export price, keeping "
                f"{sell_win.keep_soc:.0f}% for the house until 02:00; " + base[len("Flux: "):])
    return base


def _headline_charge(cheap_win: Any, backup_win: Any, gate_off: bool, today: date) -> str:
    if gate_off:
        return "Flux: grid charging is switched off, so no charge is planned"
    def when(w: Any) -> str:
        return "this morning" if w.date == today.isoformat() else "tonight"
    if backup_win and cheap_win:
        return (f"Flux: top up {backup_win.start}-{backup_win.end} to {backup_win.soc_end:.0f}% so the "
                f"battery covers the 16:00-19:00 peak, then charge 02:00-05:00 {when(cheap_win)} "
                f"to {cheap_win.soc_end:.0f}%")
    if backup_win:
        return (f"Flux: top up {backup_win.start}-{backup_win.end} to {backup_win.soc_end:.0f}% so the "
                f"battery covers the 16:00-19:00 peak")
    if cheap_win:
        return (f"Flux: charge 02:00-05:00 {when(cheap_win)} to {cheap_win.soc_end:.0f}%, "
                f"so the battery is as full as it can be at 16:00; no charging 16:00-19:00")
    return "Flux: no grid charge needed; the sun fills the battery by 16:00"


def decide(facts: Any, *, tariff: dict[str, Any] | None = None) -> Any:
    if not getattr(facts, "soc_valid", True):
        return _pol.hold_intent(
            (facts.ctx or {}).get("battery", {}).get("soc_deferred_reason") or "soc_unusable",
            facts=facts, ok=True,
        )
    if tariff is None:
        try:
            tariff = _imp("tariff").detect((getattr(facts, "ctx", None) or {}).get("tariff") or {})
        except Exception:  # noqa: BLE001 - detection is advisory here; no sell without it
            tariff = {}
    now = _now(facts)
    today = now.date()
    cap = float(facts.capacity_kwh or 32.0)
    floor_pct = FLUX_FLOOR_PCT  # Flux: 18 % everywhere (idle caps hold it); was max(20, facts.floor_pct)
    # Export keep (rails I-floor) stays at the sell floor: the 18 % is a hold, not a sell-down level.
    keep_pct = max(float(getattr(_pol, "DRAIN_FLOOR_PCT", 20.0)), float(facts.floor_pct or 20.0))
    floor_kwh = cap * floor_pct / 100.0
    ceil_pct = _lim.charge_ceiling_pct(KIND_CHEAP)
    ceil_kwh = cap * ceil_pct / 100.0
    p_kw = float(facts.p_charge_kw or 0.0)
    reasons: list[str] = []
    pv_ok = str((facts.data_quality or {}).get("pv") or "") != "missing"
    if not pv_ok:
        reasons.append("pv_missing_assume_no_sun")
    load_ok = sum(float(getattr(s, "load_kwh", 0.0) or 0.0) for s in (facts.slots or [])) >= 1.0
    if not load_ok:
        reasons.append(f"load_missing_flat_{FALLBACK_LOAD_KWH_HH}kwh_hh")
    gate_off = (facts.gates or {}).get("charge_enabled") is False
    kw = dict(cap=cap, floor_kwh=floor_kwh, ceil_kwh=ceil_kwh, p_kw=p_kw, pv_ok=pv_ok, load_ok=load_ok)
    carry = load_carry(facts, now) if load_ok else {"carry_hh": 0.0, "why": "load_missing"}
    facts_in = facts
    facts = _with_carry(facts, now, carry)
    if float(carry.get("carry_hh") or 0.0) > 0:
        reasons.append(
            f"load carry +{2 * carry['carry_hh']:.2f} kW (<= {2 * carry['level_cap_hh']:.2f} kW) to 19:00 "
            f"(metered {carry.get('span')} excess {2 * carry['excess_hh']:.2f} kW)"
        )
    cheap = plan_cheap(facts, now, **kw)
    live_bk = live_backup(facts_in, now)
    backup = plan_backup(facts, now, **kw, live=live_bk)
    backup = backup_raise_only(backup, live_bk, facts, now, cap=cap, ceil_kwh=ceil_kwh)
    floor = plan_floor(facts, now, cap=cap, floor_kwh=floor_kwh, floor_pct=floor_pct,
                       pv_ok=pv_ok, load_ok=load_ok, backup=backup)
    cheap_win = None
    if cheap["hours"] > 0.0:
        # Time-bound (owner 25 Oct): always the whole 02:00-05:00 window at the ceiling
        # (100 %), even when the battery is already near full; stop mode "Time window".
        soc_end = ceil_pct
        cheap_win = _window(cheap["start"], cheap["end"], cheap["kwh"], soc_end, KIND_CHEAP,
                            cheap["avg_import"], today)
        reasons.append(
            f"cheap {cheap_win.start}-{cheap_win.end} {cheap_win.date} to {soc_end}% "
            f"({cheap['kwh']:.1f} kWh, need@05 {cheap['need_05_kwh']})"
        )
    else:
        reasons.append("cheap_charge_not_needed")
    # Switch-over guard (12 Nov 2026): tomorrow already on Cosy -> no Flux 02:00-05:00
    # charge tomorrow (02:00-04:00 is the Cosy standard rate).
    if cheap_win is not None and cheap_win.date != today.isoformat() and \
            str((tariff or {}).get("tomorrow_family") or "") == "cosy":
        reasons.append("cheap 02:00-05:00 skipped: tomorrow's tariff is Cosy")
        cheap_win = None
    backup_win = None
    if backup.get("needed"):
        soc_end = min(ceil_pct, _pct_up(backup["target_kwh"], cap))
        if backup.get("soc_end_pct") is not None:
            soc_end = min(ceil_pct, backup["soc_end_pct"])
        backup_win = _window(backup["start"], backup["end"], backup["kwh"], soc_end, KIND_BACKUP,
                             backup["avg_import"], today)
        reasons.append(
            f"backup {backup_win.start}-{backup_win.end} to {soc_end:.0f}% "
            f"(peak short {backup.get('peak_short_ac_kwh')} kWh)"
            + (f", running top-up {backup['raise_only'].replace('_', ' ')} (raise only)"
               if backup.get("raise_only") else "")
        )
    floor_win = None
    day = floor.get("day")
    if day and backup_win and day["start"] >= backup["start"]:
        day = None
    if day:
        # Hold at the floor from just before the day crossing up to the
        # backup (or 16:00): the house imports at day rate directly.
        d_end = backup["start"] if backup_win else day["end"]
        floor_win = _window(day["start"], d_end, 0.0, day["soc_end"], KIND_FLOOR,
                            _avg_rate(facts, day["start"], d_end, "import_p", DEFAULT_IMPORT_GBP["day"]), today)
        reasons.append(f"floor hold {floor_win.start}-{floor_win.end} at {day['soc_end']:.0f}% "
                       f"(floor first crossed {_hhmm(day['first_short'])})")
    ev = floor.get("evening")
    ev_win = None
    if ev:
        ev_win = _window(ev["start"], ev["end"], 0.0, ev["soc_end"], KIND_FLOOR,
                         _avg_rate(facts, ev["start"], ev["end"], "import_p", DEFAULT_IMPORT_GBP["day"]), today)
        reasons.append(f"evening hold {ev_win.start}-{ev_win.end} {ev_win.date}: battery supplies the house down to "
                       f"{EVENING_HOLD_PCT:.0f}% then holds ({ev['soc_end']:.0f}% planned cap; never below {FLUX_FLOOR_PCT:.0f}%), "
                       f"the house runs from the grid after that, no grid charge")
    if gate_off and (cheap_win or backup_win or floor_win or ev_win):
        reasons.append("charge_gate_off")
        cheap_win = backup_win = floor_win = ev_win = None
    wins = [(w_dt, w) for w_dt, w in (
        (day["start"] if day else None, floor_win),
        (backup["start"] if backup_win else None, backup_win),
        (ev["start"] if ev else None, ev_win),
        (cheap.get("start"), cheap_win),
    ) if w is not None and w_dt is not None]
    wins.sort(key=lambda x: x[0])
    first = wins[0][1] if wins else None
    second = wins[1][1] if len(wins) > 1 else None
    sell = plan_peak_sell(facts, now, cap=cap, floor_kwh=floor_kwh, pv_ok=pv_ok, load_ok=load_ok,
                          tariff=tariff, gates=facts.gates or {}, backup=backup if backup_win else None)
    sell_win = None
    if sell.get("enabled"):
        sell_win = _pol.Window(
            start=_hhmm(sell["start"]), end=_hhmm(sell["end"]), date=today.isoformat(),
            kwh=round(sell["kwh"], 3), soc_end=float(sell["soc_end_pct"]),
            keep_soc=float(max(keep_pct, sell["keep_soc_pct"])), kind=KIND_SELL,
            avg_import=round(float(sell["export_peak_gbp"]), 5), day="today",
        )
        reasons.append(f"sell {sell_win.start}-{sell_win.end} {sell['kwh']:.1f} kWh keep {sell_win.keep_soc:.0f}%")
    else:
        reasons.append(f"no_peak_sell:{sell.get('why')}")
    reasons.insert(0, _headline(cheap_win, backup_win, gate_off, today, sell_win))
    meta = {
        "strategy": "flux",
        "source": "flux_policy",
        "path": "policy",
        "architecture": "v2",
        "tariff": dict(tariff or {}),
        "flux_rates_today": rates_check(facts, today),
        "flux_rates_tomorrow": rates_check(facts, today + timedelta(days=1)),
        "flux_cheap": {k: (v.isoformat() if isinstance(v, (date, datetime)) else v)
                       for k, v in cheap.items() if k != "after_steps"},
        "flux_backup": {k: (v.isoformat() if isinstance(v, (date, datetime)) else v)
                        for k, v in backup.items()},
        "flux_sell": {k: (v.isoformat() if isinstance(v, (date, datetime)) else v)
                      for k, v in sell.items()},
        "flux_floor": {k: ({kk: (vv.isoformat() if isinstance(vv, (date, datetime)) else vv)
                            for kk, vv in v.items()} if isinstance(v, dict) else v)
                       for k, v in floor.items()},
        "flux_load_carry": {k: (v.isoformat() if isinstance(v, (date, datetime)) else v)
                            for k, v in carry.items()},
        "flux_walk_load": walk_load(facts, now, load_ok=load_ok),
        "flux_limits": {"floor_pct": floor_pct, "peak_floor_pct": PEAK_FLOOR_PCT, "ceiling_pct": ceil_pct, "capacity_kwh": cap,
                        "p_charge_kw": p_kw},
    }
    intent = _pol.Intent(
        mode="hold", sell=sell_win, charge=first, pending_charge=second,
        keep_soc=keep_pct, reasons=reasons, ok=True, meta=meta,
    )
    _pol._sync_mode(intent)
    intent.plan = _pol.plan_from_intent(intent)
    _pol.apply_dst_clip(intent, facts_in)
    _pol._reattach_live_windows(intent, facts_in)
    _pol._respect_charge_ceiling(intent)
    _pol._sync_mode(intent)
    intent.plan = _pol.plan_from_intent(intent)
    intent.plan["summary"] = " | ".join(reasons)[:240]
    intent.fingerprint = _pol.intent_fingerprint(intent)
    intent.plan.setdefault("meta", {})["intent_fingerprint"] = intent.fingerprint
    return intent
