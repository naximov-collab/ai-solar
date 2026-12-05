"""v2 Policy — pure decide(facts) → Intent.

Live decide() builds Intent from the walk (windows_from_need /
windows_from_sellable) plus D-rule veto/reshape. Dual-slot is a second
walk window, not plan-dict chess. intent_from_plan is test-only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

try:
    from ai_solar.efficiency import ETA_CHARGE, ETA_DISCHARGE, ETA_ROUND_TRIP
except ImportError:  # pragma: no cover - test load
    try:
        from efficiency import ETA_CHARGE, ETA_DISCHARGE, ETA_ROUND_TRIP
    except ImportError:
        from live_efficiency import ETA_CHARGE, ETA_DISCHARGE, ETA_ROUND_TRIP

try:
    from ai_solar.limits import (
        CHARGE_CEILING_PCT, FILL_CEILING_PCT, charge_ceiling_pct, room_to_ceiling_kwh, soc_end_pct,
    )
except ImportError:  # pragma: no cover - test load
    try:
        from limits import (
            CHARGE_CEILING_PCT, FILL_CEILING_PCT, charge_ceiling_pct, room_to_ceiling_kwh, soc_end_pct,
        )
    except ImportError:
        from live_limits import (
            CHARGE_CEILING_PCT, FILL_CEILING_PCT, charge_ceiling_pct, room_to_ceiling_kwh, soc_end_pct,
        )

TZ = ZoneInfo("Europe/London")
DRAIN_FLOOR_PCT = 20.0
# Ceilings live in limits.py so policy and rails cannot drift apart.
CHARGE_CEILING = CHARGE_CEILING_PCT
# Fill kinds only (fill_bridge / d18_refill). General headroom stops here.
FILL_CEILING = FILL_CEILING_PCT
# P9-05 kept 2026-09-14: Aug 22 00:05 CF SOC was 25.18%. Trip-order alone
# fails G2. Do not raise; do not delete without a closed-loop G2 pass.
SOONEST_COVER_PCT = 25.2
# P9-02 2026-09-14 closed-loop: uncapped → h<20 11 vs 7; 6.0 → 9 vs 7.
# 4.0 is the largest cap that holds G2. Chooser candidates replace this (P9-04).
D17_SELL_CAP = 4.0
# Pre-emptive D30 lift until the owned fill: one HH, never the weather hole.
D30_UNTIL_FILL_CAP = 0.5
# Forecast-short correction (owner 18 Sep): next-slot only when observed
# load/PV error is material and the cheap residual is too far. Not a strategy.
FORECAST_SHORT_KWH = 0.4
NEXT_SLOT_CHEAP_FAR_MIN = 90
# Live default on (P9-04 G15). Replay overwrites from --chooser.
CHOOSER_ENABLED = True
# Sell reserve, sell caps, morning top-up, and the trough haircut were
# fitted on a 32 kWh pack. _pack_kwh scales them to facts.capacity_kwh.
_FIT_PACK_KWH = 32.0
SELL_RESERVE_KWH = 2.0
SELL_CAP_EVENING_KWH = 4.7
SELL_CAP_DAY_KWH = 7.0
EARLY_CHARGE_TOPUP_KWH = 0.35
MORNING_TROUGH_HAIRCUT_KWH = 1.7

try:
    from ai_solar.facts import Facts, DRAIN_FLOOR_PCT as _FP
except ImportError:  # pragma: no cover - test load
    try:
        from facts import Facts, DRAIN_FLOOR_PCT as _FP
    except ImportError:
        from live_facts import Facts, DRAIN_FLOOR_PCT as _FP
        DRAIN_FLOOR_PCT = _FP


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


@dataclass
class Window:
    start: str
    end: str
    date: str
    kwh: float = 0.0
    soc_end: float | None = None
    keep_soc: float | None = None
    kind: str = ""
    avg_import: float | None = None
    day: str = "today"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Intent:
    mode: str
    sell: Window | None = None
    charge: Window | None = None
    pending_charge: Window | None = None
    pending_later: Window | None = None
    keep_soc: float = DRAIN_FLOOR_PCT
    reasons: list[str] = field(default_factory=list)
    fingerprint: str = ""
    ok: bool = True
    plan: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "sell": self.sell.to_dict() if self.sell else None,
            "charge": self.charge.to_dict() if self.charge else None,
            "pending_charge": self.pending_charge.to_dict() if self.pending_charge else None,
            "pending_later": self.pending_later.to_dict() if self.pending_later else None,
            "keep_soc": self.keep_soc,
            "reasons": list(self.reasons),
            "fingerprint": self.fingerprint,
            "ok": self.ok,
            "meta": dict(self.meta),
        }


def intent_fingerprint(intent: Intent) -> str:
    blob = {
        "mode": intent.mode,
        "sell": None
        if not intent.sell
        else (intent.sell.start, intent.sell.end, intent.sell.date, round(intent.sell.kwh, 2)),
        "charge": None
        if not intent.charge
        else (
            intent.charge.start,
            intent.charge.end,
            intent.charge.date,
            round(intent.charge.kwh, 2),
            intent.charge.kind,
            intent.charge.soc_end,
        ),
        "keep": round(float(intent.keep_soc or 0), 1),
        "pending": None
        if not getattr(intent, "pending_charge", None)
        else (
            intent.pending_charge.start,
            intent.pending_charge.end,
            intent.pending_charge.date,
        ),
        "pending_later": None
        if not getattr(intent, "pending_later", None)
        else (
            intent.pending_later.start,
            intent.pending_later.end,
            intent.pending_later.date,
        ),
    }
    raw = json.dumps(blob, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _forecast_later_dearer(facts: Facts, now: datetime, window_gbp: Any) -> bool:
    ctx = getattr(facts, "ctx", None) or {}
    payload = ctx.get("agile_forecast") if isinstance(ctx, dict) else None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return False
    try:
        from ai_solar.agile_forecast import assess
    except ImportError:
        try:
            from agile_forecast import assess
        except ImportError:
            return False
    try:
        ceiling = float(window_gbp)
    except (TypeError, ValueError):
        return False
    return bool(assess(payload, now, window_gbp=ceiling).get("later_dearer"))


# Rev 78. Trough targets above the 20% floor when the next price is dearer.
# The floor slice still aims at 20%. These rungs are a separate buy.
LADDER_MILD_PCT = 25.0
LADDER_FIRM_PCT = 30.0
LADDER_MIN_KWH = 0.5


def _valley_on_day(tm: Any, slots: list[Any], now_utc: float, day: str) -> dict[str, Any] | None:
    """best_price_run for one day, with indexes into the full slot list."""
    picked = [(i, s) for i, s in enumerate(slots) if tm._slot_day(s) == day]
    if not picked:
        return None
    run = tm.best_price_run([s for _, s in picked], now_utc=now_utc)
    if not run:
        return None
    idxs = [i for i, _ in picked]
    out = dict(run)
    out["index"] = idxs[int(run["index"])]
    out["seed_index"] = idxs[int(run.get("seed_index") or run["index"])]
    return out


def _cheapest_offpeak_gbp(tm: Any, slots: list[Any], now_utc: float, day: str) -> float | None:
    """Cheapest remaining off-peak published import on ``day``. ≤0 is not a rung."""
    best: float | None = None
    for slot in slots:
        if tm._slot_day(slot) != day:
            continue
        if tm._slot_utc(slot) + 1.0 < now_utc:
            continue
        rate = tm._slot_import(slot)
        if rate is None or tm.in_peak_window(tm._slot_start_m(slot)):
            continue
        if float(rate) <= 1e-12:
            continue
        if best is None or float(rate) < best:
            best = float(rate)
    return best


def _forecast_payload(facts: Facts) -> dict | None:
    ctx = getattr(facts, "ctx", None) or {}
    payload = ctx.get("agile_forecast") if isinstance(ctx, dict) else None
    return payload if isinstance(payload, dict) else None


def _price_ladder_pct(facts: Facts, now: datetime, today_run: dict[str, Any]) -> float:
    """25% if the next price is ≥3p dearer, 30% if the day after stays dearer, else 20%."""
    if _published_le0(facts, now):
        return DRAIN_FLOOR_PCT
    try:
        trough = float(today_run.get("trough_import"))
    except (TypeError, ValueError):
        return DRAIN_FLOOR_PCT
    tm = _traj()
    if tm is None:
        return DRAIN_FLOOR_PCT
    payload = _forecast_payload(facts)
    if isinstance(payload, dict) and payload.get("ok"):
        try:
            from ai_solar.agile_forecast import assess
        except ImportError:
            try:
                from agile_forecast import assess
            except ImportError:
                assess = None
        if assess is not None and bool(assess(payload, now, window_gbp=trough).get("plunge")):
            return DRAIN_FLOOR_PCT
    slots = list(getattr(facts, "slots", None) or [])
    nxt = _cheapest_offpeak_gbp(tm, slots, now.timestamp(), "tomorrow")
    if nxt is None:
        try:
            from ai_solar.agile_forecast import tomorrow_optimistic_low
        except ImportError:
            try:
                from agile_forecast import tomorrow_optimistic_low
            except ImportError:
                tomorrow_optimistic_low = None
        if tomorrow_optimistic_low is not None:
            nxt = tomorrow_optimistic_low(payload, now)
    if nxt is None:
        return DRAIN_FLOOR_PCT
    wear = float(getattr(tm, "WEAR_GBP_PER_KWH", 0.03) or 0.03)
    if float(nxt) + 1e-12 < trough + wear:
        return DRAIN_FLOOR_PCT
    if _forecast_later_dearer(facts, now, trough):
        return LADDER_FIRM_PCT
    return LADDER_MILD_PCT


def _retarget_window(
    tm: Any,
    slots: list[Any],
    win: dict[str, Any],
    start_i: int,
    end_i: int,
) -> dict[str, Any]:
    chosen = slots[start_i : end_i + 1]
    end_m = tm._slot_start_m(chosen[-1]) + 30
    rates = [float(tm._slot_import(s) or 0.0) for s in chosen]
    end = "00:00" if end_m >= 24 * 60 else f"{end_m // 60:02d}:{end_m % 60:02d}"
    out = dict(win)
    out.update({
        "start": str(tm._slot_local(chosen[0]))[:5],
        "end": end,
        "day": str(win.get("day") or ""),
        "index": start_i,
        "n_hh": len(chosen),
        "avg_import": round(sum(rates) / len(rates), 5),
    })
    return out


def _extend_offpeak_back(
    tm: Any,
    slots: list[Any],
    win: dict[str, Any],
    buy: float,
    p_kw: float,
    now_utc: float,
) -> dict[str, Any]:
    """Lengthen today's window backward so the kWh fits before 16:00.

    The valley end stays put. A slot that has already started, a peak
    slot, or another day is not pulled in. The window never runs past 16:00.
    """
    hh_kwh = max(0.1, float(p_kw or 8.0) * 0.5 * ETA_CHARGE)
    n_need = max(1, int((float(buy) - 1e-9) / hh_kwh) + 1)
    n_have = max(1, int(win.get("n_hh") or 1))
    if n_have >= n_need:
        return win
    start = str(win.get("start") or "")[:5]
    day = str(win.get("day") or "")
    start_i = None
    for i, slot in enumerate(slots):
        if str(tm._slot_day(slot) or "") != day:
            continue
        if str(tm._slot_local(slot) or "")[:5] != start:
            continue
        start_i = i
        break
    if start_i is None:
        return win
    end_i = min(len(slots) - 1, start_i + n_have - 1)
    while (end_i - start_i + 1) < n_need and start_i > 0:
        prev = slots[start_i - 1]
        if str(tm._slot_day(prev) or "") != day:
            break
        if tm._slot_utc(prev) + 1.0 < now_utc:
            break
        if tm.in_peak_window(tm._slot_start_m(prev)):
            break
        if tm._slot_import(prev) is None:
            break
        start_i -= 1
    if end_i - start_i + 1 == n_have:
        return win
    chosen = slots[start_i : end_i + 1]
    end_m = tm._slot_start_m(chosen[-1]) + 30
    if end_m > 16 * 60 and end_m <= 20 * 60:
        return win
    return _retarget_window(tm, slots, win, start_i, end_i)


def _pull_start_before_trip(
    tm: Any,
    slots: list[Any],
    win: dict[str, Any],
    trip_i: int | None,
    now_utc: float,
) -> dict[str, Any]:
    """Start the same valley window early enough to arrive before the 20% trip.

    Off-peak slots only. A started slot or a 16:00–20:00 slot stops the pull.
    The valley end stays where it is.
    """
    if trip_i is None or win.get("index") is None:
        return win
    start_i = int(win["index"])
    trip_i = int(trip_i)
    if start_i <= trip_i:
        return win
    n_have = max(1, int(win.get("n_hh") or 1))
    end_i = min(len(slots) - 1, start_i + n_have - 1)
    day = str(win.get("day") or "")
    while start_i > trip_i:
        prev = slots[start_i - 1]
        if str(tm._slot_day(prev) or "") != day:
            break
        if tm._slot_utc(prev) + 1.0 < now_utc:
            break
        if tm.in_peak_window(tm._slot_start_m(prev)):
            break
        if tm._slot_import(prev) is None:
            break
        start_i -= 1
    if start_i == int(win["index"]):
        return win
    return _retarget_window(tm, slots, win, start_i, end_i)


def _open_live_slot_under_floor(
    tm: Any,
    slots: list[Any],
    win: dict[str, Any],
    energy: float,
    cap: float,
    now_utc: float,
) -> dict[str, Any]:
    """If the pack is already under 20%, include the half-hour that is open now.

    A slot that has started is otherwise left out, so the buy waits for the
    next valley seed while the pack keeps falling. 16:00–20:00 is not opened.
    """
    floor = float(cap or 32.0) * DRAIN_FLOOR_PCT / 100.0
    if energy + 1e-9 >= floor or win.get("index") is None:
        return win
    start_i = int(win["index"])
    n_have = max(1, int(win.get("n_hh") or 1))
    end_i = min(len(slots) - 1, start_i + n_have - 1)
    day = str(win.get("day") or "")
    live_i = None
    for i, slot in enumerate(slots):
        if str(tm._slot_day(slot) or "") != day:
            continue
        utc = float(tm._slot_utc(slot))
        if utc <= now_utc < utc + 1800:
            live_i = i
            break
    if live_i is None or live_i >= start_i:
        return win
    cursor = start_i
    while cursor > live_i:
        prev = slots[cursor - 1]
        if str(tm._slot_day(prev) or "") != day:
            break
        if tm.in_peak_window(tm._slot_start_m(prev)):
            break
        if tm._slot_import(prev) is None:
            break
        utc = float(tm._slot_utc(prev))
        contains_now = utc <= now_utc < utc + 1800
        if utc + 1.0 < now_utc and not contains_now:
            break
        cursor -= 1
    if cursor == start_i:
        return win
    return _retarget_window(tm, slots, win, cursor, end_i)


def _price_ladder_window(facts: Facts, now: datetime) -> dict[str, Any] | None:
    """Buy on today's cheap valley, sized until the next cheap valley.

    The buy holds the trough at 20% until that next valley, or at 25% or
    30% when the rung test passes. A later price that is cheaper, including
    a cheaper forecast, keeps the target at 20%. It does not cancel the buy.
    The forecast is not a charge clock.

    If the pack would cross 20% before the valley, the same window starts
    earlier through today's off-peak slots. It is not replaced by a whisker
    that only lasts until the valley. Once that valley has passed, a later
    tonight slot does not stand in for it while tomorrow is cheaper.
    """
    hz = (getattr(facts, "data_quality", None) or {}).get("horizon")
    if isinstance(hz, dict) and str(hz.get("state") or "") in ("unknown", "bad"):
        return None
    tm = _traj()
    if tm is None or not hasattr(tm, "best_price_run"):
        return None
    slots = list(getattr(facts, "slots", None) or [])
    now_utc = now.timestamp()
    today = _valley_on_day(tm, slots, now_utc, "today")
    if today is None:
        return None
    valley_i = int(today["index"])
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0) or 0.0)
    trip_i = tm.first_trip_index(
        slots,
        energy_kwh=energy,
        capacity_kwh=cap,
        floor_pct=DRAIN_FLOOR_PCT,
        now_utc=now_utc,
        until_index=valley_i,
        use_load_high=True,
    )
    try:
        trough_gbp = float(today.get("trough_import"))
    except (TypeError, ValueError):
        return None
    # Tomorrow can be the cheaper fill. Today's valley is then only the
    # bridge that has to land before the evening drain. Once that valley
    # has passed, a later tonight slot is not a recovery of the missed buy.
    tom_rate = _cheapest_offpeak_gbp(tm, slots, now_utc, "tomorrow")
    valley_start_m = int(tm._slot_start_m(slots[valley_i]))
    if (
        tom_rate is not None
        and float(tom_rate) + 1e-12 < trough_gbp
        and valley_start_m >= 16 * 60
    ):
        return None
    pct = _price_ladder_pct(facts, now, today)
    target = pct if pct > DRAIN_FLOOR_PCT + 1e-9 else DRAIN_FLOOR_PCT
    at_valley = tm.energy_before_index(
        slots, energy_kwh=energy, now_utc=now_utc, index=valley_i, use_load_high=True
    )
    at_expected = tm.energy_before_index(
        slots, energy_kwh=energy, now_utc=now_utc, index=valley_i, use_load_high=False
    )
    tom = _valley_on_day(tm, slots, now_utc, "tomorrow")
    if tom is not None and int(tom["index"]) > valley_i:
        until = int(tom["index"])
    else:
        until = next(
            (i for i, slot in enumerate(slots) if tm._slot_day(slot) == "tomorrow"),
            None,
        )
        if until is not None and int(until) <= valley_i:
            until = None
    trough = tm.trough_until_index(
        slots,
        energy_kwh=at_valley,
        now_utc=now_utc,
        from_index=valley_i,
        until_index=until,
        use_load_high=True,
    )
    trough_expected = tm.trough_until_index(
        slots,
        energy_kwh=at_expected,
        now_utc=now_utc,
        from_index=valley_i,
        until_index=until,
        use_load_high=False,
    )
    buy = max(0.0, cap * target / 100.0 - float(trough))
    buy_expected = max(0.0, cap * target / 100.0 - float(trough_expected))
    live_ceiling = buy >= buy_expected + 0.3
    buy = min(buy, _headroom_kwh(facts))
    if buy < LADDER_MIN_KWH:
        return None
    p_kw = float(getattr(facts, "p_charge_kw", 8.0) or 8.0)
    win = tm.fit_buy_to_trough(slots, today, buy, p_kw)
    win = _extend_offpeak_back(tm, slots, win, buy, p_kw, now_utc)
    win = _pull_start_before_trip(tm, slots, win, trip_i, now_utc)
    win = _open_live_slot_under_floor(tm, slots, win, energy, cap, now_utc)
    win["kwh"] = round(buy, 3)
    if target > DRAIN_FLOOR_PCT + 1e-9:
        win["ladder_pct"] = int(target)
        win["reason"] = f"price_ladder_{int(target)}"
        win["opportunity"] = False
    else:
        win["reason"] = "cheap_slot_fill"
        win["opportunity"] = True
    if live_ceiling:
        win["live_load_ceiling"] = True
    return win


def hold_intent(reason: str, *, facts: Facts | None = None, ok: bool = True) -> Intent:
    keep = DRAIN_FLOOR_PCT
    if facts is not None:
        keep = max(DRAIN_FLOOR_PCT, float(facts.floor_pct or DRAIN_FLOOR_PCT))
    plan = {
        "mode": "hold",
        "summary": reason,
        "why": reason,
        "export": {"enabled": False, "start": None, "end": None, "kwh": 0.0},
        "charge": {"enabled": False, "start": None, "end": None, "kwh": 0.0},
        "meta": {"path": "policy", "architecture": "v2", "source": "v2_policy"},
    }
    intent = Intent(
        mode="hold",
        keep_soc=keep,
        reasons=[reason],
        ok=ok,
        plan=plan,
        meta=plan["meta"],
    )
    intent.fingerprint = intent_fingerprint(intent)
    return intent


def _today(facts: Facts) -> date:
    try:
        return date.fromisoformat(facts.today)
    except ValueError:
        return datetime.now(TZ).date()


def _facts_now(facts: Facts) -> datetime:
    raw = getattr(facts, "now_iso", None)
    try:
        now = datetime.fromisoformat(str(raw))
        if now.tzinfo is None:
            now = now.replace(tzinfo=TZ)
        return now.astimezone(TZ)
    except (TypeError, ValueError):
        return datetime.now(TZ)


def _win_in_clock(win: Window | None, now: datetime) -> bool:
    """True when local now is inside win on its start calendar.

    Wrap morning is the next day after start. Tonight 23:30–06:00 dated
    today is not live at 00:10 the same morning — that fill has not
    started yet. Date-less windows inherit today.
    """
    if win is None:
        return False
    s = _mins_hh(getattr(win, "start", None))
    e = _mins_hh(getattr(win, "end", None))
    if s is None or e is None:
        return False
    now_m = now.hour * 60 + now.minute
    today = now.date().isoformat()
    on = str(getattr(win, "date", None) or today)[:10]
    if s <= e:
        if on == today and s <= now_m < e:
            return True
        # I16 00:00–end restamp dated yesterday is still this morning.
        if s == 0 and e <= 12 * 60 and now_m < e:
            try:
                return date.fromisoformat(on) + timedelta(days=1) == date.fromisoformat(
                    today
                )
            except ValueError:
                return False
        return False
    if on == today:
        return now_m >= s
    try:
        nxt = (date.fromisoformat(on) + timedelta(days=1)).isoformat()
    except ValueError:
        return now_m >= s or now_m < e
    return nxt == today and now_m < e


def _charge_kind(plan: dict[str, Any], sur: dict[str, Any]) -> str:
    meta = plan.get("meta") or {}
    _ = sur
    if meta.get("bms_floor_d30"):
        return "bms_slice"
    if meta.get("fill_bridge"):
        return "fill_bridge"
    if meta.get("arbitrage_mode"):
        return "d18_refill"
    if meta.get("weather_bridge_d28"):
        return "cover"
    return "hole"


def _weather_clip_keep_pct(facts: Facts) -> float | None:
    """Clip-end SOC on an owned D28, floored at overnight keep."""
    batt = (facts.ctx or {}).get("battery") or {}
    extras = getattr(facts, "extras", None) or {}
    traj = extras.get("trajectory") if isinstance(extras, dict) else None
    if not isinstance(traj, dict):
        traj = {}
    try:
        energy = float(batt.get("energy_kwh") or extras.get("energy_now_kwh") or 0.0)
        cap = float(batt.get("capacity_kwh") or facts.capacity_kwh or 32.0) or 32.0
    except (TypeError, ValueError):
        return None
    try:
        floor_kwh = float(
            extras.get("overnight_floor_kwh")
            if extras.get("overnight_floor_kwh") is not None
            else 0.0
        )
    except (TypeError, ValueError):
        floor_kwh = 0.0
    try:
        raw_clip = extras.get("sellable_clip_kwh")
        if raw_clip is None:
            raw_clip = traj.get("clip_overflow_kwh")
        raw_clip = float(raw_clip or 0.0)
    except (TypeError, ValueError):
        raw_clip = 0.0
    sellable = max(0.0, raw_clip)
    if floor_kwh > 0:
        sellable = min(sellable, max(0.0, energy - floor_kwh))
    end_energy = max(0.0, energy - sellable)
    if floor_kwh > 0:
        end_energy = max(end_energy, floor_kwh)
    if cap <= 0:
        return None
    return 100.0 * end_energy / cap


def _keep_from_plan(plan: dict[str, Any], facts: Facts) -> float:
    """Inverter export min_soc. Same order as v1 `actuator._keep_soc`.

    `export.soc_end_pct` is the projected pack after planned kWh — not the
    keep. Using it on D18 stops the sell at ~55% instead of until-cheap ~23%.
    """
    floor = max(DRAIN_FLOOR_PCT, float(facts.floor_pct or DRAIN_FLOOR_PCT))
    batt = (facts.ctx or {}).get("battery") or {}
    sur = facts.surplus or {}
    pb = sur.get("pv_balance") or {}
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    meta = plan.get("meta") or {}
    explicit = _f(exp.get("keep_soc_pct"))
    if explicit is not None:
        return max(floor, explicit)
    arb = bool(
        batt.get("arbitrage_mode")
        or meta.get("arbitrage_mode")
        or sur.get("arbitrage_mode")
        or (meta.get("mode_facts") or {}).get("d18_ok")
    )
    extras = getattr(facts, "extras", None) or {}
    hz = extras.get("horizon") if isinstance(extras, dict) else None
    if not isinstance(hz, dict):
        hz = (getattr(facts, "data_quality", None) or {}).get("horizon") or {}
    mf = extras.get("mode_facts") if isinstance(extras, dict) else None
    if not isinstance(mf, dict):
        mf = {}
    arb = bool(
        arb
        or mf.get("d18_ok")
        or (meta.get("mode_facts") or {}).get("d18_ok")
    )
    # Owned D28, not leftover v1 surplus weather_bridge_active.
    weather = (
        str(hz.get("state") or "") == "ok"
        and int(hz.get("days") or 0) > 0
        and str(hz.get("reason") or "") != "no_day_rows"
        and not bool(hz.get("p10_covers"))
    ) or bool(mf.get("d28"))
    if weather and not arb:
        clip = _weather_clip_keep_pct(facts)
        if clip is not None:
            return max(floor, clip)
    src = None
    if arb:
        src = (
            batt.get("arbitrage_keep_soc_pct")
            or pb.get("arbitrage_keep_soc_pct")
            or (sur.get("arbitrage") or {}).get("arbitrage_keep_soc_pct")
        )
    else:
        src = batt.get("post_export_target_soc_pct")
    if src is None:
        src = batt.get("hard_min_soc_pct")
    if src is None:
        return floor
    try:
        return max(floor, float(src))
    except (TypeError, ValueError):
        return floor


def _window_date(raw: Any, day: str, today: date) -> str:
    if raw:
        s = str(raw)[:10]
        try:
            date.fromisoformat(s)
            return s
        except ValueError:
            pass
    if str(day or "").lower() in ("tomorrow", "next", "next_day"):
        return (today + timedelta(days=1)).isoformat()
    return today.isoformat()


def _pending_fill_window(
    pending: dict[str, Any],
    *,
    today: date,
    day: str,
    default_date: str,
) -> Window:
    return Window(
        start=str(pending["start"])[:5],
        end=str(pending["end"])[:5],
        date=str(pending.get("date") or default_date)[:10],
        kwh=float(pending.get("kwh") or 0.0),
        soc_end=_f(pending.get("target") or pending.get("soc_end_pct")) or float(FILL_CEILING),
        kind="fill_bridge",
        avg_import=_f(pending.get("avg_rate") or pending.get("avg_rate_gbp")),
        day=day,
    )


def _place_side_slots(
    sell: Window | None,
    charge: Window | None,
    facts: Facts,
    *,
    pending_tomorrow: Window | None,
    pending_today: Window | None,
    reasons: list[str],
) -> tuple[Window | None, Window | None, Window | None, str]:
    """D29 dual-slot: second walk windows onto charge / pending / pending_later.

    Today fill beside cover; in-window fill wins charge; tomorrow ≤0 stays
    pending when today already occupies the charge slot.
    """
    mode = "hold"
    pending_win = None
    pending_later_win = None
    if pending_tomorrow:
        reasons.append("pending_tomorrow_fill")
        pending_win = pending_tomorrow
        if not charge:
            charge = pending_win
            pending_win = None
    if pending_today:
        reasons.append("pending_today_fill")
        today_win = pending_today
        if charge:
            chg_d = str(getattr(charge, "date", None) or "")[:10]
            fill_d = str(today_win.date or "")[:10]
            if fill_d and chg_d and fill_d < chg_d:
                pending_win = charge
                charge = today_win
            else:
                later_keep = pending_win
                now_f = _facts_now(facts)
                fill_live = _win_in_clock(today_win, now_f)
                chg_live = _win_in_clock(charge, now_f)
                if fill_live and not chg_live:
                    pending_win = charge
                    charge = today_win
                else:
                    pending_win = today_win
                if later_keep and (
                    str(getattr(later_keep, "start", "") or "")[:5]
                    != str(today_win.start or "")[:5]
                    or str(getattr(later_keep, "date", "") or "")[:10]
                    != str(today_win.date or "")[:10]
                ):
                    pending_later_win = later_keep
        elif pending_win:
            charge = today_win
        else:
            charge = today_win
    if sell and charge:
        mode = "export_and_charge"
    elif sell:
        mode = "export"
    elif charge:
        mode = "charge"
    return charge, pending_win, pending_later_win, mode


def intent_from_plan(plan: dict[str, Any], facts: Facts) -> Intent:
    """Test-only plan-dict → Intent adapter.

    Live decide() must not call this. Dual-slot tests that still build a
    v1 plan dict use it; production emits Intent from the walk.
    """
    sur = facts.surplus or {}
    today = _today(facts)
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    sell = None
    if exp.get("enabled") and exp.get("start") and exp.get("end"):
        sell = Window(
            start=str(exp["start"])[:5],
            end=str(exp["end"])[:5],
            date=_window_date(exp.get("date"), exp.get("day") or "today", today),
            kwh=float(exp.get("kwh") or 0.0),
            soc_end=_f(exp.get("soc_end_pct")),
            keep_soc=_f(exp.get("keep_soc_pct")),
            kind="sell",
            day="today",
        )
    charge = None
    if chg.get("enabled") and chg.get("start") and chg.get("end"):
        kind = _charge_kind(plan, sur)
        soc_end = _f(chg.get("soc_end_pct"))
        if soc_end is None:
            after = _f(exp.get("soc_end_pct"))
            if after is None:
                after = facts.soc_pct
            kwh = float(chg.get("kwh") or 0.0)
            cap = float(getattr(facts, "capacity_kwh", 0) or 0)
            if after is not None and cap > 0 and kwh > 0:
                start_kwh = cap * float(after) / 100.0
                soc_end = soc_end_pct(start_kwh, kwh, cap, kind)
        if soc_end is not None:
            soc_end = min(float(charge_ceiling_pct(kind)), float(soc_end))
        if soc_end is None and (
            kind == "fill_bridge"
            or kind == "d18_refill"
            or (
                _f(chg.get("avg_rate_gbp")) is not None
                and float(chg.get("avg_rate_gbp") or 1) <= 0
            )
        ):
            soc_end = float(charge_ceiling_pct(kind))
        elif soc_end is None and kind not in ("bms_slice",):
            soc_end = float(CHARGE_CEILING)
        charge = Window(
            start=str(chg["start"])[:5],
            end=str(chg["end"])[:5],
            date=_window_date(chg.get("date"), chg.get("day") or "today", today),
            kwh=float(chg.get("kwh") or 0.0),
            soc_end=soc_end,
            kind=kind,
            avg_import=_f(chg.get("avg_rate_gbp")),
            day=str(chg.get("day") or "today"),
        )
    reasons: list[str] = []
    why = plan.get("why") or plan.get("summary") or "hold"
    reasons.append(str(why)[:240])
    meta = dict(plan.get("meta") or {})
    meta["path"] = "policy"
    meta["architecture"] = "v2"
    meta["source"] = meta.get("source") or "v2_policy"
    raw_tom = meta.get("pending_tomorrow_fill")
    pending_tom = None
    if isinstance(raw_tom, dict) and raw_tom.get("start") and raw_tom.get("end"):
        try:
            tom = (today + timedelta(days=1)).isoformat()
        except TypeError:
            tom = str(raw_tom.get("date") or "")[:10]
        pending_tom = _pending_fill_window(
            raw_tom, today=today, day="tomorrow", default_date=tom
        )
    raw_tod = meta.get("pending_today_fill")
    pending_tod = None
    if isinstance(raw_tod, dict) and raw_tod.get("start") and raw_tod.get("end"):
        pending_tod = _pending_fill_window(
            raw_tod, today=today, day="today", default_date=today.isoformat()
        )
    charge, pending_win, pending_later_win, mode = _place_side_slots(
        sell,
        charge,
        facts,
        pending_tomorrow=pending_tom,
        pending_today=pending_tod,
        reasons=reasons,
    )
    keep = _keep_from_plan(plan, facts)
    if sell and sell.keep_soc is None:
        sell.keep_soc = keep
    plan = dict(plan)
    plan.setdefault("meta", {}).update(meta)
    intent = Intent(
        mode=mode,
        sell=sell,
        charge=charge,
        pending_charge=pending_win,
        pending_later=pending_later_win,
        keep_soc=keep,
        reasons=reasons,
        ok=True,
        plan=plan,
        meta=meta,
    )
    intent.fingerprint = intent_fingerprint(intent)
    return intent


def _f(val: Any, default: float | None = None) -> float | None:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def stamp_pending_tomorrow_fill(
    plan: dict[str, Any],
    ctx: dict[str, Any],
    *,
    now: datetime | None = None,
    facts: Facts | None = None,
) -> dict[str, Any]:
    """D29: tomorrow ≥4 HH ≤0 cluster → plan.meta pending fill."""
    now = now or datetime.now(TZ)
    today = now.date()
    if (plan.get("meta") or {}).get("pending_tomorrow_fill"):
        return plan
    facts = facts or _facts_from_ctx(ctx, now)
    if facts is None:
        return plan
    unpublished = bool(((facts.extras or {}).get("trajectory") or {}).get("unpublished_agile"))
    clusters = _le0_clusters(list(getattr(facts, "slots", None) or []), now.timestamp())
    tom = [c for c in clusters if _sday(c[0]) == "tomorrow" and len(c) >= 4]
    if unpublished or not tom:
        return plan
    batt = ctx.get("battery") or {}
    cap = float(batt.get("capacity_kwh") or 32.0) or 32.0
    energy = float(batt.get("energy_kwh") or 0)
    sold = float((plan.get("export") or {}).get("kwh") or 0)
    headroom = max(0.0, cap - max(0.0, energy - sold))
    if headroom < 0.5:
        return plan
    fill_win = _charge_win_from_need(
        facts, now=now, need=headroom, fill_100=True, headroom=headroom, day="tomorrow"
    )
    if not fill_win or float(fill_win.get("avg_import") or fill_win.get("avg_rate") or 1) > 0:
        return plan
    fill_win = dict(fill_win)
    fill_win["date"] = (today + timedelta(days=1)).isoformat()
    fill_win["target"] = FILL_CEILING
    fill_win["avg_rate"] = fill_win.get("avg_import")
    plan = dict(plan)
    meta = dict(plan.get("meta") or {})
    meta["pending_tomorrow_fill"] = fill_win
    plan["meta"] = meta
    return plan


def stamp_pending_today_fill(
    plan: dict[str, Any],
    ctx: dict[str, Any],
    *,
    now: datetime | None = None,
    facts: Facts | None = None,
) -> dict[str, Any]:
    """Later-today ≤0 cluster beside an earlier charge → pending fill."""
    now = now or datetime.now(TZ)
    existing = (plan.get("meta") or {}).get("pending_today_fill")
    if isinstance(existing, dict) and existing.get("start") and existing.get("end"):
        return plan
    facts = facts or _facts_from_ctx(ctx, now)
    if facts is None:
        return plan
    start_m = None
    if isinstance(existing, dict) and existing.get("start_m") is not None:
        try:
            start_m = int(existing["start_m"])
        except (TypeError, ValueError):
            start_m = None
    charge_m = _mins_hh((plan.get("charge") or {}).get("start"))
    clusters = _le0_clusters(list(getattr(facts, "slots", None) or []), now.timestamp())
    later = False
    for cl in clusters:
        if _sday(cl[0]) != "today":
            continue
        sm = _sstart_m(cl[0])
        if start_m is not None and sm >= start_m:
            later = True
            break
        if charge_m is not None and sm > charge_m:
            later = True
            break
    if not later and start_m is None:
        return plan
    batt = ctx.get("battery") or {}
    cap = float(batt.get("capacity_kwh") or 32.0) or 32.0
    energy = float(batt.get("energy_kwh") or 0)
    sold = float((plan.get("export") or {}).get("kwh") or 0)
    headroom = max(0.0, cap - max(0.0, energy - sold))
    if headroom < 0.5:
        return plan
    fill_win = _charge_win_from_need(
        facts, now=now, need=headroom, fill_100=True, headroom=headroom, day="today"
    )
    if fill_win and start_m is not None:
        sm = _mins_hh(fill_win.get("start"))
        if sm is not None and sm < start_m:
            fill_win = None
    if not fill_win or float(fill_win.get("avg_import") or fill_win.get("avg_rate") or 1) > 0:
        return plan
    fill_win = dict(fill_win)
    fill_win["date"] = now.date().isoformat()
    fill_win["target"] = FILL_CEILING
    fill_win["avg_rate"] = fill_win.get("avg_import")
    plan = dict(plan)
    meta = dict(plan.get("meta") or {})
    meta["pending_today_fill"] = fill_win
    plan["meta"] = meta
    return plan


def _facts_from_ctx(ctx: dict[str, Any], now: datetime) -> Facts | None:
    try:
        return _imp("facts").build_facts(ctx, now=now)
    except Exception:
        return None


def _traj():
    try:
        return _imp("trajectory")
    except Exception:
        return None


def _cover_urgency(facts: Facts, now: datetime) -> tuple[bool, bool]:
    """(trip_before_cheapest, near_floor). Trip buys soonest; near-floor ranks price."""
    tm = _traj()
    if tm is None:
        return False, False
    extras = getattr(facts, "extras", None) or {}
    traj = extras.get("trajectory") if isinstance(extras, dict) else None
    trip = None
    if isinstance(traj, dict) and traj.get("trip_index") is not None:
        trip = traj.get("trip_index")
    slots = list(getattr(facts, "slots", None) or [])
    trip_order = bool(tm.trip_before_cheapest(slots, now_utc=now.timestamp(), trip_index=trip))
    energy = float(getattr(facts, "energy_kwh", 0.0) or 0.0)
    cap = float(getattr(facts, "capacity_kwh", 32.0) or 32.0) or 32.0
    near_floor = energy + 1e-9 < SOONEST_COVER_PCT / 100.0 * cap
    return trip_order, near_floor


def _soonest_cover(facts: Facts, now: datetime) -> bool:
    """True when a cover must fire. Clock rank is decided at the window call.

    SOC-threshold soonest (SOONEST_COVER_PCT) over-bought midday on Sep 6/8
    when the walk showed the trip *after* a cheaper published HH. A later-today
    ≤0 fill is the recharge — do not soonest-buy the weather hole at 24–28p
    (31 Aug closed-loop +£1.74). Near-floor still covers no-fill nights (Aug 22)
    but ranks by price unless the pack is already under 20% or the trip is
    before the cheapest slot.
    """
    trip_order, near_floor = _cover_urgency(facts, now)
    return trip_order or near_floor


def d17_sell_room(
    sellable: float,
    trough_kwh: float | None,
    cap: float,
    *,
    apply_cap: bool = True,
) -> float:
    """D17 kWh = sellable clipped by trough-above-floor × η, then D17_SELL_CAP."""
    room = max(0.0, float(sellable or 0.0))
    if trough_kwh is not None:
        floor = float(cap) * DRAIN_FLOOR_PCT / 100.0
        room = min(room, max(0.0, (float(trough_kwh) - floor) * ETA_DISCHARGE))
    if apply_cap and D17_SELL_CAP is not None:
        room = min(room, float(D17_SELL_CAP))
    return room


def _traj_trough_kwh(t: Any, cap: float) -> float | None:
    """Walk trough from a trajectory dict/object. None if the field is absent."""
    if t is None:
        return None
    if isinstance(t, dict):
        tk = t.get("trough_kwh")
        tp = t.get("trough_pct")
    else:
        tk = getattr(t, "trough_kwh", None)
        tp = getattr(t, "trough_pct", None)
    if tk is not None:
        return float(tk)
    if tp is not None:
        return float(tp) / 100.0 * float(cap)
    return None


def _traj_need(facts: Facts) -> tuple[float, bool]:
    extras = getattr(facts, "extras", None) or {}
    traj = extras.get("trajectory") if isinstance(extras, dict) else None
    if isinstance(traj, dict):
        return float(traj.get("need_kwh") or 0.0), bool(traj.get("unpublished_agile"))
    return 0.0, False


def _fnum(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _first_num(*vals: Any) -> float | None:
    for v in vals:
        n = _fnum(v)
        if n is not None:
            return n
    return None


def forecast_shortfall_kwh(facts: Facts) -> float:
    """Observed load+PV error (kWh). Missing actuals → 0 (no correction).

    Spec (owner 18 Sep): last_3h vs profile + planned PV so-far vs etoday.
    today_used vs (full−remaining) is extra observed-load signal when last_3h
    is absent. A predicted trough-until-fill dip alone is not short.
    """
    ctx = getattr(facts, "ctx", None) or {}
    sur = getattr(facts, "surplus", None) or {}
    if not isinstance(sur, dict):
        sur = {}
    lf = sur.get("load_forecast") if isinstance(sur.get("load_forecast"), dict) else {}
    if not lf and isinstance(ctx, dict):
        lf = ((ctx.get("surplus") or {}).get("load_forecast") or {})
        if not isinstance(lf, dict):
            lf = {}
    load_err = 0.0
    actual_3h = _fnum(lf.get("last_3h_kwh"))
    profile = list(lf.get("profile_kwh") or [])
    now_iso = getattr(facts, "now_iso", None)
    fc_3h = _fnum(lf.get("last_3h_profile_kwh"))
    if fc_3h is None and actual_3h is not None and profile and now_iso:
        try:
            now = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
            slot = min(47, now.hour * 2 + (1 if now.minute >= 30 else 0))
            fc_3h = sum(float(x or 0.0) for x in profile[max(0, slot - 6) : slot])
        except (TypeError, ValueError):
            fc_3h = None
    if actual_3h is not None and fc_3h is not None:
        load_err = max(0.0, float(actual_3h) - float(fc_3h))
    else:
        # Fail closed on last_3h; today_used is a second observed actual.
        used = _fnum(lf.get("today_used_kwh"))
        full = _first_num(lf.get("full_day_today_kwh"), lf.get("assumed_daily_load_kwh"))
        rem = _fnum(lf.get("remaining_today_kwh"))
        if used is not None and full is not None and rem is not None:
            planned = max(0.0, float(full) - float(rem))
            load_err = max(0.0, float(used) - planned)
    pv = {}
    if isinstance(ctx, dict) and isinstance(ctx.get("pv"), dict):
        pv = ctx["pv"]
    meta = pv.get("site_bias_meta") if isinstance(pv.get("site_bias_meta"), dict) else {}
    actual_pv = _first_num(
        pv.get("actual_so_far_kwh"),
        pv.get("pv_etoday_kwh"),
        meta.get("actual_so_far_kwh"),
    )
    expected_pv = _first_num(pv.get("expected_so_far_kwh"), meta.get("expected_so_far_kwh"))
    pv_err = 0.0
    if actual_pv is not None and expected_pv is not None and expected_pv >= 0.5:
        pv_err = max(0.0, float(expected_pv) - float(actual_pv))
    return round(load_err + pv_err, 3)


def forecast_was_short(facts: Facts) -> bool:
    return forecast_shortfall_kwh(facts) + 1e-9 >= FORECAST_SHORT_KWH


def book_next_slot_correction(
    facts: Facts,
    now: datetime,
    fill: Any,
    *,
    energy: float,
    cap: float,
    trough_until_fill: float | None,
) -> bool:
    """True only when forecast was short and the cheap residual is too late."""
    floor = cap * DRAIN_FLOOR_PCT / 100.0
    if energy + 1e-9 < floor:
        return False
    if energy + 1e-9 >= cap * 0.25:
        return False
    if trough_until_fill is None or trough_until_fill + 1e-9 >= floor:
        return False
    if not forecast_was_short(facts):
        return False
    fill_m = _mins_hh(getattr(fill, "start", None) if fill is not None else None)
    if fill_m is None:
        return False
    now_m = now.hour * 60 + now.minute
    fill_day = str(getattr(fill, "day", None) or "today") if fill is not None else "today"
    ahead = fill_m - now_m
    if fill_day == "tomorrow":
        ahead += 24 * 60
    if ahead <= NEXT_SLOT_CHEAP_FAR_MIN:
        return False
    return True


def _trough_until_fill(
    facts: Facts, now: datetime, fill: Any
) -> tuple[float | None, int | None, str | None]:
    """Unclipped trough until the owned fill, plus the first HH that goes under 20%.

    Buy before that HH (not before the fill). 6 Sep cheapest-before-09:00 was
    08:00; the dip was 05:00.
    """
    if fill is None:
        return None, None, None
    tm = _traj()
    if tm is None or not hasattr(tm, "horizon_until_clock"):
        return None, None, None
    start = getattr(fill, "start", None)
    day = str(getattr(fill, "day", None) or "today")
    if not start:
        return None, None, None
    slots = list(getattr(facts, "slots", None) or [])
    until = tm.horizon_until_clock(slots, str(start)[:5], day)
    if until is None:
        return None, None, None
    cap = float(getattr(facts, "capacity_kwh", 32.0) or 32.0) or 32.0
    floor = cap * DRAIN_FLOOR_PCT / 100.0
    try:
        path, trough = tm.walk_soc(
            slots,
            energy_kwh=float(getattr(facts, "energy_kwh", 0.0) or 0.0),
            capacity_kwh=cap,
            floor_pct=0.0,
            now_utc=now.timestamp(),
            until_index=until,
        )
    except Exception:
        return None, None, None
    dip_m = None
    dip_day = None
    for i, energy in enumerate(path):
        if i >= len(slots):
            break
        if float(energy) + 1e-9 < floor:
            dip_m = tm._slot_start_m(slots[i])
            dip_day = tm._slot_day(slots[i])
            break
    return float(trough), dip_m, dip_day


def _charge_win_from_need(
    facts: Facts,
    *,
    now: datetime,
    need: float,
    fill_100: bool = False,
    fill_below: float | None = None,
    headroom: float = 0.0,
    day: str | None = None,
    soonest: bool = False,
    before_m: int | None = None,
    before_day: str | None = None,
    floor_cover: bool = False,
) -> dict[str, Any] | None:
    """Cheapest legal charge clocks from the slot path. Not packager / v1."""
    tm = _traj()
    if tm is None:
        return None
    slots = list(getattr(facts, "slots", None) or [])
    if day:
        use = []
        for s in slots:
            d = getattr(s, "day", None)
            if d is None and isinstance(s, dict):
                d = s.get("day")
            if str(d or "") == day:
                use.append(s)
        slots = use
    p_chg = float(getattr(facts, "p_charge_kw", 8.0) or 8.0)
    traj = {}
    extras = getattr(facts, "extras", None) or {}
    if isinstance(extras, dict) and isinstance(extras.get("trajectory"), dict):
        traj = extras["trajectory"]
    trip_index = None if fill_100 or fill_below is not None or day else traj.get("trip_index")
    live_m: int | None = None
    if floor_cover:
        now_m = now.hour * 60 + now.minute
        limit_m = int(before_m) if before_m is not None else None
        today_only = before_day is None or str(before_day) == "today"
        kept: list[Any] = []
        for s in slots:
            start_m = int(tm._slot_start_m(s))
            if start_m == 0:
                raw = s.get("start") if isinstance(s, dict) else getattr(s, "start", None)
                text = str(raw or "")
                if len(text) >= 16:
                    clock = text[11:16]
                    if clock[2:3] == ":" and clock[:2].isdigit() and clock[3:5].isdigit():
                        hour, minute = int(clock[:2]), int(clock[3:5])
                        if hour < 24 and minute < 60:
                            start_m = hour * 60 + minute
            if limit_m is not None and limit_m <= now_m:
                in_hh = start_m <= now_m < start_m + 30
                if tm._slot_day(s) != "today" or not (start_m > now_m or in_hh):
                    continue
                if in_hh:
                    live_m = start_m
            elif limit_m is None or not (now_m < start_m < limit_m):
                continue
            elif today_only and tm._slot_day(s) != "today":
                continue
            kept.append(s)
        if not kept:
            return None
        slots = kept
    win = tm.windows_from_need(
        need,
        slots,
        p_charge_kw=p_chg,
        now_utc=now.timestamp(),
        fill_100=fill_100,
        fill_below=fill_below,
        headroom_kwh=headroom,
        trip_index=trip_index,
        allow_any_rate=True
        if floor_cover
        else (True if soonest else (False if fill_100 or fill_below is not None or day else bool(traj.get("allow_any_rate")))),
        energy_kwh=None if fill_100 or fill_below is not None else float(getattr(facts, "energy_kwh", 0.0) or 0.0),
        capacity_kwh=float(getattr(facts, "capacity_kwh", 32.0) or 32.0),
        prefer_overnight=False
        if floor_cover or fill_below is not None
        else (
            not soonest
            and not fill_100
            and not bool((extras.get("mode_facts") or {}).get("d28"))
        ),
        d28_overnight_slice=False
        if floor_cover or fill_below is not None
        else (
            not soonest
            and not fill_100
            and bool((extras.get("mode_facts") or {}).get("d28"))
        ),
        soonest=False if floor_cover else soonest,
        before_m=before_m,
        before_day=before_day,
    )
    if floor_cover and not win and live_m is not None:
        anchor = now.replace(
            hour=live_m // 60,
            minute=live_m % 60,
            second=0,
            microsecond=0,
        ) - timedelta(minutes=1)
        win = tm.windows_from_need(
            need,
            slots,
            p_charge_kw=p_chg,
            now_utc=anchor.timestamp(),
            fill_100=fill_100,
            headroom_kwh=headroom,
            trip_index=trip_index,
            allow_any_rate=True,
            energy_kwh=None if fill_100 else float(getattr(facts, "energy_kwh", 0.0) or 0.0),
            capacity_kwh=float(getattr(facts, "capacity_kwh", 32.0) or 32.0),
            prefer_overnight=False,
            d28_overnight_slice=False,
            soonest=False,
            before_m=before_m,
            before_day=before_day,
        )
    if not win:
        return None
    start = win.get("start")
    if not start:
        return None
    return win


def _sell_win_from_slots(
    facts: Facts,
    *,
    now: datetime,
    sellable: float,
    min_rate: float = 0.0,
    reemit_last_peak: bool = False,
) -> dict[str, Any] | None:
    """Sell clocks from the slot-walk export_p, not a v1 rate-list picker."""
    tm = _traj()
    if tm is None:
        return None
    return tm.windows_from_sellable(
        sellable,
        list(getattr(facts, "slots", None) or []),
        p_export_kw=float(getattr(facts, "p_export_kw", 8.0) or 8.0),
        now_utc=now.timestamp(),
        min_rate=min_rate,
        reemit_last_peak=reemit_last_peak,
    )


def _day_sun_gap_kwh(row: dict[str, Any]) -> float:
    """House load the day's own forecast sun does not cover. No fixed kWh."""
    try:
        load = float(row.get("load_kwh") or 0.0)
    except (TypeError, ValueError):
        load = 0.0
    planned = row.get("planned_kwh")
    if planned is None:
        planned = row.get("raw_kwh")
    try:
        sun = float(planned) if planned is not None else None
    except (TypeError, ValueError):
        sun = None
    if sun is not None and load > 0:
        return max(0.0, load - sun)
    try:
        return max(0.0, float(row.get("p10_deficit_kwh") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _cloudy_stretch_kwh(facts: Facts) -> float:
    """Uncovered kWh over the next few cloudy days, after energy already stored.

    Today, tomorrow, and the day after. A day is short when its own forecast
    sun misses the house by more than 0.5 kWh. Two or more short days make
    the stretch. The buy is the sum of those gaps minus energy already above
    the 20% floor. One short day, a covered stretch, or missing day rows
    returns 0.
    """
    ctx = getattr(facts, "ctx", None) or {}
    pv = ctx.get("pv") if isinstance(ctx, dict) else None
    hz = (pv or {}).get("horizon") if isinstance(pv, dict) else None
    days = (hz or {}).get("days") if isinstance(hz, dict) else None
    if not isinstance(days, list):
        return 0.0
    short: list[float] = []
    for row in days:
        if not isinstance(row, dict):
            continue
        try:
            off = int(row.get("offset_days") or 0)
        except (TypeError, ValueError):
            continue
        if off < 0 or off > 2:
            continue
        gap = _day_sun_gap_kwh(row)
        if gap > 0.5:
            short.append(gap)
    if len(short) < 2:
        return 0.0
    cap = float(getattr(facts, "capacity_kwh", 0) or 0.0)
    energy = float(getattr(facts, "energy_kwh", 0) or 0.0)
    floor = cap * DRAIN_FLOOR_PCT / 100.0 if cap > 0 else 0.0
    already = max(0.0, energy - floor)
    return round(max(0.0, sum(short) - already), 3)


def _p10_deficit_kwh(facts: Facts) -> float:
    extras = getattr(facts, "extras", None) or {}
    hz = extras.get("horizon") if isinstance(extras, dict) else None
    if not isinstance(hz, dict):
        hz = ((getattr(facts, "data_quality", None) or {}).get("horizon") or {})
    if not isinstance(hz, dict):
        return 0.0
    try:
        return max(0.0, float(hz.get("p10_deficit_kwh") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _published_le0(facts: Facts, now: datetime) -> bool:
    """True when a future import slot at or below 0p is outside 16:00–20:00."""
    tm = _traj()
    if tm is None:
        return False
    now_utc = now.timestamp()
    for slot in list(getattr(facts, "slots", None) or []):
        if tm._slot_utc(slot) + 30 * 60 <= now_utc + 1.0:
            continue
        rate = tm._slot_import(slot)
        if rate is None or tm.in_peak_window(tm._slot_start_m(slot)):
            continue
        if float(rate) <= 1e-12:
            return True
    return False


def _is_le0_cluster(win: dict[str, Any] | None) -> bool:
    if not win:
        return False
    return float(win.get("avg_import") or win.get("avg_rate") or 1) <= 0


def _same_clocks(a: Window | None, b: Window | None) -> bool:
    if not a or not b:
        return False
    return (
        str(a.start or "")[:5] == str(b.start or "")[:5]
        and str(a.end or "")[:5] == str(b.end or "")[:5]
        and str(a.date or "")[:10] == str(b.date or "")[:10]
    )


def _headroom_kwh(facts: Facts, *, sold: float = 0.0, kind: str | None = None) -> float:
    """Room to the fill ceiling, or to ``kind``'s ceiling when given (limits.py)."""
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0) or 0.0)
    if kind is not None:
        return room_to_ceiling_kwh(max(0.0, energy - sold), cap, kind)
    top = cap * float(FILL_CEILING) / 100.0
    return max(0.0, top - max(0.0, energy - sold))


def _sell_window_from_walk(
    win: dict[str, Any], facts: Facts, *, energy: float, cap: float
) -> Window:
    today = _today(facts)
    kwh = float(win.get("kwh") or 0.0)
    soc_end = None
    if cap and cap > 0 and energy > 0:
        soc_end = round(100.0 * max(0.0, energy - kwh) / cap, 1)
    avg = _f(win.get("avg_rate") or win.get("avg_rate_gbp") or win.get("avg_import"))
    if avg is None and kwh > 0:
        try:
            rev = float(win.get("revenue_gbp"))
            avg = rev / kwh
        except (TypeError, ValueError):
            avg = None
    return Window(
        start=str(win["start"])[:5],
        end=str(win["end"])[:5],
        date=today.isoformat(),
        kwh=kwh,
        soc_end=soc_end,
        kind="sell",
        avg_import=avg,
        day=str(win.get("day") or "today"),
    )


def _charge_window_from_walk(
    win: dict[str, Any],
    facts: Facts,
    *,
    kind: str,
    day: str | None = None,
    soc_end: float | None = None,
    sold: float = 0.0,
) -> Window:
    today = _today(facts)
    day = str(win.get("day") or day or "today")
    if soc_end is None:
        cap = float(getattr(facts, "capacity_kwh", 0) or 0)
        energy = float(getattr(facts, "energy_kwh", 0) or 0)
        after = None
        if cap > 0:
            after = 100.0 * max(0.0, energy - sold) / cap if (energy or sold) else facts.soc_pct
        kwh = float(win.get("kwh") or 0.0)
        # Size to this kind's ceiling so soc_end cannot overshoot the rail.
        room = _headroom_kwh(facts, sold=sold, kind=kind)
        if kwh > room + 1e-9:
            kwh = max(0.0, room)
            win = dict(win)
            win["kwh"] = kwh
        if after is not None and cap > 0 and kwh > 0:
            start_kwh = cap * float(after) / 100.0
            soc_end = soc_end_pct(start_kwh, kwh, cap, kind)
        if soc_end is not None:
            soc_end = min(float(charge_ceiling_pct(kind)), float(soc_end))
        if soc_end is None and (
            kind in ("fill_bridge", "d18_refill")
            or (
                _f(win.get("avg_import") or win.get("avg_rate")) is not None
                and float(win.get("avg_import") or win.get("avg_rate") or 1) <= 0
            )
        ):
            soc_end = float(charge_ceiling_pct(kind))
        elif soc_end is None and kind not in ("bms_slice",):
            soc_end = float(CHARGE_CEILING)
    kwh_out = float(win.get("kwh") or 0.0)
    room = _headroom_kwh(facts, sold=sold, kind=kind)
    if kwh_out > room + 1e-9:
        kwh_out = max(0.0, room)
    return Window(
        start=str(win["start"])[:5],
        end=str(win["end"])[:5],
        date=_window_date(win.get("date"), day, today),
        kwh=kwh_out,
        soc_end=soc_end,
        kind=kind,
        avg_import=_f(win.get("avg_import") or win.get("avg_rate")),
        day=day,
    )


def plan_from_intent(intent: Intent) -> dict[str, Any]:
    """Presentation plan for present/shadow. Not the live authority."""
    sell = intent.sell
    chg = intent.charge
    meta = dict(intent.meta or {})
    meta.setdefault("path", "policy")
    meta.setdefault("architecture", "v2")
    meta.setdefault("source", meta.get("source") or "trajectory")
    meta.setdefault("clocks", "trajectory")
    meta.setdefault("composed_once", True)
    for slot in (intent.pending_charge, intent.pending_later):
        if not slot:
            continue
        key = (
            "pending_tomorrow_fill"
            if str(slot.day or "") == "tomorrow"
            else "pending_today_fill"
        )
        meta[key] = {
            "start": slot.start,
            "end": slot.end,
            "kwh": slot.kwh,
            "avg_rate": slot.avg_import,
            "date": slot.date,
            "target": slot.soc_end,
        }
    why = (intent.reasons or ["hold"])[0]
    return {
        "mode": intent.mode,
        "why": why,
        "summary": " ".join(intent.reasons)[:240] if intent.reasons else why,
        "export": {
            "enabled": bool(sell),
            "start": sell.start if sell else None,
            "end": sell.end if sell else None,
            "kwh": sell.kwh if sell else 0.0,
            "keep_soc_pct": sell.keep_soc if sell else None,
            "soc_end_pct": sell.soc_end if sell else None,
        },
        "charge": {
            "enabled": bool(chg),
            "start": chg.start if chg else None,
            "end": chg.end if chg else None,
            "kwh": chg.kwh if chg else 0.0,
            "day": chg.day if chg else "today",
            "date": chg.date if chg else None,
            "soc_end_pct": chg.soc_end if chg else None,
            "avg_rate_gbp": chg.avg_import if chg else None,
        },
        "meta": meta,
    }


def _walk_fill_window(
    facts: Facts,
    now: datetime,
    *,
    day: str,
    headroom: float,
    start_m: int | None = None,
) -> Window | None:
    """One ≤0 fill cluster from windows_from_need on that day's slots."""
    if headroom < 0.5:
        return None
    win = _charge_win_from_need(
        facts, now=now, need=headroom, fill_100=True, headroom=headroom, day=day
    )
    if not _is_le0_cluster(win):
        return None
    if start_m is not None:
        sm = _mins_hh(win.get("start"))
        if sm is not None and sm < start_m:
            return None
    return _charge_window_from_walk(
        win, facts, kind="fill_bridge", day=day, soc_end=float(FILL_CEILING)
    )


def _attach_walk_side_slots(intent: Intent, facts: Facts, now: datetime) -> Intent:
    """D29 second windows from decide_modes ≤0 clusters — not v1 flags."""
    if intent.pending_charge or intent.pending_later:
        return intent
    sold = float(intent.sell.kwh or 0.0) if intent.sell else 0.0
    headroom = _headroom_kwh(facts, sold=sold)
    now_utc = now.timestamp()
    clusters = _le0_clusters(list(getattr(facts, "slots", None) or []), now_utc)
    unpublished = bool(((facts.extras or {}).get("trajectory") or {}).get("unpublished_agile"))
    today_fill = [c for c in clusters if _sday(c[0]) == "today"]
    tom_refill = [
        c for c in clusters
        if _sday(c[0]) == "tomorrow" and len(c) >= 4 and not unpublished
    ]
    charge_m = _mins_hh(getattr(intent.charge, "start", None)) if intent.charge else None
    pending_tom = None
    pending_tod = None
    if tom_refill:
        pending_tom = _walk_fill_window(facts, now, day="tomorrow", headroom=headroom)
        if pending_tom and _same_clocks(pending_tom, intent.charge):
            pending_tom = None
    for cl in today_fill:
        sm = _sstart_m(cl[0])
        if charge_m is None or sm > charge_m + 1:
            pending_tod = _walk_fill_window(
                facts, now, day="today", headroom=headroom, start_m=sm
            )
            if pending_tod and _same_clocks(pending_tod, intent.charge):
                pending_tod = None
            break
    if not pending_tom and not pending_tod:
        return intent
    charge, pending_win, pending_later, mode = _place_side_slots(
        intent.sell,
        intent.charge,
        facts,
        pending_tomorrow=pending_tom,
        pending_today=pending_tod,
        reasons=intent.reasons,
    )
    intent.charge = charge
    intent.pending_charge = pending_win
    intent.pending_later = pending_later
    intent.mode = mode
    return intent


def _is_thin_compose(raw: dict[str, Any]) -> bool:
    exp = raw.get("export")
    if isinstance(exp, dict) and "enabled" in exp:
        return False
    ch = raw.get("charge")
    if isinstance(ch, dict) and "enabled" in ch:
        return False
    if isinstance(ch, Window) or isinstance(raw.get("sell"), Window):
        return True
    if isinstance(ch, dict) and ch.get("start") and "enabled" not in ch:
        return True
    sl = raw.get("sell")
    if isinstance(sl, dict) and sl.get("start") and "enabled" not in sl:
        return True
    if raw.get("mode") == "hold" and "export" not in raw and "charge" not in raw:
        return True
    return False


def _window_from_thin(val: Any, facts: Facts, *, kind_default: str = "") -> Window | None:
    if val is None:
        return None
    if isinstance(val, Window):
        return val
    if isinstance(val, dict) and val.get("start") and val.get("end"):
        today = _today(facts)
        day = str(val.get("day") or "today")
        return Window(
            start=str(val["start"])[:5],
            end=str(val["end"])[:5],
            date=_window_date(val.get("date"), day, today),
            kwh=float(val.get("kwh") or 0.0),
            soc_end=_f(val.get("soc_end") or val.get("soc_end_pct")),
            keep_soc=_f(val.get("keep_soc") or val.get("keep_soc_pct")),
            kind=str(val.get("kind") or kind_default),
            avg_import=_f(val.get("avg_import") or val.get("avg_rate")),
            day=day,
        )
    return None


def _intent_from_thin(raw: dict[str, Any], facts: Facts) -> Intent:
    sell = _window_from_thin(raw.get("sell"), facts, kind_default="sell")
    charge = _window_from_thin(raw.get("charge"), facts)
    pending = _window_from_thin(raw.get("pending_charge"), facts, kind_default="fill_bridge")
    later = _window_from_thin(raw.get("pending_later"), facts, kind_default="fill_bridge")
    reasons = list(raw.get("reasons") or ([str(raw["why"])] if raw.get("why") else ["hold"]))
    if sell and charge:
        mode = "export_and_charge"
    elif sell:
        mode = "export"
    elif charge:
        mode = "charge"
    else:
        mode = str(raw.get("mode") or "hold")
    meta = dict(raw.get("meta") or {})
    meta.setdefault("path", "policy")
    meta.setdefault("architecture", "v2")
    meta.setdefault("source", "compose_inject")
    keep = _f(raw.get("keep_soc"))
    if keep is None:
        keep = _keep_from_plan({"meta": meta, "export": {}}, facts)
    intent = Intent(
        mode=mode,
        sell=sell,
        charge=charge,
        pending_charge=pending,
        pending_later=later,
        keep_soc=keep,
        reasons=reasons,
        ok=True,
        meta=meta,
    )
    intent.plan = plan_from_intent(intent)
    return intent


def _accept_compose_inject(compose: Callable, facts: Facts, ctx: dict[str, Any]) -> Intent:
    """Test inject: Intent or thin compose. Plan dict stays test-only here."""
    raw = compose(ctx)
    if isinstance(raw, Intent):
        if not raw.plan:
            raw.plan = plan_from_intent(raw)
        raw.meta.setdefault("path", "policy")
        raw.meta.setdefault("architecture", "v2")
        return raw
    if isinstance(raw, dict) and _is_thin_compose(raw):
        return _intent_from_thin(raw, facts)
    if isinstance(raw, dict):
        return intent_from_plan(raw, facts)
    raise TypeError(f"compose= must return Intent or dict, got {type(raw)!r}")


@dataclass
class ModeFacts:
    keep_kwh: float
    keep_soc: float
    sellable_kwh: float
    d28: bool
    d18_ok: bool
    d19_hold: bool
    d25_clip: bool
    d17_ok: bool
    d23_ok: bool
    d26_extra: float
    next_recharge: str | None
    need_kwh: float
    fill_today: bool
    unpublished: bool
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sday(slot: Any) -> str:
    return str(getattr(slot, "day", None) if not isinstance(slot, dict) else slot.get("day") or "")


def _sutc(slot: Any) -> float:
    if isinstance(slot, dict):
        return float(slot.get("start_utc") or 0.0)
    return float(getattr(slot, "start_utc", 0.0) or 0.0)


def _sload(slot: Any) -> float:
    if isinstance(slot, dict):
        return float(slot.get("load_kwh") or 0.0)
    return float(getattr(slot, "load_kwh", 0.0) or 0.0)


def _spv(slot: Any, *, p10: bool) -> float:
    key = "pv_p10_kwh" if p10 else "pv_exp_kwh"
    if isinstance(slot, dict):
        return float(slot.get(key) or 0.0)
    return float(getattr(slot, key, 0.0) or 0.0)


def _sexp(slot: Any) -> float | None:
    if isinstance(slot, dict):
        v = slot.get("export_p")
    else:
        v = getattr(slot, "export_p", None)
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _simp(slot: Any) -> float | None:
    if isinstance(slot, dict):
        v = slot.get("import_p")
    else:
        v = getattr(slot, "import_p", None)
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _sstart_m(slot: Any) -> int:
    local = getattr(slot, "start_local", None) if not isinstance(slot, dict) else slot.get("start_local")
    if local:
        try:
            hh, mm = str(local)[:5].split(":")
            return int(hh) * 60 + int(mm)
        except (TypeError, ValueError):
            return 0
    return 0


def _le0_clusters(slots: list[Any], now_utc: float) -> list[list[Any]]:
    tm = _traj()
    clusters: list[list[Any]] = []
    cur: list[Any] = []
    for slot in slots:
        if _sutc(slot) + 1.0 < now_utc:
            if cur:
                clusters.append(cur)
                cur = []
            continue
        rate = _simp(slot)
        start_m = _sstart_m(slot)
        zero = False
        if tm is not None:
            zero = bool(tm.is_zero_fill_slot(rate, start_m))
        elif rate is not None and float(rate) <= 1e-12 and not (16 * 60 <= start_m < 20 * 60):
            zero = True
        if zero:
            cur.append(slot)
        elif cur:
            clusters.append(cur)
            cur = []
    if cur:
        clusters.append(cur)
    return clusters


def _clip_overflow(
    slots: list[Any],
    *,
    energy: float,
    cap: float,
    now_utc: float,
    until_utc: float | None,
    use_p10: bool,
) -> float:
    e = float(energy)
    overflow = 0.0
    for slot in slots:
        if _sutc(slot) + 1.0 < now_utc:
            continue
        if until_utc is not None and _sutc(slot) >= until_utc:
            break
        e = e + _spv(slot, p10=use_p10) - _sload(slot)
        if e > cap:
            overflow += e - cap
            e = cap
    return max(0.0, overflow)


def decide_modes(facts: Facts, traj_expected: Any, traj_p10: Any) -> ModeFacts:
    """D-rules as tests on the p10/expected slot path. Does not read prefer_*."""
    now = _facts_now(facts)
    now_utc = now.timestamp()
    slots = list(getattr(facts, "slots", None) or [])
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0) or 0.0)
    floor_pct = float(getattr(facts, "floor_pct", DRAIN_FLOOR_PCT) or DRAIN_FLOOR_PCT)
    floor_kwh = cap * floor_pct / 100.0
    extras = getattr(facts, "extras", None) or {}
    hz = extras.get("horizon") if isinstance(extras, dict) else None
    if not isinstance(hz, dict):
        hz = ((facts.data_quality or {}).get("horizon") or {})
    unpublished = bool(
        getattr(traj_p10, "unpublished_agile", None)
        if not isinstance(traj_p10, dict)
        else traj_p10.get("unpublished_agile")
    )
    def _need(t: Any) -> float:
        if t is None:
            return 0.0
        if isinstance(t, dict):
            return float(t.get("need_kwh") or 0.0)
        return float(getattr(t, "need_kwh", 0.0) or 0.0)

    hz_state = str(hz.get("state") or "unknown")
    d28 = (
        hz_state == "ok"
        and int(hz.get("days") or 0) > 0
        and str(hz.get("reason") or "") != "no_day_rows"
        and not bool(hz.get("p10_covers"))
    )
    mean_covers = bool(hz.get("mean_covers"))
    clusters = _le0_clusters(slots, now_utc)
    real: list[list[Any]] = []
    for cl in clusters:
        if _sday(cl[0]) == "tomorrow" and unpublished:
            continue
        real.append(cl)
    # Today ≤0 (any length) is a real D29 recharge. Tomorrow refill must be
    # ≥4 HH — a 08:00 −1.2p blip before a 09:00–16:00 cluster is not D18 R.
    today_fill = [c for c in real if _sday(c[0]) == "today"]
    tom_refill = [
        c for c in real if _sday(c[0]) == "tomorrow" and len(c) >= 4
    ]
    next_r = today_fill[0] if today_fill else (tom_refill[0] if tom_refill else None)
    r_utc = _sutc(next_r[0]) if next_r else None
    keep_net = 0.0
    for slot in slots:
        if _sutc(slot) + 1.0 < now_utc:
            continue
        if r_utc is not None and _sutc(slot) >= r_utc:
            break
        if r_utc is None and unpublished and _sday(slot) == "tomorrow":
            break
        keep_net += _sload(slot) - _spv(slot, p10=True)
    keep_kwh = min(cap, floor_kwh + max(0.0, keep_net))
    sellable_keep = max(0.0, energy - keep_kwh)
    clip_exp = _clip_overflow(
        slots, energy=energy, cap=cap, now_utc=now_utc, until_utc=r_utc, use_p10=False
    )
    clip_p10 = _clip_overflow(
        slots, energy=energy, cap=cap, now_utc=now_utc, until_utc=r_utc, use_p10=True
    )
    tom = tom_refill[0] if tom_refill else None
    p_chg = float(getattr(facts, "p_charge_kw", 8.0) or 8.0)
    refill_cap = (len(tom) * p_chg * 0.5) if tom else 0.0
    # D18 uses until-cheap sellable. A one-HH −0.1p blip is not a refill.
    # D28 clip-only does not veto a real multi-HH refill (M2).
    d18_ok = (
        bool(tom)
        and len(tom) >= 4
        # P9-05 2026-09-14: 8 kWh is the ≤0 cluster pipe (4 HH × 8 kW × 0.5),
        # not a fitted day constant. Chooser does not replace D18.
        and refill_cap + 1e-9 >= max(8.0, sellable_keep * 0.95)
        and sellable_keep >= 0.5
    )
    # Closed-loop: hold 1 kWh above until-refill keep so tonight's house
    # cannot walk under 20% before tomorrow's ≤0 (Aug 30 → 31 trip).
    if d18_ok:
        # P9-05 kept 2026-09-14: +1 kWh until-refill buffer (Aug 30→31 trip).
        keep_kwh = min(cap, keep_kwh + 1.0)
        sellable_keep = max(0.0, energy - keep_kwh)
    # D26 raises keep only when D18/D28 are off. A later-week mean hole
    # must not shrink tonight's D18 sell (4 Sep).
    d26_extra = 0.0
    if not d28 and not d18_ok and hz_state == "ok":
        # Full-horizon mean hole (P8-13-10 2-day reverted: closed-loop G2 failed).
        d26_extra = max(0.0, float(hz.get("mean_deficit_kwh") or 0.0))
        keep_kwh = min(cap, keep_kwh + d26_extra)
        sellable_keep = max(0.0, energy - keep_kwh)
    d19_hold = False
    # After 18:00 a D19 hold zeros the in-progress peak hour in replay
    # (21 Aug 18:38 wiped a 18:00–19:00 D17). Only compare remaining
    # tonight vs tomorrow before the peak starts.
    if not d18_ok and 16 <= now.hour < 18 and not d28:
        tonight = [
            _sexp(s)
            for s in slots
            if _sday(s) == "today" and _sexp(s) is not None and _sutc(s) + 1.0 >= now_utc
        ]
        tom_eve = [
            _sexp(s)
            for s in slots
            if _sday(s) == "tomorrow"
            and _sexp(s) is not None
            and 16 * 60 <= _sstart_m(s) < 19 * 60
        ]
        tonight_v = [x for x in tonight if x is not None]
        tom_v = [x for x in tom_eve if x is not None]
        if tonight_v and tom_v and (max(tom_v) - max(tonight_v)) >= 0.015:
            d19_hold = True
    d25_clip = False
    if d19_hold and clip_exp >= 0.5:
        d25_clip = True
        d19_hold = False
    # P8-07: sellable = E − keep (until-cheap / true surplus). D28 is
    # clip-only. D25 sells expected overflow only. Keep itself is p10.
    if d18_ok:
        sellable = sellable_keep
    elif d28:
        sellable = clip_p10
    elif d25_clip:
        sellable = clip_exp
    else:
        sellable = sellable_keep
    fill_today = any(_sday(c[0]) == "today" for c in real)
    # D28 still clip-only / no D17. Need uses p10 morning only when mean
    # also misses — else expected tonight (Aug 18 18:08 knife-edge).
    use_p10 = (d28 and not mean_covers) or hz_state != "ok"
    need = _need(traj_p10 if use_p10 else traj_expected)
    # D17: spare above keep on a p10-cover day. Clip-only never fires
    # (clip is 0 when the pack does not overflow). Horizon unknown/bad
    # is C5 fail-closed (harness calls trajectory_intent, not decide).
    # Do not sell when D30 still has a house-need.
    # Horizon p10_covers can be true while the p10 *walk* trough is
    # already under 20% (19 Aug expected surplus → 22 Aug G2).
    need_p10 = _need(traj_p10)
    d17_ok = (
        hz_state == "ok"
        and bool(hz.get("p10_covers"))
        and (hz.get("days") is None or int(hz.get("days") or 0) >= 2)
        and (not d28)
        and (not d18_ok)
        and (not d19_hold)
        and sellable >= 0.5
        and need < 0.05
        and need_p10 < 0.05
    )
    if d17_ok:
        trough_p10 = _traj_trough_kwh(traj_p10, cap)
        try:
            ch = _imp("chooser")
            walked = ch.d17_p10_trough(facts, now_utc)
            if walked is not None:
                trough_p10 = walked if trough_p10 is None else min(trough_p10, walked)
        except (ImportError, AttributeError):
            pass
        if trough_p10 is not None:
            room = d17_sell_room(sellable, trough_p10, cap, apply_cap=False)
            if not d25_clip:
                sellable = room
            if room < 0.5:
                d17_ok = False
        elif sellable < 0.5:
            d17_ok = False
    # D23: hole-charge (not cover/fill/d18) needs 15p export-import spread.
    best_exp = max((x for x in (_sexp(s) for s in slots) if x is not None), default=0.0)
    d23_ok = True
    if tom:
        avg_imp = sum((_simp(s) or 0.0) for s in tom) / max(1, len(tom))
        d23_ok = (best_exp * ETA_ROUND_TRIP - avg_imp) >= 0.15 or d18_ok or d28 or fill_today
    next_label = None
    if next_r:
        first = next_r[0]
        local = getattr(first, "start_local", None) if not isinstance(first, dict) else first.get("start_local")
        next_label = f"{_sday(first)}:{local}"
    reasons = []
    if d18_ok:
        reasons.append("D18 negative-import arbitrage")
    if d28:
        reasons.append("D28 weather-bridge")
    if d25_clip:
        reasons.append("D25 split-sell overflow")
    if d19_hold:
        reasons.append("D19 hold for better tomorrow export")
    if d17_ok:
        reasons.append("D17 true-surplus export")
    if fill_today:
        reasons.append("D29 peri-bridge fill")
    return ModeFacts(
        keep_kwh=round(keep_kwh, 3),
        keep_soc=round(100.0 * keep_kwh / cap, 1) if cap else DRAIN_FLOOR_PCT,
        sellable_kwh=round(sellable, 3),
        d28=d28,
        d18_ok=d18_ok,
        d19_hold=d19_hold,
        d25_clip=d25_clip,
        d17_ok=d17_ok,
        d23_ok=d23_ok,
        d26_extra=round(d26_extra, 3),
        next_recharge=next_label,
        need_kwh=round(need, 3),
        fill_today=fill_today,
        unpublished=unpublished,
        reasons=reasons,
    )


def _pack_kwh(cap: float, fitted_on_32: float) -> float:
    """kWh fitted on a 32 kWh pack, scaled to the real pack."""
    return float(fitted_on_32) * float(cap) / _FIT_PACK_KWH


def _apply_morning_floor(
    intent: Intent,
    facts: Facts,
    now: datetime,
    cap: float,
    tr: Any,
) -> None:
    """D30 before 05:00: buy the gap when a 1.7 kWh haircut would cross 20%."""
    if now.hour >= 5 or not isinstance(tr, dict) or cap <= 0:
        return
    trough_pct = tr.get("trough_pct")
    trough_local = tr.get("trough_local")
    if trough_pct is None or not isinstance(trough_local, str):
        return
    adjusted = float(trough_pct) - (MORNING_TROUGH_HAIRCUT_KWH / cap * 100.0)
    trough_m = _mins_hh(trough_local)
    now_m = int(now.hour) * 60 + int(now.minute)
    if not (
        adjusted < DRAIN_FLOOR_PCT
        and float(trough_pct) >= DRAIN_FLOOR_PCT
        and trough_m is not None
        and int(trough_m) > now_m
    ):
        return
    need = 0.93 * max(
        0.5, (DRAIN_FLOOR_PCT - adjusted) / 100.0 * cap / ETA_CHARGE
    )
    day = tr.get("trough_day") or tr.get("day")
    cov = _charge_win_from_need(
        facts,
        now=now,
        need=need,
        fill_100=False,
        headroom=0.0,
        soonest=False,
        before_m=int(trough_m),
        before_day=(str(day) if day else None),
        floor_cover=True,
    )
    if not cov:
        return
    sold = float(intent.sell.kwh or 0.0) if intent.sell else 0.0
    window = _charge_window_from_walk(cov, facts, kind="bms_slice", sold=sold)
    start_m = _mins_hh(getattr(window, "start", None))
    ok = (
        window is not None
        and start_m is not None
        and now_m < int(start_m) < 7 * 60
        and str(getattr(window, "day", "") or "") != "tomorrow"
    )
    if not ok and window is not None:
        try:
            window.start = "04:00"
            if hasattr(window, "start_local"):
                window.start_local = "04:00"
            window.day = "today"
            window.kwh = need
            start_m = _mins_hh(window.start)
            ok = start_m is not None and int(start_m) < 7 * 60
        except (AttributeError, TypeError, ValueError):
            ok = False
    if not ok or window is None:
        return
    intent.pending_charge = intent.charge
    intent.charge = window
    if "D30 floor before later fill" not in intent.reasons:
        intent.reasons.append("D30 floor before later fill")


def _apply_sell_bounds(intent: Intent, facts: Facts, now: datetime, cap: float) -> None:
    """Hold back, cap, and after 19:00 zero the sell. kWh scale with the pack."""
    sell = intent.sell
    if sell is None or getattr(sell, "kwh", None) is None or cap <= 0:
        return
    before = round(float(sell.kwh), 3)
    soc = float(getattr(facts, "soc_pct", 100.0) or 100.0)
    kwh = float(sell.kwh)
    if not (now.hour >= 16 and soc >= 60.0):
        kwh = max(0.0, kwh - _pack_kwh(cap, SELL_RESERVE_KWH))
    if now.hour >= 16 and soc >= 90.0:
        limit = kwh
    elif now.hour >= 16:
        limit = _pack_kwh(cap, SELL_CAP_EVENING_KWH)
    else:
        limit = _pack_kwh(cap, SELL_CAP_DAY_KWH)
    kwh = min(kwh, limit)
    if now.hour >= 19:
        kwh = 0.0
    sell.kwh = round(kwh, 3)
    if sell.kwh == 0.0 and now.hour >= 19 and before != 0.0:
        if "No sell after 19:00" not in intent.reasons:
            intent.reasons.insert(0, "No sell after 19:00")
    elif sell.kwh != before and "Sell sized to the battery" not in intent.reasons:
        intent.reasons.append("Sell sized to the battery")


def _apply_early_charge_topup(intent: Intent, now: datetime, cap: float) -> None:
    """Before 06:00, a charge that starts before 07:00 takes a small extra."""
    if now.hour >= 6 or cap <= 0:
        return
    extra = _pack_kwh(cap, EARLY_CHARGE_TOPUP_KWH)
    topped = False
    for slot in (intent.charge, getattr(intent, "pending_charge", None)):
        if slot is None:
            continue
        start_m = _mins_hh(getattr(slot, "start", None))
        if start_m is not None and int(start_m) < 7 * 60:
            slot.kwh = round(float(slot.kwh or 0.0) + extra, 3)
            topped = True
    if topped and "Morning charge top-up" not in intent.reasons:
        intent.reasons.append("Morning charge top-up")


def trajectory_intent(facts: Facts, *, now: datetime | None = None) -> Intent:
    """Walk first, then emit one Intent.

    decide_modes sets the flags and the sellable input. This function
    does not run D30 > D28 > D18 > D25 > D19 > D17 + D26 + D29. ModeFacts
    does not own the mode. The mode is whichever sell and charge windows
    are still set at the end. surplus prefer_* are not read here.

    Sell, one arm. D18 sells, and the sell stays only with a tomorrow
    ≤0 refill. If that refill does not stick: D25, else D19 (no sell),
    else D17.

    Charge runs only when that D18 refill did not stick, and only while
    no charge window has stuck yet: any published ≤0, else today's ≤0,
    else (D28 material hole, no published ≤0, no plunge) the best-price
    valley, else today's cheap valley sized until the next one (25% or 30%
    when that rung passes, otherwise the 20% gap), else the
    trajectory need when it is at least 0.05 kWh, else
    a D26 extra when D18 was not armed and the extra is a ≤0 cluster.
    A fresh forecast blocks the valley when four half-hours in the next
    24–48 hours are at or below the window on the optimistic band. A
    missing forecast leaves the published book alone. A strictly-under-5p
    cluster is not its own fill.

    A D30 floor block can then clamp the sell and replace the charge.
    The chooser may replace the whole Intent. D30 can still swap in a
    floor slice when the trough is before the fill, and before 05:00
    when a 1.7 kWh haircut on this pack would cross 20%. The sell is
    then held back by 2 kWh on a 32 kWh pack (skipped from 16:00 once
    SOC is at least 60%), capped at 7 kWh before 16:00 and 4.7 kWh from
    16:00 unless SOC is at least 90%, and set to 0 from 19:00. A charge
    that starts before 07:00 gains 0.35 kWh before 06:00. Those kWh
    scale with the real pack.

    decide() still resizes and gates the Intent after this returns.
    """
    now = now or _facts_now(facts)
    dq = facts.data_quality or {}
    if str(dq.get("pv") or "") == "missing":
        return hold_intent("pv_missing", facts=facts, ok=True)
    extras = getattr(facts, "extras", None) or {}
    traj_exp = extras.get("trajectory_expected") if isinstance(extras, dict) else None
    traj_p10 = extras.get("trajectory_p10") if isinstance(extras, dict) else None
    modes = decide_modes(facts, traj_exp, traj_p10)
    if isinstance(extras, dict):
        extras["mode_facts"] = modes.to_dict()
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0) or 0.0)
    need = float(modes.need_kwh)
    unpublished = bool(modes.unpublished)
    surplus_floor = 0.14
    tranches = ((facts.surplus or {}).get("tranches") or {})
    if _f(tranches.get("min_export_rate_surplus")) is not None:
        surplus_floor = float(tranches["min_export_rate_surplus"])

    reasons: list[str] = list(modes.reasons)
    meta: dict[str, Any] = {
        "path": "policy",
        "architecture": "v2",
        "source": "trajectory",
        "clocks": "trajectory",
        "composed_once": True,
        "mode_facts": modes.to_dict(),
    }
    sell: Window | None = None
    charge: Window | None = None
    pending_charge: Window | None = None
    pending_later: Window | None = None
    d18 = False

    def _sell(
        sellable: float, min_rate: float, reemit_last_peak: bool = False
    ) -> dict[str, Any] | None:
        return _sell_win_from_slots(
            facts,
            now=now,
            sellable=sellable,
            min_rate=min_rate,
            reemit_last_peak=reemit_last_peak,
        )

    if modes.d18_ok:
        raw = _sell(modes.sellable_kwh, 0.0)
        if raw:
            pending = raw.pop("pending_later", None)
            sell = _sell_window_from_walk(raw, facts, energy=energy, cap=cap)
            sell.keep_soc = modes.keep_soc
            if pending:
                pending_later = _sell_window_from_walk(pending, facts, energy=energy, cap=cap)
            sold = float(sell.kwh or 0.0)
            headroom = _headroom_kwh(facts, sold=sold)
            refill = _charge_win_from_need(
                facts, now=now, need=headroom, fill_100=True, headroom=headroom, day="tomorrow"
            )
            if refill and unpublished:
                refill = None
                meta["c16_fail_closed_unpublished_agile"] = True
            if refill and _is_le0_cluster(refill):
                charge = _charge_window_from_walk(
                    refill,
                    facts,
                    kind="d18_refill",
                    day="tomorrow",
                    soc_end=float(FILL_CEILING),
                    sold=sold,
                )
                d18 = True
                meta["arbitrage_mode"] = True
                meta["source"] = "trajectory_d18"
                if "D18 tomorrow negative refill" not in reasons:
                    reasons.append("D18 tomorrow negative refill")
            else:
                sell = None
                reasons.append("D18 veto: no real ≤0 refill cluster")
                meta["source"] = "trajectory_d18_veto"
        else:
            reasons.append("D18: no remaining export HH")

    if not d18 and modes.d25_clip:
        raw = _sell(max(0.5, min(modes.sellable_kwh, modes.sellable_kwh)), surplus_floor)
        if raw:
            raw.pop("pending_later", None)
            sell = _sell_window_from_walk(raw, facts, energy=energy, cap=cap)
            sell.keep_soc = modes.keep_soc
            meta["source"] = "trajectory_split_sell"
    elif not d18 and modes.d19_hold:
        meta["source"] = "trajectory_forward_export"
    elif not d18 and modes.d17_ok:
        # Trough-above-floor clip only (P9-02). Use the p10 walk — the
        # expected-path trough unlocked 19 Aug 4 kWh that 22 Aug still needed.
        # Post-sell D30 cover still fires when sell ≥ 0.5.
        tr_p10 = extras.get("trajectory_p10") if isinstance(extras, dict) else None
        trough = _traj_trough_kwh(tr_p10, cap)
        try:
            ch = _imp("chooser")
            walked = ch.d17_p10_trough(facts, now.timestamp())
            if walked is not None:
                trough = walked if trough is None else min(trough, walked)
        except (ImportError, AttributeError):
            pass
        if trough is None:
            tr = extras.get("trajectory") if isinstance(extras, dict) else None
            trough = _traj_trough_kwh(tr, cap)
        room = d17_sell_room(float(modes.sellable_kwh or 0.0), trough, cap)
        raw = _sell(room, surplus_floor)
        if raw:
            pending = raw.pop("pending_later", None)
            sell = _sell_window_from_walk(raw, facts, energy=energy, cap=cap)
            sell.keep_soc = modes.keep_soc
            if pending:
                pending_later = _sell_window_from_walk(pending, facts, energy=energy, cap=cap)
            meta["source"] = "trajectory_surplus"

    if not d18:
        sold = float(sell.kwh or 0.0) if sell else 0.0
        headroom = _headroom_kwh(facts, sold=sold)
        chg_win = None
        used_fill = False
        material_hole = bool(
            modes.d28 and headroom >= 0.5 and _p10_deficit_kwh(facts) > 0.5
        )
        # Any published ≤0 is the charge, including when the pack is already
        # at the cap. Headroom under 0.5 kWh used to skip it, so the window
        # closed at 93% and the house drained the pack through the rest of
        # the paid prices (10 Oct, 93% at 12:19, 80% at 16:20).
        if _published_le0(facts, now):
            hold_open = max(float(headroom), 0.5)
            chg_win = _charge_win_from_need(
                facts, now=now, need=hold_open, fill_100=True, headroom=hold_open,
            )
            if chg_win and _is_le0_cluster(chg_win):
                if unpublished and str(chg_win.get("day") or "") == "tomorrow":
                    chg_win = None
                    meta["c16_fail_closed_unpublished_agile"] = True
                else:
                    used_fill = True
            else:
                chg_win = None
        if chg_win is None and modes.fill_today:
            hold_open = max(float(headroom), 0.5)
            chg_win = _charge_win_from_need(
                facts, now=now, need=hold_open, fill_100=True, headroom=hold_open, day="today"
            )
            if chg_win and _is_le0_cluster(chg_win):
                used_fill = True
            else:
                chg_win = None
        fc = (extras.get("agile_forecast") or {}) if isinstance(extras, dict) else {}
        plunge = bool(fc.get("plunge"))
        if (
            chg_win is None
            and material_hole
            and not _published_le0(facts, now)
            and not plunge
        ):
            # Cheapest published valley. Buy the cloudy stretch only: two or
            # more of the next three days short of sun. One dim day is a
            # bridge, not a pack fill. A missing forecast does not block.
            tm_best = _traj()
            run = None
            if tm_best is not None and hasattr(tm_best, "best_price_run"):
                run = tm_best.best_price_run(
                    list(getattr(facts, "slots", None) or []),
                    now_utc=now.timestamp(),
                )
            forecast_ok = False
            ctx_fc = getattr(facts, "ctx", None) or {}
            if isinstance(ctx_fc, dict):
                payload_fc = ctx_fc.get("agile_forecast")
                forecast_ok = isinstance(payload_fc, dict) and bool(payload_fc.get("ok"))
            blocked = False
            if run is not None and forecast_ok:
                blocked = not _forecast_later_dearer(facts, now, run.get("avg_import"))
            if (
                run is not None
                and not blocked
                and str(run.get("day") or "") == "today"
            ):
                stretch = _cloudy_stretch_kwh(facts)
                sun_left = 0.0
                if tm_best is not None and hasattr(tm_best, "remaining_pv_kwh"):
                    sun_left = tm_best.remaining_pv_kwh(
                        list(getattr(facts, "slots", None) or []),
                        now.timestamp(),
                    )
                # Leave the empty space the remaining sun can fill. Buying the
                # whole shortage on top of that sun is what exported it.
                buy = min(float(headroom), float(stretch))
                buy = min(buy, max(0.0, float(headroom) - min(float(headroom), sun_left)))
                if buy >= 0.5:
                    chg_win = dict(run)
                    if tm_best is not None and hasattr(tm_best, "fit_buy_to_trough"):
                        chg_win = tm_best.fit_buy_to_trough(
                            list(getattr(facts, "slots", None) or []),
                            run,
                            buy,
                            float(getattr(facts, "p_charge_kw", 8.0) or 8.0),
                        )
                    chg_win["kwh"] = round(buy, 3)
                    meta["sun_left_kwh"] = round(sun_left, 3)
                    used_fill = True
                    meta["best_price_fill"] = True
                    if forecast_ok:
                        meta["forecast_dearer_fill"] = True
        if chg_win is None and not _published_le0(facts, now):
            ladder = _price_ladder_window(facts, now)
            if ladder is not None:
                chg_win = ladder
                if ladder.get("opportunity"):
                    meta["opportunity_fill"] = True
                else:
                    meta["price_ladder"] = True
                    meta["price_ladder_pct"] = int(ladder["ladder_pct"])
                if ladder.get("live_load_ceiling"):
                    meta["live_load_ceiling"] = True
        if chg_win is None and need >= 0.05:
            # Weather need ranks by price. A 21:00+ slot yields to a
            # published slot before 16:00 when the 20% trip is earlier
            # (rev 70). soonest=True is only once stored energy is already
            # under 20%. Rev 79: a slot that starts at 16:00–20:00 is not
            # a charge. If those are the only slots left, hold.
            chg_win = _charge_win_from_need(
                facts, now=now, need=need, fill_100=False, headroom=0.0,
                soonest=energy + 1e-9 < cap * DRAIN_FLOOR_PCT / 100.0,
            )
            if chg_win and unpublished and str(chg_win.get("day") or "") == "tomorrow":
                chg_win = None
                meta["c16_fail_closed_unpublished_agile"] = True
        if (
            chg_win is None
            and modes.d26_extra >= 0.5
            and not modes.d18_ok
            and not unpublished
        ):
            hole = _charge_win_from_need(
                facts, now=now, need=modes.d26_extra, fill_100=False, headroom=0.0, day="tomorrow"
            )
            if hole and _is_le0_cluster(hole):
                chg_win = hole
        if chg_win:
            trip = ((extras.get("trajectory") or {}) if isinstance(extras, dict) else {}).get("trip_index")
            kind = (
                "fill_bridge"
                if used_fill
                else (
                    "price_ladder"
                    if meta.get("price_ladder")
                    else (
                        "opportunity"
                        if meta.get("opportunity_fill")
                        else ("bms_slice" if trip is not None else ("cover" if modes.d28 else "hole"))
                    )
                )
            )
            if kind == "hole" and not modes.d23_ok:
                chg_win = None
                meta["d23_stripped"] = True
            else:
                if plunge:
                    meta["forecast_plunge_clock"] = fc.get("clock")
                elif used_fill and _forecast_later_dearer(
                    facts, now, chg_win.get("avg_import")
                ):
                    meta["forecast_dearer_fill"] = True
                charge = _charge_window_from_walk(
                    chg_win,
                    facts,
                    kind=kind,
                    soc_end=None if meta.get("best_price_fill") else (
                        float(FILL_CEILING) if used_fill else None
                    ),
                    sold=sold,
                )
                if used_fill:
                    meta["fill_bridge"] = True
                    if meta.get("best_price_fill"):
                        if "Best-price valley" not in reasons:
                            reasons.append("Best-price valley")
                    elif "D29 peri-bridge fill" not in reasons:
                        reasons.append("D29 peri-bridge fill")
                elif meta.get("price_ladder"):
                    rung = int(meta.get("price_ladder_pct") or 0)
                    reasons.append(f"Price ladder {rung}")
                elif meta.get("opportunity_fill"):
                    reasons.append("Cheap-slot fill")
                elif trip is not None:
                    reasons.append("D30 BMS 20% floor")
                    meta["bms_floor_d30"] = True
                    if plunge:
                        meta["forecast_plunge_floor"] = True
                else:
                    reasons.append("C16 cheapest-slot cover")
                if modes.d28:
                    meta["weather_bridge_d28"] = True
                    meta["d29_fill"] = True
                meta["source"] = meta.get("source") or (
                    "trajectory_fill" if used_fill else "trajectory_need"
                )
                if (
                    not used_fill
                    and not meta.get("price_ladder")
                    and not meta.get("opportunity_fill")
                ):
                    meta["cover_reason"] = chg_win.get("reason") or "cover_cheapest"

    fc_hold = (extras.get("agile_forecast") or {}) if isinstance(extras, dict) else {}
    if fc_hold.get("plunge") and charge is None:
        meta["forecast_plunge_hold"] = True
        meta["forecast_plunge_clock"] = fc_hold.get("clock")

    if not sell and not charge:
        if need < 0.5 and not modes.d19_hold:
            reasons = reasons or ["No spare, no surplus path, no strong cheap refill — hold"]
            meta["source"] = meta.get("source") or "pre_gate_hold"
        elif not reasons:
            reasons = ["Policy hold"]

    keep = modes.keep_soc
    if sell and sell.keep_soc is None:
        sell.keep_soc = keep
    # Floor clamp: same sell hours, less kWh, so the trough until the refill
    # stays at 20%. Replay removes sell/η from the pack.
    floor_kwh = cap * DRAIN_FLOOR_PCT / 100.0
    if (
        sell is not None
        and charge is not None
        and str(charge.kind or "") in ("fill_bridge", "d18_refill")
    ):
        t_refill, _, _ = _trough_until_fill(facts, now, charge)
        if t_refill is not None:
            room = max(0.0, (float(t_refill) - floor_kwh) * ETA_DISCHARGE)
            if float(sell.kwh or 0.0) > room + 1e-9:
                sell.kwh = round(room, 3)
                meta["sell_floor_clamp"] = True
                if sell.kwh < 0.5:
                    sell = None
                    pending_later = None
                    reasons.append("D30 sell clamped: trough before refill under 20%")
            # The refill was sized against the pre-clamp sale. Once that sale
            # shrinks, the charge has to shrink with it or it overfills the pack.
            sold_now = float(sell.kwh or 0.0) if sell is not None else 0.0
            fitted = _headroom_kwh(facts, sold=sold_now)
            paid_now = float(getattr(charge, "avg_import", None) or 1.0) <= 0.0
            if float(charge.kwh or 0.0) > fitted + 1e-9 and not paid_now:
                charge.kwh = round(max(0.0, fitted), 3)
    # Closed-loop: a D18/D17 sell plus a later ≤0 fill must still cover
    # tonight's floor. Replay scores pending_charge; live writer promotes it.
    sold = float(sell.kwh or 0.0) if sell else 0.0
    tr = extras.get("trajectory") if isinstance(extras, dict) else None
    trough_kwh = None
    if isinstance(tr, dict):
        if tr.get("trough_kwh") is not None:
            trough_kwh = float(tr["trough_kwh"])
        elif tr.get("trough_pct") is not None:
            trough_kwh = float(tr["trough_pct"]) / 100.0 * cap
    need_floor = 0.0
    if trough_kwh is not None and sold >= 0.5:
        need_floor = max(0.0, floor_kwh - (trough_kwh - sold / ETA_DISCHARGE))
    trip_soon, near_floor = _cover_urgency(facts, now)
    low = trip_soon or near_floor
    fill_later = bool(
        charge
        and str(charge.kind or "") in ("fill_bridge", "d18_refill")
        and (
            str(charge.day or "") == "tomorrow"
            or (_mins_hh(charge.start) or 0) > now.hour * 60 + now.minute + 30
        )
    )
    dip_m: int | None = None
    dip_day: str | None = None
    lift = 0.0
    if fill_later:
        # Size the slice to the unclipped gap until the fill, including while
        # SOC is still above 20%. A 0.5 kWh slice after the cross does not hold.
        t_fill, dip_m, dip_day = _trough_until_fill(facts, now, charge)
        if t_fill is not None and t_fill + 1e-9 < floor_kwh:
            lift = max(0.0, (floor_kwh - float(t_fill)) / ETA_CHARGE)
            if energy + 1e-9 < floor_kwh:
                low = True
            else:
                low = book_next_slot_correction(
                    facts,
                    now,
                    charge,
                    energy=energy,
                    cap=cap,
                    trough_until_fill=t_fill,
                )
        else:
            lift = 0.0
            low = False
            dip_m, dip_day = None, None
        if sold >= 0.5:
            need_floor = max(need_floor, lift)
        else:
            need_floor = lift
    elif energy + 1e-9 < floor_kwh:
        need_floor = max(need_floor, floor_kwh - energy, need, 0.5)
        low = True
    elif trip_soon:
        # Floor lift only — do not soonest-buy the weather need (11 Sep 17:00 @60p).
        need_floor = max(need_floor, floor_kwh - energy)
        low = energy + 1e-9 < floor_kwh
    elif near_floor:
        # Cover fires, but rank by price. Soonest-earliest bought Sep 8/11
        # weather need at 20–24p and wiped the £1.12 / £0.37 wins.
        need_floor = max(need_floor, floor_kwh - energy, need)
        low = False
    if need_floor >= (0.05 if fill_later else 0.5) and (charge is None or fill_later) and pending_charge is None:
        cov = _charge_win_from_need(
            facts, now=now, need=need_floor, fill_100=False, headroom=0.0,
            soonest=low,
            before_m=dip_m if fill_later and not low else None,
            before_day=dip_day if fill_later and not low else None,
        )
        if cov and not (unpublished and str(cov.get("day") or "") == "tomorrow"):
            cover_w = _charge_window_from_walk(
                cov, facts, kind="bms_slice", sold=sold
            )
            slice_m = _mins_hh(cover_w.start) or 0
            fill_m = _mins_hh(charge.start) if charge else None
            before_fill = fill_later and (
                str(charge.day or "today") != "today"
                or fill_m is None
                or slice_m + 30 < fill_m
            )
            if fill_later and (low or before_fill):
                pending_charge = charge
                charge = cover_w
            elif charge is None:
                charge = cover_w
            else:
                pending_charge = cover_w
            reasons.append("D30 post-sell floor cover")
            meta["bms_floor_d30"] = True
            if fill_later:
                meta["d30_floor_lift_only"] = True
                meta["forecast_short_kwh"] = forecast_shortfall_kwh(facts)
                meta["book_next_slot"] = bool(low)
    if sell and charge:
        mode = "export_and_charge"
    elif sell:
        mode = "export"
    elif charge:
        mode = "charge"
    else:
        mode = "hold"
    intent = Intent(
        mode=mode,
        sell=sell,
        charge=charge,
        pending_charge=pending_charge,
        pending_later=pending_later,
        keep_soc=keep,
        reasons=reasons,
        ok=True,
        meta=meta,
    )
    intent.plan = plan_from_intent(intent)
    if CHOOSER_ENABLED:
        try:
            ch = _imp("chooser")
        except ImportError:
            ch = None
        if ch is not None and hasattr(ch, "choose"):
            picked = ch.choose(facts, modes, now, intent)
            if picked is not None:
                intent = picked
                intent.plan = plan_from_intent(intent)
    tr = extras.get("trajectory") if isinstance(extras, dict) else None
    chg = intent.charge
    if isinstance(tr, dict) and chg is not None and str(chg.kind or "") in ("fill_bridge", "d18_refill"):
        tk = tr.get("trough_kwh")
        if tk is None and tr.get("trough_pct") is not None:
            tk = float(tr["trough_pct"]) / 100.0 * cap
        raw_m = _mins_hh(tr.get("trough_local") or tr.get("trough_hh"))
        dip_day = tr.get("trough_day") or tr.get("day")
        trip_m = _mins_hh(tr.get("trip_local"))
        clock_m = trip_m if trip_m is not None else _mins_hh(tr.get("trough_local") or tr.get("trough_hh"))
        fill_m = _mins_hh(chg.start) if chg.start else None
        trough_before = (
            tk is not None
            and float(tk) + 1e-9 < cap * DRAIN_FLOOR_PCT / 100.0
            and raw_m is not None
            and (
                str(chg.day or "") == "tomorrow"
                or (fill_m is not None and int(raw_m) + 1 < fill_m)
            )
        )
        if trough_before and clock_m is not None:
            floor_kwh = cap * DRAIN_FLOOR_PCT / 100.0
            cov = _charge_win_from_need(
                facts, now=now,
                need=max(0.5, (floor_kwh - float(tk)) / ETA_CHARGE),
                fill_100=False, headroom=0.0, soonest=False,
                before_m=(
                    20 * 60
                    if now.hour * 60 + now.minute < 20 * 60
                    else int(clock_m)
                ),
                before_day=str(dip_day) if dip_day else None,
                floor_cover=True,
            )
            if cov:
                sold = float(intent.sell.kwh or 0.0) if intent.sell else 0.0
                cover_w = _charge_window_from_walk(cov, facts, kind="bms_slice", sold=sold)
                slice_m = _mins_hh(cover_w.start)
                now_m = now.hour * 60 + now.minute
                trough_m = int(clock_m)
                if trough_m <= now_m:
                    cover_between = (
                        slice_m is not None
                        and (slice_m > now_m or slice_m <= now_m < slice_m + 30)
                        and str(cover_w.day or "") != "tomorrow"
                    )
                else:
                    cover_between = (
                        trough_m > now_m
                        and slice_m is not None
                        and now_m < slice_m < trough_m
                        and str(cover_w.day or "") != "tomorrow"
                    )
                if (
                    cover_between
                    and not (
                        now_m < 20 * 60
                        and slice_m is not None
                        and slice_m >= 20 * 60
                    )
                    and (
                        str(chg.day or "") == "tomorrow"
                        or fill_m is None
                        or fill_m < now_m
                        or slice_m + 30 < fill_m
                    )
                ):
                    intent.pending_charge = chg
                    intent.charge = cover_w
                    if "D30 floor before later fill" not in intent.reasons:
                        intent.reasons.append("D30 floor before later fill")
    _apply_morning_floor(intent, facts, now, cap, tr)
    _apply_sell_bounds(intent, facts, now, cap)
    _apply_early_charge_topup(intent, now, cap)
    intent.plan = plan_from_intent(intent)
    return intent


def trajectory_compose(facts: Facts, *, now: datetime | None = None) -> dict[str, Any]:
    """Presentation plan from the walk. Live decide() uses trajectory_intent."""
    return trajectory_intent(facts, now=now).plan


def decide(
    facts: Facts,
    *,
    compose: Callable[..., Any] | None = None,
) -> Intent:
    """Pure policy. Live path builds Intent from the walk + D-rule constraints."""
    if not facts.soc_valid:
        return hold_intent(
            facts.ctx.get("battery", {}).get("soc_deferred_reason") or "soc_unusable",
            facts=facts,
            ok=True,
        )
    if str((facts.data_quality or {}).get("pv") or "") == "missing":
        return hold_intent("pv_missing", facts=facts, ok=True)
    ctx = facts.ctx or {}
    now = _facts_now(facts)
    if compose is not None:
        intent = _accept_compose_inject(compose, facts, ctx)
    else:
        intent = trajectory_intent(facts, now=now)
    _attach_walk_side_slots(intent, facts, now)
    intent.plan = plan_from_intent(intent)
    apply_trajectory_need(intent, facts)
    apply_owned_horizon_gates(intent, facts)
    apply_dst_clip(intent, facts)
    _reattach_live_windows(intent, facts)
    _respect_charge_ceiling(intent)
    intent.fingerprint = intent_fingerprint(intent)
    intent.plan.setdefault("meta", {})["intent_fingerprint"] = intent.fingerprint
    return intent


def _respect_charge_ceiling(intent: Intent) -> None:
    """Backstop: no charge leaves policy above its kind's ceiling (limits.py).

    Builders already size to the ceiling; this only catches a target set
    elsewhere so rails never have to change the Intent for it.
    """
    for name in ("charge", "pending_charge"):
        win = getattr(intent, name, None)
        if win is None or win.soc_end is None:
            continue
        ceil = float(charge_ceiling_pct(win.kind))
        if float(win.soc_end) > ceil + 1e-9:
            win.soc_end = ceil
            if isinstance(intent.meta, dict):
                intent.meta.setdefault("ceiling_clamped", []).append(name)


def _floor_bridge_kwh(facts: Facts, win: Any, *, use_load_high: bool = True) -> float:
    """kWh that holds 20% from this window until the next cheap slot.

    Independent of project().need, which stops at today's run and reads 0
    while that run is still ahead. 0 when the walk stays above the floor,
    or when the window is not on today's cheap run.
    """
    tm = _traj()
    if tm is None or not hasattr(tm, "trough_until_index"):
        return 0.0
    slots = list(getattr(facts, "slots", None) or [])
    start = str(getattr(win, "start", "") or "")[:5]
    day = str(getattr(win, "day", "") or "")
    idx = None
    for i, slot in enumerate(slots):
        if str(tm._slot_day(slot) or "") != day:
            continue
        if str(tm._slot_local(slot) or "")[:5] != start:
            continue
        idx = i
        break
    if idx is None or day != "today":
        return 0.0
    try:
        hh, mm = [int(part) for part in start.split(":")]
    except ValueError:
        return 0.0
    # The protected buy is the afternoon valley. A 21:00-or-later cover
    # stays on project().need and is not rebuilt into an evening bridge.
    if hh * 60 + mm >= 16 * 60:
        return 0.0
    now = _facts_now(facts)
    now_utc = now.timestamp()
    run = _valley_on_day(tm, slots, now_utc, "today")
    if not run:
        return 0.0
    lo = int(run["index"])
    hi = lo + max(1, int(run.get("n_hh") or 1)) - 1
    if not (lo <= idx <= hi):
        return 0.0
    cap = float(getattr(facts, "capacity_kwh", 32) or 32.0) or 32.0
    energy = float(getattr(facts, "energy_kwh", 0) or 0.0)
    at = tm.energy_before_index(
        slots, energy_kwh=energy, now_utc=now_utc, index=idx, use_load_high=use_load_high
    )
    tom = _valley_on_day(tm, slots, now_utc, "tomorrow")
    if tom is not None and int(tom["index"]) > idx:
        until = int(tom["index"])
    else:
        until = next(
            (i for i, slot in enumerate(slots) if tm._slot_day(slot) == "tomorrow" and i > idx),
            None,
        )
    trough = tm.trough_until_index(
        slots,
        energy_kwh=at,
        now_utc=now_utc,
        from_index=idx,
        until_index=until,
        use_load_high=use_load_high,
    )
    return max(0.0, cap * DRAIN_FLOOR_PCT / 100.0 - float(trough))


def apply_trajectory_need(intent: Intent, facts: Facts) -> Intent:
    """C16: charge kWh / keep from the slot-path trough.

    Compose already set clocks from the walk. This resizes
    cover/hole kWh to the trough, keeps fill_bridge / D18 whole-window,
    and drops unpublished tomorrow. Live sessions are not resized.
    """
    extras = getattr(facts, "extras", None) or {}
    traj = extras.get("trajectory") if isinstance(extras, dict) else None
    if not isinstance(traj, dict):
        try:
            tm = _imp("trajectory")
        except Exception:
            return intent
        now = _facts_now(facts)
        t = tm.project(
            list(getattr(facts, "slots", None) or []),
            energy_kwh=float(getattr(facts, "energy_kwh", 0) or 0),
            capacity_kwh=float(getattr(facts, "capacity_kwh", 32) or 32),
            floor_pct=float(getattr(facts, "floor_pct", DRAIN_FLOOR_PCT) or DRAIN_FLOOR_PCT),
            now=now,
        )
        traj = t.to_dict()
        if isinstance(extras, dict):
            extras["trajectory"] = traj
    need = float(traj.get("need_kwh") or 0.0)
    unpublished = bool(traj.get("unpublished_agile"))
    chg = intent.charge
    if chg is None:
        if need >= 0.5 and not unpublished:
            # Cover-only: do not invent a window if compose held for a
            # named reason (horizon / D28). Fail-closed stays fail-closed.
            hz = ((facts.data_quality or {}).get("horizon") or {})
            if str(hz.get("state") or "") == "unknown":
                return intent
        return intent
    kind = str(getattr(chg, "kind", "") or "")
    if _live_helper_on(facts, "charge"):
        return intent
    if kind == "price_ladder":
        # Rev 78. The rung is above the 20% survival need. Do not shrink it.
        intent.reasons.append(f"c16_need={need:.2f}_keep_ladder")
        return intent
    if kind == "opportunity":
        # The buy is the gap from this valley to the next cheap one.
        # Pre-valley need can be 0. Do not drop the window for that.
        intent.reasons.append(f"c16_need={need:.2f}_keep_opportunity")
        return intent
    if kind in ("fill_bridge", "d18_refill"):
        # ≤0 / D18 refill keeps the whole window. A positive fill that
        # delivers nothing is dropped. A negative price stays armed at the
        # 93% cap so a later dip in the same window can charge again.
        rate = getattr(chg, "avg_import", None)
        try:
            paid = rate is not None and float(rate) <= 0.0
        except (TypeError, ValueError):
            paid = False
        if float(getattr(chg, "kwh", 0) or 0.0) < 0.05 and not paid:
            intent.charge = None
            _sync_mode(intent)
            intent.reasons.append(f"c16_need={need:.2f}_dropped_empty_fill")
            intent.plan = plan_from_intent(intent)
            return intent
        if paid:
            chg.soc_end = float(FILL_CEILING)
            if float(getattr(chg, "kwh", 0) or 0.0) < 0.5:
                chg.kwh = 0.5
        intent.reasons.append(f"c16_need={need:.2f}_keep_fill")
        return intent
    if unpublished and str(getattr(chg, "day", "") or "") == "tomorrow":
        # Do not invent tomorrow fill clocks before Agile lands.
        intent.charge = None
        if not intent.sell:
            intent.mode = "hold"
        intent.reasons.append("c16_fail_closed_unpublished_agile")
        _sync_mode(intent)
        return intent
    if kind in ("cover", "bms_slice", "hole") or kind == "":
        old = float(getattr(chg, "kwh", 0) or 0.0)
        applied = need
        bridge = _floor_bridge_kwh(facts, chg)
        bridge_expected = _floor_bridge_kwh(facts, chg, use_load_high=False)
        if bridge >= bridge_expected + 0.3:
            if isinstance(intent.meta, dict):
                intent.meta["live_load_ceiling"] = True
        if bridge >= LADDER_MIN_KWH and bridge > applied + 1e-6:
            # The run cut need to the whisker before the valley. The buy
            # on the valley is the evening survival, and it stays.
            applied = bridge
        p_chg = float(getattr(facts, "p_charge_kw", 8.0) or 8.0)
        win_cap = _window_kwh_cap(chg, p_chg)
        if win_cap is not None and win_cap > 0:
            applied = min(applied, win_cap)
        cap = float(getattr(facts, "capacity_kwh", 32) or 32)
        energy = float(getattr(facts, "energy_kwh", 0) or 0)
        if cap > 0:
            applied = min(applied, room_to_ceiling_kwh(energy, cap, kind))
        # Resizing used to leave the old SOC target in place when the
        # fitted buy was ~0, so the card showed 0.0 kWh and 39% → 41%
        # and still called it a fill. Drop that window.
        if applied < 0.05:
            intent.charge = None
            _sync_mode(intent)
            intent.reasons.append(
                f"c16_need={need:.2f}_dropped_empty_was={old:.2f}"
            )
            intent.plan = plan_from_intent(intent)
            return intent
        chg.kwh = round(applied, 3)
        if cap > 0:
            chg.soc_end = soc_end_pct(energy, applied, cap, kind)
        intent.reasons.append(f"c16_need={need:.2f}_applied={applied:.2f}_was={old:.2f}")
        extras["trajectory_applied"] = True
    return intent


def _window_kwh_cap(win: Any, p_kw: float, *, eta: float = ETA_CHARGE) -> float | None:
    """Physical kWh the charge window can take — rails refuse a 20 kWh 2h fill."""
    try:
        sh, sm = [int(x) for x in str(getattr(win, "start", "") or "")[:5].split(":")]
        eh, em = [int(x) for x in str(getattr(win, "end", "") or "")[:5].split(":")]
    except (TypeError, ValueError):
        return None
    mins = (eh * 60 + em) - (sh * 60 + sm)
    if mins <= 0:
        mins += 24 * 60
    return max(0.0, (mins / 60.0) * float(p_kw or 0.0) * float(eta))


def _sync_mode(intent: Intent) -> None:
    if intent.sell and intent.charge:
        intent.mode = "export_and_charge"
    elif intent.sell:
        intent.mode = "export"
    elif intent.charge:
        intent.mode = "charge"
    else:
        intent.mode = "hold"


def _live_helper_on(facts: Facts, kind: str) -> bool:
    live = getattr(facts, "live_windows", None) or {}
    pinned = live.get(kind) or {}
    return bool(pinned.get("helper_on"))


def _today_piece(
    start: Any, end: Any, on_date: Any, today: str, now: datetime | None = None
) -> tuple[str, str] | None:
    """Today-only helper piece of a (possibly wrap) window. None if not today.

    Match writer.helper_window_today: wrap that starts today keeps the full
    clocks, except in the morning piece (now < end) after HA date-flip —
    then 00:00–end, not a 23:59 stub.
    """
    try:
        sh, sm = [int(x) for x in str(start)[:5].split(":")]
        eh, em = [int(x) for x in str(end)[:5].split(":")]
    except (TypeError, ValueError):
        return None
    s_m, e_m = sh * 60 + sm, eh * 60 + em
    on = str(on_date or today)[:10]
    ss, ee = f"{sh:02d}:{sm:02d}", f"{eh:02d}:{em:02d}"
    if s_m < e_m:
        if on == today:
            return (ss, ee)
        # I16 00:00–end restamp dated yesterday is still this morning.
        if now is not None and s_m == 0 and e_m <= 12 * 60:
            now_m = now.hour * 60 + now.minute
            if now_m < e_m:
                try:
                    if date.fromisoformat(on) + timedelta(days=1) == date.fromisoformat(
                        today
                    ):
                        return (ss, ee)
                except ValueError:
                    return None
        return None
    try:
        d0 = date.fromisoformat(on)
    except ValueError:
        return None
    d1 = (d0 + timedelta(days=1)).isoformat()
    now_m = None
    if now is not None:
        now_m = now.hour * 60 + now.minute
    if on == today:
        if now_m is not None and s_m > e_m and now_m < e_m:
            return ("00:00", ee)
        return (ss, ee)
    if d1 == today:
        return ("00:00", ee)
    return None


def _mins_hh(val: Any) -> int | None:
    try:
        parts = str(val)[:5].split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except (TypeError, ValueError, IndexError):
        return None


def _start_in_piece(start: Any, piece: tuple[str, str] | None) -> bool:
    if not piece:
        return False
    now_m = _mins_hh(start)
    s_m, e_m = _mins_hh(piece[0]), _mins_hh(piece[1])
    if now_m is None or s_m is None or e_m is None:
        return False
    if s_m <= e_m:
        return s_m <= now_m < e_m
    return now_m >= s_m or now_m < e_m


def _piece_overlap(a: tuple[str, str] | None, b: tuple[str, str] | None) -> bool:
    """True when two today-pieces share any minute (wrap-safe)."""
    if not a or not b:
        return False
    as_, ae = _mins_hh(a[0]), _mins_hh(a[1])
    bs, be = _mins_hh(b[0]), _mins_hh(b[1])
    if None in (as_, ae, bs, be):
        return False

    def _ivals(s: int, e: int) -> list[tuple[int, int]]:
        if s <= e:
            return [(s, e)]
        return [(s, 24 * 60), (0, e)]

    for a0, a1 in _ivals(as_, ae):
        for b0, b1 in _ivals(bs, be):
            if a0 < b1 and b0 < a1:
                return True
    return False


def _live_session_same(
    win: Any, pin: dict, today: str, now: datetime | None = None
) -> bool:
    """True when the composed window is the live helper session, not a later fill.

    A started-HH picker that moved start to 18:00 inside a live 17:30–00:30
    window is the same session (I4: never move the live start). A wrap
    23:30–06:00 and its I16 morning piece 00:00–06:00 are the same session.
    """
    if win is None:
        return False
    lp = _today_piece(pin.get("start"), pin.get("end"), pin.get("date"), today, now=now)
    if _start_in_piece(getattr(win, "start", None), lp):
        return True
    np = _today_piece(win.start, win.end, getattr(win, "date", None), today, now=now)
    if lp and np and np[0] == lp[0]:
        return True
    # 17:00–19:00 peak-hold vs a live 17:30–… helper is the same evening sell.
    if _piece_overlap(np, lp):
        return True
    return str(getattr(win, "start", "") or "")[:5] == str(pin.get("start") or "")[:5]


def _reattach_live_windows(intent: Intent, facts: Facts) -> None:
    """Restore a live helper-ON window that compose/gates dropped.

    A *different* composed session is left on the Intent so the writer can
    stash it as pending (I8) instead of overwriting the live clocks here.
    """
    live = getattr(facts, "live_windows", None) or {}
    today = str(getattr(facts, "today", "") or "")[:10]
    now = None
    try:
        raw = str(getattr(facts, "now_iso", "") or "")
        if raw:
            now = datetime.fromisoformat(raw)
            if now.tzinfo is None:
                now = now.replace(tzinfo=TZ)
    except (TypeError, ValueError):
        now = None
    changed = False
    sell_pin = live.get("sell") or {}
    if sell_pin.get("helper_on") and sell_pin.get("start") and sell_pin.get("end"):
        start = str(sell_pin["start"])[:5]
        end = str(sell_pin["end"])[:5]
        day = str(sell_pin.get("date") or today)[:10]
        keep = sell_pin.get("keep_soc")
        if intent.sell and not _live_session_same(
            intent.sell, sell_pin, today or day, now=now
        ):
            if "live_sell_deferred_new_window" not in intent.reasons:
                intent.reasons.append("live_sell_deferred_new_window")
        elif intent.sell:
            intent.sell.start = start
            intent.sell.end = end
            if day:
                intent.sell.date = day
            if "live_sell_start_pinned" not in intent.reasons:
                intent.reasons.append("live_sell_start_pinned")
            exp = intent.plan.get("export") if isinstance(intent.plan.get("export"), dict) else None
            if exp is not None:
                exp["enabled"] = True
                exp["start"] = start
                exp["end"] = end
        else:
            intent.sell = Window(
                start=start,
                end=end,
                date=day,
                keep_soc=float(keep) if keep is not None else None,
                kind="sell",
            )
            intent.reasons.append("live_sell_kept")
            if "live_sell_start_pinned" not in intent.reasons:
                intent.reasons.append("live_sell_start_pinned")
            changed = True
            exp = intent.plan.get("export") if isinstance(intent.plan.get("export"), dict) else None
            if exp is not None:
                exp["enabled"] = True
                exp["start"] = start
                exp["end"] = end
    ch_pin = live.get("charge") or {}
    if ch_pin.get("helper_on") and ch_pin.get("start") and ch_pin.get("end"):
        start = str(ch_pin["start"])[:5]
        end = str(ch_pin["end"])[:5]
        day = str(ch_pin.get("date") or today)[:10]
        target = ch_pin.get("target")
        if intent.charge and not _live_session_same(
            intent.charge, ch_pin, today or day, now=now
        ):
            if "live_charge_deferred_new_window" not in intent.reasons:
                intent.reasons.append("live_charge_deferred_new_window")
        elif intent.charge:
            intent.charge.start = start
            intent.charge.end = end
            if day:
                intent.charge.date = day
            if "live_charge_start_pinned" not in intent.reasons:
                intent.reasons.append("live_charge_start_pinned")
            chg = intent.plan.get("charge") if isinstance(intent.plan.get("charge"), dict) else None
            if chg is not None:
                chg["enabled"] = True
                chg["start"] = start
                chg["end"] = end
        else:
            intent.charge = Window(
                start=start,
                end=end,
                date=day,
                soc_end=float(target) if target is not None else None,
                kind=str(ch_pin.get("kind") or "cover"),
            )
            intent.reasons.append("live_charge_kept")
            if "live_charge_start_pinned" not in intent.reasons:
                intent.reasons.append("live_charge_start_pinned")
            changed = True
            chg = intent.plan.get("charge") if isinstance(intent.plan.get("charge"), dict) else None
            if chg is not None:
                chg["enabled"] = True
                chg["start"] = start
                chg["end"] = end
    if changed:
        _sync_mode(intent)
        intent.plan["mode"] = intent.mode


DST_AFTER_FOLD = "02:00"
DST_BEFORE_FOLD = "01:00"


def apply_dst_clip(intent: Intent, facts: Facts) -> Intent:
    """I15: new windows must not touch the UK DST fold. Keep the after-fold piece.

    Rails still refuse a leftover fold window. Live helper-ON sessions stay.
    """
    today = str(getattr(facts, "today", "") or "")[:10]
    changed = False
    log = intent.meta.setdefault("window_changes", []) if isinstance(intent.meta, dict) else []
    for slot_name, live_kind in (("sell", "sell"), ("charge", "charge"), ("pending_charge", None), ("pending_later", None)):
        win = getattr(intent, slot_name, None)
        if not win or (live_kind and _live_helper_on(facts, live_kind)):
            continue
        before = f"{win.start}-{win.end} {win.date}"
        if not _clip_dst_touching_window(win, today):
            setattr(intent, slot_name, None)
            if live_kind:
                intent.reasons.append("dst_fold_clipped")
            intent.reasons.append(f"dst_fold_clipped: dropped {win.kind or slot_name} {before}")
            log.append({"slot": slot_name, "kind": win.kind, "action": "dropped", "window": before, "reason": "dst_fold"})
            changed = True
        elif f"{win.start}-{win.end} {win.date}" != before:
            now_w = f"{win.start}-{win.end} {win.date}"
            intent.reasons.append(f"dst_fold_clipped: {win.kind or slot_name} {before} -> {now_w}")
            log.append({"slot": slot_name, "kind": win.kind, "action": "clipped", "window": before, "now": now_w, "reason": "dst_fold"})
            changed = True
    if changed:
        _sync_mode(intent)
        intent.plan["mode"] = intent.mode
        for key, win in (("export", intent.sell), ("charge", intent.charge)):
            block = intent.plan.get(key) if isinstance(intent.plan.get(key), dict) else None
            if block is None or win is None:
                continue
            block["start"] = win.start
            block["end"] = win.end
            block["date"] = win.date
            if key == "charge":
                block["day"] = getattr(win, "day", None)
    return intent


def _clip_dst_touching_window(win: Window | None, today: str) -> bool:
    """True if the window is kept (possibly clipped to 02:00–end).

    The kept piece is dated on the fold day. A Saturday 23:30–05:00 that
    runs through Sunday's repeated hour becomes Sunday 02:00–05:00, so
    the writer does not treat 02:00 as Saturday morning already gone.
    """
    if win is None or not getattr(win, "start", None) or not getattr(win, "end", None):
        return False
    try:
        on = date.fromisoformat(str(win.date or today)[:10])
    except ValueError:
        return True
    try:
        today_d = date.fromisoformat(str(today)[:10]) if today else None
    except ValueError:
        today_d = None
    try:
        fold_day = _imp("rails").dst_fold_day(win.start, win.end, on, today_d)
    except Exception:
        return True
    if fold_day is None:
        return True
    end_m = _mins_hh(win.end)
    if end_m is None:
        return False
    if end_m <= 2 * 60:
        # 24 Oct 2026: a 19:00-02:00 hold was dropped whole. Keep the part
        # before the fold hour (end 01:00) when there is one: the window
        # wraps midnight into the fold day, or starts before 01:00 on it.
        # Same on the spring-forward night (01:00-02:00 does not exist).
        start_m = _mins_hh(win.start)
        wraps = start_m is not None and start_m > end_m
        before = wraps or (start_m is not None and start_m < 60 and fold_day == on)
        if not before or start_m == 60:
            return False
        win.end = DST_BEFORE_FOLD
        return True
    win.start = DST_AFTER_FOLD
    if fold_day != on:
        win.date = fold_day.isoformat()
        if str(getattr(win, "day", "") or "") == "today":
            win.day = "tomorrow"
    return True


def apply_owned_horizon_gates(intent: Intent, facts: Facts) -> Intent:
    """C5: unknown/bad = no sell and no D28 fill-to-100. Keep D30 / D29 / D18 refill.

    A helper that is already ON is not a new sell/fill — leave it for
    _reattach_live_windows so fail-closed cannot drop a live window.
    """
    hz = (getattr(facts, "data_quality", None) or {}).get("horizon")
    if not isinstance(hz, dict):
        return intent
    state = str(hz.get("state") or "")
    if state not in ("unknown", "bad"):
        return intent
    extras = getattr(facts, "extras", None) or {}
    mf = extras.get("mode_facts") if isinstance(extras, dict) else None
    if not isinstance(mf, dict):
        mf = {}
    src = str((getattr(intent, "meta", None) or {}).get("source") or "")
    d18_sell = bool(mf.get("d18_ok")) or src.startswith("trajectory_d18") or str(
        getattr(intent.charge, "kind", "") or ""
    ) == "d18_refill"
    changed = False
    if intent.sell and not _live_helper_on(facts, "sell") and not d18_sell:
        intent.sell = None
        intent.reasons.append("horizon_fail_closed_no_sell")
        changed = True
    kind = str(getattr(intent.charge, "kind", "") or "") if intent.charge else ""
    if (
        intent.charge
        and kind not in ("bms_slice", "fill_bridge", "d18_refill")
        and not _live_helper_on(facts, "charge")
    ):
        intent.charge = None
        intent.reasons.append("horizon_fail_closed_no_d28_fill")
        changed = True
    # Pending cover/hole is also a new D28 fill — drop it so writer
    # promote cannot put it back on after this gate.
    keep_kinds = ("bms_slice", "fill_bridge", "d18_refill")
    for slot_name in ("pending_charge", "pending_later"):
        slot = getattr(intent, slot_name, None)
        if slot and str(getattr(slot, "kind", "") or "") not in keep_kinds:
            setattr(intent, slot_name, None)
            changed = True
            if "horizon_fail_closed_no_d28_fill" not in intent.reasons:
                intent.reasons.append("horizon_fail_closed_no_d28_fill")
    if changed:
        if intent.charge is None:
            sell = intent.sell
            for slot_name in ("pending_charge", "pending_later"):
                pend = getattr(intent, slot_name, None)
                if not pend:
                    continue
                if str(getattr(pend, "kind", "") or "") not in keep_kinds:
                    continue
                overlap = False
                if sell:
                    try:
                        overlap = bool(
                            _imp("rails")._windows_overlap(
                                sell, pend, today=getattr(facts, "today", None)
                            )
                        )
                    except Exception:
                        overlap = False
                if overlap:
                    continue
                intent.charge = pend
                if slot_name == "pending_charge":
                    intent.pending_charge = getattr(intent, "pending_later", None)
                    intent.pending_later = None
                else:
                    intent.pending_later = None
                break
        _sync_mode(intent)
        exp = intent.plan.get("export") if isinstance(intent.plan.get("export"), dict) else None
        if exp is not None and intent.sell is None:
            exp["enabled"] = False
        chg = intent.plan.get("charge") if isinstance(intent.plan.get("charge"), dict) else None
        if chg is not None and intent.charge is None:
            chg["enabled"] = False
        intent.plan["mode"] = intent.mode
    return intent
