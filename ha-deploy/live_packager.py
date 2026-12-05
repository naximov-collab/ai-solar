"""Deterministic context packager — battery + rates + PV + tomorrow refill."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

try:
    from ai_solar.efficiency import ETA_CHARGE, ETA_DISCHARGE
except ImportError:  # pragma: no cover - test load
    try:
        from efficiency import ETA_CHARGE, ETA_DISCHARGE
    except ImportError:
        from live_efficiency import ETA_CHARGE, ETA_DISCHARGE


TZ = ZoneInfo("Europe/London")

# rev 59: a started half-hour still counts for a charge window while at least
# this many minutes remain; below that the window starts at the next HH.
STARTED_SLOT_MIN_LEFT_MIN = 10

# After HA/AppDaemon restart, SolarSynk SOC/energy can be unavailable or briefly 0.
# Never treat that as a real empty pack for plan text or charge arming.
SOC_LAST_GOOD_TTL_S = 30 * 60
SOC_NEAR_EMPTY_PCT = 1.0
SOC_ZERO_SUSPECT_IF_LAST_GE = 18.0
ENERGY_ZERO_SUSPECT_IF_LAST_GE = 2.0


def _f(val: Any, default: float = 0.0) -> float:
    try:
        if val in (None, "", "unknown", "unavailable"):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def parse_ha_float(val: Any) -> float | None:
    """Parse an HA state to float. None for unavailable / unknown / empty / bad."""
    try:
        if val in (None, "", "unknown", "unavailable"):
            return None
        return float(val)
    except (TypeError, ValueError):
        return None


def resolve_battery_reading(
    *,
    soc_raw: Any,
    energy_raw: Any = None,
    last_good_soc: float | None = None,
    last_good_energy: float | None = None,
    last_good_mono: float | None = None,
    now_mono: float | None = None,
    capacity_default: float = 32.0,
    ttl_s: float = SOC_LAST_GOOD_TTL_S,
) -> dict[str, Any]:
    """Resolve live SOC/energy without inventing 0 from restart glitches.

    Returns soc_pct/energy_kwh usable for planning when valid or last-good
    within TTL. ``deferred`` means do not treat the pack as empty truth —
    wait for the inverter (or use last-good already applied).
    """
    import time as _time

    now = float(now_mono if now_mono is not None else _time.monotonic())
    raw_soc = parse_ha_float(soc_raw)
    raw_energy = parse_ha_float(energy_raw)

    last_soc = None
    try:
        if last_good_soc is not None:
            last_soc = float(last_good_soc)
    except (TypeError, ValueError):
        last_soc = None
    last_energy = None
    try:
        if last_good_energy is not None:
            last_energy = float(last_good_energy)
    except (TypeError, ValueError):
        last_energy = None

    last_fresh = False
    if last_soc is not None and last_good_mono is not None:
        try:
            age = now - float(last_good_mono)
            last_fresh = 0.0 <= age <= float(ttl_s)
        except (TypeError, ValueError):
            last_fresh = False

    deferred_reason: str | None = None
    soc_pct: float | None = None
    soc_source: str | None = None
    soc_valid = False

    if raw_soc is None:
        deferred_reason = "soc_unavailable"
        if last_fresh:
            soc_pct = last_soc
            soc_source = "last_good"
            soc_valid = True
        else:
            soc_pct = None
            soc_source = None
            soc_valid = False
    elif raw_soc <= SOC_NEAR_EMPTY_PCT:
        # Numeric 0 right after a much higher reading is a restart glitch.
        if last_fresh and last_soc is not None and last_soc >= SOC_ZERO_SUSPECT_IF_LAST_GE:
            deferred_reason = "soc_zero_after_high"
            soc_pct = last_soc
            soc_source = "last_good"
            soc_valid = True
        elif last_fresh and last_soc is not None and last_soc <= SOC_ZERO_SUSPECT_IF_LAST_GE:
            # Pack was already near empty — trust the live near-zero.
            soc_pct = raw_soc
            soc_source = "live"
            soc_valid = True
            deferred_reason = None
        else:
            # Cold start / no last-good: never publish invented empty.
            deferred_reason = "soc_zero_unconfirmed"
            soc_pct = None
            soc_source = None
            soc_valid = False
    else:
        # Healthy live reading including real low SOC (5–15% BMS path).
        soc_pct = raw_soc
        soc_source = "live"
        soc_valid = True
        deferred_reason = None

    energy_kwh: float | None = None
    energy_source: str | None = None
    energy_valid = False
    cap = float(capacity_default) if capacity_default else 32.0

    if raw_energy is None:
        if last_fresh and last_energy is not None and last_energy > 0:
            energy_kwh = last_energy
            energy_source = "last_good"
            energy_valid = True
        elif soc_valid and soc_pct is not None and soc_pct > SOC_NEAR_EMPTY_PCT:
            energy_kwh = round(cap * float(soc_pct) / 100.0, 3)
            energy_source = "derived_from_soc"
            energy_valid = True
        else:
            energy_kwh = None
            energy_valid = False
    elif (
        raw_energy <= 0.05
        and last_fresh
        and last_energy is not None
        and last_energy >= ENERGY_ZERO_SUSPECT_IF_LAST_GE
    ):
        # Energy sensor briefly reports 0 on SolarSynk reconnect.
        energy_kwh = last_energy
        energy_source = "last_good"
        energy_valid = True
        if deferred_reason is None:
            deferred_reason = "energy_zero_after_high"
    elif (
        raw_energy <= 0.05
        and soc_valid
        and soc_pct is not None
        and soc_pct > SOC_NEAR_EMPTY_PCT
    ):
        energy_kwh = round(cap * float(soc_pct) / 100.0, 3)
        energy_source = "derived_from_soc"
        energy_valid = True
        if deferred_reason is None:
            deferred_reason = "energy_zero_derived"
    elif raw_energy is not None and raw_energy >= 0:
        energy_kwh = raw_energy
        energy_source = "live"
        energy_valid = True
    else:
        energy_kwh = None
        energy_valid = False

    # Energy-only repairs do not block a full plan when SOC is usable.
    block_plan = not soc_valid

    return {
        "soc_pct": round(soc_pct, 2) if soc_pct is not None else None,
        "energy_kwh": round(energy_kwh, 3) if energy_kwh is not None else None,
        "raw_soc": raw_soc,
        "raw_energy": raw_energy,
        "soc_valid": soc_valid,
        "energy_valid": energy_valid,
        "soc_source": soc_source,
        "energy_source": energy_source,
        "deferred": block_plan,
        "deferred_reason": deferred_reason,
        "last_good_used": soc_source == "last_good" or energy_source == "last_good",
    }


def derive_capacity_kwh(energy_kwh: float, soc_pct: float, default: float = 32.0) -> float:
    if 5.0 < soc_pct < 100.0 and energy_kwh > 0:
        cap = energy_kwh / (soc_pct / 100.0)
        if 10.0 <= cap <= 60.0:
            return cap
    return default


def parse_octopus_rates(raw: Any) -> list[dict[str, Any]]:
    if not raw or raw in (None, "unavailable", "unknown"):
        return []
    out: list[dict[str, Any]] = []
    for slot in raw:
        try:
            out.append(
                {
                    "start": slot["start"],
                    "end": slot["end"],
                    "gbp_per_kwh": float(slot["value_inc_vat"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def remaining_today(slots: list[dict[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    now = now or datetime.now(TZ)
    out = []
    for s in slots:
        end = _parse_dt(s.get("end", ""))
        if end is None:
            continue
        if end.tzinfo is None:
            end = end.replace(tzinfo=TZ)
        if end > now:
            out.append(s)
    return out


def elapsed_today(slots: list[dict[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    """Export/import slots whose end is at or before now (past prices today)."""
    now = now or datetime.now(TZ)
    out = []
    for s in slots:
        end = _parse_dt(s.get("end", ""))
        if end is None:
            continue
        if end.tzinfo is None:
            end = end.replace(tzinfo=TZ)
        if end <= now:
            out.append(s)
    return out


def rate_stats(slots: list[dict[str, Any]]) -> dict[str, Any]:
    if not slots:
        return {"min": None, "max": None, "avg": None, "count": 0}
    vals = [s["gbp_per_kwh"] for s in slots]
    return {
        "min": round(min(vals), 4),
        "max": round(max(vals), 4),
        "avg": round(sum(vals) / len(vals), 4),
        "count": len(vals),
    }


def slot_hours(slot: dict[str, Any]) -> float:
    start = _parse_dt(slot.get("start", ""))
    end = _parse_dt(slot.get("end", ""))
    if not start or not end:
        return 0.5
    return max(0.0, (end - start).total_seconds() / 3600.0)


def derive_inverter_power(
    *,
    battery_voltage_v: float | None,
    max_charge_current_a: float | None,
    max_discharge_current_a: float | None,
    pv_max_limit_w: float | None = None,
    solar_max_sell_power_w: float | None = None,
    eta_charge: float = ETA_CHARGE,
    eta_discharge: float = ETA_DISCHARGE,
) -> dict[str, Any]:
    """Core Spec §4.1 — P from SolarSynk I×V and AC caps; no fixed 5 kW invent.

    Fail closed: if voltage or a current limit is missing/invalid, the
    corresponding P is None (callers must not invent kW for export/charge).
    """
    missing: list[str] = []
    v = battery_voltage_v
    if v is None or v <= 0:
        missing.append("battery_voltage")
        v = None
    i_chg = max_charge_current_a
    if i_chg is None or i_chg <= 0:
        missing.append("max_charge_current")
        i_chg = None
    i_dis = max_discharge_current_a
    if i_dis is None or i_dis <= 0:
        missing.append("max_discharge_current")
        i_dis = None

    p_batt_charge = (i_chg * v / 1000.0) if (i_chg is not None and v is not None) else None
    p_batt_export = (i_dis * v / 1000.0) if (i_dis is not None and v is not None) else None

    ac_inverter_kw = None
    if pv_max_limit_w is not None and pv_max_limit_w > 0:
        ac_inverter_kw = pv_max_limit_w / 1000.0
    ac_sell_kw = None
    if solar_max_sell_power_w is not None and solar_max_sell_power_w > 0:
        ac_sell_kw = solar_max_sell_power_w / 1000.0

    def _min_positive(*vals: float | None) -> float | None:
        good = [x for x in vals if x is not None and x > 0]
        return min(good) if good else None

    p_charge = _min_positive(p_batt_charge, ac_inverter_kw)
    p_export = _min_positive(p_batt_export, ac_inverter_kw, ac_sell_kw)
    ok = p_charge is not None and p_export is not None

    return {
        "ok": ok,
        "source": "solarsynk_ixv" if ok else "unavailable",
        "missing": missing,
        "battery_voltage_v": round(v, 2) if v is not None else None,
        "max_charge_current_a": round(i_chg, 2) if i_chg is not None else None,
        "max_discharge_current_a": round(i_dis, 2) if i_dis is not None else None,
        "p_batt_charge_kw": round(p_batt_charge, 3) if p_batt_charge is not None else None,
        "p_batt_export_kw": round(p_batt_export, 3) if p_batt_export is not None else None,
        "ac_inverter_kw": round(ac_inverter_kw, 3) if ac_inverter_kw is not None else None,
        "ac_sell_kw": round(ac_sell_kw, 3) if ac_sell_kw is not None else None,
        "p_charge_kw": round(p_charge, 3) if p_charge is not None else None,
        "p_export_kw": round(p_export, 3) if p_export is not None else None,
        "eta_charge": eta_charge,
        "eta_discharge": eta_discharge,
    }


def window_energy_kwh(
    power_kw: float | None,
    hours: float,
    *,
    eta: float = 1.0,
) -> float | None:
    """E = P × hours × η. None if power unknown (fail closed)."""
    if power_kw is None or power_kw <= 0 or hours <= 0:
        return None
    return round(power_kw * hours * eta, 3)


def compute_tomorrow_refill(
    tomorrow_import_slots: list[dict[str, Any]],
    *,
    value_use_gbp: float,
    min_charge_spread_gbp: float = 0.15,
    max_charge_power_kw: float | None = None,
    full_refill_hours: float = 4.0,
    min_refill_hours: float = 0.5,
    charge_eff: float = ETA_CHARGE,
    headroom_kwh: float = 0.0,
) -> dict[str, Any]:
    if not tomorrow_import_slots:
        return {
            "rates_available": False,
            "refill_hours": 0.0,
            "refill_potential_kwh": 0.0,
            "refill_kwh_capped": 0.0,
            "refill_strength": 0.0,
            "includes_negative": False,
            "includes_very_low": False,
            "negative_hours": 0.0,
            "first_negative_start_m": None,
            "negative_slot_count": 0,
            "avg_negative_rate": None,
            "selfuse_weight_eff": 0.85,
            "slot_count": 0,
            "charge_eff": charge_eff,
        }

    refill_slots = []
    negative_slots = []
    includes_negative = False
    includes_very_low = False
    for s in tomorrow_import_slots:
        rate = s["gbp_per_kwh"]
        spread = value_use_gbp - rate
        if rate <= 0:
            refill_slots.append(s)
            negative_slots.append(s)
            includes_negative = True
        elif spread >= min_charge_spread_gbp:
            refill_slots.append(s)
            includes_very_low = True

    hours = sum(slot_hours(s) for s in refill_slots)
    neg_hours = sum(slot_hours(s) for s in negative_slots)
    first_neg_m = None
    for s in negative_slots:
        m = _slot_clock_minutes(s.get("start"))
        if m is None:
            continue
        if first_neg_m is None or m < first_neg_m:
            first_neg_m = m
    neg_rates = [float(s["gbp_per_kwh"]) for s in negative_slots]
    avg_neg = (sum(neg_rates) / len(neg_rates)) if neg_rates else None
    # Fail closed on unknown charge power: hours still useful; kWh potential = 0
    p_chg = max_charge_power_kw if (max_charge_power_kw is not None and max_charge_power_kw > 0) else None
    potential = (hours * p_chg * charge_eff) if p_chg is not None else 0.0
    # Negative-only potential (uncapped by current headroom — D18 uses this for sell sizing)
    neg_potential = (neg_hours * p_chg * charge_eff) if p_chg is not None else 0.0
    capped = min(potential, max(0.0, headroom_kwh)) if headroom_kwh > 0 else potential
    strength = min(1.0, hours / full_refill_hours) if full_refill_hours > 0 else 0.0

    # Ease self-use weight when refill is meaningful (needs known charge power)
    base_w, floor_w = 0.85, 0.55
    if hours >= min_refill_hours and p_chg is not None:
        selfuse_weight_eff = base_w - (base_w - floor_w) * strength
    else:
        selfuse_weight_eff = base_w
        capped = 0.0
        strength = 0.0

    return {
        "rates_available": True,
        "refill_hours": round(hours, 3),
        "refill_potential_kwh": round(potential, 3),
        "refill_kwh_capped": round(capped, 3),
        "refill_strength": round(strength, 3),
        "includes_negative": includes_negative,
        "includes_very_low": includes_very_low,
        "negative_hours": round(neg_hours, 3),
        "first_negative_start_m": first_neg_m,
        "negative_slot_count": len(negative_slots),
        "avg_negative_rate": round(avg_neg, 4) if avg_neg is not None else None,
        "negative_refill_potential_kwh": round(neg_potential, 3),
        "selfuse_weight_eff": round(selfuse_weight_eff, 3),
        "slot_count": len(refill_slots),
        "max_charge_power_kw": round(p_chg, 3) if p_chg is not None else None,
        "charge_eff": charge_eff,
    }


def _slot_clock_minutes(iso_or_t: Any) -> int | None:
    t = str(iso_or_t or "")
    if "T" in t:
        try:
            dt = _parse_dt(t)
            if dt is None:
                return None
            if dt.tzinfo is not None:
                dt = dt.astimezone(TZ)
            return dt.hour * 60 + dt.minute
        except Exception:
            return None
    parts = t.replace(".", ":").split(":")
    try:
        return int(parts[0]) * 60 + int(parts[1] if len(parts) > 1 else 0)
    except (ValueError, IndexError):
        return None


def _hhmm_from_minutes(m: int) -> str:
    m = max(0, min(int(m), 23 * 60 + 30))
    m = (m // 30) * 30
    h, mm = divmod(m, 60)
    return f"{h:02d}:{mm:02d}"


def infer_slot_day(slot: dict[str, Any], now: datetime | None = None) -> str:
    """today | tomorrow from explicit tag or ISO start date."""
    tagged = str(slot.get("day") or "").strip().lower()
    if tagged in ("today", "tomorrow"):
        return tagged
    now = now or datetime.now(TZ)
    dt = _parse_dt(str(slot.get("start") or ""))
    if dt is None:
        return "tomorrow"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    if dt.astimezone(TZ).date() > now.date():
        return "tomorrow"
    return "today"


def slot_overlaps_charge_peak(
    start_m: int,
    end_m: int,
    *,
    peak_start: str = "16:00",
    peak_end: str = "20:00",
) -> bool:
    """True if the slot overlaps the no-grid-charge band (actuator c5)."""
    ps = _slot_clock_minutes(peak_start)
    pe = _slot_clock_minutes(peak_end)
    if ps is None or pe is None:
        return False
    if end_m <= start_m:
        end_m = start_m + 30
    return start_m < pe and end_m > ps


SHORTFALL_FILL_BELOW_GBP = 0.05


def house_need_rate_ok(
    rate: float,
    *,
    peak_import_gbp: float = 0.40,
    min_spread_gbp: float = 0.15,
) -> bool:
    if rate <= 0:
        return True
    return (float(peak_import_gbp) - float(rate)) + 1e-12 >= float(min_spread_gbp)


def best_charge_window(
    slots: list[dict[str, Any]] | None,
    *,
    max_kwh: float,
    p_charge_kw: float | None,
    charge_eff: float = ETA_CHARGE,
    prefer_negative: bool = True,
    max_rate: float | None = None,
    now: datetime | None = None,
    exclude_peak: bool = True,
    peak_start: str = "16:00",
    peak_end: str = "20:00",
    qualifying_only: bool = False,
    peak_import_gbp: float = 0.40,
    min_spread_gbp: float = 0.15,
    default_day: str = "tomorrow",
    fill_to_need: bool = False,
    lead_kwh: float = 0.0,
    lead_until_m: int | None = None,
    before_m: int | None = None,
    prefer_earliest: bool = False,
    extend_cheap: bool = True,
) -> dict[str, Any] | None:
    """Best contiguous import cluster on today and/or tomorrow (D18 / D29).

    Does not join a 23:30 today slot to 00:00 tomorrow. Peak 16:00–20:00 is
    excluded by default so we never schedule a window the actuator cannot run.

    ``fill_to_need`` (paid-to-import / fill_bridge): rank volume toward
    ``max_kwh`` first so a 3h ≤0 cluster beats one very-negative HH. A paid
    (all ≤0) window is never trimmed — charge through the whole cluster. If
    the full ≤0 cluster is still short, grow into adjacent 15p-eligible slots.

    ``max_rate`` (rev 65 shortfall fill): pool is import strictly below that
    £/kWh (5p → 0.05). The whole contiguous cluster is kept, same as ≤0.
    It does not grow into 8p or 15p neighbours. 5.0p is excluded.

    ``lead_kwh`` / ``lead_until_m``: energy the pack needs *before* the chosen
    ≤0 cluster starts (projected dip below floor+buffer) and the HH start by
    which the window must already be charging (trip HH). The window grows
    earlier into adjacent ≤0 / 15p-eligible HH until both are satisfied.

    ``before_m``: D30 too-late slice — only today slots starting at or before
    this clock minute (the HH in which the pack would trip) are eligible.
    ``prefer_earliest``: D30 fallback when nothing is left before the trip —
    the soonest window that meets need, price second.
    """
    if not slots or max_kwh < 0.5:
        return None
    if p_charge_kw is None or p_charge_kw <= 0:
        return None
    now = now or datetime.now(TZ)
    now_m = now.hour * 60 + now.minute

    parsed: list[dict[str, Any]] = []
    for s in slots:
        try:
            r = float(s.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        s_m = _slot_clock_minutes(s.get("start"))
        e_m = _slot_clock_minutes(s.get("end"))
        if s_m is None or e_m is None:
            continue
        if e_m <= s_m:
            e_m = s_m + 30
        day = infer_slot_day(s, now) if s.get("day") or _parse_dt(str(s.get("start") or "")) else default_day
        if day not in ("today", "tomorrow"):
            day = default_day
        if exclude_peak and slot_overlaps_charge_peak(
            s_m, e_m, peak_start=peak_start, peak_end=peak_end
        ):
            continue
        if qualifying_only and not house_need_rate_ok(
            r, peak_import_gbp=peak_import_gbp, min_spread_gbp=min_spread_gbp
        ):
            continue
        if day == "today" and e_m <= now_m:
            continue
        if before_m is not None and (day != "today" or s_m > int(before_m)):
            continue
        parsed.append({"start_m": s_m, "end_m": e_m, "rate": r, "day": day})
    if not parsed:
        return None

    if max_rate is not None:
        cap_r = float(max_rate)
        pool = [p for p in parsed if float(p["rate"]) < cap_r - 1e-12]
        if not pool:
            return None
    elif prefer_negative:
        pool = [p for p in parsed if p["rate"] <= 0]
        if not pool:
            return None
    else:
        pool = parsed
    if not pool:
        return None

    by_key: dict[tuple[str, int], dict] = {}
    for p in pool:
        key = (p["day"], p["start_m"])
        prev = by_key.get(key)
        if prev is None or p["rate"] < prev["rate"]:
            by_key[key] = p
    day_rank = {"today": 0, "tomorrow": 1}
    ordered = sorted(
        by_key.values(), key=lambda x: (day_rank.get(x["day"], 9), x["start_m"])
    )

    clusters: list[list[dict]] = []
    cur = [ordered[0]]
    for slot in ordered[1:]:
        same_day = slot["day"] == cur[-1]["day"]
        contiguous = slot["start_m"] <= cur[-1]["end_m"] + 1
        if same_day and contiguous:
            cur.append(slot)
        else:
            clusters.append(cur)
            cur = [slot]
    clusters.append(cur)

    best = None
    best_key = None
    for cl in clusters:
        n = len(cl)
        cl_day = cl[0]["day"]
        for i in range(n):
            for j in range(i, n):
                sub = cl[i : j + 1]
                start_m = sub[0]["start_m"]
                end_m = sub[-1]["end_m"]
                if end_m > 23 * 60 + 30:
                    end_m = 23 * 60 + 30
                if end_m <= start_m:
                    continue
                if cl_day == "today" and end_m <= now_m:
                    continue
                eff_start_m = start_m
                if cl_day == "today" and start_m < now_m:
                    # rev 59: a half-hour that has started but not ended is
                    # still buyable. Keep it and start the window at its HH
                    # boundary so the window is live *now* and the actuator
                    # arms at once (Fri 04 Sep: 11:30 −0.9p slot was dropped
                    # at 11:42 and the plan slid to a 12:00 start nobody
                    # armed). Only the minutes left count toward the kWh.
                    sub = [s for s in sub if s["end_m"] > now_m]
                    if not sub:
                        continue
                    first = sub[0]
                    if int(first["start_m"]) < now_m:
                        if int(first["end_m"]) - now_m < STARTED_SLOT_MIN_LEFT_MIN:
                            sub = sub[1:]
                            if not sub:
                                continue
                            start_m = int(sub[0]["start_m"])
                        else:
                            start_m = max(int(first["start_m"]), (now_m // 30) * 30)
                    else:
                        start_m = int(first["start_m"])
                    eff_start_m = max(start_m, now_m)
                if end_m - start_m < 30 - 1e-9:
                    continue
                dur_h = (end_m - eff_start_m) / 60.0
                if dur_h <= 1e-9:
                    continue
                max_h = max_kwh / (p_charge_kw * charge_eff) if p_charge_kw > 0 else dur_h
                # Paid to import: never trim an all-≤0 window. The inverter
                # stops at 100% and the house stays on paid grid.
                below_cap = max_rate is not None and all(
                    float(s["rate"]) < float(max_rate) - 1e-12 for s in sub
                )
                paid_fill = bool(
                    fill_to_need
                    and (
                        (prefer_negative and all(float(s["rate"]) <= 0 for s in sub))
                        or (below_cap and not prefer_negative)
                    )
                )
                if dur_h > max_h + 1e-6 and not paid_fill:
                    # Minutes already gone in a started first HH still occupy
                    # the window, so the end stays on the HH grid.
                    need_min = max_h * 60.0 + (eff_start_m - start_m)
                    if fill_to_need:
                        # Round up to the next HH so we actually meet need.
                        step = int((need_min + 29.999) // 30) * 30
                    else:
                        step = int(need_min) // 30 * 30
                    end_m = start_m + max(30, step)
                    if end_m > 23 * 60 + 30:
                        end_m = 23 * 60 + 30
                    dur_h = (end_m - eff_start_m) / 60.0
                    sub = [s for s in sub if s["start_m"] < end_m]
                    if not sub or dur_h <= 1e-9:
                        continue
                avg_r = sum(s["rate"] for s in sub) / len(sub)
                kwh = min(max_kwh, dur_h * p_charge_kw * charge_eff)
                delivered = min(kwh, max_kwh)
                n_paid = sum(1 for s in sub if float(s["rate"]) <= 0)
                if prefer_earliest:
                    # D30 buy-sooner: the soonest window wins outright; a slot
                    # after the trip is useless however much it could deliver.
                    key = (
                        -day_rank.get(cl_day, 9),
                        -start_m,
                        round(delivered, 2),
                        -round(avg_r, 4),
                    )
                elif fill_to_need and max_rate is not None:
                    # Whole below-5p cluster: more slots beat a cheaper single HH
                    # once delivered kWh is tied at headroom.
                    key = (
                        round(delivered, 2),
                        len(sub),
                        -round(avg_r, 4),
                        -day_rank.get(cl_day, 9),
                        -start_m,
                    )
                elif fill_to_need:
                    # Meet need first; then more paid HH; then cheaper avg;
                    # then today / earlier.
                    key = (
                        round(delivered, 2),
                        n_paid,
                        -round(avg_r, 4),
                        -day_rank.get(cl_day, 9),
                        -start_m,
                    )
                else:
                    # Prefer more negative avg, then more kWh, then earlier, then today
                    key = (
                        -round(avg_r, 4),
                        round(kwh, 2),
                        -day_rank.get(cl_day, 9),
                        -start_m,
                    )
                if best_key is None or key > best_key:
                    best_key = key
                    best = {
                        "start": _hhmm_from_minutes(start_m),
                        "end": _hhmm_from_minutes(end_m),
                        "kwh": round(kwh, 2),
                        "avg_rate": avg_r,
                        "min_rate": min(s["rate"] for s in sub),
                        "slots": len(sub),
                        "day": cl_day,
                        "power_kw": p_charge_kw,
                        "start_m": start_m,
                        "end_m": end_m,
                    }
    if best and fill_to_need and prefer_negative:
        if extend_cheap:
            # Grow into adjacent 15p only when D30 live_hold is off.
            # 19 Sep 20:01 used this to pull 23:00 ≤0 back to 20:00 @ 18p.
            best = _extend_fill_with_cheap(
                best,
                parsed,
                max_kwh=max_kwh,
                p_charge_kw=p_charge_kw,
                charge_eff=charge_eff,
                peak_import_gbp=peak_import_gbp,
                min_spread_gbp=min_spread_gbp,
                now_m=now_m,
            )
        try:
            lead = float(lead_kwh or 0.0)
        except (TypeError, ValueError):
            lead = 0.0
        try:
            lead_until = int(lead_until_m) if lead_until_m is not None else None
        except (TypeError, ValueError):
            lead_until = None
        if lead >= 0.5 or lead_until is not None:
            best = _extend_fill_lead(
                best,
                parsed,
                lead_kwh=lead,
                lead_until_m=lead_until,
                max_kwh=max_kwh,
                p_charge_kw=p_charge_kw,
                charge_eff=charge_eff,
                peak_import_gbp=peak_import_gbp,
                min_spread_gbp=min_spread_gbp,
                now_m=now_m,
            )
    return best


def _extend_fill_lead(
    best: dict[str, Any],
    all_parsed: list[dict[str, Any]],
    *,
    lead_kwh: float,
    max_kwh: float,
    p_charge_kw: float,
    charge_eff: float,
    peak_import_gbp: float,
    min_spread_gbp: float,
    now_m: int,
    lead_until_m: int | None = None,
) -> dict[str, Any]:
    """Grow a ≤0 fill *earlier* into adjacent ≤0 / 15p-eligible HH.

    Covers the projected dip before the cluster starts (rev 58) so the pack
    does not sit below floor+buffer — or trip 20% — waiting for the paid window.
    """
    day = best.get("day")
    start_m = best.get("start_m")
    end_m = best.get("end_m")
    if start_m is None or end_m is None:
        return best
    per_hh = 0.5 * float(p_charge_kw) * float(charge_eff)
    if per_hh <= 0:
        return best
    if lead_until_m is not None and day != "today":
        lead_until_m = None
    eligible = {
        int(p["start_m"]): p
        for p in all_parsed
        if p.get("day") == day
        and (
            float(p.get("rate") or 0.0) <= 0
            or house_need_rate_ok(
                p["rate"],
                peak_import_gbp=peak_import_gbp,
                min_spread_gbp=min_spread_gbp,
            )
        )
    }
    added = 0.0
    n_lead = 0
    cur = int(start_m)
    while (added + 1e-9 < float(lead_kwh)) or (
        lead_until_m is not None and cur > int(lead_until_m)
    ):
        prev = eligible.get(cur - 30)
        if prev is None or int(prev["end_m"]) != cur:
            break
        if day == "today" and int(prev["start_m"]) < now_m:
            # rev 59: the started HH still counts while enough of it is left.
            left = int(prev["end_m"]) - now_m
            if left < STARTED_SLOT_MIN_LEFT_MIN:
                break
            cur = max(int(prev["start_m"]), (now_m // 30) * 30)
            added += per_hh * (left / 30.0)
            n_lead += 1
            break
        cur = int(prev["start_m"])
        added += per_hh
        n_lead += 1
    if n_lead == 0:
        return best
    in_win = [
        p
        for p in all_parsed
        if p.get("day") == day
        and int(p["start_m"]) < int(end_m)
        and int(p["end_m"]) > cur
    ]
    if not in_win:
        return best
    eff_cur = max(cur, now_m) if day == "today" else cur
    dur_h = (int(end_m) - eff_cur) / 60.0
    best = dict(best)
    best["start"] = _hhmm_from_minutes(cur)
    best["start_m"] = cur
    best["kwh"] = round(min(float(max_kwh), dur_h * float(p_charge_kw) * float(charge_eff)), 2)
    best["avg_rate"] = sum(float(s["rate"]) for s in in_win) / len(in_win)
    best["min_rate"] = min(float(s["rate"]) for s in in_win)
    best["slots"] = len(in_win)
    best["lead_slots"] = n_lead
    best["lead_kwh"] = round(added, 2)
    return best


def _extend_fill_with_cheap(
    best: dict[str, Any],
    all_parsed: list[dict[str, Any]],
    *,
    max_kwh: float,
    p_charge_kw: float,
    charge_eff: float,
    peak_import_gbp: float,
    min_spread_gbp: float,
    now_m: int | None = None,
) -> dict[str, Any]:
    """After the full ≤0 cluster: add adjacent 15p-eligible slots until need."""
    try:
        have = float(best.get("kwh") or 0.0)
    except (TypeError, ValueError):
        have = 0.0
    if have + 1e-12 >= float(max_kwh) - 0.5:
        return best
    day = best.get("day")
    start_m = best.get("start_m")
    end_m = best.get("end_m")
    if start_m is None or end_m is None:
        return best
    cheap = [
        p
        for p in all_parsed
        if p.get("day") == day
        and float(p.get("rate") or 0.0) > 0
        and house_need_rate_ok(
            p["rate"],
            peak_import_gbp=peak_import_gbp,
            min_spread_gbp=min_spread_gbp,
        )
    ]
    used: set[tuple[int, int]] = set()
    while have + 1e-12 < float(max_kwh) - 0.5:
        candidates: list[tuple[str, dict[str, Any]]] = []
        for p in cheap:
            key = (int(p["start_m"]), int(p["end_m"]))
            if key in used:
                continue
            if abs(int(p["end_m"]) - int(start_m)) <= 1:
                candidates.append(("before", p))
            elif abs(int(p["start_m"]) - int(end_m)) <= 1:
                candidates.append(("after", p))
        if not candidates:
            break
        candidates.sort(key=lambda x: (float(x[1]["rate"]), int(x[1]["start_m"])))
        side, p = candidates[0]
        used.add((int(p["start_m"]), int(p["end_m"])))
        if side == "before":
            if (
                day == "today"
                and now_m is not None
                and int(p["start_m"]) < int(now_m)
            ):
                # rev 59: a started HH is usable only while enough is left.
                if int(p["end_m"]) - int(now_m) < STARTED_SLOT_MIN_LEFT_MIN:
                    continue
                start_m = min(int(start_m), max(int(p["start_m"]), (int(now_m) // 30) * 30))
            else:
                start_m = min(int(start_m), int(p["start_m"]))
        else:
            end_m = max(int(end_m), int(p["end_m"]))
        if end_m > 23 * 60 + 30:
            end_m = 23 * 60 + 30
        # rev 59: only the minutes left in a started first HH deliver energy.
        eff_start = (
            max(int(start_m), int(now_m))
            if (day == "today" and now_m is not None)
            else int(start_m)
        )
        dur_h = (end_m - eff_start) / 60.0
        if p_charge_kw > 0:
            max_h = float(max_kwh) / (p_charge_kw * charge_eff)
            if dur_h > max_h + 1e-6:
                need_min = max_h * 60.0 + (eff_start - int(start_m))
                step = int((need_min + 29.999) // 30) * 30
                end_m = start_m + max(30, step)
                if end_m > 23 * 60 + 30:
                    end_m = 23 * 60 + 30
                dur_h = (end_m - eff_start) / 60.0
        have = min(float(max_kwh), dur_h * p_charge_kw * charge_eff)
        if dur_h <= 1e-9:
            break
    in_win = [
        p
        for p in all_parsed
        if p.get("day") == day
        and int(p["start_m"]) < int(end_m)
        and int(p["end_m"]) > int(start_m)
    ]
    if not in_win:
        return best
    avg_r = sum(float(s["rate"]) for s in in_win) / len(in_win)
    best = dict(best)
    best["start"] = _hhmm_from_minutes(int(start_m))
    best["end"] = _hhmm_from_minutes(int(end_m))
    best["start_m"] = int(start_m)
    best["end_m"] = int(end_m)
    best["kwh"] = round(have, 2)
    best["avg_rate"] = avg_r
    best["min_rate"] = min(float(s["rate"]) for s in in_win)
    best["slots"] = len(in_win)
    best["extended_cheap"] = bool(used)
    return best


def best_tomorrow_charge_window(
    tomorrow_import_slots: list[dict[str, Any]] | None,
    *,
    max_kwh: float,
    p_charge_kw: float | None,
    charge_eff: float = ETA_CHARGE,
    prefer_negative: bool = True,
    fill_to_need: bool = True,
) -> dict[str, Any] | None:
    """Best contiguous tomorrow import cluster for grid charge (D18).

    Prefers negative (≤0) rates; else cheapest refill slots. Times are local HH:MM
    on *tomorrow* (charge.day='tomorrow'). Peak 16:00–20:00 is excluded.
    Default ``fill_to_need`` uses the ≤0 cluster to meet need, not one HH.
    """
    tagged: list[dict[str, Any]] = []
    for s in tomorrow_import_slots or []:
        if not isinstance(s, dict):
            continue
        row = dict(s)
        row["day"] = "tomorrow"
        tagged.append(row)
    return best_charge_window(
        tagged,
        max_kwh=max_kwh,
        p_charge_kw=p_charge_kw,
        charge_eff=charge_eff,
        prefer_negative=prefer_negative,
        exclude_peak=True,
        default_day="tomorrow",
        fill_to_need=fill_to_need,
    )


def build_battery_context(
    *,
    soc_pct: float,
    energy_kwh: float,
    capacity_ah: float | None,
    hard_min_soc_pct: float,
    overnight_use_soc_pct: float,
    post_export_buffer_soc_pct: float,
    extra_hold_kwh: float,
    capacity_default: float = 32.0,
    tomorrow_refill_kwh: float = 0.0,
    arbitrage_mode: bool = False,
) -> dict[str, Any]:
    capacity_kwh = derive_capacity_kwh(energy_kwh, soc_pct, capacity_default)
    try:
        hard_min_soc_pct = float(hard_min_soc_pct)
    except (TypeError, ValueError):
        hard_min_soc_pct = 20.0
    hard_min_soc_pct = max(20.0, hard_min_soc_pct)
    post_export_target_soc_pct = (
        hard_min_soc_pct + overnight_use_soc_pct + post_export_buffer_soc_pct
    )
    base_target_kwh = capacity_kwh * (post_export_target_soc_pct / 100.0)
    floor_target_kwh = capacity_kwh * (
        (hard_min_soc_pct + overnight_use_soc_pct) / 100.0
    )
    # D18: when negative-import arbitrage is active, keep hard floor + buffer only
    # (skip overnight_use from planning floor — overnight may use grid until refill).
    arbitrage_keep_soc_pct = hard_min_soc_pct + post_export_buffer_soc_pct
    arbitrage_keep_kwh = capacity_kwh * (arbitrage_keep_soc_pct / 100.0)
    if arbitrage_mode:
        effective_target_kwh = arbitrage_keep_kwh
    else:
        effective_target_kwh = max(
            floor_target_kwh, base_target_kwh - max(0.0, tomorrow_refill_kwh)
        )
    hard_min_kwh = capacity_kwh * (hard_min_soc_pct / 100.0)
    overnight_use_kwh = capacity_kwh * (overnight_use_soc_pct / 100.0)
    spare = max(0.0, energy_kwh - effective_target_kwh - max(0.0, extra_hold_kwh))
    return {
        "soc_pct": round(float(soc_pct), 2),
        "energy_kwh": round(float(energy_kwh), 3),
        "capacity_kwh": round(capacity_kwh, 3),
        "capacity_ah": capacity_ah,
        "hard_min_soc_pct": hard_min_soc_pct,
        "hard_min_kwh": round(hard_min_kwh, 3),
        "overnight_use_soc_pct": overnight_use_soc_pct,
        "overnight_use_kwh": round(overnight_use_kwh, 3),
        "post_export_buffer_soc_pct": post_export_buffer_soc_pct,
        "post_export_target_soc_pct": round(post_export_target_soc_pct, 2),
        "post_export_target_kwh": round(base_target_kwh, 3),
        "effective_target_kwh": round(effective_target_kwh, 3),
        "arbitrage_mode": bool(arbitrage_mode),
        "arbitrage_keep_soc_pct": round(arbitrage_keep_soc_pct, 2),
        "arbitrage_keep_kwh": round(arbitrage_keep_kwh, 3),
        "extra_hold_kwh": round(extra_hold_kwh, 3),
        "spare_exportable_kwh": round(spare, 3),
        "soc_valid": True,
        "soc_source": "live",
    }


def solcast_mean_dampen_factor(detailed_forecast: Any) -> float | None:
    """Mean dampening_factor from Solcast detailedForecast intervals (1.0 = none)."""
    if not detailed_forecast or not isinstance(detailed_forecast, list):
        return None
    factors: list[float] = []
    for row in detailed_forecast:
        if not isinstance(row, dict):
            continue
        try:
            f = float(row.get("dampening_factor"))
        except (TypeError, ValueError):
            continue
        if f > 0:
            factors.append(f)
    if not factors:
        return None
    return round(sum(factors) / len(factors), 4)


def site_pv_bias(
    *,
    pv_etoday_kwh: float | None,
    forecast_today_kwh: float | None,
    forecast_remaining_kwh: float | None,
    hours_left_today: float,
) -> dict[str, Any]:
    """Optional bias = actual so-far / expected so-far (clipped). Soft only."""
    out: dict[str, Any] = {
        "bias": 1.0,
        "applied": False,
        "actual_so_far_kwh": None,
        "expected_so_far_kwh": None,
    }
    if pv_etoday_kwh is None or forecast_today_kwh is None or forecast_today_kwh <= 0:
        return out
    rem = float(forecast_remaining_kwh or 0.0)
    # Expected produced so far ≈ today forecast - remaining (Solcast remaining is residual)
    expected = max(0.0, float(forecast_today_kwh) - rem)
    out["actual_so_far_kwh"] = round(float(pv_etoday_kwh), 3)
    out["expected_so_far_kwh"] = round(expected, 3)
    # Need enough day progress and expected kWh to avoid wild ratios
    if hours_left_today > 14 or expected < 2.0 or pv_etoday_kwh < 0.5:
        return out
    raw_bias = float(pv_etoday_kwh) / expected
    bias = max(0.75, min(1.15, raw_bias))
    out["bias"] = round(bias, 3)
    out["applied"] = abs(bias - 1.0) >= 0.03
    return out


def build_pv_horizon(
    *,
    day_forecasts: list[dict[str, Any]] | None,
    daily_load_kwh: float | None,
    dampen_scale: float = 1.0,
    cover_factor: float = 0.95,
    remaining_scale: float | None = None,
) -> dict[str, Any]:
    """Multi-day PV vs house load (tomorrow + Solcast day 3..7 when available).

    If cloudy days ahead, horizon_ok=False so we do not treat battery spare as
    freely sellable (SOC would dwindle covering house load).
    planned_kwh = scale × raw (no 75/25). dampened_kwh may blend toward p10.
    """
    load = float(daily_load_kwh or 0.0)
    scale = dampen_scale if dampen_scale > 0 else 1.0
    rem_scale = (
        float(remaining_scale)
        if remaining_scale is not None and float(remaining_scale) > 0
        else scale
    )
    days_out: list[dict[str, Any]] = []
    if day_forecasts:
        for row in day_forecasts:
            if not isinstance(row, dict):
                continue
            raw = row.get("raw_kwh")
            if raw is None:
                continue
            try:
                raw_f = float(raw)
            except (TypeError, ValueError):
                continue
            if raw_f < 0:
                continue
            try:
                off_i = int(row.get("offset_days") or 0)
            except (TypeError, ValueError):
                off_i = 0
            day_scale = rem_scale if off_i == 0 else scale
            planned = round(max(0.0, raw_f * day_scale), 3)
            damp = planned
            p10 = row.get("estimate10_kwh")
            try:
                if p10 is not None and float(p10) > 0 and float(p10) < damp:
                    damp = round(0.75 * damp + 0.25 * float(p10), 3)
            except (TypeError, ValueError):
                pass
            day_load = row.get("load_kwh")
            try:
                day_load_f = float(day_load) if day_load is not None else load
            except (TypeError, ValueError):
                day_load_f = load
            p10_scaled = None
            try:
                if p10 is not None and float(p10) > 0:
                    p10_scaled = round(max(0.0, float(p10) * scale), 3)
            except (TypeError, ValueError):
                p10_scaled = None
            # D28 cover uses scaled p10 when present; else the dampened mean (not fail-open).
            p10_use = p10_scaled if p10_scaled is not None else damp
            covers = damp >= day_load_f * cover_factor if day_load_f > 0 else True
            covers_p10 = p10_use >= day_load_f * cover_factor if day_load_f > 0 else True
            deficit = max(0.0, day_load_f - damp) if day_load_f > 0 else 0.0
            deficit_p10 = max(0.0, day_load_f - p10_use) if day_load_f > 0 else 0.0
            days_out.append(
                {
                    "offset_days": int(row.get("offset_days") or 0),
                    "label": row.get("label"),
                    "raw_kwh": round(raw_f, 3),
                    "planned_kwh": planned,
                    "dampened_kwh": damp,
                    "p10_kwh": round(p10_use, 3),
                    "estimate10_kwh": (
                        round(float(p10), 3) if p10 is not None else None
                    ),
                    "load_kwh": round(day_load_f, 2) if day_load_f else None,
                    "covers_load": covers,
                    "covers_p10": covers_p10,
                    "deficit_kwh": round(deficit, 2),
                    "p10_deficit_kwh": round(deficit_p10, 2),
                }
            )

    n = len(days_out)
    weak = [d for d in days_out if not d.get("covers_load")]
    weak_p10 = [d for d in days_out if not d.get("covers_p10")]
    total_pv = sum(float(d["dampened_kwh"]) for d in days_out)
    total_load = sum(float(d["load_kwh"] or 0) for d in days_out)
    total_deficit = sum(float(d["deficit_kwh"] or 0) for d in days_out)
    total_p10 = sum(float(d.get("p10_kwh") or 0) for d in days_out)
    total_p10_deficit = sum(float(d.get("p10_deficit_kwh") or 0) for d in days_out)
    after_refill = [d for d in days_out if int(d.get("offset_days") or 0) >= 2]
    after_refill_load = sum(float(d.get("load_kwh") or 0) for d in after_refill)
    after_refill_p10 = sum(float(d.get("p10_kwh") or 0) for d in after_refill)
    after_refill_def = sum(float(d.get("p10_deficit_kwh") or 0) for d in after_refill)
    after_refill_weak = sum(1 for d in after_refill if not d.get("covers_p10"))

    def _band(n_days: int, load_sum: float, pv_sum: float, deficit: float, n_weak: int) -> tuple[bool, str]:
        if n_days == 0:
            return False, "no_forward_days"
        if load_sum <= 0:
            return True, "no_load_estimate"
        if deficit <= 0.5 and n_weak <= 1:
            return True, "horizon_covers_load"
        if n_weak >= 2 or deficit > max(3.0, load_sum * 0.25):
            return False, "cloudy_or_deficit_ahead"
        ok = pv_sum >= load_sum * cover_factor
        return ok, ("horizon_marginal" if ok else "cloudy_or_deficit_ahead")

    horizon_ok, reason = _band(n, total_load, total_pv, total_deficit, len(weak))
    p10_ok, p10_reason = _band(n, total_load, total_p10, total_p10_deficit, len(weak_p10))
    if after_refill:
        p10_after_ok, p10_after_reason = _band(
            len(after_refill),
            after_refill_load,
            after_refill_p10,
            after_refill_def,
            after_refill_weak,
        )
    else:
        p10_after_ok, p10_after_reason = p10_ok, p10_reason
    if p10_after_reason == "horizon_marginal":
        p10_after_ok = False

    return {
        "days": days_out,
        "days_available": n,
        "horizon_ok": horizon_ok,
        "horizon_reason": reason,
        "weak_days": len(weak),
        "total_pv_dampened_kwh": round(total_pv, 2),
        "total_load_kwh": round(total_load, 2),
        "total_deficit_kwh": round(total_deficit, 2),
        "p10_horizon_ok": p10_ok,
        "p10_horizon_reason": p10_reason,
        "p10_weak_days": len(weak_p10),
        "p10_deficit_kwh": round(total_p10_deficit, 2),
        "total_p10_kwh": round(total_p10, 2),
        "p10_after_refill_ok": p10_after_ok,
        "p10_after_refill_reason": p10_after_reason,
        "includes_today_remaining": any(
            int(d.get("offset_days") or 0) == 0 for d in days_out
        ),
        "note": (
            "Enable Solcast Forecast Day 3-7 entities for multi-day horizon; "
            "tomorrow-only if those sensors are missing/disabled."
        ),
    }


def build_pv_pack(
    *,
    solcast_today: float | None,
    solcast_tomorrow: float | None,
    solcast_remaining: float | None,
    estimate10_today: float | None = None,
    estimate10_tomorrow: float | None = None,
    estimate10_remaining: float | None = None,
    dampen_factor: float | None = None,
    site_bias: float = 1.0,
    site_bias_meta: dict[str, Any] | None = None,
    pv_etoday_kwh: float | None = None,
    tomorrow_label: str | None = None,
    forward_days: list[dict[str, Any]] | None = None,
    daily_load_kwh: float | None = None,
    remaining_today_load_kwh: float | None = None,
) -> dict[str, Any]:
    """Raw + dampened PV + multi-day horizon (Core Spec §3.3)."""
    df = dampen_factor if (dampen_factor is not None and dampen_factor > 0) else 1.0
    bias = site_bias if site_bias > 0 else 1.0
    # Combined soft dampen: integration factor × site actual/forecast bias
    scale = df * bias

    def _d(raw: float | None) -> float | None:
        if raw is None:
            return None
        return round(max(0.0, float(raw) * scale), 3)

    raw_today = solcast_today
    raw_tom = solcast_tomorrow
    raw_rem = solcast_remaining
    d_today = _d(raw_today)
    d_tom = _d(raw_tom)
    d_rem = _d(raw_rem)

    # Optional: blend toward p10 when spread is wide (conservative stress)
    def _blend_p10(damp: float | None, p10: float | None) -> float | None:
        if damp is None:
            return None
        if p10 is None or p10 <= 0:
            return damp
        # 25% weight to p10 if p10 < damp (more conservative)
        if float(p10) < float(damp):
            return round(0.75 * float(damp) + 0.25 * float(p10), 3)
        return damp

    d_tom_use = _blend_p10(d_tom, estimate10_tomorrow)
    d_rem_use = _blend_p10(d_rem, estimate10_remaining)

    # Build horizon list: today remaining + tomorrow + optional day 3..7
    horizon_rows: list[dict[str, Any]] = []
    if raw_rem is not None and remaining_today_load_kwh is not None:
        horizon_rows.append(
            {
                "offset_days": 0,
                "label": "today remaining",
                "raw_kwh": raw_rem,
                "estimate10_kwh": estimate10_remaining,
                "load_kwh": remaining_today_load_kwh,
            }
        )
    if raw_tom is not None:
        horizon_rows.append(
            {
                "offset_days": 1,
                "label": tomorrow_label or "tomorrow",
                "raw_kwh": raw_tom,
                "estimate10_kwh": estimate10_tomorrow,
                "load_kwh": daily_load_kwh,
            }
        )
    if forward_days:
        for row in forward_days:
            if not isinstance(row, dict):
                continue
            if row.get("raw_kwh") is None:
                continue
            horizon_rows.append(row)

    horizon = build_pv_horizon(
        day_forecasts=horizon_rows,
        daily_load_kwh=daily_load_kwh,
        dampen_scale=scale,
    )

    return {
        "primary_forecast_source": "solcast",
        "solcast_today_kwh": raw_today,
        "solcast_tomorrow_kwh": raw_tom,
        "solcast_remaining_today_kwh": raw_rem,
        "solcast_today_kwh_raw": raw_today,
        "solcast_tomorrow_kwh_raw": raw_tom,
        "solcast_remaining_today_kwh_raw": raw_rem,
        "solcast_today_kwh_dampened": d_today,
        "solcast_tomorrow_kwh_dampened": d_tom_use,
        "solcast_remaining_today_kwh_dampened": d_rem_use,
        "solcast_tomorrow_kwh_planned": d_tom,
        "solcast_remaining_today_kwh_planned": d_rem,
        "estimate10_today_kwh": estimate10_today,
        "estimate10_tomorrow_kwh": estimate10_tomorrow,
        "estimate10_remaining_kwh": estimate10_remaining,
        "dampen_factor": round(df, 4),
        "site_bias": round(bias, 3),
        "site_bias_meta": site_bias_meta or {},
        "pv_etoday_kwh": (
            round(float(pv_etoday_kwh), 3) if pv_etoday_kwh is not None else None
        ),
        "tomorrow_label": tomorrow_label,
        "scale_applied": round(scale, 4),
        "horizon": horizon,
    }


def build_history_signals(
    *,
    pv_etoday_kwh: float | None = None,
    grid_etotal_from_kwh: float | None = None,
    grid_etotal_to_kwh: float | None = None,
    battery_etoday_charge_kwh: float | None = None,
    battery_etoday_discharge_kwh: float | None = None,
    load_comparable_n: int = 0,
    load_method: str | None = None,
    load_confidence: float | None = None,
    pv_pack: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Lightweight history_signals for pack / summary / Grok view (Core Spec §3.5)."""
    sources: list[str] = []
    if pv_etoday_kwh is not None:
        sources.append("solarsynk_pv_etoday")
    if grid_etotal_from_kwh is not None or grid_etotal_to_kwh is not None:
        sources.append("solarsynk_grid_etotal")
    if battery_etoday_charge_kwh is not None or battery_etoday_discharge_kwh is not None:
        sources.append("solarsynk_battery_etoday")
    if load_comparable_n > 0:
        sources.append("load_comparable_history")
    if pv_pack:
        sources.append("solcast_forecast")

    conf = 0.4
    if load_confidence is not None:
        conf = max(conf, float(load_confidence) * 0.9)
    if load_comparable_n >= 8:
        conf = min(0.85, conf + 0.1)
    if pv_etoday_kwh is not None and (pv_pack or {}).get("solcast_today_kwh"):
        conf = min(0.9, conf + 0.05)

    return {
        "sources": sources,
        "confidence": round(conf, 2),
        "load_comparable_n": int(load_comparable_n or 0),
        "load_method": load_method,
        "today": {
            "pv_etoday_kwh": (
                round(float(pv_etoday_kwh), 3) if pv_etoday_kwh is not None else None
            ),
            "battery_etoday_charge_kwh": (
                round(float(battery_etoday_charge_kwh), 3)
                if battery_etoday_charge_kwh is not None
                else None
            ),
            "battery_etoday_discharge_kwh": (
                round(float(battery_etoday_discharge_kwh), 3)
                if battery_etoday_discharge_kwh is not None
                else None
            ),
        },
        "lifetime_meters": {
            "grid_etotal_from_kwh": (
                round(float(grid_etotal_from_kwh), 1)
                if grid_etotal_from_kwh is not None
                else None
            ),
            "grid_etotal_to_kwh": (
                round(float(grid_etotal_to_kwh), 1)
                if grid_etotal_to_kwh is not None
                else None
            ),
        },
        "note": "Deep Energy statistics optional later; etoday/etotal are live signals",
    }


def build_context_v1(
    *,
    battery: dict[str, Any],
    import_now: float | None,
    export_now: float | None,
    export_remaining: list[dict[str, Any]],
    tomorrow_refill: dict[str, Any],
    solcast_today: float | None,
    solcast_tomorrow: float | None,
    solcast_remaining: float | None,
    load_w: float | None,
    import_peak_start: str = "16:00",
    import_peak_end: str = "19:00",
    power: dict[str, Any] | None = None,
    pv: dict[str, Any] | None = None,
    history_signals: dict[str, Any] | None = None,
    tomorrow_import: list[dict[str, Any]] | None = None,
    import_remaining_today: list[dict[str, Any]] | None = None,
    tomorrow_export: list[dict[str, Any]] | None = None,
    export_past: list[dict[str, Any]] | None = None,
    export_today_all: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    now = datetime.now(TZ)
    stats = rate_stats(export_remaining)
    tom_exp = list(tomorrow_export or [])
    past_exp = list(export_past or [])
    today_all = list(export_today_all or [])
    tom_stats = rate_stats(tom_exp)
    past_stats = rate_stats(past_exp)
    today_all_stats = rate_stats(today_all)
    p_export = None
    if power and power.get("p_export_kw") is not None:
        try:
            p_export = float(power["p_export_kw"])
        except (TypeError, ValueError):
            p_export = None
    spare = float(battery.get("spare_exportable_kwh") or 0.0)
    if spare > 0 and p_export is not None and p_export > 0:
        max_export_h = round(spare / p_export, 3)
    else:
        max_export_h = 0.0
    if pv is None:
        pv = {
            "solcast_today_kwh": solcast_today,
            "solcast_tomorrow_kwh": solcast_tomorrow,
            "solcast_remaining_today_kwh": solcast_remaining,
            "solcast_today_kwh_raw": solcast_today,
            "solcast_tomorrow_kwh_raw": solcast_tomorrow,
            "solcast_remaining_today_kwh_raw": solcast_remaining,
            "solcast_today_kwh_dampened": solcast_today,
            "solcast_tomorrow_kwh_dampened": solcast_tomorrow,
            "solcast_remaining_today_kwh_dampened": solcast_remaining,
            "primary_forecast_source": "solcast_only",
            "dampen_factor": 1.0,
            "site_bias": 1.0,
        }
    return {
        "meta": {
            "generated_at": now.isoformat(),
            "timezone": "Europe/London",
            "site": "Surrey UK",
            "plan_horizon": "remaining_today_only",
            "run_type": "post_export_rates",
            "actuation_date": now.date().isoformat(),
        },
        "battery": battery,
        "power": power or {"ok": False, "source": "unset"},
        "rates": {
            "import_now_gbp_per_kwh": import_now,
            "export_now_gbp_per_kwh": export_now,
            "export_remaining_today": export_remaining,
            "export_stats_remaining": stats,
            "export_past_today": past_exp,
            "export_stats_past": past_stats,
            "export_today_all": today_all,
            "export_stats_today_all": today_all_stats,
            # Day-ahead export (D19) when Octopus has published next-day rates
            "export_tomorrow": tom_exp,
            "export_stats_tomorrow": tom_stats,
            "import_peak_band": {
                "start": import_peak_start,
                "end": import_peak_end,
                "assumed_expensive": True,
            },
            "tomorrow_refill": tomorrow_refill,
            # Full tomorrow import slots for D18 charge window (not full-sent to Grok)
            "tomorrow_import": list(tomorrow_import or []),
            # Remaining today Agile import (D29 agile buy-bridge)
            "import_remaining_today": list(import_remaining_today or []),
        },
        "pv": pv,
        "history_signals": history_signals or {"sources": [], "confidence": 0.0},
        "load": {"power_w_now": load_w},
        "derived": {
            "max_export_duration_hours": max_export_h,
            "tomorrow_refill_strength": tomorrow_refill.get("refill_strength", 0.0),
        },
    }


def export_opportunity_gate(
    *,
    assumed_peak_import_gbp: float,
    selfuse_weight: float,
    min_export_spread_gbp: float,
    selfuse_weight_eff: float | None = None,
) -> dict:
    """Deterministic min export rate to beat self-use (V10-style)."""
    w = selfuse_weight_eff if selfuse_weight_eff is not None else selfuse_weight
    opportunity = assumed_peak_import_gbp * w
    min_sell = opportunity + min_export_spread_gbp
    return {
        "assumed_peak_import_gbp": round(assumed_peak_import_gbp, 4),
        "selfuse_weight_used": round(w, 4),
        "opportunity_cost_per_kwh": round(opportunity, 4),
        "min_export_rate_to_sell": round(min_sell, 4),
        "min_export_spread_gbp": round(min_export_spread_gbp, 4),
    }


def compact_rates(slots: list[dict[str, Any]] | None, *, max_slots: int = 48) -> str:
    """Dense local HH rate string for Grok (T2). Full slots stay on ctx for G9.

    Format: HHMM-HHMM:p/kWh space-separated, e.g. 1630-1700:15.1 1700-1730:14.8
    """
    if not slots:
        return ""
    parts: list[str] = []
    for s in slots[:max_slots]:
        try:
            rate = float(s.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        start = _parse_dt(str(s.get("start", "")))
        end = _parse_dt(str(s.get("end", "")))
        if start is None or end is None:
            continue
        if start.tzinfo is not None:
            start = start.astimezone(TZ)
        if end.tzinfo is not None:
            end = end.astimezone(TZ)
        parts.append(
            f"{start.hour:02d}{start.minute:02d}-{end.hour:02d}{end.minute:02d}:"
            f"{rate * 100:.1f}"
        )
    return " ".join(parts)


def build_grok_view(ctx: dict[str, Any]) -> dict[str, Any]:
    """Slim fact card for Grok API (Core Spec T1). Not full HA context."""
    b = ctx.get("battery") or {}
    pwr = ctx.get("power") or {}
    pv = ctx.get("pv") or {}
    rates = ctx.get("rates") or {}
    tr = rates.get("tomorrow_refill") or {}
    sur = ctx.get("surplus") or {}
    lf = sur.get("load_forecast") or {}
    pb = sur.get("pv_balance") or {}
    gate = (ctx.get("derived") or {}).get("export_gate") or {}
    cons = ctx.get("constraints") or {}
    hs = ctx.get("history_signals") or {}
    meta = ctx.get("meta") or {}

    export_slots = rates.get("export_remaining_today") or []
    # Import HH for charge decisions: only a compact refill hint (hours/strength)
    # Full import strips can be large; refill summary is enough for winter charge cue.
    view: dict[str, Any] = {
        "plan_date": meta.get("actuation_date") or datetime.now(TZ).date().isoformat(),
        "site": "Surrey UK",
        "phase": cons.get("control_phase") or "plan_only",
        "kill": bool(cons.get("inverter_control_enabled")),
        "note": "Phase 1 plan only — do not invent inverter writes",
        "battery": {
            "soc_pct": b.get("soc_pct"),
            "energy_kwh": b.get("energy_kwh"),
            "capacity_kwh": b.get("capacity_kwh"),
            "spare_kwh": b.get("spare_exportable_kwh"),
            "keep_at_least_pct": (
                b.get("arbitrage_keep_soc_pct")
                if b.get("arbitrage_mode")
                else b.get("post_export_target_soc_pct")
            ),
            "nominal_keep_pct": b.get("post_export_target_soc_pct"),
            "hard_floor_pct": b.get("hard_min_soc_pct"),
            "arbitrage_mode": bool(b.get("arbitrage_mode")),
        },
        "power_kw": {
            "charge": pwr.get("p_charge_kw") or cons.get("max_charge_power_kw"),
            "export": pwr.get("p_export_kw") or cons.get("max_export_power_kw"),
        },
        "pv": {
            "remaining_raw": pv.get("solcast_remaining_today_kwh_raw")
            or pv.get("solcast_remaining_today_kwh"),
            "remaining_dampened": pv.get("solcast_remaining_today_kwh_dampened"),
            "tomorrow_raw": pv.get("solcast_tomorrow_kwh_raw")
            or pv.get("solcast_tomorrow_kwh"),
            "tomorrow_dampened": pv.get("solcast_tomorrow_kwh_dampened"),
            "tomorrow_label": pv.get("tomorrow_label"),
            "etoday_kwh": pv.get("pv_etoday_kwh"),
            "dampen_factor": pv.get("dampen_factor"),
            "site_bias": pv.get("site_bias"),
            "horizon_ok": (pv.get("horizon") or {}).get("horizon_ok")
            if isinstance(pv.get("horizon"), dict)
            else pb.get("horizon_ok"),
            "horizon_reason": (pv.get("horizon") or {}).get("horizon_reason")
            if isinstance(pv.get("horizon"), dict)
            else pb.get("horizon_reason"),
            "horizon_days": (pv.get("horizon") or {}).get("days_available")
            if isinstance(pv.get("horizon"), dict)
            else pb.get("horizon_days_available"),
            "horizon_deficit_kwh": (pv.get("horizon") or {}).get("total_deficit_kwh")
            if isinstance(pv.get("horizon"), dict)
            else pb.get("horizon_deficit_kwh"),
            "horizon_weak_days": (pv.get("horizon") or {}).get("weak_days")
            if isinstance(pv.get("horizon"), dict)
            else pb.get("horizon_weak_days"),
            "p10_horizon_ok": (pv.get("horizon") or {}).get("p10_horizon_ok")
            if isinstance(pv.get("horizon"), dict)
            else pb.get("p10_horizon_ok"),
            "p10_deficit_kwh": (pv.get("horizon") or {}).get("p10_deficit_kwh")
            if isinstance(pv.get("horizon"), dict)
            else pb.get("p10_deficit_kwh"),
            "includes_today_remaining": (pv.get("horizon") or {}).get(
                "includes_today_remaining"
            )
            if isinstance(pv.get("horizon"), dict)
            else None,
        },
        "load": {
            "today_used_kwh": lf.get("today_used_kwh"),
            "remaining_today_kwh": lf.get("remaining_today_kwh"),
            "full_day_kwh": lf.get("full_day_today_kwh") or lf.get("assumed_daily_load_kwh"),
            "tomorrow_kwh": lf.get("tomorrow_kwh"),
            "tomorrow_label": lf.get("tomorrow_label"),
            "method": lf.get("load_method"),
            "comparable_n": lf.get("comparable_days_n"),
            "confidence": lf.get("confidence"),
            "overnight_kwh_est": lf.get("overnight_kwh_est"),
            "inday_scale": lf.get("inday_scale"),
            "holiday": bool(lf.get("holiday_applied")),
            "holiday_daily_kwh": lf.get("holiday_daily_kwh"),
            "holiday_from": lf.get("holiday_from"),
            "holiday_to": lf.get("holiday_to"),
        },
        "surplus_facts": {
            "sellable_kwh": pb.get("sellable_surplus_kwh"),
            "true_surplus_kwh": pb.get("true_surplus_kwh"),
            "sunny_tomorrow": pb.get("sunny_tomorrow"),
            "horizon_ok": pb.get("horizon_ok"),
            "surplus_mode": pb.get("surplus_mode"),
            "spill_tomorrow_kwh": pb.get("spill_tomorrow_kwh"),
            "headroom_morning_kwh": pb.get("headroom_morning_kwh"),
            "spill_risk": pb.get("spill_risk") or sur.get("spill_risk"),
            "prefer_export_surplus": sur.get("prefer_export_surplus"),
            "prefer_negative_arbitrage": sur.get("prefer_negative_arbitrage"),
            "prefer_hold_for_horizon_deficit": sur.get(
                "prefer_hold_for_horizon_deficit"
            ),
            "horizon_reserve_active": sur.get("horizon_reserve_active")
            or pb.get("horizon_reserve_active"),
            "weather_bridge_active": sur.get("weather_bridge_active")
            or pb.get("weather_bridge_active"),
            "p10_horizon_ok": pb.get("p10_horizon_ok"),
            "p10_deficit_kwh": pb.get("p10_deficit_kwh"),
            "p10_after_refill_ok": pb.get("p10_after_refill_ok"),
            "prefer_charge_horizon_hole": sur.get("prefer_charge_horizon_hole"),
            "horizon_hole_charge_kwh": (sur.get("horizon_hole_charge") or {}).get(
                "charge_kwh"
            ),
            "horizon_reason": pb.get("horizon_reason"),
            "horizon_deficit_kwh": pb.get("horizon_deficit_kwh"),
            "prefer_hold_for_better_export": sur.get("prefer_hold_for_better_export"),
            "prefer_split_sell": sur.get("prefer_split_sell"),
            "sell_tonight_kwh": sur.get("sell_tonight_kwh")
            or (sur.get("split_sell") or {}).get("sell_tonight_kwh"),
            "peak_pipe_kwh": (sur.get("split_sell") or {}).get("peak_pipe_kwh"),
            "good_floor_gbp": (sur.get("split_sell") or {}).get("good_floor_gbp"),
            "must_sell_kwh": (sur.get("split_sell") or {}).get("must_sell_kwh"),
            "forward_export_mode": sur.get("forward_export_mode"),
            "arbitrage_mode": sur.get("arbitrage_mode") or b.get("arbitrage_mode"),
            "sellable_arbitrage_kwh": sur.get("sellable_arbitrage_kwh")
            or pb.get("sellable_arbitrage_kwh"),
            "min_sell_surplus": (sur.get("tranches") or {}).get("min_export_rate_surplus")
            or gate.get("min_export_rate_surplus"),
            "export_max": sur.get("export_max_gbp")
            or (rates.get("export_stats_remaining") or {}).get("max"),
            "export_max_tomorrow": sur.get("export_max_tomorrow_gbp")
            or (rates.get("export_stats_tomorrow") or {}).get("max"),
            "export_avg_past": sur.get("export_avg_past_gbp"),
            "hint": sur.get("recommended_mode_hint"),
            "buy_to_sell_eligible": (sur.get("buy_to_sell") or {}).get("eligible"),
            "buy_to_sell_gap_gbp": (sur.get("buy_to_sell") or {}).get("gap_gbp"),
            "buy_to_sell_min_gap_gbp": (sur.get("buy_to_sell") or {}).get("min_gap_gbp"),
            "buy_to_sell_best_export_gbp": (sur.get("buy_to_sell") or {}).get(
                "best_export_gbp"
            ),
            "buy_to_sell_cheapest_import_gbp": (sur.get("buy_to_sell") or {}).get(
                "cheapest_import_gbp"
            ),
        },
        "rates": {
            "import_now": rates.get("import_now_gbp_per_kwh"),
            "export_now": rates.get("export_now_gbp_per_kwh"),
            "export_max_remaining": (rates.get("export_stats_remaining") or {}).get("max"),
            "export_hh_pence": compact_rates(export_slots),
            "export_max_tomorrow": (rates.get("export_stats_tomorrow") or {}).get("max"),
            "export_avg_tomorrow": (rates.get("export_stats_tomorrow") or {}).get("avg"),
            "export_avg_past": sur.get("export_avg_past_gbp")
            or (rates.get("export_stats_past") or {}).get("avg"),
            "export_tomorrow_hh_pence": compact_rates(
                rates.get("export_tomorrow") or [], max_slots=48
            ),
            "min_sell_hint": gate.get("min_export_rate_to_sell"),
            "min_sell_surplus_hint": gate.get("min_export_rate_surplus"),
            "tomorrow_refill_hours": tr.get("refill_hours"),
            "tomorrow_refill_strength": tr.get("refill_strength"),
            "tomorrow_refill_kwh": tr.get("refill_kwh_capped"),
            "includes_negative": tr.get("includes_negative"),
            "negative_hours": tr.get("negative_hours"),
            "avg_negative_rate": tr.get("avg_negative_rate"),
        },
        "soft_prefs": {
            "prefer_self_use": True,
            "default_charge_spread_gbp": 0.15,
            "may_override_spread_for_deficit": True,
            "buy_to_sell_only_when_gap_ge_min": True,
            "buy_to_sell_min_gap_gbp": (sur.get("buy_to_sell") or {}).get("min_gap_gbp")
            or 0.15,
            # Tranche A: house reserve uses self-use gate. Tranche B: true surplus uses spill price.
            "prefer_sell_true_surplus_at_best_export": True,
            "do_not_apply_selfuse_gate_to_true_surplus": True,
            "do_not_sell_if_horizon_cloudy": True,
            "horizon_reserve_then_continue": True,
            "prefer_charge_horizon_hole_on_negative": True,
            "avoid_hold_into_spill_dump": True,
            "prefer_negative_import_arbitrage": True,
            # D19: tomorrow 16-19 max > today 16-19 avg → hold/maximise for tomorrow
            "prefer_hold_when_tomorrow_export_better": True,
            # D25: sell only overflow tonight; hold the rest
            "prefer_split_sell_when_overflow": True,
        },
        "history_signals": {
            "sources": hs.get("sources"),
            "confidence": hs.get("confidence"),
            "today": (hs.get("today") or {}),
        },
    }
    return view
