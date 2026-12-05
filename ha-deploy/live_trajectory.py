"""C16 trajectory — leftover energy is SOC; need is the slot-path trough.

Pure functions. No HA. No Predbat. Facts/policy call this; surplus.py stays
the v1 blob path (Q1).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
DRAIN_FLOOR_PCT = 20.0
D31_RESIDUAL_HOURS = 4.0
D31_LOOKBACK_HOURS = 3.0
try:
    from ai_solar.efficiency import ETA_CHARGE, ETA_DISCHARGE
except ImportError:  # pragma: no cover - test load
    try:
        from efficiency import ETA_CHARGE, ETA_DISCHARGE
    except ImportError:
        from live_efficiency import ETA_CHARGE, ETA_DISCHARGE

CHARGE_ETA = ETA_CHARGE
DISCHARGE_ETA = ETA_DISCHARGE
PEAK_START_M = 16 * 60
PEAK_END_M = 20 * 60
# Evening export peak used for D17/D18 sell clocks. 19:00–19:30 is still
# peak (4 Sep v1). Shoulder from 19:30 (20:00–21:00) is never a new sell.
CORE_SELL_START_M = 17 * 60
CORE_SELL_END_M = 19 * 60 + 30
DAYLIGHT_START_M = 8 * 60
DAYLIGHT_END_M = 16 * 60
# D18 / D29 refill: a one-HH −0.1p blip is not a recharge (4 Sep 08:00 vs 09:30).
MIN_REFILL_HH = 4
# Adjacent pre-cluster lead: 1p-class only. 15p pulled Sat 5 Sep D18 morning
# and cost G1′ £1.21. 6 Sep 08:30 @1p is the intended v1 lead-in.
FILL_LEAD_MAX = 0.02
# D29 rev 65: material p10 hole may fill on import strictly below 5p.
SHORTFALL_FILL_BELOW_GBP = 0.05
SHORTFALL_LATER_MARGIN_GBP = 0.015
# P9 objective (2026-09-14): wear is throughput £/kWh both ways. Flat 25p is
# only the fallback / `--terminal flat` residual. Do not retune these to a day.
WEAR_GBP_PER_KWH = 0.03
RESIDUAL_VALUE_GBP = 0.25
LOW_PV_KWH = 5.0
CLIP_SOC_PCT = 95.0
# P9-05 kept 2026-09-14 — reasons, not knobs. Do not delete without a G2 harness:
# policy.SOONEST_COVER_PCT 25.2 = Aug 22 00:05 CF SOC 25.18% (trip-order alone fails G2).
# policy.D17_SELL_CAP 4.0 = largest closed-loop cap with h<20 ≤ v1 (uncapped 11, 6.0 → 9).
# policy D18 keep +1.0 kWh = Aug 30→31 until-refill buffer; chooser does not replace D18.
# policy D18 refill max(8.0, sellable×0.95) = 4 HH × 8 kW × 0.5 ≤0 pipe, not a day fit.


def _f(val: Any, default: float | None = None) -> float | None:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def apply_throughput_wear(
    energy_gbp: float,
    buy_kwh: float,
    sell_kwh: float,
    *,
    wear: float = WEAR_GBP_PER_KWH,
) -> float:
    """Energy £ plus wear × (buy + sell). Symmetric — equal kWh leaves Δ unchanged."""
    return float(energy_gbp) + float(wear) * (float(buy_kwh or 0.0) + float(sell_kwh or 0.0))


def mean_cheapest_n(rates: list[float], n: int = 4) -> float | None:
    vals = [float(x) for x in rates if x is not None]
    if not vals:
        return None
    take = sorted(vals)[: max(1, min(int(n), len(vals)))]
    return sum(take) / len(take)


def day_spread_gbp(
    *,
    peak_export: float,
    cheap4_import: float,
    wear: float = WEAR_GBP_PER_KWH,
    eta: float | None = None,
    eta_c: float = CHARGE_ETA,
    eta_d: float = DISCHARGE_ETA,
) -> float:
    """exp_peak×η_d − cheap4/η_c − wear. Positive ⇒ D18/D23-class buy-to-sell pays.

    Per stored kWh, so the trade clears on round trip η_c×η_d. ``eta`` (legacy)
    sets both.
    """
    if eta is not None:
        eta_c = eta_d = float(eta)
    return float(peak_export) * float(eta_d) - float(cheap4_import) / float(eta_c) - float(wear)


def terminal_price_gbp(
    *,
    next_load_kwh: float | None = None,
    next_pv_kwh: float | None = None,
    next_import_overnight: list[float] | None = None,
    next_export_peak: list[float] | None = None,
    soc_end_pct: float | None = None,
    eta: float = DISCHARGE_ETA,
    fallback: float = RESIDUAL_VALUE_GBP,
    mode: str = "marginal",
) -> float:
    """£/kWh of leftover SOC at the horizon end.

    marginal: clip (≥95%) → 0; next-day short (load>PV) → cheapest-4h import;
    spill (PV≥load) → mean peak export × η; missing next-day data → fallback.
    flat: always fallback (P8 residual).
    """
    if str(mode or "marginal") == "flat":
        return float(fallback)
    if soc_end_pct is not None and float(soc_end_pct) + 1e-9 >= CLIP_SOC_PCT:
        return 0.0
    if next_load_kwh is None or next_pv_kwh is None:
        return float(fallback)
    if float(next_load_kwh) > float(next_pv_kwh):
        cheap = mean_cheapest_n(list(next_import_overnight or []), 4)
        return float(fallback) if cheap is None else cheap
    peak = [float(x) for x in (next_export_peak or []) if x is not None]
    if not peak:
        return float(fallback)
    return (sum(peak) / len(peak)) * float(eta)


def residual_soc_gbp(
    soc_end_pct: float,
    ref_soc_pct: float,
    *,
    cap_kwh: float = 32.0,
    price_gbp: float = RESIDUAL_VALUE_GBP,
) -> float:
    """Credit for leftover SOC vs a reference (meter or v1). Positive = we hold more."""
    return (float(soc_end_pct) - float(ref_soc_pct)) / 100.0 * float(cap_kwh) * float(price_gbp)


def g13_low_pv_rows(
    days: dict[str, dict[str, Any]],
    *,
    threshold: float = LOW_PV_KWH,
) -> list[dict[str, Any]]:
    """Days whose meter PV is below threshold, with v2−v1 Δ."""
    rows = []
    for iso in sorted(days):
        rec = days[iso] or {}
        pv = _f(rec.get("pv_meter"), rec.get("pv"))
        if pv is None or float(pv) >= float(threshold):
            continue
        v1 = float(rec.get("v1_cost") or 0.0)
        v2 = float(rec.get("v2_cost") or 0.0)
        rows.append({"day": iso, "pv": float(pv), "v1": v1, "v2": v2, "delta": v2 - v1})
    return rows


def g13_pass(rows: list[dict[str, Any]], *, each_max: float = 0.30) -> bool:
    if not rows:
        return True
    if any(float(r["delta"]) > float(each_max) + 1e-9 for r in rows):
        return False
    return sum(float(r["delta"]) for r in rows) <= 1e-9


def g14_disagree(
    *,
    spread: float | None,
    buy_to_sell: bool,
    held_with_sellable: bool,
) -> str | None:
    """None if policy sign matches the computed spread. Else a reason tag."""
    if spread is None:
        return None
    # 2p deadband: wear is 3p, a +1p print is noise (Aug 28).
    if abs(float(spread)) <= 0.02:
        return None
    if spread > 1e-9 and held_with_sellable:
        return "spread_pos_held"
    if spread < -1e-9 and buy_to_sell:
        return "spread_neg_arb"
    return None


def _hhmm_m(text: Any) -> int | None:
    s = str(text or "")
    if len(s) < 4 or ":" not in s:
        return None
    try:
        hh, mm = s[:5].split(":")
        return int(hh) * 60 + int(mm)
    except (TypeError, ValueError):
        return None


def daylight_weight(start_m: int) -> float:
    """Simple solar shape 08:00–16:00. Zero outside. Not hours_left smear."""
    if start_m < DAYLIGHT_START_M or start_m >= DAYLIGHT_END_M:
        return 0.0
    # Half-sine over the eight daylight hours.
    span = float(DAYLIGHT_END_M - DAYLIGHT_START_M)
    x = (start_m - DAYLIGHT_START_M + 15) / span
    import math

    return max(0.0, math.sin(math.pi * min(1.0, max(0.0, x))))


def allocate_remaining_pv(
    remaining_kwh: float,
    *,
    now_m: int,
    day: str,
    start_m: int,
    weights_today: list[float] | None = None,
) -> float:
    """Put remaining-today PV only on remaining daylight slots from now."""
    rem = max(0.0, float(remaining_kwh or 0.0))
    if rem <= 0:
        return 0.0
    if day == "today" and start_m + 30 <= now_m:
        return 0.0
    w = daylight_weight(start_m)
    if w <= 0:
        return 0.0
    if day == "today":
        if start_m < now_m < start_m + 30:
            w *= (start_m + 30 - now_m) / 30.0
        total_w = 0.0
        slot = max(now_m // 30 * 30, DAYLIGHT_START_M)
        while slot < DAYLIGHT_END_M:
            sw = daylight_weight(slot)
            if slot < now_m < slot + 30:
                sw *= (slot + 30 - now_m) / 30.0
            elif slot + 30 <= now_m:
                sw = 0.0
            total_w += sw
            slot += 30
        if total_w <= 0:
            return 0.0
        return rem * (w / total_w)
    # Tomorrow: full daylight shape.
    total_w = 0.0
    slot = DAYLIGHT_START_M
    while slot < DAYLIGHT_END_M:
        total_w += daylight_weight(slot)
        slot += 30
    if total_w <= 0:
        return 0.0
    return rem * (w / total_w)


def d31_residual_from_meter(
    actual_3h_kwh: float | None,
    forecast_3h_kwh: float | None,
    **_kw: Any,
) -> float:
    """kWh per remaining HH: (actual_3h − forecast_3h) / 6."""
    used = _f(actual_3h_kwh)
    so_far = _f(forecast_3h_kwh)
    if used is None or so_far is None:
        return 0.0
    return (float(used) - float(so_far)) / 6.0


def apply_d31_residual(
    profile_kwh: list[float],
    *,
    now_slot: int,
    residual_kwh_per_hh: float,
    full_hh: int = 4,
    decay_hh: int = 4,
    positive_until_slot: int | None = None,
) -> list[float]:
    """Add residual to the next 4 HH at 100%, then linear to 0 over 4 HH.

    Never past midnight. Never to tomorrow (profile is one calendar day).
    A positive residual from a cheap window stops at positive_until_slot.
    """
    if not profile_kwh:
        return []
    n = len(profile_kwh)
    now_slot = max(0, min(n, int(now_slot)))
    residual = float(residual_kwh_per_hh or 0.0)
    out: list[float] = []
    midnight = n  # do not cross
    for i, raw in enumerate(profile_kwh):
        try:
            v = float(raw or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if residual == 0.0 or i < now_slot or i >= midnight:
            out.append(round(max(0.0, v), 4))
            continue
        offset = i - now_slot
        if (
            residual > 0
            and positive_until_slot is not None
            and i >= int(positive_until_slot)
        ):
            add = 0.0
        elif offset < full_hh:
            add = residual
        elif offset < full_hh + decay_hh:
            add = residual * (1.0 - (offset - full_hh + 1) / float(decay_hh))
        else:
            add = 0.0
        out.append(round(max(0.0, v + add), 4))
    return out


@dataclass
class Trajectory:
    trough_kwh: float
    trough_pct: float
    need_kwh: float
    next_cheap_index: int | None
    next_cheap_local: str | None
    next_cheap_day: str | None
    next_cheap_rate: float | None
    unpublished_agile: bool
    path_kwh: list[float] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    trip_index: int | None = None
    trip_local: str | None = None
    allow_any_rate: bool = False
    energy_6h: float | None = None
    soc_6h_pct: float | None = None
    trough_local: str | None = None
    trough_day: str | None = None
    trough_g3_kwh: float | None = None
    trough_g3_local: str | None = None
    trough_g3_day: str | None = None
    post_fill_need_kwh: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "trough_kwh": round(self.trough_kwh, 3),
            "trough_pct": round(self.trough_pct, 2),
            "need_kwh": round(self.need_kwh, 3),
            "next_cheap_index": self.next_cheap_index,
            "next_cheap_local": self.next_cheap_local,
            "next_cheap_day": self.next_cheap_day,
            "next_cheap_rate": self.next_cheap_rate,
            "unpublished_agile": self.unpublished_agile,
            "trip_index": self.trip_index,
            "trip_local": self.trip_local,
            "allow_any_rate": bool(self.allow_any_rate),
            "energy_6h": None if self.energy_6h is None else round(self.energy_6h, 3),
            "soc_6h_pct": None if self.soc_6h_pct is None else round(self.soc_6h_pct, 2),
            "trough_local": self.trough_local,
            "trough_day": self.trough_day,
            "trough_g3_kwh": None if self.trough_g3_kwh is None else round(self.trough_g3_kwh, 3),
            "trough_g3_local": self.trough_g3_local,
            "trough_g3_day": self.trough_g3_day,
            "post_fill_need_kwh": (
                None if self.post_fill_need_kwh is None else round(self.post_fill_need_kwh, 3)
            ),
            "notes": list(self.notes),
        }


def _slot_import(slot: Any) -> float | None:
    if hasattr(slot, "import_p"):
        return _f(getattr(slot, "import_p"))
    if isinstance(slot, dict):
        return _f(slot.get("import_p"))
    return None


def _slot_export(slot: Any) -> float | None:
    if hasattr(slot, "export_p"):
        return _f(getattr(slot, "export_p"))
    if isinstance(slot, dict):
        v = _f(slot.get("export_p"))
        if v is not None:
            return v
        v = _f(slot.get("gbp_per_kwh"))
        if v is not None:
            return v
        v = _f(slot.get("value_inc_vat"))
        if v is not None:
            return v / 100.0 if abs(v) > 2 else v
    return None


def _slot_pv(slot: Any, *, p10: bool = False) -> float:
    key = "pv_p10_kwh" if p10 else "pv_exp_kwh"
    if hasattr(slot, key):
        return max(0.0, _f(getattr(slot, key), 0.0) or 0.0)
    if isinstance(slot, dict):
        return max(0.0, _f(slot.get(key), 0.0) or 0.0)
    return 0.0


def _slot_load(slot: Any) -> float:
    if hasattr(slot, "load_kwh"):
        return max(0.0, _f(getattr(slot, "load_kwh"), 0.0) or 0.0)
    if isinstance(slot, dict):
        return max(0.0, _f(slot.get("load_kwh"), 0.0) or 0.0)
    return 0.0


def _slot_floor_load(slot: Any, *, high: bool) -> float:
    """Expected load, or the live ceiling when the 20% walk asks for it.

    A missing ceiling, or one below the expected slot, stays on the expected
    number. The ceiling never shrinks a buy.
    """
    base = _slot_load(slot)
    if not high:
        return base
    raw = None
    if hasattr(slot, "load_high_kwh"):
        raw = _f(getattr(slot, "load_high_kwh"))
    elif isinstance(slot, dict):
        raw = _f(slot.get("load_high_kwh"))
    if raw is None:
        return base
    return max(base, float(raw))


def _slot_start_m(slot: Any) -> int:
    local = getattr(slot, "start_local", None) if not isinstance(slot, dict) else slot.get("start_local")
    m = _hhmm_m(local)
    if m is not None:
        return m
    return 0


def _slot_day(slot: Any) -> str:
    if hasattr(slot, "day"):
        return str(getattr(slot, "day") or "today")
    if isinstance(slot, dict):
        return str(slot.get("day") or "today")
    return "today"


def _slot_utc(slot: Any) -> float:
    if hasattr(slot, "start_utc"):
        try:
            return float(getattr(slot, "start_utc") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    if isinstance(slot, dict):
        try:
            return float(slot.get("start_utc") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


HH_SECONDS = 1800.0
# Spec: started HH stays live while ≥10 min remain. Cover/fill pickers must
# not drop 04:30 at 04:31 (Aug 22 D30 chase → 6 h <20%).
MIN_START_REMAIN_S = 10 * 60


def slot_is_remaining(slot: Any, now_utc: float) -> bool:
    """True while the HH has not ended and ≥10 min remain (or it is still future)."""
    start = _slot_utc(slot)
    end = start + HH_SECONDS
    if now_utc + 1.0 <= start:
        return True
    if now_utc >= end:
        return False
    return (end - now_utc) + 1e-9 >= MIN_START_REMAIN_S


def facts_terminal_price(facts: Any, *, soc_end_pct: float | None = None, mode: str = "marginal") -> float:
    """Tomorrow's marginal £/kWh from the facts slot path (chooser + shadow)."""
    slots = list(getattr(facts, "slots", None) or [])
    if not slots:
        soc = soc_end_pct if soc_end_pct is not None else _f(getattr(facts, "soc_pct", None))
        return terminal_price_gbp(soc_end_pct=soc, mode=mode)
    load = 0.0
    pv = 0.0
    overnight: list[float] = []
    any_import: list[float] = []
    peak: list[float] = []
    any_export: list[float] = []
    has_tomorrow = False
    for slot in slots:
        if _slot_day(slot) != "tomorrow":
            continue
        has_tomorrow = True
        load += _slot_load(slot)
        pv += _slot_pv(slot, p10=False)
        start_m = _slot_start_m(slot)
        imp = _slot_import(slot)
        exp = _slot_export(slot)
        if imp is not None:
            any_import.append(imp)
            if 0 <= start_m < 7 * 60:
                overnight.append(imp)
        if exp is not None:
            any_export.append(exp)
            if PEAK_START_M <= start_m < PEAK_END_M:
                peak.append(exp)
    soc = soc_end_pct
    if soc is None:
        soc = _f(getattr(facts, "soc_pct", None))
    if not has_tomorrow:
        return terminal_price_gbp(soc_end_pct=soc, mode=mode)
    # Incomplete tomorrow (morning-only fixture, or Agile not yet through 16–20)
    # must not fall back to 25p — that makes hold beat a 20p D17 sell.
    return terminal_price_gbp(
        next_load_kwh=load,
        next_pv_kwh=pv,
        next_import_overnight=overnight or any_import,
        next_export_peak=peak or any_export,
        soc_end_pct=soc,
        mode=mode,
    )


def terminal_value_gbp(
    facts: Any,
    *,
    soc_end_pct: float | None = None,
    cap_kwh: float | None = None,
    mode: str = "marginal",
) -> dict[str, float]:
    """Price and £-value of leftover energy at soc_end (or current SOC)."""
    cap = float(cap_kwh or getattr(facts, "capacity_kwh", None) or 32.0) or 32.0
    soc = soc_end_pct
    if soc is None:
        soc = _f(getattr(facts, "soc_pct", None), 0.0) or 0.0
    price = facts_terminal_price(facts, soc_end_pct=soc, mode=mode)
    energy = float(soc) / 100.0 * cap
    return {"price_gbp": price, "kwh": energy, "gbp": energy * price}


def in_peak_window(start_m: int) -> bool:
    return PEAK_START_M <= int(start_m) < PEAK_END_M


def is_published_rate(import_p: float | None) -> bool:
    return import_p is not None


def is_cover_candidate(
    import_p: float | None,
    start_m: int,
    *,
    allow_peak: bool = False,
) -> bool:
    """Published remaining HH. No pence threshold — rank by import_p later.

    Peak 16:00–20:00 is excluded unless D30 allow_peak (no other published
    slot can prevent the 20% trip). Unpublished (None) is never a candidate.
    """
    if import_p is None:
        return False
    if not allow_peak and in_peak_window(start_m):
        return False
    return True


def is_zero_fill_slot(import_p: float | None, start_m: int) -> bool:
    if import_p is None:
        return False
    if in_peak_window(start_m):
        return False
    return float(import_p) <= 1e-12


def is_shortfall_fill_slot(
    import_p: float | None,
    start_m: int,
    *,
    ceiling: float = SHORTFALL_FILL_BELOW_GBP,
) -> bool:
    """Positive import strictly below `ceiling` (default 5p), outside 16:00–20:00.

    5.0p does not qualify. ≤0 does not either — that price is the ≤0 fill,
    which wins whenever it is published. The material-hole gate lives in policy.
    """
    if import_p is None:
        return False
    if in_peak_window(start_m):
        return False
    rate = float(import_p)
    return 1e-12 < rate < float(ceiling) - 1e-12


def future_slot_cheap(import_p: float | None, start_m: int) -> bool:
    """≤0 or strictly below 5p, outside 16:00–20:00. Exactly 5.0p is ordinary."""
    if import_p is None or in_peak_window(start_m):
        return False
    return float(import_p) < float(SHORTFALL_FILL_BELOW_GBP) - 1e-12


def day_is_opportunistic(rates: list | None) -> bool:
    """True when the day contained a ≤0 half-hour or a sub-5p run.

    One ≤0 half-hour outside the peak is enough (that is a fill cluster of
    one). A strictly-below-5p run needs two consecutive half-hours so a
    single 4p blip does not drop the day. Exactly 5.0p stays ordinary.
    Missing rates are not opportunistic.
    """
    if not rates:
        return False
    run_sub = 0
    for i, raw in enumerate(list(rates)[:48]):
        start_m = i * 30
        if raw is None or in_peak_window(start_m):
            run_sub = 0
            continue
        try:
            rate = float(raw)
        except (TypeError, ValueError):
            run_sub = 0
            continue
        if rate <= 1e-12:
            return True
        if is_shortfall_fill_slot(rate, start_m):
            run_sub += 1
            if run_sub >= 2:
                return True
        else:
            run_sub = 0
    return False


def tonight_horizon_until(slots: list[Any]) -> int | None:
    """Exclusive index: remaining today only (midnight). Clear-day D30."""
    last = None
    for i, slot in enumerate(slots):
        if _slot_day(slot) == "today":
            last = i
        elif _slot_day(slot) == "tomorrow":
            break
    if last is None:
        return None
    return last + 1


def g3_horizon_until(slots: list[Any], now: datetime) -> int | None:
    """G3 compare window. Need/D30 still use the unpublished/bridge horizon.

    Pre-dawn: today's 08:00 (morning slice). After 08:00: end of today.
    """
    n = now.astimezone(TZ) if now.tzinfo else now.replace(tzinfo=TZ)
    now_m = n.hour * 60 + n.minute
    if now_m < DAYLIGHT_START_M:
        last = None
        for i, slot in enumerate(slots):
            if _slot_day(slot) == "today" and _slot_start_m(slot) < DAYLIGHT_START_M:
                last = i
            else:
                break
        return None if last is None else last + 1
    return tonight_horizon_until(slots)


def unpublished_horizon_until(slots: list[Any], now: datetime | None = None) -> int | None:
    """Exclusive index: remaining today + tomorrow morning only (before 08:00).

    Dummy unpublished Agile is not a recharge. Do not size a today buy
    against a full stub tomorrow (load, no rates) — that invents ~20 kWh.
    `now` is accepted for callers; the cut does not depend on clock.
    """
    last = None
    for i, slot in enumerate(slots):
        day = _slot_day(slot)
        if day == "today":
            last = i
            continue
        if day == "tomorrow" and _slot_start_m(slot) < DAYLIGHT_START_M:
            last = i
            continue
        if day == "tomorrow":
            break
    if last is None:
        return None
    return last + 1


def unpublished_tomorrow_agile(slots: list[Any], *, now: datetime | None = None) -> bool:
    """True unless ≥ 12 HH have import_p on tomorrow's calendar date.

    At 00:05 with only today's rates (even if they sat on the
    ``tomorrow_import`` list), this is True — tomorrow is unknown until 16:00.
    """
    tom = [s for s in slots if _slot_day(s) == "tomorrow" and _slot_import(s) is not None]
    return len(tom) < 12


def next_zero_fill(
    slots: list[Any],
    *,
    now_utc: float,
    after_index: int = -1,
) -> tuple[int | None, Any]:
    """Next ≤0 fill cluster — the only 'real recharge' that ends the need walk."""
    for i, slot in enumerate(slots):
        if i <= after_index:
            continue
        if _slot_utc(slot) + 1.0 < now_utc:
            continue
        if is_zero_fill_slot(_slot_import(slot), _slot_start_m(slot)):
            return i, slot
    return None, None


def zero_cluster_last(
    slots: list[Any],
    start_i: int,
) -> int:
    """Last index of consecutive ≤0 HH starting at start_i (one paid recharge)."""
    last = start_i
    for i in range(start_i, len(slots)):
        if not is_zero_fill_slot(_slot_import(slots[i]), _slot_start_m(slots[i])):
            break
        last = i
    return last


def _slot_local(slot: Any) -> str | None:
    local = getattr(slot, "start_local", None) if not isinstance(slot, dict) else slot.get("start_local")
    if local:
        return str(local)[:5]
    return None


def horizon_until_clock(
    slots: list[Any], hhmm: str, day: str = "today"
) -> int | None:
    """Exclusive index: slots on ``day`` that start before ``hhmm``.

    D30 until-fill walk stops at the owned ≤0 window so the weather hole
    after the fill is not sized as a paid lift (31 Aug 4.85 kWh).
    """
    raw = str(hhmm or "")[:5]
    if ":" not in raw:
        return None
    try:
        h, m = [int(x) for x in raw.split(":")]
    except (TypeError, ValueError):
        return None
    target = h * 60 + m
    last = None
    want = str(day or "today")
    for i, slot in enumerate(slots):
        if _slot_day(slot) != want:
            if last is not None:
                break
            continue
        if _slot_start_m(slot) < target:
            last = i
        else:
            break
    return None if last is None else last + 1


def iter_cover_candidates(
    slots: list[Any],
    *,
    now_utc: float,
    allow_peak: bool = False,
    before_index: int | None = None,
    keep_started: bool = False,
) -> list[tuple[float, int, Any]]:
    """Remaining published HH. None import_p is unpublished — never invented.

    ``keep_started`` is D30-only: a live HH with ≥10 min remain stays
    (04:31 must not drop 04:30 and chase 05:30 — Aug 22 6 h <20%).
    Cheapest/fill pickers leave this off so a started paid cover can die.
    """
    out: list[tuple[float, int, Any]] = []
    for i, slot in enumerate(slots):
        if before_index is not None and i > before_index:
            continue
        started = _slot_utc(slot) + 1.0 < now_utc
        if started:
            if not (keep_started and slot_is_remaining(slot, now_utc)):
                continue
        rate = _slot_import(slot)
        if not is_cover_candidate(rate, _slot_start_m(slot), allow_peak=allow_peak):
            continue
        out.append((float(rate), i, slot))
    return out


def cheapest_published(
    slots: list[Any],
    *,
    now_utc: float,
    allow_peak: bool = False,
    before_index: int | None = None,
) -> tuple[int | None, Any]:
    """Lowest import_p among remaining published HH; earliest on a tie."""
    cands = iter_cover_candidates(
        slots, now_utc=now_utc, allow_peak=allow_peak, before_index=before_index
    )
    if not cands:
        return None, None
    rate, i, slot = min(cands, key=lambda x: (x[0], x[1]))
    return i, slot


def trip_before_cheapest(
    slots: list[Any],
    *,
    now_utc: float,
    trip_index: int | None,
) -> bool:
    """True iff the BMS trip HH is earlier than the cheapest published cover slot."""
    if trip_index is None:
        return False
    cheap_i, _ = cheapest_published(slots, now_utc=now_utc, allow_peak=False)
    if cheap_i is None:
        cheap_i, _ = cheapest_published(slots, now_utc=now_utc, allow_peak=True)
    if cheap_i is None:
        return False
    return int(trip_index) < int(cheap_i)


def soonest_published(
    slots: list[Any],
    *,
    now_utc: float,
    allow_peak: bool = True,
    before_index: int | None = None,
) -> tuple[int | None, Any]:
    cands = iter_cover_candidates(
        slots, now_utc=now_utc, allow_peak=allow_peak, before_index=before_index
    )
    if not cands:
        return None, None
    rate, i, slot = min(cands, key=lambda x: x[1])
    return i, slot


# Neighbour stays in the cheapest valley while it is within this multiple of
# the trough price. Relative, so a 7p run does not swallow 12p and a 29p run
# does not need a fixed pence cap.
BEST_VALLEY_BAND = 1.35


def best_price_run(
    slots: list[Any],
    *,
    now_utc: float,
) -> dict[str, Any] | None:
    """Cheapest published valley outside 16:00–20:00. ≤0 is not this run.

    The seed is the cheapest remaining half-hour (a tie keeps the sooner one).
    Adjacent half-hours stay in the valley while their price is within
    BEST_VALLEY_BAND of that trough. One blip is still a run; the caller
    decides whether it is long enough to use.
    """
    cands: list[tuple[float, int, Any]] = []
    for i, slot in enumerate(slots):
        if _slot_utc(slot) + 1.0 < now_utc:
            continue
        rate = _slot_import(slot)
        start_m = _slot_start_m(slot)
        if rate is None or in_peak_window(start_m):
            continue
        if float(rate) <= 1e-12:
            continue
        cands.append((float(rate), i, slot))
    if not cands:
        return None
    trough = min(c[0] for c in cands)
    _rate, seed_i, seed = min(
        (c for c in cands if c[0] <= trough + 1e-9), key=lambda c: c[1]
    )
    ceiling = trough * BEST_VALLEY_BAND
    lo = hi = seed_i

    def _join(i: int) -> bool:
        if i < 0 or i >= len(slots):
            return False
        rate = _slot_import(slots[i])
        if rate is None or in_peak_window(_slot_start_m(slots[i])):
            return False
        if float(rate) <= 1e-12:
            return False
        return float(rate) <= ceiling + 1e-9

    while _join(lo - 1):
        lo -= 1
    while _join(hi + 1):
        hi += 1
    picked = slots[lo : hi + 1]
    rates = [float(_slot_import(s) or 0.0) for s in picked]
    first, last = picked[0], picked[-1]
    end_m = _slot_start_m(last) + 30
    end = "00:00" if end_m >= 24 * 60 else f"{end_m // 60:02d}:{end_m % 60:02d}"
    start = _slot_local(first)
    return {
        "start": str(start)[:5],
        "end": end,
        "day": _slot_day(first),
        "index": lo,
        "n_hh": hi - lo + 1,
        "avg_import": round(sum(rates) / len(rates), 5),
        "trough_import": round(trough, 5),
        "seed_index": seed_i,
        "kind": "best_price",
        "reason": "best_price_valley",
    }


def remaining_pv_kwh(slots: list[Any], now_utc: float) -> float:
    """Forecast sun still to come today. Tomorrow's sun stays in that day's gap."""
    total = 0.0
    for slot in slots:
        if _slot_day(slot) != "today":
            continue
        if _slot_utc(slot) + 1.0 < now_utc:
            continue
        total += _slot_pv(slot)
    return round(total, 3)


def fit_buy_to_trough(
    slots: list[Any],
    run: dict[str, Any],
    kwh: float,
    p_charge_kw: float,
) -> dict[str, Any]:
    """Put the buy on the trough end of the valley.

    A neighbour within the price band can open the valley early. The inverter
    charges at full power from the start, so an early open fills the battery
    before the cheapest half-hour. Use only as many half-hours as the buy
    needs, and on a tie keep the slice that ends latest.
    """
    lo = int(run.get("index") or 0)
    n = int(run.get("n_hh") or 0)
    if n < 1 or lo < 0 or lo >= len(slots):
        out = dict(run)
        out["kwh"] = round(max(0.0, kwh), 3)
        return out
    hi = min(len(slots) - 1, lo + n - 1)
    valley = list(range(lo, hi + 1))
    seed = int(run.get("seed_index") or lo)
    hh_kwh = max(0.1, float(p_charge_kw or 8.0) * 0.5 * CHARGE_ETA)
    n_need = max(1, int((float(kwh) - 1e-9) / hh_kwh) + 1)
    chosen = valley
    if n_need < len(valley):
        best_key: tuple | None = None
        best: list[int] | None = None
        for i in range(0, len(valley) - n_need + 1):
            idxs = valley[i : i + n_need]
            rates = [float(_slot_import(slots[j]) or 0.0) for j in idxs]
            avg = sum(rates) / len(rates)
            includes = 1 if seed in idxs else 0
            key = (avg, -includes, -idxs[-1])
            if best_key is None or key < best_key:
                best_key = key
                best = idxs
        chosen = best or valley
    first, last = slots[chosen[0]], slots[chosen[-1]]
    rates = [float(_slot_import(s) or 0.0) for s in (slots[j] for j in chosen)]
    end_m = _slot_start_m(last) + 30
    end = "00:00" if end_m >= 24 * 60 else f"{end_m // 60:02d}:{end_m % 60:02d}"
    out = dict(run)
    out.update({
        "start": str(_slot_local(first))[:5],
        "end": end,
        "day": _slot_day(first),
        "index": chosen[0],
        "n_hh": len(chosen),
        "avg_import": round(sum(rates) / len(rates), 5),
        "kwh": round(max(0.0, kwh), 3),
    })
    return out


def energy_before_index(
    slots: list[Any],
    *,
    energy_kwh: float,
    now_utc: float,
    index: int,
    use_load_high: bool = False,
) -> float:
    """Unclipped stored energy at the start of ``index``, before that slot."""
    raw = max(0.0, float(energy_kwh or 0.0))
    for i, slot in enumerate(slots):
        if i >= int(index):
            break
        if _slot_utc(slot) + 1.0 < now_utc:
            continue
        raw += _slot_pv(slot) - _slot_floor_load(slot, high=use_load_high)
    return raw


def trough_until_index(
    slots: list[Any],
    *,
    energy_kwh: float,
    now_utc: float,
    from_index: int,
    until_index: int | None,
    use_load_high: bool = False,
) -> float:
    """Unclipped minimum from the start of ``from_index`` until ``until_index``.

    ``energy_kwh`` is the energy at the start of ``from_index``, before that
    slot. ``until_index`` is exclusive. None walks the rest of the book.
    """
    raw = max(0.0, float(energy_kwh or 0.0))
    trough = raw
    stop = len(slots) if until_index is None else int(until_index)
    for i, slot in enumerate(slots):
        if i < int(from_index):
            continue
        if i >= stop:
            break
        if _slot_utc(slot) + 1.0 < now_utc:
            continue
        raw += _slot_pv(slot) - _slot_floor_load(slot, high=use_load_high)
        if raw < trough:
            trough = raw
    return trough


def next_real_cheap(
    slots: list[Any],
    *,
    now_utc: float,
    after_index: int = -1,
) -> tuple[int | None, Any]:
    """Cheapest remaining published cover slot (no pence gate)."""
    use = slots[after_index + 1 :] if after_index >= 0 else slots
    offset = after_index + 1 if after_index >= 0 else 0
    i, slot = cheapest_published(use, now_utc=now_utc, allow_peak=False)
    if i is None:
        return None, None
    return i + offset, slot


def cheapest_contiguous_cluster(
    candidates: list[tuple[float, int, Any]],
    n_hh: int,
) -> list[tuple[float, int, Any]]:
    """Cheapest contiguous published run of n_hh (or the longest cheap run)."""
    if not candidates or n_hh < 1:
        return []
    ordered = sorted(candidates, key=lambda x: x[1])
    groups: list[list[tuple[float, int, Any]]] = []
    cur: list[tuple[float, int, Any]] = []
    for item in ordered:
        if cur and item[1] != cur[-1][1] + 1:
            groups.append(cur)
            cur = [item]
        else:
            cur.append(item)
    if cur:
        groups.append(cur)
    best: list[tuple[float, int, Any]] = []
    best_key: tuple | None = None
    want = max(1, int(n_hh))
    for g in groups:
        width = min(want, len(g))
        if width < 1:
            continue
        for i in range(0, len(g) - width + 1):
            sl = g[i : i + width]
            avg = sum(x[0] for x in sl) / width
            # Prefer a full-size slice, then cheaper, then sooner.
            key = (0 if width == want else 1, avg, sl[0][1])
            if best_key is None or key < best_key:
                best_key = key
                best = sl
    return best


def first_trip_index(
    slots: list[Any],
    *,
    energy_kwh: float,
    capacity_kwh: float,
    floor_pct: float,
    now_utc: float,
    until_index: int | None = None,
    use_p10: bool = False,
    use_load_high: bool = False,
) -> int | None:
    """First remaining HH where unclipped SOC would break the 20% floor."""
    cap = max(0.1, float(capacity_kwh or 32.0))
    floor_kwh = cap * float(floor_pct) / 100.0
    raw = max(0.0, float(energy_kwh or 0.0))
    if raw + 1e-12 < floor_kwh:
        for i, slot in enumerate(slots):
            if until_index is not None and i >= until_index:
                break
            if _slot_utc(slot) + 1.0 < now_utc:
                continue
            return i
        return None
    for i, slot in enumerate(slots):
        if until_index is not None and i >= until_index:
            break
        if _slot_utc(slot) + 1.0 < now_utc:
            continue
        raw += _slot_pv(slot, p10=use_p10) - _slot_floor_load(slot, high=use_load_high)
        if raw + 1e-12 < floor_kwh:
            return i
    return None


def pick_cover_slot(
    slots: list[Any],
    *,
    now_utc: float,
    trip_index: int | None,
) -> tuple[int | None, Any, bool, list[str]]:
    """D30-aware cover target: cheapest published, or at/before the trip HH."""
    notes: list[str] = []
    allow_any = False
    cheap_i, cheap = cheapest_published(slots, now_utc=now_utc, allow_peak=False)
    if cheap_i is None:
        cheap_i, cheap = cheapest_published(slots, now_utc=now_utc, allow_peak=True)
        if cheap_i is not None:
            allow_any = True
            notes.append("d30_allow_any_rate")
    if cheap_i is None:
        notes.append("no_published_slot")
        return None, None, False, notes
    if trip_index is not None and cheap_i > trip_index:
        before_i, before = cheapest_published(
            slots, now_utc=now_utc, allow_peak=False, before_index=trip_index
        )
        if before_i is None:
            before_i, before = cheapest_published(
                slots, now_utc=now_utc, allow_peak=True, before_index=trip_index
            )
            if before_i is not None:
                allow_any = True
                notes.append("d30_allow_any_rate")
        if before_i is not None:
            notes.append("d30_before_trip")
            return before_i, before, allow_any, notes
        soon_i, soon = soonest_published(
            slots, now_utc=now_utc, allow_peak=True, before_index=trip_index
        )
        if soon_i is None:
            soon_i, soon = soonest_published(slots, now_utc=now_utc, allow_peak=True)
        if soon_i is not None:
            notes.append("d30_soonest")
            allow_any = True
            return soon_i, soon, allow_any, notes
    return cheap_i, cheap, allow_any, notes


def walk_soc(
    slots: list[Any],
    *,
    energy_kwh: float,
    capacity_kwh: float,
    floor_pct: float = DRAIN_FLOOR_PCT,
    now_utc: float = 0.0,
    until_index: int | None = None,
    use_p10: bool = False,
    grid_charge_kwh: list[float] | None = None,
    export_kwh: list[float] | None = None,
) -> tuple[list[float], float]:
    """SOC += PV − load + charge − sell, clipped to floor–100%. Returns path, trough."""
    cap = max(0.1, float(capacity_kwh or 32.0))
    floor_kwh = cap * float(floor_pct) / 100.0
    energy = max(0.0, float(energy_kwh or 0.0))
    path: list[float] = []
    trough = energy
    for i, slot in enumerate(slots):
        if until_index is not None and i >= until_index:
            break
        if _slot_utc(slot) + 1.0 < now_utc:
            path.append(round(energy, 4))
            continue
        energy += _slot_pv(slot, p10=use_p10) - _slot_load(slot)
        if grid_charge_kwh and i < len(grid_charge_kwh):
            energy += max(0.0, float(grid_charge_kwh[i] or 0.0))
        if export_kwh and i < len(export_kwh):
            energy -= max(0.0, float(export_kwh[i] or 0.0))
        energy = min(cap, max(floor_kwh, energy))
        trough = min(trough, energy)
        path.append(round(energy, 4))
    return path, trough


def _energy_at_hours(
    slots: list[Any],
    *,
    energy_kwh: float,
    capacity_kwh: float,
    now_utc: float,
    hours: float,
    use_p10: bool = False,
) -> float | None:
    """Unclipped energy at now+hours (G4). Independent of the need-cut."""
    cap = max(0.1, float(capacity_kwh or 32.0))
    raw = max(0.0, float(energy_kwh or 0.0))
    target = float(now_utc) + float(hours) * 3600.0
    saw = False
    for slot in slots:
        st = _slot_utc(slot)
        if st + 1.0 < now_utc:
            continue
        if st >= target:
            break
        saw = True
        delta = _slot_pv(slot, p10=use_p10) - _slot_load(slot)
        end = st + 1800.0
        if end > target:
            raw += delta * max(0.0, (target - st) / 1800.0)
            break
        raw += delta
    if not saw:
        return min(cap, max(0.0, raw))
    return min(cap, max(0.0, raw))


def project(
    slots: list[Any],
    *,
    energy_kwh: float,
    capacity_kwh: float,
    floor_pct: float = DRAIN_FLOOR_PCT,
    now: datetime | None = None,
    use_p10: bool = False,
    forecast_cut_utc: float | None = None,
) -> Trajectory:
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    else:
        now = now.astimezone(TZ)
    now_utc = now.timestamp()
    notes: list[str] = []
    unpublished = unpublished_tomorrow_agile(slots, now=now)
    if unpublished:
        notes.append("unpublished_agile")
    # Paid survival stops at the next ≤0 window. That window refills the
    # pack; a hole after it is not bought tonight at a positive price.
    # A 24p cover slot is a buy, not the end of drain. Dummy unpublished
    # Agile still cuts at tomorrow 08:00.
    unpub_until = unpublished_horizon_until(slots, now=now) if unpublished else None
    zero_i, _ = next_zero_fill(slots, now_utc=now_utc)
    following_i = None
    cluster_last = None
    if zero_i is not None:
        cluster_last = zero_cluster_last(slots, zero_i)
        following_i, _ = next_zero_fill(
            slots, now_utc=now_utc, after_index=cluster_last
        )
        until = zero_i
        notes.append(f"need_to_next_zero={zero_i}")
        if unpub_until is not None and until > unpub_until:
            until = unpub_until
            notes.append("need_cut_unpublished_morning")
    else:
        # No ≤0 recharge. Dummy Agile: tonight + tomorrow morning.
        # Clear expected path: tonight only — tomorrow morning is a new
        # decide (Aug 18 v1 bought 1.1 kWh at 22:30, not 4 kWh at 20:00).
        # Bridge / p10: tonight + tomorrow morning, not the whole book.
        if unpublished:
            until = unpub_until
            if until is not None:
                notes.append("need_cut_unpublished_morning")
        elif use_p10:
            until = unpublished_horizon_until(slots, now=now)
            if until is not None:
                notes.append("need_cut_bridge_morning")
        else:
            until = tonight_horizon_until(slots)
            if until is not None:
                notes.append("need_cut_tonight")
        notes.append("no_zero_fill")
    if forecast_cut_utc is not None:
        cut_i = None
        for i, slot in enumerate(slots):
            if _slot_utc(slot) + 1.0 < now_utc:
                continue
            if _slot_utc(slot) + 1e-6 >= float(forecast_cut_utc):
                cut_i = i
                break
        if cut_i is not None and (until is None or cut_i < until):
            until = cut_i
            notes.append(f"forecast_plunge_cut={cut_i}")
    # A dearer buy only has to last until the cheapest published valley.
    # Sun inside that valley is free and is not bought ahead of it.
    best = best_price_run(slots, now_utc=now_utc)
    if best is not None:
        best_i = int(best["index"])
        if until is None or best_i < until:
            until = best_i
            notes.append(f"need_to_best_price={best_i}")
    cap = max(0.1, float(capacity_kwh or 32.0))
    floor_kwh = cap * float(floor_pct) / 100.0
    path, trough = walk_soc(
        slots,
        energy_kwh=energy_kwh,
        capacity_kwh=cap,
        floor_pct=floor_pct,
        now_utc=now_utc,
        until_index=until,
        use_p10=use_p10,
    )
    # Need is lift so the *unclipped* physics trough would stay ≥ floor.
    # walk_soc clips to floor, so recompute raw trough for need.
    def _raw_trough(until_i: int | None) -> tuple[float, int | None]:
        raw = max(0.0, float(energy_kwh or 0.0))
        trough = raw
        t_i: int | None = None
        for i, slot in enumerate(slots):
            if until_i is not None and i >= until_i:
                break
            if _slot_utc(slot) + 1.0 < now_utc:
                continue
            raw += _slot_pv(slot, p10=use_p10) - _slot_load(slot)
            if raw < trough - 1e-12:
                trough = raw
                t_i = i
        return trough, t_i

    raw_trough, trough_i = _raw_trough(until)
    need = max(0.0, floor_kwh - raw_trough)
    g3_until = g3_horizon_until(slots, now)
    g3_trough, g3_i = _raw_trough(g3_until)
    trip_i = first_trip_index(
        slots,
        energy_kwh=energy_kwh,
        capacity_kwh=cap,
        floor_pct=floor_pct,
        now_utc=now_utc,
        until_index=until,
        use_p10=use_p10,
    )
    cheap_i, cheap, allow_any, cover_notes = pick_cover_slot(
        slots, now_utc=now_utc, trip_index=trip_i
    )
    notes.extend(cover_notes)
    cheap_local = _slot_local(cheap) if cheap is not None else None
    cheap_day = _slot_day(cheap) if cheap is not None else None
    cheap_rate = _slot_import(cheap) if cheap is not None else None
    trip_local = None
    if trip_i is not None and 0 <= trip_i < len(slots):
        trip_local = _slot_local(slots[trip_i])
    energy_6h = _energy_at_hours(
        slots,
        energy_kwh=energy_kwh,
        capacity_kwh=cap,
        now_utc=now_utc,
        hours=6.0,
        use_p10=use_p10,
    )
    soc_6h = None if energy_6h is None else 100.0 * energy_6h / cap
    trough_at = slots[trough_i] if trough_i is not None and 0 <= trough_i < len(slots) else None
    g3_at = slots[g3_i] if g3_i is not None and 0 <= g3_i < len(slots) else None
    post_fill = None
    if zero_i is not None and cluster_last is not None:
        post_until = following_i
        if unpub_until is not None and (post_until is None or post_until > unpub_until):
            post_until = unpub_until
        post_fill = _post_fill_need(
            slots,
            capacity_kwh=cap,
            floor_kwh=floor_kwh,
            now_utc=now_utc,
            after_index=int(cluster_last),
            until_index=post_until,
            use_p10=use_p10,
        )
        notes.append(f"post_fill_need={float(post_fill):.2f}")
    return Trajectory(
        trough_kwh=max(0.0, raw_trough),
        trough_pct=100.0 * max(0.0, raw_trough) / cap,
        need_kwh=need,
        next_cheap_index=cheap_i,
        next_cheap_local=str(cheap_local) if cheap_local else None,
        next_cheap_day=cheap_day,
        next_cheap_rate=cheap_rate,
        unpublished_agile=unpublished,
        path_kwh=path,
        notes=notes,
        trip_index=trip_i,
        trip_local=trip_local,
        allow_any_rate=allow_any,
        energy_6h=energy_6h,
        soc_6h_pct=soc_6h,
        trough_local=str(_slot_local(trough_at)) if trough_at is not None else None,
        trough_day=_slot_day(trough_at) if trough_at is not None else None,
        trough_g3_kwh=max(0.0, g3_trough),
        trough_g3_local=str(_slot_local(g3_at)) if g3_at is not None else None,
        trough_g3_day=_slot_day(g3_at) if g3_at is not None else None,
        post_fill_need_kwh=post_fill,
    )


def _post_fill_need(
    slots: list[Any],
    *,
    capacity_kwh: float,
    floor_kwh: float,
    now_utc: float,
    after_index: int,
    until_index: int | None,
    use_p10: bool,
) -> float:
    """kWh short of the floor after a headroom fill lands on 100%.

    Walks only past the ≤0 cluster. Not added to the paid survival need.
    """
    raw = float(capacity_kwh)
    trough = raw
    for i, slot in enumerate(slots):
        if i <= after_index:
            continue
        if until_index is not None and i >= until_index:
            break
        if _slot_utc(slot) + 1.0 < now_utc:
            continue
        raw += _slot_pv(slot, p10=use_p10) - _slot_load(slot)
        if raw < trough:
            trough = raw
    return max(0.0, float(floor_kwh) - trough)


def windows_from_need(
    need_kwh: float,
    slots: list[Any],
    *,
    p_charge_kw: float,
    now_utc: float,
    fill_100: bool = False,
    fill_below: float | None = None,
    headroom_kwh: float = 0.0,
    trip_index: int | None = None,
    allow_any_rate: bool = False,
    energy_kwh: float | None = None,
    capacity_kwh: float = 32.0,
    prefer_overnight: bool = False,
    d28_overnight_slice: bool = False,
    soonest: bool = False,
    before_m: int | None = None,
    before_day: str | None = None,
) -> dict[str, Any] | None:
    """Cover = cheapest published slice sized to trough-need. fill_100 = ≤0 only.

    ``fill_below`` (rev 65): whole contiguous cluster strictly under that
    £/kWh, sized to headroom. Not a cover-slice and not a 15p lead-in.
    ``soonest`` is D30: first remaining HH, keep a started one with ≥10 min.
    While a today slot before 16:00 remains, soonest stays on those slots.
    ``allow_any_rate`` alone still ranks by price (01:38 Aug 22 bought 06:00).
    """
    need = max(0.0, float(need_kwh or 0.0))
    if fill_100 or fill_below is not None:
        need = max(need, max(0.0, float(headroom_kwh or 0.0)))
    p_kw = max(0.1, float(p_charge_kw or 8.0))
    if before_m is not None:
        want = str(before_day or "today")
        cut = int(before_m)
        slots = [
            s
            for s in slots
            if (
                (_slot_day(s) == "today" and want == "tomorrow")
                or (_slot_day(s) == want and _slot_start_m(s) < cut)
            )
        ]
    if fill_below is not None and not fill_100:
        # Material-hole pack fill. Whole contiguous run strictly below the cap.
        # 8p / 15p must not join. No one-HH trim. ≤0 still wins on average price.
        hh_kwh = max(0.1, p_kw * 0.5 * CHARGE_ETA)
        ceiling = float(fill_below)
        clusters: list[list[tuple[float, int, Any]]] = []
        cur: list[tuple[float, int, Any]] = []
        for i, slot in enumerate(slots):
            if _slot_utc(slot) + 1.0 < now_utc:
                if cur:
                    clusters.append(cur)
                    cur = []
                continue
            rate = _slot_import(slot)
            start_m = _slot_start_m(slot)
            if not is_shortfall_fill_slot(rate, start_m, ceiling=ceiling):
                if cur:
                    clusters.append(cur)
                    cur = []
                continue
            cur.append((float(rate), i, slot))
        if cur:
            clusters.append(cur)
        if not clusters:
            return None

        def _avg(cl: list[tuple[float, int, Any]]) -> float:
            return sum(x[0] for x in cl) / len(cl)

        today_cls = [cl for cl in clusters if _slot_day(cl[0][2]) == "today"]
        tom_cls = [cl for cl in clusters if _slot_day(cl[0][2]) == "tomorrow"]
        best_today = min(today_cls, key=lambda cl: (_avg(cl), cl[0][1])) if today_cls else None
        best_tom = min(tom_cls, key=lambda cl: (_avg(cl), cl[0][1])) if tom_cls else None
        if (
            best_today is not None
            and best_tom is not None
            and _avg(best_tom) + 1e-12 < _avg(best_today)
        ):
            picked = best_tom
        else:
            picked = best_today or best_tom or min(clusters, key=lambda cl: (_avg(cl), cl[0][1]))
        n_hh = len(picked)
        need = min(max(0.0, float(headroom_kwh or need or 0.0)), n_hh * hh_kwh)
        if need < 0.05:
            return None
        first = picked[0][2]
        last = picked[-1][2]
        start = getattr(first, "start_local", None)
        if not start and isinstance(first, dict):
            start = first.get("start_local") or first.get("start")
        end_m = _slot_start_m(last) + 30
        end = "00:00" if end_m >= 24 * 60 else f"{end_m // 60:02d}:{end_m % 60:02d}"
        return {
            "start": str(start)[:5],
            "end": end,
            "day": _slot_day(first),
            "kwh": round(min(need, n_hh * hh_kwh), 3),
            "n_hh": n_hh,
            "avg_import": round(sum(p[0] for p in picked) / len(picked), 5),
            "kind": "fill_shortfall",
            "reason": "fill_shortfall_below_5p",
        }
    if fill_100:
        # D29: the paid ≤0 cluster is the window — never one HH / never trim.
        # Cover-cheap (24p / 30p) must not take this path.
        hh_kwh = max(0.1, p_kw * 0.5 * CHARGE_ETA)
        clusters: list[list[tuple[float, int, Any]]] = []
        cur: list[tuple[float, int, Any]] = []
        for i, slot in enumerate(slots):
            # A half-hour that has started still belongs to the paid window.
            # Dropping it at the first minute left 15:30–16:00 unarmed on
            # 10 Oct while the price was still negative.
            if _slot_utc(slot) + 30 * 60 <= now_utc + 1.0:
                if cur:
                    clusters.append(cur)
                    cur = []
                continue
            rate = _slot_import(slot)
            start_m = _slot_start_m(slot)
            if rate is None or in_peak_window(start_m):
                if cur:
                    clusters.append(cur)
                    cur = []
                continue
            if not is_zero_fill_slot(rate, start_m):
                if cur:
                    clusters.append(cur)
                    cur = []
                continue
            cur.append((float(rate), i, slot))
        if cur:
            clusters.append(cur)
        if not clusters:
            return None
        def _avg(cl: list[tuple[float, int, Any]]) -> float:
            return sum(x[0] for x in cl) / len(cl)
        # Skip one-HH blips when a real ≥4 HH cluster exists (Sep 5 08:00).
        pool = [cl for cl in clusters if len(cl) >= MIN_REFILL_HH] or clusters

        def _in_progress(cl: list[tuple[float, int, Any]]) -> bool:
            for _, _, slot in cl:
                start = _slot_utc(slot)
                if start <= now_utc < start + 30 * 60:
                    return True
            return False

        # Money being paid right now beats a cheaper cluster that has not started.
        running = [cl for cl in pool if _in_progress(cl)]
        best = running[0] if running else min(pool, key=lambda cl: (_avg(cl), cl[0][1]))
        picked = best
        core_avg = sum(x[0] for x in picked) / len(picked)
        lead: list[tuple[float, int, Any]] = []
        first_i = picked[0][1]
        core_day = _slot_day(picked[0][2])
        for j in range(first_i - 1, -1, -1):
            slot = slots[j]
            if _slot_utc(slot) + 1.0 < now_utc:
                break
            if _slot_day(slot) != core_day:
                break
            rate = _slot_import(slot)
            start_m = _slot_start_m(slot)
            if rate is None or in_peak_window(start_m):
                break
            if float(rate) > FILL_LEAD_MAX + 1e-12:
                break
            lead.append((float(rate), j, slot))
        lead.reverse()
        if lead:
            picked = lead + picked
            reason = "fill_100_lead"
        else:
            reason = "fill_100"
        n_hh = len(picked)
        # Whole ≤0 cluster stays the window; kWh is headroom, not duration×P.
        # A pack already at the cap still keeps the window (0.5 kWh floor) so
        # the inverter can top back up when the house draws it down.
        need = min(max(0.0, float(headroom_kwh or 0.0)), n_hh * hh_kwh)
        if need < 0.5:
            need = min(0.5, n_hh * hh_kwh)
    else:
        if need < 0.05:
            return None
        # Battery kWh per HH after η — slice is the trough lift, not 20%−SOC.
        hh_kwh = max(0.1, p_kw * 0.5 * CHARGE_ETA)
        n_want = max(1, int((need + hh_kwh - 1e-9) // hh_kwh))
        if need > n_want * hh_kwh:
            n_want += 1
        if soonest:
            # Already under 20%. Buy the next pre-16:00 slot while one
            # remains. Once those slots are gone, hold. 16:00–20:00 is
            # not a charge clock.
            pre_peak = [
                c
                for c in iter_cover_candidates(
                    slots, now_utc=now_utc, allow_peak=False, keep_started=True
                )
                if _slot_day(c[2]) == "today" and _slot_start_m(c[2]) < PEAK_START_M
            ]
            if pre_peak:
                pre_peak.sort(key=lambda x: x[1])
                picked = pre_peak[:n_want]
            else:
                # Rev 79. 16:00–20:00 is not a charge clock. Hold.
                return None
            reason = "d30_soonest"
            n_hh = len(picked)
        else:
            # Size the slice to need (D30 cheapest). The old 1-HH/2-HH SOC cap
            # was an open-loop replay compensation; closed-loop later snaps
            # see the real SOC and must be allowed to buy the trough lift.
            candidates = iter_cover_candidates(
                slots, now_utc=now_utc, allow_peak=False
            )
            reason = "cover_cheapest"
            if not candidates:
                return None
            # Healthy SOC: buy the cheapest overnight HH (21:00+) when it is
            # as cheap as the book. A later block still pulls that buy back
            # to a slot before 16:00 when the 20% trip is earlier (rev 70).
            # Aug 18 / Sep 9 keep 21:00+ only once no such slot remains.
            overnight = [
                c
                for c in candidates
                if _slot_day(c[2]) == "today" and _slot_start_m(c[2]) >= 21 * 60
            ]
            ov_cheaper = False
            if overnight and candidates:
                ov_cheaper = min(c[0] for c in overnight) <= min(c[0] for c in candidates) + 1e-9
            if overnight and ov_cheaper and (prefer_overnight or d28_overnight_slice):
                picked = cheapest_contiguous_cluster(overnight, min(1, n_want))
                reason = "cover_overnight"
                if d28_overnight_slice:
                    need = max(need, hh_kwh)
            else:
                picked = cheapest_contiguous_cluster(candidates, n_want)
            if (
                picked
                and trip_index is not None
                and picked[0][1] > trip_index
            ):
                # Rev 70. A 21:00+ preference used to skip this pull, so the
                # floor buy waited past a 16:00–20:00 crossing and the next
                # plan soonest-bought the peak (11 Sep 17:00, 12 Oct 19:30).
                before = iter_cover_candidates(
                    slots, now_utc=now_utc, allow_peak=False, before_index=trip_index
                )
                if before:
                    picked = cheapest_contiguous_cluster(before, min(n_want, len(before)))
                    reason = "d30_before_trip"
                elif reason != "cover_overnight":
                    # No off-peak slot before the trip. Do not take 16:00–20:00.
                    picked = []
                # cover_overnight with no off-peak slot before the trip
                # keeps 21:00+ (18 Aug 19:16 stays 22:30, not a 19:30 buy).
            if not picked:
                return None
            hour = datetime.fromtimestamp(now_utc, tz=TZ).hour
            # Replay later snaps see v1's drained SOC and D30-before-trip
            # pulls into the peak (18 Aug 19:16 → 19:30). Keep the overnight
            # clock while an evening 21:00+ HH is still ahead.
            if (
                overnight
                and ov_cheaper
                and (prefer_overnight or d28_overnight_slice)
                and 16 <= hour < 21
                and _slot_start_m(picked[0][2]) < 21 * 60
            ):
                picked = cheapest_contiguous_cluster(overnight, min(1, n_want))
                reason = "cover_overnight"
                if d28_overnight_slice:
                    need = max(need, hh_kwh)
            if not picked:
                return None
            if in_peak_window(_slot_start_m(picked[0][2])):
                return None
            n_hh = len(picked)
            if allow_any_rate and reason == "cover_cheapest":
                reason = "d30_allow_any_rate"
    first = picked[0][2]
    last = picked[-1][2]
    start = getattr(first, "start_local", None)
    if not start and isinstance(first, dict):
        start = first.get("start_local") or first.get("start")
    end_m = _slot_start_m(last) + 30
    if end_m >= 24 * 60:
        end = "00:00"
    else:
        end = f"{end_m // 60:02d}:{end_m % 60:02d}"
    return {
        "start": str(start)[:5],
        "end": end,
        "day": _slot_day(first),
        "kwh": round(min(need, n_hh * hh_kwh), 3),
        "n_hh": n_hh,
        "avg_import": round(
            core_avg if fill_100 else sum(p[0] for p in picked) / len(picked), 5
        ),
        "kind": "fill_100" if fill_100 else "cover",
        "reason": reason,
    }


def windows_from_sellable(
    sellable_kwh: float,
    slots: list[Any],
    *,
    p_export_kw: float,
    now_utc: float,
    min_rate: float = 0.0,
    reemit_last_peak: bool = False,
) -> dict[str, Any] | None:
    """Best remaining-today export HHs until sellable is filled.

    Sort by rate desc; take HHs until Σ P×0.5×η_d ≥ sellable. Window is
    the contiguous span of the chosen set. If not contiguous, prefer the
    run containing the best HH that delivers ≥ 80 % of revenue; else split
    into sell + pending_later.
    """
    sellable = max(0.0, float(sellable_kwh or 0.0))
    if sellable < 0.5:
        return None
    now_local = datetime.fromtimestamp(float(now_utc), tz=TZ)
    now_m = now_local.hour * 60 + now_local.minute
    p_kw = max(0.1, float(p_export_kw or 8.0))
    # Peak is over — do not slide onto 20:00–21:00. D18 still names the
    # finished 19:00 HH so a 19:52 snap (past slots dropped) does not
    # zero hour 19. D17 is capped at 4 kWh — do not invent that HH.
    if now_m >= CORE_SELL_END_M:
        # D18 (reemit_last_peak) always names the finished 19:00 HH so a
        # 19:52 snap does not zero hour 19. D17 is capped at 4 kWh and
        # must not invent that HH (sellable>=8 is the no-flag fallback).
        if not reemit_last_peak and sellable < 8.0:
            return None
        if sellable < 0.5:
            return None
        hh = p_kw * 0.5 * DISCHARGE_ETA
        return {
            "start": "19:00",
            "end": "19:30",
            "kwh": round(min(sellable, hh), 3),
            "max_rate": None,
            "n_hh": 1,
            "day": "today",
        }
    rows: list[tuple[int, float]] = []
    for slot in slots:
        st = _slot_utc(slot)
        m = _slot_start_m(slot)
        if _slot_day(slot) != "today":
            continue
        if m >= CORE_SELL_END_M:
            continue
        # In-progress core-peak HH stays (4 Sep 17:32 → 17:30–19:00 like
        # v1; 5 Sep 18:41 → 18:30–19:00). Pre-17:00 started HHs stay
        # dropped so 16:05 cannot be lengthened at 16:31 (G2).
        in_last_peak = CORE_SELL_START_M <= m < CORE_SELL_END_M and st <= now_utc < st + 1800.0
        if not in_last_peak and st + 1.0 < now_utc:
            continue
        # D17 4 kWh cap is per-decision. At 19:04 the 19:00 HH is still
        # "in progress" and opens a second 3.8 kWh window after 18:00–19:00
        # already delivered the cap (21 Aug 7.5 kWh → 22 Aug 6 h <20%).
        # D18 (sellable > 4 or reemit_last_peak) keeps the live 19:00 HH.
        if (
            not reemit_last_peak
            and sellable <= 4.0 + 1e-6
            and now_m >= 19 * 60
            and m >= 19 * 60
        ):
            continue
        r = _slot_export(slot)
        if r is None or r < float(min_rate):
            continue
        rows.append((m, float(r)))
    if not rows:
        return None
    p_kw = max(0.1, float(p_export_kw or 8.0))
    hh_kwh = p_kw * 0.5 * DISCHARGE_ETA
    best_rate = max(r for _, r in rows)
    floor_r = max(float(min_rate), best_rate * 0.80)
    core = [(m, r) for m, r in rows if r + 1e-12 >= floor_r]
    if not core:
        core = list(rows)
    ranked = sorted(core, key=lambda x: (-x[1], x[0]))
    chosen: list[tuple[int, float]] = []
    acc = 0.0
    for m, r in ranked:
        chosen.append((m, r))
        acc += hh_kwh
        if acc >= sellable - 1e-9:
            break
    if not chosen:
        return None
    chosen.sort()
    contiguous = all(
        chosen[i][0] == chosen[i - 1][0] + 30 for i in range(1, len(chosen))
    )

    def _pack(cl: list[tuple[int, float]], kwh_cap: float) -> dict[str, Any]:
        hours = 0.5 * len(cl)
        kwh = min(kwh_cap, max(0.0, p_kw * hours * DISCHARGE_ETA))
        start = cl[0][0]
        end = cl[-1][0] + 30
        avg = sum(r for _, r in cl) / len(cl)
        return {
            "start": f"{start // 60:02d}:{start % 60:02d}",
            "end": "24:00" if end >= 24 * 60 else f"{end // 60:02d}:{end % 60:02d}",
            "kwh": round(kwh, 3),
            "max_rate": max(r for _, r in cl),
            "avg_rate": round(avg, 5),
            "revenue_gbp": round(sum(0.5 * p_kw * DISCHARGE_ETA * r for _, r in cl), 4),
            "n_hh": len(cl),
            "day": "today",
        }

    if contiguous:
        return _pack(chosen, sellable)

    # Cluster the chosen HHs; pick the run with the single best HH if it
    # holds ≥ 80 % of chosen revenue, else sell the best run and pending the rest.
    clusters: list[list[tuple[int, float]]] = []
    cur = [chosen[0]]
    for m, r in chosen[1:]:
        if m == cur[-1][0] + 30:
            cur.append((m, r))
        else:
            clusters.append(cur)
            cur = [(m, r)]
    clusters.append(cur)
    best_hh = max(chosen, key=lambda x: (x[1], -x[0]))
    host = next(cl for cl in clusters if best_hh in cl)
    total_rev = sum(r for _, r in chosen) or 1.0
    host_rev = sum(r for _, r in host)
    if host_rev / total_rev >= 0.80:
        return _pack(host, sellable)
    clusters.sort(key=lambda cl: (-max(r for _, r in cl), cl[0][0]))
    primary = clusters[0]
    rest = [hh for cl in clusters[1:] for hh in cl]
    out = _pack(primary, sellable)
    leftover = max(0.0, sellable - float(out["kwh"]))
    if rest and leftover >= 0.5:
        out["pending_later"] = _pack(sorted(rest), leftover)
    return out
