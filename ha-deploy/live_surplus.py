"""Load/usage forecast + dual-tranche surplus economics (Core Spec load §3.4).

Rev 33: classical half-hour weighted profile + in-day adjust (Predbat-inspired).
Not Predbat product; not neural Load ML; not LLM-primary load numbers.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

try:
    from ai_solar.efficiency import ETA_CHARGE, ETA_DISCHARGE, ETA_ROUND_TRIP
except ImportError:  # pragma: no cover - test load
    try:
        from efficiency import ETA_CHARGE, ETA_DISCHARGE, ETA_ROUND_TRIP
    except ImportError:
        from live_efficiency import ETA_CHARGE, ETA_DISCHARGE, ETA_ROUND_TRIP

# Half-hour slots per day
_SLOTS = 48
_SLOT_H = 0.5

# D26: same 0.5 kWh as horizon_covers_load — sub-0.5 noise does not raise reserve
HORIZON_DEFICIT_MATERIAL_KWH = 0.5
# D19: tomorrow pipe must beat tonight eligible slots by this £/kWh
D19_RATE_MARGIN_GBP = 0.015
# D29: Agile tomorrow is "known" once this many HH exist
AGILE_TOMORROW_MIN_SLOTS = 12
# D29: no grid-charge band — matches actuator c5:10
CHARGE_PEAK_START = "16:00"
CHARGE_PEAK_END = "20:00"
COVER_BUFFER_KWH = 0.5
CHEAPER_LATER_MARGIN_GBP = 0.015
# D29 rev 65: a material p10 hole may fill the pack on import strictly below 5p.
# 5.0p does not qualify. ≤0 stays on the paid-to-import path.
SHORTFALL_FILL_BELOW_GBP = 0.05
# D30: planner drain floor. Hardware BMS still force-charges ~15% → 30%;
# we never plan a trough below 20% so that trip cannot fire.
BMS_TRIP_SOC_PCT = 20.0
# Live discharge sample: SOC drop over this many seconds is recorded as
# pack diagnostics. D30 live_hold uses continuing house W, not a short
# SOC-drop burst projected across the wait to the next ≤0 window.
LIVE_DRAIN_MIN_S = 600.0
# D27 holiday: empty-house = passive fraction of typical + one light appliance visit
HOLIDAY_PASSIVE_FRAC = 0.40
HOLIDAY_OCCASIONAL_KWH = 1.5
HOLIDAY_MIN_FRAC = 0.30
HOLIDAY_MAX_FRAC = 0.62
HOLIDAY_LEARN_MIN_HOURS = 8.0


def clamp_hard_min_soc_pct(raw: Any, default: float = BMS_TRIP_SOC_PCT) -> float:
    """Hardware floor. A helper below 20% is ignored — D30 drain floor is 20%."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = float(default)
    if v != v:  # NaN
        v = float(default)
    return max(float(BMS_TRIP_SOC_PCT), v)


def minutes_from_hhmm(val: Any) -> int | None:
    t = str(val or "").strip()
    if not t:
        return None
    parts = t.replace(".", ":").split(":")
    try:
        return int(parts[0]) * 60 + int(parts[1] if len(parts) > 1 else 0)
    except (ValueError, IndexError):
        return None


def keep_started_export_slot(
    s_m: int, e_m: int, now_m: int
) -> tuple[int, int] | None:
    """Keep a half-hour that has started but not ended.

    Extra plans used to clamp start to the next full HH, which dropped
    18:30-19:00 at 18:40 and rescheduled a worse later window.
    """
    if e_m <= s_m:
        e_m = s_m + 30
    if e_m <= now_m:
        return None
    return int(s_m), int(e_m)


def extra_soc_skip_reason(*, in_export_window: bool) -> str | None:
    """SOC drop during an armed sell is expected — do not replan."""
    return extra_live_window_skip_reason(
        in_export_window=in_export_window, in_charge_window=False
    )


def extra_live_window_skip_reason(
    *,
    in_export_window: bool,
    in_charge_window: bool = False,
    charge_pending_today: bool = False,
) -> str | None:
    """Skip extras only during a live sell or live charge.

    ``charge_pending_today`` is kept for call-site compatibility and ignored:
    a reserved-future charge must not block a cover restamp.
    """
    if in_export_window:
        return "in_export_window"
    if in_charge_window:
        return "in_charge_window"
    _ = charge_pending_today
    return None


def in_clock_window(now_m: int, start_m: int, end_m: int) -> bool:
    if start_m <= end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


def _armed_clock_window_now(
    *,
    enabled: bool,
    valid_date: str | None,
    start: str | None,
    end: str | None,
    now: datetime,
) -> bool:
    if not enabled:
        return False
    if str(valid_date or "")[:10] != now.date().isoformat():
        return False
    s_m = minutes_from_hhmm(start)
    e_m = minutes_from_hhmm(end)
    if s_m is None or e_m is None:
        return False
    now_m = now.hour * 60 + now.minute
    return in_clock_window(now_m, s_m, e_m)


def armed_export_window_now(
    *,
    enabled: bool,
    valid_date: str | None,
    start: str | None,
    end: str | None,
    now: datetime,
) -> bool:
    return _armed_clock_window_now(
        enabled=enabled, valid_date=valid_date, start=start, end=end, now=now
    )


def armed_charge_window_now(
    *,
    enabled: bool,
    valid_date: str | None,
    start: str | None,
    end: str | None,
    now: datetime,
) -> bool:
    return _armed_clock_window_now(
        enabled=enabled, valid_date=valid_date, start=start, end=end, now=now
    )


def armed_charge_reserved_today(
    *,
    enabled: bool,
    valid_date: str | None,
    start: str | None,
    end: str | None,
    now: datetime,
) -> bool:
    """Helper on for today and the window has not ended — includes 00:05–start wait."""
    if not enabled:
        return False
    if str(valid_date or "")[:10] != now.date().isoformat():
        return False
    e_m = minutes_from_hhmm(end)
    if e_m is None:
        return False
    now_m = now.hour * 60 + now.minute
    return e_m > now_m


def should_pin_live_window(
    *,
    armed_now: bool,
    want_arm: bool,
    new_start: str | None,
    new_end: str | None,
    now_m: int,
) -> bool:
    """True when overlay must keep the live helpers.

    Pin whenever the window is live — do not shrink or rewrite start/end even
    if the new candidate still covers now. Leftover kWh is the export-tail extra.
    """
    _ = (want_arm, new_start, new_end, now_m)
    return bool(armed_now)


def _f(val: Any, default: float | None = None) -> float | None:
    try:
        if val in (None, "", "unknown", "unavailable"):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return float(s[mid - 1] + s[mid]) / 2.0


def _parse_day(s: str) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _doy(d: date) -> int:
    return int(d.timetuple().tm_yday)


def _in_season_window(sample: date, ref: date, half_window: int = 45) -> bool:
    """True if sample day-of-year is within half_window of ref (circular)."""
    sd, rd = _doy(sample), _doy(ref)
    diff = abs(sd - rd)
    circ = min(diff, 365 - diff)
    return circ <= half_window


def _parse_ts(raw: Any) -> datetime | None:
    """Parse HA last_changed / ISO timestamp to aware UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _day_type_weight(sample_wd: int, ref_wd: int) -> float:
    """Predbat-like weekday weight: same day 1.0, same type 0.7, cross 0.5."""
    if sample_wd == ref_wd:
        return 1.0
    s_we = sample_wd >= 5
    r_we = ref_wd >= 5
    if s_we == r_we:
        return 0.7
    return 0.5


def _recency_weight(age_days: float, half_life: float = 10.0) -> float:
    """Exponential-ish recency: ~0.9 yesterday … floor 0.1 after ~month."""
    if age_days < 0:
        age_days = 0.0
    # Match Predbat-ish: 0.9 for yesterday, −0.03/day floor 0.1
    w = 0.93 - 0.03 * age_days
    return max(0.1, min(1.0, w))


def _slot_index(dt: datetime) -> int:
    """0..47 half-hour index in local wall time of dt (caller should localise)."""
    return min(47, max(0, dt.hour * 2 + (1 if dt.minute >= 30 else 0)))


def _peaks_summary(
    by_day: dict[str, float],
    *,
    source: str = "raw",
) -> dict[str, Any]:
    samples = sorted(by_day.items())
    vals = [v for _, v in samples]
    mean = sum(vals) / len(vals) if vals else None
    return {
        "days": {d: round(v, 2) for d, v in samples},
        "samples": [round(v, 2) for v in vals],
        "mean": round(mean, 2) if mean is not None else None,
        "n": len(vals),
        "min": round(min(vals), 2) if vals else None,
        "max": round(max(vals), 2) if vals else None,
        "source": source,
    }


def daily_peaks_from_history(
    history_rows: list[dict[str, Any]] | None,
    *,
    today_local: str | None = None,
    min_day_kwh: float = 1.0,
) -> dict[str, Any]:
    """Collapse HA recorder rows for a daily-reset load sensor into per-day peaks.

    For sensors like Sunsynk load_daily_used (resets ~midnight), the max state
    observed on a calendar day is a good proxy for that day's total kWh.
    Excludes *today* (partial) by default.
    """
    by_day: dict[str, float] = {}
    if not history_rows:
        return _peaks_summary({}, source="raw")

    for row in history_rows:
        try:
            st = row.get("state")
            if st in (None, "", "unknown", "unavailable"):
                continue
            val = float(st)
        except (TypeError, ValueError):
            continue
        lc = row.get("last_changed") or row.get("last_updated") or ""
        day = str(lc)[:10]
        if len(day) != 10:
            continue
        if today_local and day == today_local:
            continue
        if val < min_day_kwh:
            continue
        prev = by_day.get(day)
        if prev is None or val > prev:
            by_day[day] = val

    return _peaks_summary(by_day, source="raw")


def daily_peaks_from_statistics(
    stats_rows: list[dict[str, Any]] | None,
    *,
    today_local: str | None = None,
    min_day_kwh: float = 1.0,
    prefer: str = "change",
) -> dict[str, Any]:
    """Collapse HA long-term statistics (period=day) into per-day load kWh.

    Prefer ``change`` for total_increasing lifetime meters (e.g. load_total_used).
    Fall back to ``state`` (end-of-period) for daily-reset sensors.
    ``start`` may be ISO string or unix ms/seconds.
    """
    by_day: dict[str, float] = {}
    if not stats_rows:
        return _peaks_summary({}, source="statistics")

    for row in stats_rows:
        if not isinstance(row, dict):
            continue
        day = _stat_row_day(row)
        if not day:
            continue
        if today_local and day == today_local:
            continue
        val = None
        if prefer == "change":
            val = _f(row.get("change"))
            if val is None or val < min_day_kwh:
                val = _f(row.get("state"))
        else:
            val = _f(row.get("state"))
            if val is None or val < min_day_kwh:
                val = _f(row.get("change"))
        if val is None or val < min_day_kwh:
            continue
        # Guard absurd spikes (integration glitches)
        if val > 200.0:
            continue
        prev = by_day.get(day)
        if prev is None or val > prev:
            by_day[day] = float(val)

    return _peaks_summary(by_day, source="statistics")


def _stat_row_day(row: dict[str, Any], *, local_tz=None) -> str | None:
    """Extract calendar day (local if tz given) from a statistics row start field.

    HA LTS day buckets often start at local midnight expressed in UTC
    (e.g. 2026-05-07T23:00:00+00:00 == 2026-05-08 00:00 Europe/London).
    Prefer local_tz so house load days match wall calendar.
    """
    start = row.get("start")
    if start is None:
        start = row.get("start_ts")
    if start is None:
        return None
    try:
        from zoneinfo import ZoneInfo

        tz = local_tz or ZoneInfo("Europe/London")
    except Exception:
        tz = timezone.utc

    dt: datetime | None = None
    if isinstance(start, (int, float)):
        ts = float(start)
        if ts > 1e12:
            ts = ts / 1000.0
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        s = str(start).replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            if len(s) >= 10 and s[4] == "-" and s[7] == "-":
                return s[:10]
            return None
    try:
        return dt.astimezone(tz).date().isoformat()
    except Exception:
        return dt.date().isoformat()


def merge_daily_peaks(
    *peak_dicts: dict[str, Any] | None,
    today_local: str | None = None,
    min_day_kwh: float = 1.0,
    prefer_later: bool = True,
) -> dict[str, Any]:
    """Merge multiple peaks maps. Later sources overlay earlier when prefer_later.

    Typical call: merge_daily_peaks(lts_peaks, raw_peaks) so raw wins on overlap.
    """
    by_day: dict[str, float] = {}
    sources: list[str] = []
    for peaks in peak_dicts:
        if not peaks:
            continue
        src = str(peaks.get("source") or "unknown")
        days = peaks.get("days") or {}
        if days:
            sources.append(src)
        for d, v in days.items():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if today_local and d == today_local:
                continue
            if fv < min_day_kwh:
                continue
            if prefer_later or d not in by_day:
                by_day[d] = fv
            else:
                # keep max if not overlaying
                if fv > by_day[d]:
                    by_day[d] = fv

    if not sources:
        source = "none"
    elif len(set(sources)) == 1:
        source = sources[0]
    else:
        # preserve order uniqueness
        seen: list[str] = []
        for s in sources:
            if s not in seen:
                seen.append(s)
        source = "+".join(seen)

    out = _peaks_summary(by_day, source=source)
    out["source_parts"] = sources
    return out


def _robust_centre(vals: list[float], *, drop_lowest: bool = True) -> float | None:
    """Median after optional drop of lowest day (Predbat modal-style)."""
    if not vals:
        return None
    use = list(vals)
    if drop_lowest and len(use) >= 4:
        use = sorted(use)[1:]  # drop single lowest
    return _median(use)


def comparable_daily_load(
    days: dict[str, float] | None,
    *,
    ref_date: date | None = None,
    season_half_window: int = 45,
    min_weekday_n: int = 3,
    min_daytype_n: int = 4,
) -> dict[str, Any]:
    """Season- and day-type adjusted daily house load (fallback path).

    Not a plain mean of the last N calendar days. Rev 33: drop-lowest + light
    recency tilt via weighted mean when n>=3 (median still used if sparse).
    """
    ref = ref_date or date.today()
    empty = {
        "centre_kwh": None,
        "n": 0,
        "method": None,
        "season_filtered": False,
        "sample_days": [],
    }
    if not days:
        return empty

    parsed: list[tuple[date, float]] = []
    for k, v in days.items():
        dd = _parse_day(k)
        if dd is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if fv > 0:
            parsed.append((dd, fv))
    if not parsed:
        return empty

    seasonal = [p for p in parsed if _in_season_window(p[0], ref, season_half_window)]
    use_season = len(seasonal) >= min_daytype_n
    pool = seasonal if use_season else parsed

    weekday = ref.weekday()  # Mon=0
    is_weekend = weekday >= 5

    def _centre_from(pairs: list[tuple[date, float]]) -> float | None:
        if not pairs:
            return None
        # Recency-weighted mean blended with robust median
        wsum = 0.0
        vsum = 0.0
        for d, v in pairs:
            age = max(0, (ref - d).days)
            w = _recency_weight(float(age)) * _day_type_weight(d.weekday(), weekday)
            wsum += w
            vsum += w * v
        wmean = (vsum / wsum) if wsum > 0 else None
        med = _robust_centre([v for _, v in pairs])
        if wmean is None:
            return med
        if med is None:
            return wmean
        # 60% weighted recent mean, 40% robust median
        return 0.6 * wmean + 0.4 * med

    same_wd = [(d, v) for d, v in pool if d.weekday() == weekday]
    if len(same_wd) >= min_weekday_n or (
        len(same_wd) >= 2 and len(same_wd) >= len(pool) // 3
    ):
        centre = _centre_from(same_wd)
        return {
            "centre_kwh": round(centre, 2) if centre is not None else None,
            "n": len(same_wd),
            "method": "comparable_day_seasonal",
            "season_filtered": use_season,
            "sample_days": [d.isoformat() for d, _ in sorted(same_wd)[-14:]],
        }

    daytype = [
        (d, v)
        for d, v in pool
        if (d.weekday() >= 5) == is_weekend
    ]
    if len(daytype) >= min_daytype_n or len(daytype) >= 2:
        centre = _centre_from(daytype)
        return {
            "centre_kwh": round(centre, 2) if centre is not None else None,
            "n": len(daytype),
            "method": "day_type_seasonal",
            "season_filtered": use_season,
            "sample_days": [d.isoformat() for d, _ in sorted(daytype)[-14:]],
        }

    # Sparse history: still use robust centre of whatever we have (labelled day_type)
    centre = _centre_from(pool)
    return {
        "centre_kwh": round(centre, 2) if centre is not None else None,
        "n": len(pool),
        "method": "day_type_seasonal",
        "season_filtered": use_season,
        "sample_days": [d.isoformat() for d, _ in sorted(pool)[-14:]],
    }


def integrate_power_to_daily_slots(
    history_rows: list[dict[str, Any]] | None,
    *,
    tz: Any = None,
    max_gap_hours: float = 2.0,
    min_day_kwh: float = 1.0,
    exclude_date: date | None = None,
) -> dict[str, list[float]]:
    """Integrate load power (W) history into per-day 48 half-hour kWh vectors.

    Uses stepwise-constant power between HA state changes. Caps gaps so a stuck
    sensor does not invent multi-hour energy.
    """
    if not history_rows:
        return {}

    points: list[tuple[datetime, float]] = []
    for row in history_rows:
        try:
            st = row.get("state")
            if st in (None, "", "unknown", "unavailable"):
                continue
            w = float(st)
        except (TypeError, ValueError):
            continue
        if w < 0:
            continue
        # Sanity: house load rarely multi-megawatt
        if w > 50000:
            continue
        ts = _parse_ts(row.get("last_changed") or row.get("last_updated"))
        if ts is None:
            continue
        if tz is not None:
            try:
                ts = ts.astimezone(tz)
            except Exception:
                pass
        points.append((ts, w))

    if len(points) < 2:
        return {}

    points.sort(key=lambda x: x[0])
    by_day: dict[str, list[float]] = {}

    def _ensure(day_key: str) -> list[float]:
        if day_key not in by_day:
            by_day[day_key] = [0.0] * _SLOTS
        return by_day[day_key]

    for i in range(len(points) - 1):
        t0, w0 = points[i]
        t1 = points[i + 1][0]
        if t1 <= t0:
            continue
        hours = (t1 - t0).total_seconds() / 3600.0
        if hours > max_gap_hours:
            # Cap contribution to max_gap_hours at this power
            hours = max_gap_hours
            t1 = t0 + timedelta(hours=max_gap_hours)
        # Walk in small steps across half-hour boundaries
        cur = t0
        remaining_h = hours
        while remaining_h > 1e-9 and cur < t1:
            slot = _slot_index(cur)
            # End of current half-hour
            if cur.minute < 30:
                slot_end = cur.replace(minute=30, second=0, microsecond=0)
            else:
                slot_end = (cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
            if slot_end > t1:
                slot_end = t1
            dt_h = (slot_end - cur).total_seconds() / 3600.0
            if dt_h <= 0:
                break
            kwh = (w0 / 1000.0) * dt_h
            day_key = cur.date().isoformat()
            if exclude_date is None or cur.date() != exclude_date:
                _ensure(day_key)[slot] += kwh
            cur = slot_end
            remaining_h -= dt_h

    # Drop thin days
    return {
        d: slots
        for d, slots in by_day.items()
        if sum(slots) >= min_day_kwh
    }


def _day_is_opportunistic(rates: list | None) -> bool:
    if not rates:
        return False
    for mod_name in ("ai_solar.trajectory", "trajectory", "live_trajectory"):
        try:
            mod = __import__(mod_name, fromlist=["day_is_opportunistic"])
        except ImportError:
            continue
        fn = getattr(mod, "day_is_opportunistic", None)
        if fn is not None:
            return bool(fn(rates))
    return False


def import_rates_by_day_from_history(
    history_rows: list | None,
    *,
    tz: Any = None,
) -> dict[str, list]:
    """Last import £/kWh in each half-hour, keyed by local date.

    Values with absolute value above 1.5 are treated as pence.
    """
    out: dict[str, list] = {}
    if not history_rows:
        return out
    points: list[tuple[datetime, float]] = []
    for row in history_rows:
        if not isinstance(row, dict):
            continue
        raw = row.get("state")
        if raw in (None, "", "unknown", "unavailable"):
            continue
        try:
            rate = float(raw)
        except (TypeError, ValueError):
            continue
        if abs(rate) > 1.5:
            rate = rate / 100.0
        ts = _parse_ts(row.get("last_changed") or row.get("last_updated"))
        if ts is None:
            continue
        if tz is not None:
            try:
                ts = ts.astimezone(tz)
            except Exception:
                pass
        points.append((ts, rate))
    points.sort(key=lambda x: x[0])
    for ts, rate in points:
        key = ts.date().isoformat()
        slots = out.get(key)
        if slots is None:
            slots = [None] * _SLOTS
            out[key] = slots
        slots[_slot_index(ts)] = rate
    return out


def slot_series_from_history(
    history_rows: list | None,
    *,
    tz: Any = None,
    kind: str = "number",
) -> dict[str, list]:
    """Last value in each local half-hour, forward-filled within the day."""
    points: list[tuple[datetime, Any]] = []
    for row in history_rows or []:
        if not isinstance(row, dict):
            continue
        ts = _parse_ts(row.get("last_changed") or row.get("last_updated"))
        if ts is None:
            continue
        if tz is not None:
            try:
                ts = ts.astimezone(tz)
            except Exception:
                pass
        if kind == "heat":
            attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
            raw = attrs.get("preset_mode") or row.get("state")
            if raw in (None, "", "unknown", "unavailable"):
                continue
            text = str(raw).strip().lower()
            if text in ("heat", "auto"):
                continue
            val: Any = text in ("home", "boost", "on")
        else:
            raw = row.get("state")
            if raw in (None, "", "unknown", "unavailable"):
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                continue
        points.append((ts, val))
    points.sort(key=lambda x: x[0])
    out: dict[str, list] = {}
    for ts, val in points:
        key = ts.date().isoformat()
        slots = out.get(key)
        if slots is None:
            slots = [None] * _SLOTS
            out[key] = slots
        slots[_slot_index(ts)] = val
    for slots in out.values():
        last = None
        for i, val in enumerate(slots):
            if val is None:
                slots[i] = last
            else:
                last = val
    return out


def outdoor_c_from_forecast(rows: list | None, *, tz: Any = None) -> dict[str, dict[str, float]]:
    """Map an hourly weather forecast onto local HH:MM temperatures."""
    out: dict[str, dict[str, float]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        temp = row.get("temperature")
        if temp is None:
            temp = row.get("temp")
        try:
            celsius = float(temp)
        except (TypeError, ValueError):
            continue
        ts = _parse_ts(row.get("datetime") or row.get("start") or row.get("time"))
        if ts is None:
            continue
        if tz is not None:
            try:
                ts = ts.astimezone(tz)
            except Exception:
                pass
        day = out.setdefault(ts.date().isoformat(), {})
        hhmm = f"{ts.hour:02d}:{ts.minute:02d}"
        day[hhmm] = celsius
        if ts.minute == 0:
            day[f"{ts.hour:02d}:30"] = celsius
    return out


def ufh_kwh_per_hh(
    *,
    load_kwh_by_day: dict | None,
    soc_by_day: dict | None,
    outdoor_by_day: dict | None,
    heating_on_by_day: dict | None,
) -> float | None:
    """Median extra kWh per half-hour when the floor heating was on.

    On-samples: 08:00–22:00, outdoor below 15°C, SOC above 40%, heating on.
    Off-samples: same clock and outdoor band, heating off. Needs four of each.
    """
    if not load_kwh_by_day or not heating_on_by_day:
        return None
    on: list[float] = []
    off: list[float] = []
    for day, loads in load_kwh_by_day.items():
        if not isinstance(loads, (list, tuple)) or len(loads) < 48:
            continue
        heat = (heating_on_by_day or {}).get(day)
        socs = (soc_by_day or {}).get(day)
        temps = (outdoor_by_day or {}).get(day)
        if not isinstance(heat, (list, tuple)):
            continue
        for i in range(16, 44):  # 08:00–22:00
            try:
                kwh = float(loads[i])
            except (TypeError, ValueError):
                continue
            flag = heat[i] if i < len(heat) else None
            if flag is None:
                continue
            temp = None
            if isinstance(temps, (list, tuple)) and i < len(temps):
                try:
                    temp = float(temps[i]) if temps[i] is not None else None
                except (TypeError, ValueError):
                    temp = None
            if temp is None or temp >= 15.0:
                continue
            if bool(flag):
                soc = None
                if isinstance(socs, (list, tuple)) and i < len(socs) and socs[i] is not None:
                    try:
                        soc = float(socs[i])
                    except (TypeError, ValueError):
                        soc = None
                if soc is None or soc <= 40.0:
                    continue
                on.append(kwh)
            else:
                off.append(kwh)
    if len(on) < 4 or len(off) < 4:
        return None
    on.sort()
    off.sort()
    delta = on[len(on) // 2] - off[len(off) // 2]
    if delta <= 0.02:
        return None
    return round(float(delta), 3)


# ---------------------------------------------------------------------------
# Guest / outside-temperature load adjustment (forecast inputs only).
# Fitted on Sep-Oct 2026 daily house load (37 clean days, 7 guest days):
#   load = 12.7 + 0.72*HDD(15.5C) + 18.3*guest   (R2 0.87, rmse 3.3 kWh)
# The HDD slope is weakly identified (0.3-0.7 kWh/C), so 0.5 is used and the
# temperature term is clamped. The guest hourly shape is the mean guest-day
# minus non-guest-day profile. With no context every function is a no-op.
# ---------------------------------------------------------------------------
GUEST_DELTA_PRIOR_KWH = 18.5
GUEST_DELTA_CLAMP = (8.0, 30.0)
GUEST_SHRINK_K = 4.0
GUEST_LEARN_LAST_N = 4  # most recent guest days used to learn the delta
GUEST_PREHEAT_FRACTION = 0.5  # day before check-in (annexe pre-heat)
GUEST_CHECKOUT_FRACTION = 0.5  # check-out day
HDD_BASE_C = 15.5
HDD_KWH_PER_C = 0.5
TEMP_ADJ_CLAMP_KWH = 4.0
SLOT_MIN_AFTER_ADJUST_KWH = 0.08  # per half-hour; removing guest load never goes below this
_GUEST_HOURLY_DELTA = [
    0.57, 0.79, 0.45, 0.60, 0.50, 1.06, 1.16, 0.47, 2.42, 1.42, 1.52, 1.52,
    0.45, 0.92, 1.09, 0.97, 0.48, 0.99, 0.72, 1.15, 0.67, 0.78, 0.68, 0.69,
]
_GUEST_SHAPE_48 = [
    (x / 2.0) / (sum(_GUEST_HOURLY_DELTA) / 2.0 * 1.0) / 2.0
    for x in _GUEST_HOURLY_DELTA
    for _ in (0, 1)
]
_g_sum = sum(_GUEST_SHAPE_48)
_GUEST_SHAPE_48 = [x / _g_sum for x in _GUEST_SHAPE_48]


def parse_guest_stays(text: Any) -> list[tuple[date, date]]:
    """'2026-10-21>2026-10-25;2026-10-26>2026-10-30' -> [(checkin, checkout)].

    Separators ; , or newline. Bad pieces are dropped. checkout > checkin.
    """
    out: list[tuple[date, date]] = []
    if text in (None, "", "unknown", "unavailable"):
        return out
    raw = str(text).replace("\n", ";").replace(",", ";")
    for piece in raw.split(";"):
        piece = piece.strip()
        if ">" not in piece:
            continue
        a, b = piece.split(">", 1)
        da, db = _parse_day(a.strip()[:10]), _parse_day(b.strip()[:10])
        if da is None or db is None or db <= da:
            continue
        out.append((da, db))
    return sorted(out)


def guest_fraction_from_stays(day: date, stays: list[tuple[date, date]]) -> float:
    """1 on a stay day, 0.5 on check-out day and on the pre-heat day, else 0."""
    best = 0.0
    for cin, cout in stays or []:
        if cin <= day < cout:
            return 1.0
        if day == cout:
            best = max(best, GUEST_CHECKOUT_FRACTION)
        elif day == cin - timedelta(days=1):
            best = max(best, GUEST_PREHEAT_FRACTION)
    return best


# Annexe schedule driven by the bookings (annexe_control app, 28 Oct 2026):
# everything on from check-in 11:00 to check-out 11:00 (back-to-back stays are one
# stay), floors set back to 19 between 20:00 and 08:00 (2 Nov 2026). The night setback is assumed
# to cut that period's guest load by half until history shows otherwise.
ANNEXE_ON_HOUR = 11
ANNEXE_NIGHT_START_SLOT = 40  # 20:00
ANNEXE_NIGHT_END_SLOT = 16  # 08:00 (exclusive)
ANNEXE_NIGHT_FACTOR = 0.5
# 13 Nov 2026 (owner): annexe room target 21.5 C in every phase, guests or not, no night
# setback; floors 27/25/24 when heating. From this day:
#   * guest slots weigh 1.0 around the clock (no night factor);
#   * an empty annexe still heats: its slots and days weigh ANNEXE_EMPTY_HEAT_FRACTION
#     of a guest day. 0.65 = underfloor share of annexe electricity in the Hostaway
#     ledger on 13 Nov (est. UFH 178 kWh of 275 kWh combined); boiler and fridge stay
#     off when empty. Empty days at 0.65 fall outside both learning buckets of
#     resolve_guest_delta_kwh (<=0.1 plain, >=0.75 guest), so they are not double-counted.
ANNEXE_ALWAYS_HEAT_FROM = date(2026, 11, 13)
ANNEXE_EMPTY_HEAT_FRACTION = 0.65


def annexe_heats_always(day: date) -> bool:
    return day >= ANNEXE_ALWAYS_HEAT_FROM


def _merge_stays(stays: list[tuple[date, date]]) -> list[tuple[date, date]]:
    out: list[list[date]] = []
    for a, b in sorted(stays or []):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def annexe_slot_mask(day: date, stays: list[tuple[date, date]]) -> list[float]:
    """48 half-hour weights for `day`: 1 while a guest is in, 0.5 on guest nights, 0 empty.

    From ANNEXE_ALWAYS_HEAT_FROM: 1 while a guest is in (day and night) and
    ANNEXE_EMPTY_HEAT_FRACTION when empty.
    """
    merged = _merge_stays(stays)
    always = annexe_heats_always(day)
    out: list[float] = []
    for i in range(_SLOTS):
        t = datetime(day.year, day.month, day.day) + timedelta(minutes=30 * i)
        on = False
        for a, b in merged:
            if datetime(a.year, a.month, a.day, ANNEXE_ON_HOUR) <= t < datetime(b.year, b.month, b.day, ANNEXE_ON_HOUR):
                on = True
                break
        if not on:
            out.append(ANNEXE_EMPTY_HEAT_FRACTION if always else 0.0)
        elif always:
            out.append(1.0)
        elif i >= ANNEXE_NIGHT_START_SLOT or i < ANNEXE_NIGHT_END_SLOT:
            out.append(ANNEXE_NIGHT_FACTOR)
        else:
            out.append(1.0)
    return out


def schedule_guest_vector(
    day: date, stays: list[tuple[date, date]], auto_share: float = 1.0
) -> list[float]:
    """Guest load shape for `day` under the annexe schedule (sum = effective day fraction).

    auto_share (0..1) is the share of the annexe heating that follows the schedule;
    the rest (devices left in manual mode) keeps the old whole-day fraction.
    """
    a = max(0.0, min(1.0, float(auto_share)))
    mask = annexe_slot_mask(day, stays)
    frac = guest_fraction_from_stays(day, stays)
    if annexe_heats_always(day):
        frac = max(frac, ANNEXE_EMPTY_HEAT_FRACTION)
    return [a * mask[i] * _GUEST_SHAPE_48[i] + (1.0 - a) * frac * _GUEST_SHAPE_48[i] for i in range(_SLOTS)]


def on_fraction_by_day(
    rows: list | None, *, tz: Any, now: datetime
) -> dict[str, float]:
    """Share of each local day an on/off helper was on, from recorder rows."""
    pts: list[tuple[datetime, bool]] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        st = str(r.get("state") or "").lower()
        if st not in ("on", "off"):
            continue
        ts = _parse_ts(r.get("last_changed") or r.get("last_updated"))
        if ts is None:
            continue
        try:
            ts = ts.astimezone(tz) if tz is not None else ts
        except Exception:
            pass
        pts.append((ts, st == "on"))
    if not pts:
        return {}
    pts.sort(key=lambda x: x[0])
    first = pts[0][0].date()
    last_day = now.date()
    out: dict[str, float] = {}
    d = first
    while d <= last_day:
        d0 = datetime(d.year, d.month, d.day, tzinfo=pts[0][0].tzinfo)
        d1 = d0 + timedelta(days=1)
        if d == last_day:
            d1 = min(d1, now)
        span = (d1 - d0).total_seconds()
        if span > 0:
            on_s = 0.0
            for i, (t0, on) in enumerate(pts):
                t1 = pts[i + 1][0] if i + 1 < len(pts) else d1
                lo, hi = max(t0, d0), min(t1, d1)
                if on and hi > lo:
                    on_s += (hi - lo).total_seconds()
            out[d.isoformat()] = round(min(1.0, on_s / span), 3)
        d += timedelta(days=1)
    return out


def guest_day_map(
    days: list[date],
    *,
    stays: list[tuple[date, date]] | None,
    hist_on: dict[str, float] | None,
    helper_on_now: bool | None,
    today: date,
) -> dict[str, float]:
    """Guest fraction 0..1 per day. Stays text wins where it speaks."""
    stays = stays or []
    hist_on = hist_on or {}
    lo = min((c for c, _ in stays), default=None)
    hi = max((o for _, o in stays), default=None)
    out: dict[str, float] = {}
    for d in days:
        if stays and lo is not None and hi is not None and (
            lo - timedelta(days=1) <= d <= hi
        ):
            g = guest_fraction_from_stays(d, stays)
        elif d < today:
            g = float(hist_on.get(d.isoformat(), 0.0) or 0.0)
        elif d == today:
            g = 1.0 if helper_on_now else float(hist_on.get(d.isoformat(), 0.0) or 0.0)
        elif d == today + timedelta(days=1) and not stays:
            g = 1.0 if helper_on_now else 0.0  # persist the live helper one day
        else:
            g = 0.0
        if annexe_heats_always(d):
            g = max(g, ANNEXE_EMPTY_HEAT_FRACTION)  # 13 Nov 2026: empty annexe still heats
        out[d.isoformat()] = max(0.0, min(1.0, g))
    return out


def hdd(temp_c: float | None, base: float = HDD_BASE_C) -> float | None:
    if temp_c is None:
        return None
    try:
        return max(0.0, float(base) - float(temp_c))
    except (TypeError, ValueError):
        return None


def resolve_guest_delta_kwh(
    daily_slots: dict[str, list[float]] | None,
    adjust: dict | None,
) -> dict[str, Any]:
    """Guest kWh/day: prior shrunk toward what the history shows (median days).

    Learned = median(last 4 guest days >=0.75) - median(non-guest days <=0.1),
    both less the temperature term. Needs >=3 of each; else the prior. Clamped.
    """
    info = {"delta_kwh": GUEST_DELTA_PRIOR_KWH, "learned_kwh": None, "n_guest": 0, "n_plain": 0}
    if not adjust or not daily_slots:
        return info
    gmap = adjust.get("guest_by_day") or {}
    tmap = adjust.get("temp_by_day") or {}
    gt_k: list[tuple[str, float]] = []
    pt: list[float] = []
    for k, slots in sorted(daily_slots.items()):
        if not slots or len(slots) != _SLOTS:
            continue
        tot = float(sum(slots))
        if tot < 3.0:
            continue
        g = float(gmap.get(k, 0.0) or 0.0)
        h = hdd(tmap.get(k))
        tt = tot - (HDD_KWH_PER_C * h if h is not None else 0.0)
        if g >= 0.75:
            gt_k.append((k, tt))
        elif g <= 0.1:
            pt.append(tt)
    # the annexe warms up over a stay, so the latest guest days are the fair guide
    gt = [t for _, t in gt_k[-GUEST_LEARN_LAST_N:]]
    info["n_guest"], info["n_plain"] = len(gt_k), len(pt)
    if len(gt) >= 3 and len(pt) >= 3:
        gt.sort()
        pt.sort()
        learned = gt[len(gt) // 2] - pt[len(pt) // 2]
        info["learned_kwh"] = round(learned, 2)
        n = float(len(gt))
        delta = (GUEST_SHRINK_K * GUEST_DELTA_PRIOR_KWH + n * learned) / (GUEST_SHRINK_K + n)
        info["delta_kwh"] = round(max(GUEST_DELTA_CLAMP[0], min(GUEST_DELTA_CLAMP[1], delta)), 2)
    return info


def daily_mean_from_statistics(rows: list | None, *, tz: Any = None) -> dict[str, float]:
    """{local day: mean} from recorder statistics rows (period=day, type=mean)."""
    out: dict[str, float] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        day = _stat_row_day(row, local_tz=tz)
        val = _f(row.get("mean"))
        if day and val is not None and -40.0 < val < 50.0:
            out[day] = float(val)
    return out


def forecast_day_mean_c(
    outdoor: dict | None, day: date, *, min_hours: int = 18
) -> float | None:
    """Mean of an hourly forecast day from outdoor_c_from_forecast, or None if thin."""
    hours = (outdoor or {}).get(day.isoformat())
    if not isinstance(hours, dict):
        return None
    hh = {k[:2]: v for k, v in hours.items() if str(k).endswith(":00")}
    if len(hh) < min_hours:
        return None
    try:
        return sum(float(v) for v in hh.values()) / len(hh)
    except (TypeError, ValueError):
        return None


def adjust_slots_for_context(
    slots: list[float],
    *,
    g_train: float,
    t_train: float | None,
    g_target: float,
    t_target: float | None,
    delta_kwh: float,
    target_vec: list[float] | None = None,
) -> list[float]:
    """Move one training day's 48 slots to the target day's guest/temperature state.

    target_vec (optional, 48 values): the target day's own guest shape (annexe
    schedule); then the guest term is delta * (target_vec - g_train * shape) per slot.
    """
    vec_ok = bool(target_vec) and len(target_vec) == _SLOTS
    g_term = (float(g_target) - float(g_train)) * float(delta_kwh)
    if vec_ok:
        g_term = (sum(float(v) for v in target_vec) - float(g_train)) * float(delta_kwh)
    h_t, h_s = hdd(t_target), hdd(t_train)
    t_term = 0.0
    if h_t is not None and h_s is not None:
        t_term = HDD_KWH_PER_C * (h_t - h_s)
        t_term = max(-TEMP_ADJ_CLAMP_KWH, min(TEMP_ADJ_CLAMP_KWH, t_term))
    if abs(g_term) < 1e-9 and abs(t_term) < 1e-9 and not vec_ok:
        return list(slots)
    tot = float(sum(slots)) or 1.0
    out = []
    for i, x in enumerate(slots):
        if vec_ok:
            g_i = (float(target_vec[i]) - float(g_train) * _GUEST_SHAPE_48[i]) * float(delta_kwh)
        else:
            g_i = g_term * _GUEST_SHAPE_48[i]
        v = float(x) + g_i + t_term * (float(x) / tot)
        out.append(max(min(float(x), SLOT_MIN_AFTER_ADJUST_KWH), v))
    return out


def build_hh_load_profile(
    daily_slots: dict[str, list[float]] | None,
    *,
    ref_date: date | None = None,
    season_half_window: int = 45,
    min_days: int = 3,
    min_slot_weight: float = 0.5,
    rates_by_day: dict | None = None,
    adjust: dict | None = None,
) -> dict[str, Any]:
    """Weighted half-hour load profile for ref_date (Predbat-inspired buckets).

    adjust (optional): {guest_by_day, temp_by_day, g_target, t_target,
    guest_delta_kwh}. Each training day is moved to the target day's guest and
    outside-temperature state before weighting. None = unchanged behaviour.

    Returns profile_kwh[48], daily_kwh, n_days, method fields.
    """
    ref = ref_date or date.today()
    empty = {
        "profile_kwh": None,
        "daily_kwh": None,
        "n_days": 0,
        "slot_weight_sum": [],
        "season_filtered": False,
        "sample_days": [],
    }
    if not daily_slots:
        return empty

    parsed: list[tuple[date, list[float]]] = []
    for k, slots in daily_slots.items():
        dd = _parse_day(k)
        if dd is None or not slots or len(slots) != _SLOTS:
            continue
        if sum(slots) <= 0:
            continue
        fs = [float(x) for x in slots]
        if adjust:
            try:
                fs = adjust_slots_for_context(
                    fs,
                    g_train=float((adjust.get("guest_by_day") or {}).get(dd.isoformat(), 0.0) or 0.0),
                    t_train=(adjust.get("temp_by_day") or {}).get(dd.isoformat()),
                    g_target=float(adjust.get("g_target") or 0.0),
                    t_target=adjust.get("t_target"),
                    delta_kwh=float(adjust.get("guest_delta_kwh") or GUEST_DELTA_PRIOR_KWH),
                    target_vec=adjust.get("g_target_vec"),
                )
            except Exception:
                fs = [float(x) for x in slots]
        parsed.append((dd, fs))
    if len(parsed) < 1:
        return empty

    seasonal = [p for p in parsed if _in_season_window(p[0], ref, season_half_window)]
    use_season = len(seasonal) >= min_days
    pool = seasonal if use_season else parsed
    if isinstance(rates_by_day, dict) and rates_by_day:
        ordinary = []
        for d, day_slots in pool:
            rates = rates_by_day.get(d.isoformat())
            if rates is not None and _day_is_opportunistic(rates):
                continue
            ordinary.append((d, day_slots))
        if ordinary:
            pool = ordinary

    # Drop lowest full-day total if enough samples (outlier)
    if len(pool) >= 4:
        pool = sorted(pool, key=lambda x: sum(x[1]))[1:]

    ref_wd = ref.weekday()
    acc = [0.0] * _SLOTS
    wacc = [0.0] * _SLOTS
    used_days: list[str] = []
    for d, slots in pool:
        age = float(max(0, (ref - d).days))
        w = _day_type_weight(d.weekday(), ref_wd) * _recency_weight(age)
        if w <= 0:
            continue
        used_days.append(d.isoformat())
        for i in range(_SLOTS):
            acc[i] += w * slots[i]
            wacc[i] += w

    if not used_days or max(wacc) < min_slot_weight:
        return empty

    profile = []
    for i in range(_SLOTS):
        if wacc[i] >= min_slot_weight * 0.25:
            profile.append(max(0.0, acc[i] / wacc[i]))
        else:
            # Sparse slot: use mean of populated neighbours or day mean fraction
            profile.append(0.0)

    # Fill zero slots with average of non-zero if any holes
    nz = [p for p in profile if p > 0]
    if nz and any(p == 0 for p in profile):
        fill = sum(nz) / len(nz)
        profile = [p if p > 0 else fill * 0.5 for p in profile]

    daily = sum(profile)
    if daily < min_days and len(used_days) < min_days:
        # Too thin — still return if we have at least 1 day and daily > 1
        if daily < 1.0 or len(used_days) < 1:
            return empty

    return {
        "profile_kwh": [round(p, 4) for p in profile],
        "daily_kwh": round(daily, 2),
        "n_days": len(used_days),
        "slot_weight_sum": [round(w, 3) for w in wacc],
        "season_filtered": use_season,
        "sample_days": sorted(used_days)[-14:],
    }


def profile_remaining_and_overnight(
    profile_kwh: list[float],
    *,
    now_slot: int,
    today_used_kwh: float | None = None,
    inday_damping: float = 0.85,
    inday_clip: tuple[float, float] = (0.55, 1.55),
    overnight_start_slot: int = 36,  # 18:00
    overnight_end_slot: int = 14,  # 07:00 next day (slots 36..47 + 0..13)
) -> dict[str, Any]:
    """Remaining today + overnight from profile; optional in-day scale."""
    if not profile_kwh or len(profile_kwh) != _SLOTS:
        return {
            "remaining_today_kwh": None,
            "overnight_kwh_est": None,
            "overnight_after_midnight_kwh": None,
            "so_far_profile_kwh": None,
            "inday_scale": 1.0,
            "full_day_kwh": None,
            "profile_kwh": None,
        }
    now_slot = max(0, min(_SLOTS - 1, int(now_slot)))
    so_far = sum(profile_kwh[:now_slot])
    remaining_raw = sum(profile_kwh[now_slot:])
    full = sum(profile_kwh)

    scale = 1.0
    if today_used_kwh is not None and so_far > 0.5 and today_used_kwh >= 0:
        raw_ratio = float(today_used_kwh) / so_far
        # Damped pull toward observed ratio
        scale = 1.0 + inday_damping * (raw_ratio - 1.0)
        scale = max(inday_clip[0], min(inday_clip[1], scale))

    remaining = remaining_raw * scale

    # Overnight: from max(now, overnight_start) through end of night window
    # Night = slots [overnight_start_slot .. 47] + [0 .. overnight_end_slot)
    night_slots: list[int] = list(range(overnight_start_slot, _SLOTS)) + list(
        range(0, overnight_end_slot)
    )
    if now_slot >= overnight_start_slot:
        # Already in evening: remaining night today only (to midnight) + early morning
        # For "overnight need from now": slots from now_slot..47 + 0..overnight_end
        ons = list(range(now_slot, _SLOTS)) + list(range(0, overnight_end_slot))
    elif now_slot < overnight_end_slot:
        # Early morning: only rest of morning night window
        ons = list(range(now_slot, overnight_end_slot))
    else:
        # Daytime: full upcoming overnight window
        ons = night_slots
    overnight = sum(profile_kwh[i] for i in ons) * scale
    after_midnight = sum(profile_kwh[i] for i in range(0, overnight_end_slot)) * scale

    return {
        "remaining_today_kwh": round(max(0.0, remaining), 2),
        "overnight_kwh_est": round(max(0.0, overnight), 2),
        "overnight_after_midnight_kwh": round(max(0.0, after_midnight), 2),
        "so_far_profile_kwh": round(so_far, 2),
        "inday_scale": round(scale, 3),
        "full_day_kwh": round(full * scale if today_used_kwh is not None else full, 2),
        "profile_kwh": [round(float(x) * scale, 4) for x in profile_kwh],
    }


def estimate_load_forecast(
    *,
    overnight_use_soc_pct: float,
    capacity_kwh: float,
    assumed_daily_load_kwh: float | None,
    load_power_w_now: float | None,
    hours_left_today: float,
    history_days: dict[str, float] | None = None,
    today_used_kwh: float | None = None,
    ref_date: date | None = None,
    # Legacy kwargs kept for call-site compatibility (not primary path)
    history_daily_mean_kwh: float | None = None,
    history_days_sampled: int = 0,
    history_samples: list[float] | None = None,
    # Rev 33: power history rows and/or pre-binned daily slots
    power_history_rows: list[dict[str, Any]] | None = None,
    daily_slot_profiles: dict[str, list[float]] | None = None,
    now_slot: int | None = None,
    local_tz: Any = None,
    import_rates_by_day: dict | None = None,
    load_context: dict | None = None,
) -> dict[str, Any]:
    """Load forecast: HH weighted profile → season daily → config → heuristic.

    Config helper wins only when explicitly set > 0.
    """
    ref = ref_date or date.today()
    tomorrow_d = ref + timedelta(days=1)
    hours_left = max(0.0, min(24.0, hours_left_today))
    if now_slot is None:
        # Approximate slot from hours left (end of day = 24)
        elapsed_h = 24.0 - hours_left
        now_slot = int(max(0, min(47, elapsed_h / _SLOT_H)))

    load_method = "heuristic"
    confidence = 0.35
    comparable_n = 0
    daily: float
    tomorrow: float
    source = "heuristic_from_overnight"
    hist_centre_today = None
    hist_centre_tom = None
    season_filtered = False
    remaining_today: float
    overnight_kwh_est: float | None = None
    overnight_after_midnight_kwh: float | None = None
    stored_profile_kwh: list[float] | None = None
    inday_scale = 1.0
    profile_slots_n = 0
    profile_sample_days: list[str] = []
    forward_day_loads: dict[str, float] = {}

    # --- Build slot profiles once when power history available ---
    slots_by_day = daily_slot_profiles
    if slots_by_day is None and power_history_rows:
        slots_by_day = integrate_power_to_daily_slots(
            power_history_rows,
            tz=local_tz,
            exclude_date=None,  # include partial today for in-day only via meter
        )
        # Exclude incomplete today from profile training
        if ref.isoformat() in (slots_by_day or {}):
            slots_by_day = {
                k: v for k, v in slots_by_day.items() if k != ref.isoformat()
            }

    guest_info: dict[str, Any] | None = None
    adjust_for = lambda _d: None  # noqa: E731
    if load_context and slots_by_day:
        try:
            guest_info = resolve_guest_delta_kwh(slots_by_day, load_context)
            tg = load_context.get("target_guest_by_day") or {}
            tt = load_context.get("target_temp_by_day") or {}
            tv = load_context.get("target_guest_vec_by_day") or {}

            def adjust_for(_d: date) -> dict | None:  # type: ignore[no-redef]
                k = _d.isoformat()
                t_target = tt.get(k)
                g_target = tg.get(k)
                if g_target is None and t_target is None:
                    return None
                return {
                    "guest_by_day": load_context.get("guest_by_day") or {},
                    "temp_by_day": load_context.get("temp_by_day") or {},
                    "g_target": float(g_target or 0.0),
                    "g_target_vec": tv.get(k),
                    "t_target": t_target,
                    "guest_delta_kwh": guest_info["delta_kwh"],
                }

            guest_info["guest_today"] = tg.get(ref.isoformat())
            guest_info["guest_tomorrow"] = tg.get(tomorrow_d.isoformat())
            guest_info["schedule"] = bool(tv)
            if tv:
                for _lbl, _dd in (("today", ref), ("tomorrow", tomorrow_d)):
                    _v = tv.get(_dd.isoformat())
                    guest_info[f"schedule_{_lbl}_fraction"] = round(sum(_v), 3) if _v else None
            guest_info["temp_today_c"] = tt.get(ref.isoformat())
            guest_info["temp_tomorrow_c"] = tt.get(tomorrow_d.isoformat())
            guest_info["source"] = load_context.get("source")
        except Exception:
            guest_info = None
            adjust_for = lambda _d: None  # noqa: E731

    prof_today = (
        build_hh_load_profile(
            slots_by_day,
            ref_date=ref,
            rates_by_day=import_rates_by_day,
            adjust=adjust_for(ref),
        )
        if slots_by_day
        else None
    )
    prof_tom = (
        build_hh_load_profile(
            slots_by_day,
            ref_date=tomorrow_d,
            rates_by_day=import_rates_by_day,
            adjust=adjust_for(tomorrow_d),
        )
        if slots_by_day
        else None
    )
    profile_ok = bool(
        prof_today
        and prof_today.get("profile_kwh")
        and (prof_today.get("daily_kwh") or 0) >= 1.0
        and (prof_today.get("n_days") or 0) >= 2
    )

    # 1) Explicit config override
    if assumed_daily_load_kwh is not None and float(assumed_daily_load_kwh) > 0:
        daily = float(assumed_daily_load_kwh)
        tomorrow = daily
        load_method = "config_override"
        source = "config_override"
        confidence = 0.7
        if history_days:
            base = comparable_daily_load(history_days, ref_date=ref)
            comparable_n = int(base.get("n") or 0)
            hist_centre_today = base.get("centre_kwh")
            season_filtered = bool(base.get("season_filtered"))
        # Remaining: flat residual (override wins on totals)
        if today_used_kwh is not None and today_used_kwh >= 0:
            remaining_today = max(0.0, daily - today_used_kwh)
            source = source + "+today_meter"
        else:
            remaining_today = daily * min(1.0, (hours_left / 24.0) * 1.15)
        overnight_kwh_est = round(daily * 0.35, 2)

    elif profile_ok:
        # 2) Primary rev 33: weighted HH profile + in-day adjust
        p_kwh = list(prof_today["profile_kwh"])
        pr = profile_remaining_and_overnight(
            p_kwh,
            now_slot=int(now_slot),
            today_used_kwh=today_used_kwh,
        )
        daily = float(prof_today["daily_kwh"] or 0)
        # Prefer profile full-day; if meter+scale, blend full_day from helper
        if pr.get("full_day_kwh") and today_used_kwh is not None:
            # full_day ≈ used + remaining
            daily = max(daily, float(today_used_kwh) + float(pr["remaining_today_kwh"] or 0))
            daily = 0.5 * float(prof_today["daily_kwh"]) + 0.5 * daily
        remaining_today = float(pr.get("remaining_today_kwh") or 0)
        overnight_kwh_est = pr.get("overnight_kwh_est")
        overnight_after_midnight_kwh = pr.get("overnight_after_midnight_kwh")
        stored_profile_kwh = list(pr.get("profile_kwh") or p_kwh)
        inday_scale = float(pr.get("inday_scale") or 1.0)
        comparable_n = int(prof_today.get("n_days") or 0)
        season_filtered = bool(prof_today.get("season_filtered"))
        profile_sample_days = list(prof_today.get("sample_days") or [])
        profile_slots_n = _SLOTS
        load_method = "weighted_hh_profile"
        source = "weighted_hh_profile"
        if today_used_kwh is not None:
            source = source + "+inday"
        hist_centre_today = float(prof_today["daily_kwh"])
        if prof_tom and prof_tom.get("daily_kwh"):
            tomorrow = float(prof_tom["daily_kwh"])
            hist_centre_tom = tomorrow
        else:
            tomorrow = daily
        confidence = min(0.93, 0.50 + 0.04 * min(comparable_n, 10))
        if season_filtered:
            confidence = min(0.95, confidence + 0.03)
        if abs(inday_scale - 1.0) > 0.15:
            confidence = min(confidence, 0.85)
        # Forward day loads for horizon (next 6 days)
        for off in range(1, 8):
            d = ref + timedelta(days=off)
            pf = build_hh_load_profile(
                slots_by_day,
                ref_date=d,
                rates_by_day=import_rates_by_day,
                adjust=adjust_for(d),
            )
            if pf and pf.get("daily_kwh"):
                forward_day_loads[d.isoformat()] = float(pf["daily_kwh"])

    else:
        # 3) Season-adjusted comparable daily history (rev 32 fallback)
        base_today = comparable_daily_load(history_days, ref_date=ref)
        base_tom = comparable_daily_load(history_days, ref_date=tomorrow_d)
        c_today = base_today.get("centre_kwh")
        c_tom = base_tom.get("centre_kwh")

        if c_today is not None and c_today > 0:
            daily = float(c_today)
            tomorrow = float(c_tom) if (c_tom is not None and c_tom > 0) else daily
            load_method = str(base_today.get("method") or "day_type_seasonal")
            comparable_n = int(base_today.get("n") or 0)
            season_filtered = bool(base_today.get("season_filtered"))
            hist_centre_today = c_today
            hist_centre_tom = c_tom
            confidence = min(0.88, 0.40 + 0.04 * min(comparable_n, 12))
            if season_filtered:
                confidence = min(0.90, confidence + 0.05)
            if load_method == "comparable_day_seasonal":
                confidence = min(0.92, confidence + 0.03)
            source = load_method
        elif history_daily_mean_kwh is not None and history_daily_mean_kwh > 0:
            daily = float(history_daily_mean_kwh)
            tomorrow = daily
            load_method = "day_type_seasonal"
            comparable_n = int(history_days_sampled or 0)
            source = "legacy_history_mean"
            confidence = min(0.55, 0.35 + 0.02 * min(comparable_n, 10))
            hist_centre_today = daily
        else:
            night_kwh = capacity_kwh * (overnight_use_soc_pct / 100.0)
            daily = max(8.0, night_kwh * 2.5)
            tomorrow = daily
            load_method = "heuristic"
            source = "heuristic_from_overnight"
            confidence = 0.35

        # Remaining today: meter residual + day fraction blend
        if today_used_kwh is not None and today_used_kwh >= 0:
            residual = max(0.0, daily - today_used_kwh)
            frac_left = hours_left / 24.0
            frac_est = daily * min(1.0, frac_left * 1.15)
            if hours_left <= 8:
                remaining_today = max(residual, frac_est * 0.5)
            else:
                remaining_today = 0.55 * residual + 0.45 * frac_est
            if remaining_today < 0.5 and hours_left > 1:
                remaining_today = max(0.5, daily * 0.08)
            source = source + "+today_meter"
        else:
            remaining_today = daily * min(1.0, (hours_left / 24.0) * 1.15)
        overnight_kwh_est = round(daily * 0.35, 2)
        for off in range(1, 8):
            d = ref + timedelta(days=off)
            b = comparable_daily_load(history_days, ref_date=d)
            if b.get("centre_kwh"):
                forward_day_loads[d.isoformat()] = float(b["centre_kwh"])

    peak_band_today = daily * 0.18 * min(1.0, max(0.0, 3.0 / max(hours_left, 0.5)))

    if load_power_w_now is not None and load_power_w_now > 0 and load_method != "config_override":
        live_daily_proxy = (load_power_w_now / 1000.0) * 24.0 * 0.35
        if live_daily_proxy > daily * 1.3:
            remaining_today *= 1.1
            confidence = min(confidence, 0.55)
        source = source + "+live_load_hint"

    tomorrow_label = tomorrow_d.strftime("%A %d %b %Y")

    return {
        "source": source,
        "load_method": load_method,
        "assumed_daily_load_kwh": round(float(daily), 2),
        "full_day_today_kwh": round(float(daily), 2),
        "remaining_today_kwh": round(float(remaining_today), 2),
        "tomorrow_kwh": round(float(tomorrow), 2),
        "tomorrow_label": tomorrow_label,
        "peak_band_today_kwh": round(peak_band_today, 2),
        "confidence": round(confidence, 2),
        "hours_left_today": round(hours_left, 2),
        "comparable_days_n": int(comparable_n),
        "history_days_sampled": int(comparable_n),
        "history_daily_mean_kwh": (
            round(float(hist_centre_today), 2) if hist_centre_today is not None else None
        ),
        "history_centre_tomorrow_kwh": (
            round(float(hist_centre_tom), 2) if hist_centre_tom is not None else None
        ),
        "season_filtered": season_filtered,
        "history_samples": list(history_samples or [])[-14:],
        "today_used_kwh": (
            round(float(today_used_kwh), 2) if today_used_kwh is not None else None
        ),
        "overnight_kwh_est": (
            round(float(overnight_kwh_est), 2) if overnight_kwh_est is not None else None
        ),
        "inday_scale": round(float(inday_scale), 3),
        "profile_slots_n": int(profile_slots_n),
        "profile_sample_days": profile_sample_days[-14:],
        "forward_day_loads": {
            k: round(v, 2) for k, v in list(forward_day_loads.items())[:7]
        },
        "now_slot": int(now_slot),
        "profile_kwh": stored_profile_kwh,
        "daily_slot_profiles": slots_by_day if slots_by_day else None,
        "import_rates_by_day": import_rates_by_day if import_rates_by_day else None,
        "guest_adjust": guest_info if (guest_info and load_method == "weighted_hh_profile") else None,
        "overnight_after_midnight_kwh": (
            round(float(overnight_after_midnight_kwh), 2)
            if overnight_after_midnight_kwh is not None
            else None
        ),
    }


def parse_holiday_datetime(raw: Any, tz: Any = None) -> datetime | None:
    """Parse HA input_datetime (naive local or ISO) into tz-aware local time."""
    if raw in (None, "", "unknown", "unavailable", "off"):
        return None
    if isinstance(raw, datetime):
        dt = raw
        if dt.tzinfo is None and tz is not None:
            return dt.replace(tzinfo=tz)
        if tz is not None:
            return dt.astimezone(tz)
        return dt
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            dt = datetime.fromisoformat(s[:-1] + "+00:00")
        else:
            dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz) if tz is not None else dt
    if tz is not None:
        return dt.astimezone(tz)
    return dt


def holiday_daily_kwh(typical_kwh: float) -> float:
    """Empty-house daily: fridge/standby + one occasional wash."""
    typical = float(typical_kwh) if typical_kwh and typical_kwh > 0 else 10.0
    raw = typical * HOLIDAY_PASSIVE_FRAC + HOLIDAY_OCCASIONAL_KWH
    lo = typical * HOLIDAY_MIN_FRAC
    hi = typical * HOLIDAY_MAX_FRAC
    return round(max(lo, min(hi, raw)), 2)


def holiday_overlap_hours(
    day: date,
    start: datetime,
    end: datetime,
    *,
    tz: Any = None,
    day_start: datetime | None = None,
    day_end: datetime | None = None,
) -> float:
    """Hours of [start, end) that fall on calendar day (or an explicit window)."""
    if end <= start:
        return 0.0
    if day_start is None or day_end is None:
        midnight = datetime(day.year, day.month, day.day, tzinfo=tz or start.tzinfo)
        day_start = midnight
        day_end = midnight + timedelta(days=1)
    lo = max(start, day_start)
    hi = min(end, day_end)
    if hi <= lo:
        return 0.0
    return (hi - lo).total_seconds() / 3600.0


def holiday_days_in_window(
    start: datetime,
    end: datetime,
    *,
    min_hours: float = HOLIDAY_LEARN_MIN_HOURS,
) -> list[str]:
    """Calendar days with at least min_hours of holiday (for D11/D22 exclude)."""
    if end <= start:
        return []
    out: list[str] = []
    tz = start.tzinfo
    d = start.date()
    last = end.date()
    # Bound the walk (max ~120 days)
    for _ in range(0, 121):
        if d > last:
            break
        if holiday_overlap_hours(d, start, end, tz=tz) + 1e-9 >= float(min_hours):
            out.append(d.isoformat())
        d = d + timedelta(days=1)
    return out


def _blend_kwh(occupied: float | None, holiday: float, frac: float) -> float | None:
    if occupied is None:
        occupied = holiday
    frac = max(0.0, min(1.0, float(frac)))
    return round(float(occupied) * (1.0 - frac) + float(holiday) * frac, 2)


def apply_holiday_load(
    lf: dict[str, Any],
    *,
    enabled: bool,
    start: datetime | None,
    end: datetime | None,
    ref_date: date | None = None,
    now: datetime | None = None,
    hours_left_today: float | None = None,
) -> dict[str, Any]:
    """Overlay empty-house load on days/hours inside the holiday window.

    Apply after D11 + D22 occupied scale. Does not invent load when the
    toggle is off or the dates do not parse.
    """
    lf = dict(lf or {})
    lf["holiday_enabled"] = bool(enabled)
    lf["holiday_active"] = False
    lf["holiday_applied"] = False
    if not enabled:
        return lf
    if start is None or end is None:
        lf["holiday_reason"] = "missing_dates"
        return lf
    if end <= start:
        start, end = end, start
    if (end - start).total_seconds() < 1800:
        lf["holiday_reason"] = "window_too_short"
        lf["holiday_from"] = start.isoformat()
        lf["holiday_to"] = end.isoformat()
        return lf

    tz = start.tzinfo
    ref = ref_date or (now.date() if now is not None else date.today())
    if now is None:
        now = datetime.now(tz) if tz is not None else datetime.now()
    elif tz is not None and now.tzinfo is None:
        now = now.replace(tzinfo=tz)

    lf["holiday_from"] = start.isoformat()
    lf["holiday_to"] = end.isoformat()
    marked = holiday_days_in_window(start, end)
    lf["holiday_days"] = marked

    typical = (
        _f(lf.get("history_daily_mean_kwh"))
        or _f(lf.get("accuracy_raw_assumed_daily_load_kwh"))
        or _f(lf.get("assumed_daily_load_kwh"))
        or _f(lf.get("full_day_today_kwh"))
        or 10.0
    )
    h_daily = holiday_daily_kwh(float(typical))
    lf["holiday_typical_kwh"] = round(float(typical), 2)
    lf["holiday_daily_kwh"] = h_daily

    tomorrow_d = ref + timedelta(days=1)
    midnight = datetime(ref.year, ref.month, ref.day, tzinfo=tz) + timedelta(days=1)
    hours_left = float(hours_left_today) if hours_left_today is not None else max(
        0.0, (midnight - now).total_seconds() / 3600.0
    )
    hours_left = max(0.0, min(24.0, hours_left))
    hol_left = holiday_overlap_hours(
        ref, start, end, tz=tz, day_start=now, day_end=midnight
    )
    frac_today = (hol_left / hours_left) if hours_left > 0.05 else 0.0

    any_overlap = hol_left > 0.05
    tom_h = holiday_overlap_hours(tomorrow_d, start, end, tz=tz)
    if tom_h > 0.05:
        any_overlap = True
    fwd = dict(lf.get("forward_day_loads") or {})
    for key in list(fwd.keys()):
        dd = _parse_day(key)
        if dd is None:
            continue
        if holiday_overlap_hours(dd, start, end, tz=tz) > 0.05:
            any_overlap = True
            break
    if not any_overlap and now >= end:
        lf["holiday_reason"] = "window_past"
        return lf
    if not any_overlap and now < start:
        # Future window — still apply to overlapping forward days below
        pass

    lf["holiday_active"] = True
    lf["holiday_now"] = bool(start <= now < end)
    lf["holiday_hours_left_today"] = round(hol_left, 2)

    def _keep(key: str) -> None:
        raw_key = f"holiday_raw_{key}"
        if lf.get(raw_key) is None and lf.get(key) is not None:
            lf[raw_key] = lf.get(key)

    for key in (
        "assumed_daily_load_kwh",
        "full_day_today_kwh",
        "remaining_today_kwh",
        "tomorrow_kwh",
        "overnight_kwh_est",
        "overnight_after_midnight_kwh",
        "peak_band_today_kwh",
    ):
        _keep(key)

    used = _f(lf.get("today_used_kwh")) or 0.0
    rem_occ = _f(lf.get("remaining_today_kwh"))
    if rem_occ is None:
        rem_occ = max(0.0, float(typical) * (hours_left / 24.0))
    holiday_rem = h_daily * (hol_left / 24.0)
    occupied_keep = rem_occ * (1.0 - frac_today)
    new_rem = round(max(0.0, occupied_keep + holiday_rem), 2)
    lf["remaining_today_kwh"] = new_rem
    new_full = round(max(used, used + new_rem), 2)
    lf["full_day_today_kwh"] = new_full
    lf["assumed_daily_load_kwh"] = new_full

    tom_frac = 1.0 if tom_h >= 20.0 else (tom_h / 24.0)
    tom_occ = _f(lf.get("tomorrow_kwh"))
    if tom_occ is None:
        tom_occ = float(typical)
    lf["tomorrow_kwh"] = _blend_kwh(tom_occ, h_daily, tom_frac)

    on_occ = _f(lf.get("overnight_kwh_est"))
    if on_occ is not None:
        # Overnight ~18:00–07:00. Blend by how much of that span is holiday.
        on_start = datetime(ref.year, ref.month, ref.day, 18, 0, tzinfo=tz)
        if now > on_start:
            on_start = now
        on_end = datetime(tomorrow_d.year, tomorrow_d.month, tomorrow_d.day, 7, 0, tzinfo=tz)
        on_hours = max(0.0, (on_end - on_start).total_seconds() / 3600.0)
        on_hol = holiday_overlap_hours(
            ref, start, end, tz=tz, day_start=on_start, day_end=on_end
        )
        on_frac = (on_hol / on_hours) if on_hours > 0.05 else 0.0
        on_hol_kwh = h_daily * (on_hol / 24.0)
        lf["overnight_kwh_est"] = round(
            max(0.0, on_occ * (1.0 - on_frac) + on_hol_kwh), 2
        )

    on_am = _f(lf.get("overnight_after_midnight_kwh"))
    if on_am is not None:
        am_start = datetime(tomorrow_d.year, tomorrow_d.month, tomorrow_d.day, 0, 0, tzinfo=tz)
        am_end = datetime(tomorrow_d.year, tomorrow_d.month, tomorrow_d.day, 7, 0, tzinfo=tz)
        am_hours = max(0.0, (am_end - am_start).total_seconds() / 3600.0)
        am_hol = holiday_overlap_hours(
            tomorrow_d, start, end, tz=tz, day_start=am_start, day_end=am_end
        )
        am_frac = (am_hol / am_hours) if am_hours > 0.05 else 0.0
        am_hol_kwh = h_daily * (am_hol / 24.0)
        lf["overnight_after_midnight_kwh"] = round(
            max(0.0, on_am * (1.0 - am_frac) + am_hol_kwh), 2
        )

    prof = lf.get("profile_kwh")
    if isinstance(prof, list) and len(prof) == _SLOTS and typical > 0.05:
        lf["holiday_raw_profile_kwh"] = list(prof)
        scale = float(h_daily) / float(typical)
        new_prof: list[float] = []
        for i, v in enumerate(prof):
            try:
                val = float(v)
            except (TypeError, ValueError):
                val = 0.0
            slot_dt = datetime(
                ref.year, ref.month, ref.day, tzinfo=tz
            ) + timedelta(minutes=30 * i)
            if start < slot_dt + timedelta(minutes=30) and end > slot_dt:
                new_prof.append(round(val * scale, 4))
            else:
                new_prof.append(round(val, 4))
        # Slots 0–13 are also tomorrow 00:00–07:00 for D29 overnight drain.
        if tom_h > 0.05:
            tom_scale = float(h_daily) / float(typical)
            for i in range(0, 14):
                try:
                    val = float(prof[i])
                except (TypeError, ValueError):
                    val = 0.0
                new_prof[i] = round(val * tom_scale, 4)
        lf["profile_kwh"] = new_prof

    peak = _f(lf.get("peak_band_today_kwh"))
    if peak is not None:
        lf["peak_band_today_kwh"] = _blend_kwh(peak, h_daily * 0.12, frac_today)

    if fwd:
        lf["holiday_raw_forward_day_loads"] = dict(fwd)
        new_fwd: dict[str, float] = {}
        for key, val in fwd.items():
            dd = _parse_day(key)
            occ = _f(val)
            if dd is None or occ is None:
                if occ is not None:
                    new_fwd[key] = occ
                continue
            day_h = holiday_overlap_hours(dd, start, end, tz=tz)
            frac = 1.0 if day_h >= 20.0 else (day_h / 24.0)
            blended = _blend_kwh(occ, h_daily, frac)
            if blended is not None:
                new_fwd[key] = blended
        lf["forward_day_loads"] = new_fwd

    src = str(lf.get("source") or "")
    if "+holiday" not in src:
        lf["source"] = (src + "+holiday") if src else "holiday"
    lf["holiday_applied"] = True
    lf["holiday_reason"] = "empty_house_passive"
    return lf


def evaluate_horizon_deficit_hold(
    *,
    horizon_ok: bool = True,
    horizon_reason: str | None = None,
    horizon_deficit_kwh: float = 0.0,
    horizon_weak_days: int | None = None,
    horizon_days_available: int | None = None,
    material_kwh: float = HORIZON_DEFICIT_MATERIAL_KWH,
) -> dict[str, Any]:
    """D26: raise house reserve through a forward PV hole / marginal cover.

    Rev 44: reserve-and-continue — does NOT freeze D17/D18/D25/D19.
    prefer_hold_for_horizon_deficit is always False (legacy freeze-all removed).
    No latch — each plan run rebuilds the horizon.
    """
    reason = str(horizon_reason or "")
    try:
        deficit = float(horizon_deficit_kwh or 0.0)
    except (TypeError, ValueError):
        deficit = 0.0
    try:
        weak = int(horizon_weak_days) if horizon_weak_days is not None else None
    except (TypeError, ValueError):
        weak = None
    try:
        days_n = (
            int(horizon_days_available) if horizon_days_available is not None else None
        )
    except (TypeError, ValueError):
        days_n = None
    reserve = bool(
        (not horizon_ok)
        or reason == "horizon_marginal"
        or deficit > float(material_kwh)
    )
    return {
        "horizon_reserve_active": reserve,
        "prefer_hold_for_horizon_deficit": False,
        "horizon_ok": bool(horizon_ok),
        "horizon_reason": reason or None,
        "horizon_deficit_kwh": round(deficit, 2),
        "horizon_weak_days": weak,
        "horizon_days_available": days_n,
        "material_kwh": float(material_kwh),
        "latched": False,
        "reason": ("horizon_reserve" if reserve else "horizon_covers_load_resume"),
    }


def evaluate_weather_bridge(
    *,
    horizon: dict[str, Any] | None = None,
    spill_tomorrow_kwh: float = 0.0,
    energy_now_kwh: float = 0.0,
    overnight_floor_kwh: float = 0.0,
    material_kwh: float = HORIZON_DEFICIT_MATERIAL_KWH,
) -> dict[str, Any]:
    """D28: p10 / cloudy stretch → fill toward 100%; sell only clip."""
    hz = horizon or {}
    p10_ok = hz.get("p10_horizon_ok")
    p10_present = (
        p10_ok is not None
        or hz.get("p10_deficit_kwh") is not None
        or bool(hz.get("p10_horizon_reason"))
        or hz.get("p10_after_refill_ok") is not None
        or any(
            isinstance(d, dict) and d.get("p10_kwh") is not None
            for d in (hz.get("days") or [])
        )
    )
    # HA drops falsey attrs. Missing p10_horizon_ok with other p10 fields
    # present is fail-closed. A mean-only pack (no p10 keys) must not
    # invent a weather-bridge.
    if p10_ok is None:
        p10_ok = False if p10_present else True
    p10_reason = str(hz.get("p10_horizon_reason") or "")
    try:
        p10_def = float(
            hz.get("p10_deficit_kwh")
            if hz.get("p10_deficit_kwh") is not None
            else (hz.get("total_deficit_kwh") or 0.0)
        )
    except (TypeError, ValueError):
        p10_def = 0.0
    try:
        mean_def = float(hz.get("total_deficit_kwh") or 0.0)
    except (TypeError, ValueError):
        mean_def = 0.0
    mean_ok = bool(hz.get("horizon_ok", True))
    mean_reason = str(hz.get("horizon_reason") or "")
    mean_reserve = bool(
        (not mean_ok)
        or mean_reason == "horizon_marginal"
        or mean_def > float(material_kwh)
    )
    p10_reserve = bool(
        (not p10_ok)
        or p10_reason == "horizon_marginal"
        or p10_def > float(material_kwh)
    )
    active = bool(mean_reserve or p10_reserve)
    try:
        spill = max(0.0, float(spill_tomorrow_kwh or 0.0))
    except (TypeError, ValueError):
        spill = 0.0
    try:
        floor = max(0.0, float(overnight_floor_kwh or 0.0))
    except (TypeError, ValueError):
        floor = 0.0
    try:
        energy = max(0.0, float(energy_now_kwh or 0.0))
    except (TypeError, ValueError):
        energy = 0.0
    sellable_clip = min(spill, max(0.0, energy - floor)) if active else 0.0
    after_ok = hz.get("p10_after_refill_ok")
    after_reason = str(hz.get("p10_after_refill_reason") or "")
    if after_ok is None:
        after_ok = False
    if after_reason == "horizon_marginal":
        after_ok = False
    return {
        "weather_bridge_active": active,
        "p10_horizon_ok": bool(p10_ok),
        "p10_horizon_reason": p10_reason or None,
        "p10_deficit_kwh": round(p10_def, 2),
        "p10_after_refill_ok": bool(after_ok),
        "sellable_clip_kwh": round(sellable_clip, 2),
        "prefer_hold_except_clip": bool(active and sellable_clip + 1e-12 < 0.5),
        "reason": ("weather_bridge" if active else "p10_horizon_covers"),
    }


def format_horizon_deficit_why(
    hold: dict[str, Any] | None = None,
    pv_balance: dict[str, Any] | None = None,
) -> str:
    """§7 why for D26/D28 — reserve the hole; D28 sells only clip."""
    hold = hold or {}
    pb = pv_balance or {}
    try:
        raw = hold.get("horizon_deficit_kwh")
        if raw is None:
            raw = pb.get("horizon_deficit_kwh") or 0.0
        deficit = float(raw)
    except (TypeError, ValueError):
        deficit = 0.0
    reason = str(hold.get("horizon_reason") or pb.get("horizon_reason") or "")
    if reason == "no_forward_days":
        return (
            "Hold: no reliable forward PV days in the pack, so true surplus cannot be "
            "confirmed — keep battery for the house."
        )
    days_n = hold.get("horizon_days_available")
    if days_n is None:
        days_n = pb.get("horizon_days_available")
    weak = hold.get("horizon_weak_days")
    if weak is None:
        weak = pb.get("horizon_weak_days")
    ok = hold.get("horizon_ok")
    if ok is None:
        ok = pb.get("horizon_ok")
    if reason == "horizon_marginal":
        label = "horizon marginal"
    elif ok is False:
        label = "horizon not covering load"
    else:
        label = "forward weather hole"
    days_s = f"{int(days_n)} day(s)" if days_n is not None else "the forward horizon"
    extra = ""
    if weak is not None:
        extra = f", {int(weak)} weak day" + ("" if int(weak) == 1 else "s")
    if pb.get("weather_bridge_active") or hold.get("weather_bridge_active"):
        clip = _f(pb.get("spill_tomorrow_kwh"), 0.0) or 0.0
        p10_def = _f(pb.get("p10_deficit_kwh"), deficit) or deficit
        if clip + 1e-12 >= 0.5:
            return (
                f"Weather bridge: p10 hole ~{p10_def:.1f} kWh over {days_s}{extra} "
                f"({label}). Filling toward 100%; selling only ~{clip:.1f} kWh expected spill."
            )
        return (
            f"Weather bridge: p10 hole ~{p10_def:.1f} kWh over {days_s}{extra} "
            f"({label}). Filling toward 100% — only expected spill above a full pack would be sold."
        )
    return (
        f"Kept ~{deficit:.1f} kWh for the forward weather hole over "
        f"{days_s}{extra} ({label}). Energy above that reserve follows the usual rules."
    )


def compute_pv_balance(
    *,
    energy_now_kwh: float,
    capacity_kwh: float,
    hard_min_soc_pct: float,
    overnight_use_soc_pct: float,
    post_export_buffer_soc_pct: float,
    pv_remaining_today_kwh: float | None,
    pv_tomorrow_kwh: float | None,
    load_forecast: dict[str, Any],
    soc_spare_kwh: float,
    pv_horizon: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """True surplus vs SOC spare — multi-day PV horizon aware."""
    pv_rem = float(pv_remaining_today_kwh or 0.0)
    pv_tom = float(pv_tomorrow_kwh or 0.0)
    load_rem = float(load_forecast.get("remaining_today_kwh") or 0.0)
    load_tom = float(load_forecast.get("tomorrow_kwh") or 0.0)
    daily = float(
        load_forecast.get("full_day_today_kwh")
        or load_forecast.get("assumed_daily_load_kwh")
        or load_tom
        or 0.0
    )

    hz = pv_horizon or {}
    hz_days = list(hz.get("days") or [])
    # Forward full days after today. Offset 0 is today remaining — do not
    # double-count it against load_rem / pv_rem in battery_need.
    def _off(d: dict) -> int:
        try:
            return int(d.get("offset_days") or 0)
        except (TypeError, ValueError):
            return 0

    fwd_days = [d for d in hz_days if _off(d) != 0] if hz_days else []
    if fwd_days:
        pv_forward = sum(float(d.get("dampened_kwh") or 0) for d in fwd_days)
        load_forward = sum(float(d.get("load_kwh") or daily) for d in fwd_days)
    elif hz_days:
        pv_forward = sum(float(d.get("dampened_kwh") or 0) for d in hz_days)
        load_forward = sum(float(d.get("load_kwh") or daily) for d in hz_days)
    else:
        pv_forward = pv_tom
        load_forward = load_tom

    hard_min_soc_pct = clamp_hard_min_soc_pct(hard_min_soc_pct)
    reserve_floor_kwh = capacity_kwh * (
        (hard_min_soc_pct + overnight_use_soc_pct + post_export_buffer_soc_pct) / 100.0
    )
    overnight_floor_kwh = capacity_kwh * (
        (hard_min_soc_pct + overnight_use_soc_pct) / 100.0
    )

    # Need battery for: rest of today + multi-day load net of PV + overnight floor
    battery_need_kwh = max(
        0.0,
        (load_rem + load_forward) - (pv_rem + pv_forward) + overnight_floor_kwh,
    )
    # Extra reserve when a forward hole / marginal cover is live (D26)
    horizon_ok = bool(hz.get("horizon_ok", True)) if hz else True
    horizon_deficit = float(hz.get("total_deficit_kwh") or 0.0)
    d26 = evaluate_horizon_deficit_hold(
        horizon_ok=horizon_ok,
        horizon_reason=hz.get("horizon_reason"),
        horizon_deficit_kwh=horizon_deficit,
        horizon_weak_days=hz.get("weak_days"),
        horizon_days_available=hz.get("days_available"),
    )
    reserve_d26 = bool(d26.get("horizon_reserve_active"))
    if reserve_d26 and horizon_deficit > 0:
        battery_need_kwh = max(battery_need_kwh, horizon_deficit + overnight_floor_kwh)

    hard_min_kwh = capacity_kwh * (hard_min_soc_pct / 100.0)
    overnight_use_kwh = capacity_kwh * (overnight_use_soc_pct / 100.0)
    max_need = max(0.0, energy_now_kwh - hard_min_kwh)
    battery_need_kwh = min(battery_need_kwh, max_need)

    true_surplus_kwh = max(0.0, energy_now_kwh - battery_need_kwh)
    max_sell_by_floor = max(0.0, energy_now_kwh - overnight_floor_kwh)
    true_surplus_kwh = min(true_surplus_kwh, max_sell_by_floor)

    sellable_surplus_kwh = min(float(soc_spare_kwh or 0.0), true_surplus_kwh)

    sunny_tomorrow = pv_tom >= load_tom * 1.05 if load_tom > 0 else pv_tom > 0
    # Spill / headroom first — D28 uses expected clip as the only sellable
    # on a cloudy stretch (computed below after morning_energy).

    # Spill / headroom: if pack stays full, tomorrow net PV may force cheap dump
    morning_energy_kwh = max(hard_min_kwh, energy_now_kwh - overnight_use_kwh)
    headroom_morning_kwh = max(0.0, capacity_kwh - morning_energy_kwh)
    headroom_now_kwh = max(0.0, capacity_kwh - energy_now_kwh)
    net_pv_tomorrow_kwh = max(0.0, pv_tom - load_tom)
    spill_tomorrow_kwh = max(0.0, net_pv_tomorrow_kwh - headroom_morning_kwh)
    # Tight pack: little free capacity vs tomorrow net solar
    headroom_tight = (
        headroom_morning_kwh < 3.0 and net_pv_tomorrow_kwh > headroom_morning_kwh
    )

    # D28 clip: p10 tomorrow spill + today's p10 overfill (not mean/dampened).
    p10_tom = None
    p10_rem = None
    for d in hz_days:
        try:
            off = int(d.get("offset_days") or 0)
        except (TypeError, ValueError):
            off = 0
        try:
            p10_v = float(d.get("p10_kwh")) if d.get("p10_kwh") is not None else None
        except (TypeError, ValueError):
            p10_v = None
        if off == 0 and p10_v is not None:
            p10_rem = p10_v
        if off == 1 and p10_v is not None:
            p10_tom = p10_v
    if p10_tom is None:
        p10_tom = pv_tom
    if p10_rem is None:
        p10_rem = pv_rem
    p10_spill_tomorrow = max(0.0, float(p10_tom) - load_tom - headroom_morning_kwh)
    p10_today_overfill = max(0.0, float(p10_rem) - load_rem - headroom_now_kwh)
    spill_clip = p10_spill_tomorrow + p10_today_overfill

    # D28: p10 / cloudy stretch — only expected clip is sellable.
    bridge = evaluate_weather_bridge(
        horizon=hz,
        spill_tomorrow_kwh=spill_clip,
        energy_now_kwh=energy_now_kwh,
        overnight_floor_kwh=overnight_floor_kwh,
    )
    weather_bridge = bool(bridge.get("weather_bridge_active"))
    p10_horizon_ok = bool(bridge.get("p10_horizon_ok"))
    if weather_bridge:
        true_surplus_kwh = min(true_surplus_kwh, float(bridge.get("sellable_clip_kwh") or 0.0))
        sellable_surplus_kwh = min(sellable_surplus_kwh, true_surplus_kwh)
        surplus_mode = sellable_surplus_kwh >= 0.5
    else:
        # D14 restored: true surplus needs sunny tomorrow + p10 cover.
        surplus_mode = (
            sellable_surplus_kwh >= 0.5 and sunny_tomorrow and p10_horizon_ok
        )
    spill_risk = spill_tomorrow_kwh >= 0.5 or (
        surplus_mode and headroom_tight and net_pv_tomorrow_kwh >= 2.0
    )

    return {
        "energy_now_kwh": round(energy_now_kwh, 2),
        "overnight_use_kwh": round(overnight_use_kwh, 2),
        "pv_remaining_today_kwh": round(pv_rem, 2),
        "pv_tomorrow_kwh": round(pv_tom, 2),
        "pv_forward_kwh": round(pv_forward, 2),
        "load_remaining_today_kwh": round(load_rem, 2),
        "load_tomorrow_kwh": round(load_tom, 2),
        "load_forward_kwh": round(load_forward, 2),
        "reserve_floor_kwh": round(reserve_floor_kwh, 2),
        "overnight_floor_kwh": round(overnight_floor_kwh, 2),
        "battery_need_kwh": round(battery_need_kwh, 2),
        "true_surplus_kwh": round(true_surplus_kwh, 2),
        "soc_spare_kwh": round(float(soc_spare_kwh or 0.0), 2),
        "sellable_surplus_kwh": round(sellable_surplus_kwh, 2),
        "sunny_tomorrow": sunny_tomorrow,
        "horizon_ok": horizon_ok,
        "horizon_reason": hz.get("horizon_reason"),
        "horizon_days_available": hz.get("days_available"),
        "horizon_weak_days": hz.get("weak_days"),
        "horizon_deficit_kwh": round(horizon_deficit, 2),
        "prefer_hold_for_horizon_deficit": False,
        "horizon_reserve_active": reserve_d26 or weather_bridge,
        "horizon_deficit_hold": d26,
        "weather_bridge_active": weather_bridge,
        "weather_bridge": bridge,
        "p10_horizon_ok": p10_horizon_ok,
        "p10_horizon_reason": hz.get("p10_horizon_reason") or bridge.get("p10_horizon_reason"),
        "p10_deficit_kwh": bridge.get("p10_deficit_kwh"),
        "p10_weak_days": hz.get("p10_weak_days"),
        "p10_after_refill_ok": bridge.get("p10_after_refill_ok"),
        "surplus_mode": surplus_mode,
        "headroom_now_kwh": round(headroom_now_kwh, 2),
        "headroom_morning_kwh": round(headroom_morning_kwh, 2),
        "morning_energy_kwh": round(morning_energy_kwh, 2),
        "net_pv_tomorrow_kwh": round(net_pv_tomorrow_kwh, 2),
        "spill_tomorrow_kwh": round(spill_tomorrow_kwh, 2),
        "spill_clip_kwh": round(spill_clip, 2),
        "p10_spill_tomorrow_kwh": round(p10_spill_tomorrow, 2),
        "p10_today_overfill_kwh": round(p10_today_overfill, 2),
        "headroom_tight": headroom_tight,
        "spill_risk": spill_risk,
    }


def dual_tranche_gates(
    *,
    assumed_peak_import_gbp: float,
    selfuse_weight_eff: float,
    min_export_spread_gbp: float,
    assumed_tomorrow_surplus_export_gbp: float,
    min_export_spread_surplus_gbp: float = 0.02,
    surplus_sell_enabled: bool = True,
) -> dict[str, Any]:
    """min_sell_A (reserve) vs min_sell_B (true surplus) — pack/fallback facts."""
    min_sell_a = (
        assumed_peak_import_gbp * selfuse_weight_eff + min_export_spread_gbp
    )
    min_sell_b = (
        assumed_tomorrow_surplus_export_gbp + min_export_spread_surplus_gbp
    )
    return {
        "surplus_sell_enabled": surplus_sell_enabled,
        "assumed_peak_import_gbp": round(assumed_peak_import_gbp, 4),
        "selfuse_weight_eff": round(selfuse_weight_eff, 4),
        "min_export_rate_reserve": round(min_sell_a, 4),
        "min_export_rate_surplus": round(min_sell_b, 4),
        # D18: buy-back ≤0 → any non-negative export is ROI-positive (η separate)
        "min_export_rate_arbitrage": 0.0,
        "assumed_tomorrow_surplus_export_gbp": round(
            assumed_tomorrow_surplus_export_gbp, 4
        ),
    }


def _hhmm_minutes(s: Any) -> int | None:
    text = str(s or "").strip()
    if not text:
        return None
    parts = text.replace(".", ":").split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def _slot_local_start_minutes(slot: dict[str, Any], tz: Any) -> int | None:
    start = slot.get("start")
    if not start:
        return None
    text = str(start)
    if "T" in text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            local = dt.astimezone(tz)
            return local.hour * 60 + local.minute
        except (TypeError, ValueError):
            return None
    return _hhmm_minutes(text)


def filter_slots_peak_band(
    slots: list | None,
    *,
    peak_start: str = "16:00",
    peak_end: str = "19:00",
    local_tz: Any = None,
) -> list[dict[str, Any]]:
    """Keep slots whose local start is in [peak_start, peak_end). Default 16:00–19:00."""
    from zoneinfo import ZoneInfo

    tz = local_tz or ZoneInfo("Europe/London")
    start_m = _hhmm_minutes(peak_start)
    end_m = _hhmm_minutes(peak_end)
    if start_m is None:
        start_m = 16 * 60
    if end_m is None:
        end_m = 19 * 60
    out: list[dict[str, Any]] = []
    for s in slots or []:
        if not isinstance(s, dict):
            continue
        sm = _slot_local_start_minutes(s, tz)
        if sm is None:
            continue
        if start_m <= sm < end_m:
            out.append(s)
    return out


def expected_export_revenue_gbp(
    slots: list | None,
    kwh: float,
    p_kw: float | None,
    *,
    min_rate_gbp: float | None = None,
    local_tz: Any = None,
) -> dict[str, Any]:
    """Fill highest-rate slots first. Returns revenue, kWh placed, effective £/kWh."""
    from zoneinfo import ZoneInfo

    tz = local_tz or ZoneInfo("Europe/London")
    try:
        remaining = max(0.0, float(kwh or 0.0))
    except (TypeError, ValueError):
        remaining = 0.0
    try:
        p = float(p_kw) if p_kw is not None else None
    except (TypeError, ValueError):
        p = None
    if p is not None and p <= 0:
        p = None

    ranked: list[tuple[float, float]] = []
    for slot in slots or []:
        if not isinstance(slot, dict):
            continue
        try:
            rate = float(slot.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        if min_rate_gbp is not None:
            try:
                if rate + 1e-12 < float(min_rate_gbp):
                    continue
            except (TypeError, ValueError):
                continue
        hours = _slot_hours(slot, tz)
        cap = hours * p if p is not None else hours * 1.0
        if cap <= 0:
            continue
        ranked.append((rate, cap))
    ranked.sort(key=lambda x: -x[0])

    rev = 0.0
    placed = 0.0
    for rate, cap in ranked:
        take = min(remaining, cap)
        if take <= 0:
            continue
        rev += take * rate
        placed += take
        remaining -= take
        if remaining <= 1e-12:
            break
    eff = (rev / placed) if placed > 1e-12 else None
    return {
        "revenue_gbp": round(rev, 4),
        "kwh": round(placed, 3),
        "eff_gbp": round(eff, 4) if eff is not None else None,
        "p_export_kw": round(p, 3) if p is not None else None,
    }


def evaluate_forward_export(
    *,
    export_past_slots: list | None,
    export_today_all_slots: list | None,
    export_tomorrow_slots: list | None,
    horizon_ok: bool,
    prefer_negative_arbitrage: bool = False,
    prefer_hold_for_horizon_deficit: bool = False,
    spill_tomorrow_kwh: float = 0.0,
    headroom_tight: bool = False,
    spill_risk: bool = False,
    min_past_slots: int = 2,
    min_tomorrow_slots: int = 2,
    peak_start: str = "16:00",
    peak_end: str = "19:00",
    local_tz: Any = None,
    spare_kwh: float | None = None,
    p_export_kw: float | None = None,
    export_remaining: list | None = None,
    min_sell_b_gbp: float | None = None,
    rate_margin_gbp: float = D19_RATE_MARGIN_GBP,
) -> dict[str, Any]:
    """D19 rev 44: expected £ through tomorrow 4–7pm pipe vs tonight remaining.

    Hold if tomorrow effective £/kWh beats tonight (slots ≥ min_sell_B) by
    ≥ rate_margin (default 1.5p). Not max-vs-average. Not 24h average.
    prefer_hold_for_horizon_deficit is ignored (D26 no longer freezes D19).
    """
    from zoneinfo import ZoneInfo

    tz = local_tz or ZoneInfo("Europe/London")
    today_all = list(export_today_all_slots or export_past_slots or [])
    tom = list(export_tomorrow_slots or [])
    today_peak = filter_slots_peak_band(
        today_all, peak_start=peak_start, peak_end=peak_end, local_tz=tz
    )
    tom_peak = filter_slots_peak_band(
        tom, peak_start=peak_start, peak_end=peak_end, local_tz=tz
    )

    def _vals(slots: list) -> list[float]:
        out: list[float] = []
        for s in slots:
            try:
                out.append(float(s.get("gbp_per_kwh")))
            except (TypeError, ValueError):
                continue
        return out

    past_vals = _vals(today_peak)
    tom_vals = _vals(tom_peak)
    baseline_source = "expected_gbp"
    past_avg = (sum(past_vals) / len(past_vals)) if past_vals else None
    tom_max = max(tom_vals) if tom_vals else None
    tom_avg = (sum(tom_vals) / len(tom_vals)) if tom_vals else None

    try:
        spare = max(0.0, float(spare_kwh or 0.0))
    except (TypeError, ValueError):
        spare = 0.0
    try:
        p_kw = float(p_export_kw) if p_export_kw is not None else None
    except (TypeError, ValueError):
        p_kw = None
    if p_kw is not None and p_kw <= 0:
        p_kw = None
    hours = peak_band_hours(peak_start, peak_end)
    peak_pipe = (p_kw * hours) if p_kw is not None else None
    kwh_cmp = (
        min(spare, float(peak_pipe))
        if peak_pipe is not None and spare > 0
        else 0.0
    )

    tonight_slots = list(export_remaining) if export_remaining is not None else []
    tonight = expected_export_revenue_gbp(
        tonight_slots,
        kwh_cmp,
        p_kw,
        min_rate_gbp=min_sell_b_gbp,
        local_tz=tz,
    )
    tomorrow = expected_export_revenue_gbp(
        tom_peak,
        kwh_cmp,
        p_kw,
        min_rate_gbp=None,
        local_tz=tz,
    )
    tonight_eff = tonight.get("eff_gbp")
    tom_eff = tomorrow.get("eff_gbp")
    try:
        margin_need = float(rate_margin_gbp)
    except (TypeError, ValueError):
        margin_need = D19_RATE_MARGIN_GBP

    inputs_ok = (
        p_kw is not None
        and kwh_cmp + 1e-12 >= 0.5
        and len(tom_vals) >= min_tomorrow_slots
    )
    if tonight_eff is None and (tonight.get("kwh") or 0) < 0.5:
        # Cannot sell tonight — banking is free if tomorrow can take the kWh
        better = bool(inputs_ok and tom_eff is not None)
    else:
        better = bool(
            inputs_ok
            and tonight_eff is not None
            and tom_eff is not None
            and float(tom_eff) > float(tonight_eff) + margin_need
        )
    margin = (
        round(float(tom_eff) - float(tonight_eff), 4)
        if better and tom_eff is not None and tonight_eff is not None
        else 0.0
    )

    spill_force = bool(
        float(spill_tomorrow_kwh or 0.0) >= 1.0
        and (headroom_tight or spill_risk)
    )

    d19_candidate = bool(better and not prefer_negative_arbitrage)
    prefer = d19_candidate
    if not inputs_ok:
        reason = "comparison_inputs_missing"
    elif prefer_negative_arbitrage:
        reason = "d18_wins"
    elif prefer:
        reason = "hold_for_tomorrow_export"
    else:
        reason = "tomorrow_not_better"

    return {
        "prefer_hold_for_better_export": prefer,
        "forward_export_mode": prefer,
        "d19_candidate": d19_candidate,
        "tomorrow_export_known": bool(len(tom_vals) >= min_tomorrow_slots),
        "export_avg_past_gbp": round(past_avg, 4) if past_avg is not None else None,
        "export_max_tomorrow_gbp": round(tom_max, 4) if tom_max is not None else None,
        "export_avg_tomorrow_gbp": round(tom_avg, 4) if tom_avg is not None else None,
        "export_past_slots_n": len(past_vals),
        "export_tomorrow_slots_n": len(tom_vals),
        "baseline_source": baseline_source,
        "peak_band_start": str(peak_start)[:5],
        "peak_band_end": str(peak_end)[:5],
        "margin_gbp": margin,
        "rate_margin_gbp": round(margin_need, 4),
        "kwh_compared": round(kwh_cmp, 3),
        "peak_pipe_kwh": round(peak_pipe, 3) if peak_pipe is not None else None,
        "tonight_revenue_gbp": tonight.get("revenue_gbp"),
        "tomorrow_peak_revenue_gbp": tomorrow.get("revenue_gbp"),
        "tonight_eff_gbp": tonight_eff,
        "tomorrow_eff_gbp": tom_eff,
        "threshold": "tomorrow_eff > tonight_eff + 1.5p",
        "spill_force_sell": spill_force,
        "horizon_ok": bool(horizon_ok),
        "blocked_by_d18": bool(prefer_negative_arbitrage),
        "blocked_by_d26": False,
        "reason": reason,
    }


def peak_band_hours(peak_start: str = "16:00", peak_end: str = "19:00") -> float:
    """Length of the peak band in hours. Default 16:00–19:00 = 3.0."""
    start_m = _hhmm_minutes(peak_start)
    end_m = _hhmm_minutes(peak_end)
    if start_m is None:
        start_m = 16 * 60
    if end_m is None:
        end_m = 19 * 60
    if end_m <= start_m:
        return 3.0
    return (end_m - start_m) / 60.0


def _slot_hours(slot: dict[str, Any], tz: Any) -> float:
    """Duration of one export slot in hours (default half-hour)."""
    start_m = _slot_local_start_minutes(slot, tz)
    end_raw = slot.get("end")
    end_m = None
    if end_raw:
        text = str(end_raw)
        if "T" in text:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=tz)
                local = dt.astimezone(tz)
                end_m = local.hour * 60 + local.minute
            except (TypeError, ValueError):
                end_m = None
        else:
            end_m = _hhmm_minutes(text)
    if start_m is not None and end_m is not None and end_m > start_m:
        hours = (end_m - start_m) / 60.0
        if 0 < hours <= 2.0:
            return hours
    return 0.5


def evaluate_split_sell(
    *,
    d19_candidate: bool,
    prefer_negative_arbitrage: bool = False,
    prefer_hold_for_horizon_deficit: bool = False,
    spare_kwh: float = 0.0,
    spill_tomorrow_kwh: float = 0.0,
    p_export_kw: float | None = None,
    export_remaining: list | None = None,
    today_peak_avg_gbp: float | None = None,
    min_sell_b_gbp: float | None = None,
    peak_start: str = "16:00",
    peak_end: str = "19:00",
    min_sell_kwh: float = 0.5,
    local_tz: Any = None,
) -> dict[str, Any]:
    """D25: sell only the overflow that cannot wait; hold the rest.

    sell_tonight = min(good remaining capacity,
                       max(spill_tomorrow, spare − tomorrow 4–7pm pipe))
    Good remaining = today's leftover export HH at or above today's 4–7pm
    average (and never below min_sell_B). Thin 15–17p leftovers are unused.
    """
    from zoneinfo import ZoneInfo

    tz = local_tz or ZoneInfo("Europe/London")
    reasons: list[str] = []
    spare = max(0.0, float(spare_kwh or 0.0))
    spill = max(0.0, float(spill_tomorrow_kwh or 0.0))

    try:
        p_kw = float(p_export_kw) if p_export_kw is not None else None
    except (TypeError, ValueError):
        p_kw = None
    if p_kw is not None and p_kw <= 0:
        p_kw = None

    hours = peak_band_hours(peak_start, peak_end)
    peak_pipe = round(p_kw * hours, 3) if p_kw is not None else None
    undeliverable = (
        max(0.0, spare - float(peak_pipe)) if peak_pipe is not None else 0.0
    )
    must_sell = min(spare, max(spill, undeliverable)) if spare > 0 else 0.0

    floor_cands: list[float] = []
    if today_peak_avg_gbp is not None:
        try:
            floor_cands.append(float(today_peak_avg_gbp))
        except (TypeError, ValueError):
            pass
    if min_sell_b_gbp is not None:
        try:
            floor_cands.append(float(min_sell_b_gbp))
        except (TypeError, ValueError):
            pass
    good_floor = max(floor_cands) if floor_cands else None

    good_n = 0
    good_hours = 0.0
    if good_floor is not None:
        for slot in export_remaining or []:
            if not isinstance(slot, dict):
                continue
            try:
                rate = float(slot.get("gbp_per_kwh"))
            except (TypeError, ValueError):
                continue
            if rate + 1e-12 < good_floor:
                continue
            good_n += 1
            good_hours += _slot_hours(slot, tz)
    good_capacity = (
        round(good_hours * p_kw, 3) if p_kw is not None and good_n > 0 else 0.0
    )

    if prefer_negative_arbitrage:
        reasons.append("d18_wins")
    if not d19_candidate:
        reasons.append("not_d19_candidate")
    if p_kw is None:
        reasons.append("export_power_unknown")
    if today_peak_avg_gbp is None:
        reasons.append("today_peak_avg_unknown")
    if good_n <= 0:
        reasons.append("no_good_remaining_slots")
    if must_sell + 1e-12 < float(min_sell_kwh):
        reasons.append("must_sell_too_small")

    sell_tonight = 0.0
    if (
        d19_candidate
        and not prefer_negative_arbitrage
        and p_kw is not None
        and good_floor is not None
        and good_capacity > 0
        and must_sell + 1e-12 >= float(min_sell_kwh)
    ):
        sell_tonight = min(good_capacity, must_sell)
        if sell_tonight + 1e-12 < float(min_sell_kwh):
            sell_tonight = 0.0

    prefer = sell_tonight + 1e-12 >= float(min_sell_kwh)
    if prefer:
        reason = "split_sell_tonight"
    else:
        reason = "|".join(reasons) or "inactive"

    return {
        "prefer_split_sell": prefer,
        "sell_tonight_kwh": round(sell_tonight, 2),
        "must_sell_kwh": round(must_sell, 2),
        "spill_tomorrow_kwh": round(spill, 2),
        "undeliverable_kwh": round(undeliverable, 2),
        "peak_pipe_kwh": round(peak_pipe, 2) if peak_pipe is not None else None,
        "peak_band_hours": round(hours, 3),
        "good_floor_gbp": round(good_floor, 4) if good_floor is not None else None,
        "good_slots_n": good_n,
        "good_capacity_kwh": round(good_capacity, 2),
        "spare_kwh": round(spare, 2),
        "p_export_kw": round(p_kw, 3) if p_kw is not None else None,
        "reason": reason,
    }


def format_split_why(split: dict[str, Any] | None, fwd: dict[str, Any] | None = None) -> str:
    """One/two-sentence why for a D25 sized export."""
    split = split or {}
    fwd = fwd or {}
    sell = float(split.get("sell_tonight_kwh") or 0.0)
    floor = split.get("good_floor_gbp")
    if floor is None:
        floor = fwd.get("export_avg_past_gbp")
    tom = fwd.get("export_max_tomorrow_gbp")
    spill = float(split.get("spill_tomorrow_kwh") or 0.0)
    undel = float(split.get("undeliverable_kwh") or 0.0)
    pipe = split.get("peak_pipe_kwh")
    floor_s = f"{float(floor)*100:.1f}p" if floor is not None else "today's 4–7pm average"
    tom_s = (
        f"tomorrow's better 4–7pm peak ({float(tom)*100:.1f}p)"
        if tom is not None
        else "tomorrow's better 4–7pm peak"
    )
    if spill + 1e-12 >= undel and spill >= 0.5:
        cause = f"tomorrow spill ~{spill:.1f} kWh"
    elif pipe is not None:
        cause = (
            f"spare is ~{undel:.1f} kWh above tomorrow's 4–7pm pipe "
            f"({float(pipe):.1f} kWh)"
        )
    else:
        cause = "kWh that cannot wait for tomorrow evening"
    return (
        f"Sell ~{sell:.1f} kWh tonight at remaining rates at or above "
        f"{floor_s}; hold the rest for {tom_s}. Tonight's slice is {cause}."
    )


def evaluate_horizon_hole_charge(
    *,
    reserve_active: bool,
    horizon_deficit_kwh: float = 0.0,
    prefer_negative_arbitrage: bool = False,
    tomorrow_refill: dict[str, Any] | None = None,
    energy_now_kwh: float | None = None,
    capacity_kwh: float | None = None,
    headroom_kwh: float | None = None,
    min_charge_kwh: float = 0.5,
    allow_non_negative: bool = False,
) -> dict[str, Any]:
    """D26/D28: charge the forward hole. D26 requires tomorrow import ≤ 0.
    D28 (allow_non_negative) sizes a peri-bridge fill; planner still applies
    the house-need 15p-vs-peak gate before writing a window.
    """
    tr = tomorrow_refill or {}
    try:
        deficit = max(0.0, float(horizon_deficit_kwh or 0.0))
    except (TypeError, ValueError):
        deficit = 0.0
    includes_neg = bool(tr.get("includes_negative"))
    try:
        neg_hours = float(tr.get("negative_hours") or 0.0)
    except (TypeError, ValueError):
        neg_hours = 0.0
    try:
        neg_pot = float(
            tr.get("negative_refill_potential_kwh")
            or tr.get("refill_potential_kwh")
            or 0.0
        )
    except (TypeError, ValueError):
        neg_pot = 0.0
    try:
        headroom = float(headroom_kwh) if headroom_kwh is not None else None
    except (TypeError, ValueError):
        headroom = None
    if headroom is None and capacity_kwh is not None and energy_now_kwh is not None:
        try:
            headroom = max(0.0, float(capacity_kwh) - float(energy_now_kwh))
        except (TypeError, ValueError):
            headroom = None

    reasons: list[str] = []
    if not reserve_active:
        reasons.append("no_horizon_reserve")
    if deficit + 1e-12 < float(min_charge_kwh):
        reasons.append("deficit_too_small")
    if prefer_negative_arbitrage:
        reasons.append("d18_refill_covers")
    if not allow_non_negative:
        if not includes_neg:
            reasons.append("no_negative_import_tomorrow")
        if neg_hours < 1.0:
            reasons.append("negative_hours<1")

    charge_kwh = 0.0
    if not reasons:
        caps = [deficit]
        # D26 is sized to the negative-import pot. D28 fills toward 100%
        # from cheapest house-need slots; do not cap that fill by ≤0p hours.
        if not allow_non_negative and neg_pot > 0:
            caps.append(neg_pot)
        if headroom is not None:
            caps.append(max(0.0, headroom))
        charge_kwh = min(caps) if caps else 0.0
        if charge_kwh + 1e-12 < float(min_charge_kwh):
            reasons.append("charge_too_small")
            charge_kwh = 0.0

    prefer = charge_kwh + 1e-12 >= float(min_charge_kwh) and not reasons
    return {
        "prefer_charge_horizon_hole": prefer,
        "charge_kwh": round(charge_kwh if prefer else 0.0, 2),
        "deficit_kwh": round(deficit, 2),
        "headroom_kwh": round(headroom, 2) if headroom is not None else None,
        "negative_hours": round(neg_hours, 3),
        "blockers": reasons,
        "reason": "charge_horizon_hole" if prefer else ("|".join(reasons) or "inactive"),
        "intent": "house_need",
        "day": "tomorrow",
    }


def _parse_slot_dt(raw: Any) -> datetime | None:
    s = str(raw or "")
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _slot_day_label(slot: dict[str, Any], now: datetime) -> str:
    tagged = str(slot.get("day") or "").strip().lower()
    if tagged in ("today", "tomorrow"):
        return tagged
    dt = _parse_slot_dt(slot.get("start"))
    if dt is None:
        return "tomorrow"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=now.tzinfo) if now.tzinfo else dt
    try:
        local = dt.astimezone(now.tzinfo) if now.tzinfo else dt
    except Exception:
        local = dt
    if local.date() > now.date():
        return "tomorrow"
    return "today"


def _slot_clock_m(slot: dict[str, Any], key: str) -> int | None:
    raw = slot.get(key)
    dt = _parse_slot_dt(raw)
    if dt is not None:
        return dt.hour * 60 + dt.minute
    return minutes_from_hhmm(raw)


def _overlaps_charge_peak(start_m: int, end_m: int) -> bool:
    ps = minutes_from_hhmm(CHARGE_PEAK_START) or 16 * 60
    pe = minutes_from_hhmm(CHARGE_PEAK_END) or 20 * 60
    if end_m <= start_m:
        end_m = start_m + 30
    return start_m < pe and end_m > ps


def shortfall_fill_rate(rate: float) -> bool:
    """Positive import strictly below 5p. ≤0 is the paid path, not this one."""
    try:
        r = float(rate)
    except (TypeError, ValueError):
        return False
    return 1e-12 < r < SHORTFALL_FILL_BELOW_GBP - 1e-12


def house_need_rate_ok(
    rate: float,
    *,
    peak_import_gbp: float = 0.40,
    min_spread_gbp: float = 0.15,
) -> bool:
    if rate <= 0:
        return True
    return (float(peak_import_gbp) - float(rate)) + 1e-12 >= float(min_spread_gbp)


def iter_buy_slots(
    slots: list[dict[str, Any]] | None,
    *,
    now: datetime,
    exclude_peak: bool = True,
) -> list[dict[str, Any]]:
    """Normalise today/tomorrow import slots for D29 (skip 16:00–20:00)."""
    now_m = now.hour * 60 + now.minute
    out: list[dict[str, Any]] = []
    for s in slots or []:
        if not isinstance(s, dict):
            continue
        try:
            rate = float(s.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        s_m = _slot_clock_m(s, "start")
        e_m = _slot_clock_m(s, "end")
        if s_m is None:
            continue
        if e_m is None or e_m <= s_m:
            e_m = s_m + 30
        day = _slot_day_label(s, now)
        if exclude_peak and _overlaps_charge_peak(s_m, e_m):
            continue
        if day == "today" and e_m <= now_m:
            continue
        out.append(
            {
                "start_m": s_m,
                "end_m": e_m,
                "rate": rate,
                "day": day,
                "start": s.get("start"),
                "end": s.get("end"),
            }
        )
    out.sort(key=lambda x: (0 if x["day"] == "today" else 1, x["start_m"], x["rate"]))
    return out


def load_kwh_until(
    profile_kwh: list[float] | None,
    *,
    now_slot: int,
    until_slot: int,
    scale: float = 1.0,
    wrap_midnight: bool = False,
) -> float | None:
    """Sum scaled HH load from now_slot to until_slot (exclusive)."""
    if not profile_kwh or len(profile_kwh) != _SLOTS:
        return None
    now_slot = max(0, min(_SLOTS, int(now_slot)))
    until_slot = max(0, min(_SLOTS, int(until_slot)))
    if wrap_midnight:
        return float(scale) * (
            sum(profile_kwh[now_slot:]) + sum(profile_kwh[:until_slot])
        )
    if until_slot <= now_slot:
        return 0.0
    return float(scale) * sum(profile_kwh[now_slot:until_slot])


def live_agile_peak_import_gbp(
    import_remaining_today: list[dict[str, Any]] | None,
    import_tomorrow: list[dict[str, Any]] | None,
    *,
    now: datetime | None = None,
    fallback: float = 0.40,
) -> float:
    """Max remaining-today + tomorrow 16:00–20:00 Agile import (not the helper)."""
    now = now or datetime.now()
    now_m = now.hour * 60 + now.minute
    rates: list[float] = []
    for s in list(import_remaining_today or []) + list(import_tomorrow or []):
        if not isinstance(s, dict):
            continue
        try:
            rate = float(s.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        s_m = _slot_clock_m(s, "start")
        e_m = _slot_clock_m(s, "end")
        if s_m is None:
            continue
        if e_m is None or e_m <= s_m:
            e_m = s_m + 30
        if not _overlaps_charge_peak(s_m, e_m):
            continue
        day = _slot_day_label(s, now)
        if day == "today" and e_m <= now_m:
            continue
        rates.append(rate)
    if not rates:
        try:
            return float(fallback)
        except (TypeError, ValueError):
            return 0.40
    return max(rates)


def hours_until_start_m(
    now_m: int,
    start_m: int | None,
    *,
    wrap_midnight: bool = True,
) -> float | None:
    """Hours from now_m to start_m. Wrap when the start is tomorrow."""
    if start_m is None:
        return None
    try:
        now_i = int(now_m)
        start_i = int(start_m)
    except (TypeError, ValueError):
        return None
    if start_i < now_i and wrap_midnight:
        return max(0.0, (24 * 60 - now_i + start_i) / 60.0)
    return max(0.0, (start_i - now_i) / 60.0)


def mean_recent_load_w(
    rows: list[dict[str, Any]] | None,
    *,
    now: datetime | None = None,
    hours: float = 2.0,
) -> float | None:
    """Mean house/load W over the last ``hours`` from HA history rows."""
    if not rows or hours <= 0:
        return None
    now = now or datetime.now()
    if now.tzinfo is None:
        cutoff = now - timedelta(hours=float(hours))
        now_naive = True
    else:
        cutoff = now - timedelta(hours=float(hours))
        now_naive = False
    vals: list[float] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = row.get("last_changed") or row.get("last_updated") or row.get("timestamp")
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if now_naive and dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        elif (not now_naive) and dt.tzinfo is None:
            dt = dt.replace(tzinfo=now.tzinfo)
        if dt < cutoff:
            continue
        try:
            w = float(row.get("state"))
        except (TypeError, ValueError):
            continue
        if w >= 0:
            vals.append(w)
    if not vals:
        return None
    return sum(vals) / len(vals)


def observe_live_drain_kw(
    *,
    soc_drop_pct: float | None = None,
    elapsed_h: float | None = None,
    capacity_kwh: float = 32.0,
    house_load_w: float | None = None,
    instant_load_w: float | None = None,
) -> dict[str, Any]:
    """Live pack drain in kW.

    1. SOC drop since the last plan (≥ 10 min) while discharging
    2. Else recent house-load W
    3. Else instant load W
    Missing live → ``live_drain_kw`` is None (caller keeps smear).
    """
    live_kw = None
    source = None
    try:
        elapsed = float(elapsed_h) if elapsed_h is not None else None
    except (TypeError, ValueError):
        elapsed = None
    if (
        soc_drop_pct is not None
        and elapsed is not None
        and elapsed >= (LIVE_DRAIN_MIN_S / 3600.0)
    ):
        try:
            drop = float(soc_drop_pct)
            cap = float(capacity_kwh or 32.0) or 32.0
        except (TypeError, ValueError):
            drop = 0.0
            cap = 32.0
        if drop > 0:
            live_kw = (drop / 100.0) * cap / elapsed
            source = "soc_drop"
    if live_kw is None:
        for raw, label in ((house_load_w, "house_w"), (instant_load_w, "instant_w")):
            if raw is None:
                continue
            try:
                w = float(raw)
            except (TypeError, ValueError):
                continue
            if w >= 0:
                live_kw = w / 1000.0
                source = label
                break
    return {
        "live_drain_kw": None if live_kw is None else round(float(live_kw), 4),
        "source": source,
    }


def continuing_house_drain_kw(
    *,
    house_load_w: float | None = None,
    instant_load_w: float | None = None,
) -> dict[str, Any]:
    """Continuing house drain for D30 live_hold / too_late.

    Take the larger of the 2h mean and instant load. A 10–30 min SOC-drop
    burst (oven, car, etc.) must not be projected across the wait to the
    next ≤0 window — that path filled 100% at 18p on 19 Sep 20:01.
    """
    best = None
    source = None
    for raw, label in ((house_load_w, "house_w"), (instant_load_w, "instant_w")):
        if raw is None:
            continue
        try:
            w = float(raw)
        except (TypeError, ValueError):
            continue
        if w < 0:
            continue
        kw = w / 1000.0
        if best is None or kw > best:
            best = kw
            source = label
    return {
        "live_drain_kw": None if best is None else round(float(best), 4),
        "source": source,
    }


def drain_until_refill_starts_kwh(
    *,
    remaining_today_kwh: float = 0.0,
    overnight_after_midnight_kwh: float | None = None,
    overnight_use_kwh: float = 0.0,
    first_refill_start_m: int | None = None,
    profile_kwh: list[float] | None = None,
    planned_pv_remaining_kwh: float = 0.0,
    live_drain_kw: float | None = None,
    now_m: int | None = None,
) -> float:
    """Net kWh that leaves the pack before tomorrow's refill window starts.

    Remaining-today load + midnight→refill, minus remaining planned PV.
    Do not treat the overnight estimate alone as the until-cheap reserve —
    evening house use still comes from the pack.

    When live drain is present, take max(smear, live×hours) so a quiet-night
    smear / PV credit cannot oversell the runway to the cheap window.
    """
    try:
        rem = max(0.0, float(remaining_today_kwh or 0.0))
    except (TypeError, ValueError):
        rem = 0.0
    try:
        pv = max(0.0, float(planned_pv_remaining_kwh or 0.0))
    except (TypeError, ValueError):
        pv = 0.0
    try:
        start = int(first_refill_start_m) if first_refill_start_m is not None else None
    except (TypeError, ValueError):
        start = None
    if start is not None and start <= 0:
        smear = max(0.0, rem - pv)
    else:
        after: float | None = None
        if start is not None:
            hh = load_kwh_until(
                profile_kwh, now_slot=0, until_slot=max(0, start // 30), scale=1.0
            )
            if hh is not None:
                after = hh
        if after is None:
            after = overnight_after_midnight_kwh
            if after is None:
                after = overnight_use_kwh
        try:
            after_f = max(0.0, float(after or 0.0))
        except (TypeError, ValueError):
            after_f = 0.0
        smear = max(0.0, rem + after_f - pv)
    live = None
    if live_drain_kw is not None and now_m is not None:
        hours = hours_until_start_m(int(now_m), start, wrap_midnight=True)
        if hours is not None:
            try:
                live = max(0.0, float(live_drain_kw) * hours)
            except (TypeError, ValueError):
                live = None
    if live is None:
        return smear
    return max(smear, live)


def project_energy_until_cheap(
    *,
    energy_now_kwh: float,
    planned_pv_remaining_kwh: float,
    load_remaining_today_kwh: float,
    overnight_use_kwh: float,
    hours_left_today: float,
    next_day: str,
    next_start_m: int | None,
    now_m: int,
    profile_kwh: list[float] | None = None,
    now_slot: int | None = None,
    overnight_after_midnight_kwh: float | None = None,
    recharge_at_horizon: bool = True,
) -> dict[str, Any]:
    """Project pack kWh at the next cheap window using planned expected PV."""
    energy = max(0.0, float(energy_now_kwh or 0.0))
    pv = max(0.0, float(planned_pv_remaining_kwh or 0.0))
    load = max(0.0, float(load_remaining_today_kwh or 0.0))
    overnight = max(0.0, float(overnight_use_kwh or 0.0))
    hours_left = max(0.25, float(hours_left_today or 0.0))
    ns = int(now_slot) if now_slot is not None else max(0, min(_SLOTS - 1, int(now_m) // 30))
    if next_day == "today" and next_start_m is not None:
        hours_until = max(0.0, (int(next_start_m) - int(now_m)) / 60.0)
        frac = min(1.0, hours_until / hours_left)
        until_slot = max(0, min(_SLOTS, int(next_start_m) // 30))
        hh_load = load_kwh_until(
            profile_kwh, now_slot=ns, until_slot=until_slot, scale=1.0
        )
        load_use = hh_load if hh_load is not None else load * frac
        projected = energy + pv * frac - load_use
        path = "later_today_hh" if hh_load is not None else "later_today"
    else:
        after_mid = overnight_after_midnight_kwh
        if next_start_m is not None and int(next_start_m) <= 0:
            # Real midnight recharge: trough is at 00:00 (no post-midnight
            # drain yet). Dummy 00:00 (Agile still unpublished) is only a
            # decision point — keep the overnight drain.
            if recharge_at_horizon:
                after_mid = 0.0
            elif after_mid is None:
                after_mid = overnight
        elif next_start_m is not None:
            until_slot = max(0, min(_SLOTS, int(next_start_m) // 30))
            hh_am = load_kwh_until(
                profile_kwh, now_slot=0, until_slot=until_slot, scale=1.0
            )
            if hh_am is not None:
                after_mid = hh_am
            elif after_mid is None:
                after_mid = overnight
        if after_mid is None:
            after_mid = overnight
        projected = energy + pv - load - float(after_mid or 0.0)
        path = "through_overnight"
    return {
        "projected_kwh": round(projected, 3),
        "path": path,
        "planned_pv_used_kwh": round(pv, 3),
    }


def evaluate_agile_buy_bridge(
    *,
    weather_bridge_active: bool,
    energy_now_kwh: float,
    capacity_kwh: float,
    hard_min_soc_pct: float,
    post_export_buffer_soc_pct: float,
    overnight_use_kwh: float,
    planned_pv_remaining_kwh: float | None,
    load_remaining_today_kwh: float | None,
    hours_left_today: float,
    p10_deficit_kwh: float = 0.0,
    import_remaining_today: list[dict[str, Any]] | None = None,
    import_tomorrow: list[dict[str, Any]] | None = None,
    peak_import_gbp: float = 0.40,
    min_spread_gbp: float = 0.15,
    p_charge_kw: float | None = None,
    now: datetime | None = None,
    min_charge_kwh: float = 0.5,
    profile_kwh: list[float] | None = None,
    now_slot: int | None = None,
    overnight_after_midnight_kwh: float | None = None,
    live_drain_kw: float | None = None,
) -> dict[str, Any]:
    """D29: cover-first weather-bridge buy + paid-to-import fill.

    Cover is decided before a later-today ≤0 fill. Import ≤ 0 always fills
    toward 100% (need = headroom, not p10_deficit). A 15p-vs-peak slot
    covers the shortage only — it must not fill the pack.

    Rev 65–66: a positive import strictly below 5p fills headroom only when
    the weather-bridge has a material p10 hole (>0.5 kWh) AND no ≤0 price
    is published. If any ≤0 price is known, that is the charge: the cheapest
    one (a tie keeps the sooner slot). On a long-term PV shortfall a ≤0
    charge always applies — it is the cheapest fill, and a negative price
    is income. Exactly 5.0p and 8p do not fill. House-need, not buy-to-sell.
    A floor slice still runs if the pack would hit 20% before that window.

    When live drain says the pack still clears 20% until the next ≤0
    window, hold (do not 15p-cover / soonest-buy). Live breach or
    already-at-20% still soonest-buys. Missing live → smear unchanged.
    """
    now = now or datetime.now()
    now_m = now.hour * 60 + now.minute
    cap = float(capacity_kwh or 0.0) or 32.0
    energy = max(0.0, float(energy_now_kwh or 0.0))
    headroom = max(0.0, cap - energy)
    hard_min_soc_pct = clamp_hard_min_soc_pct(hard_min_soc_pct)
    try:
        buf_pct = float(post_export_buffer_soc_pct)
    except (TypeError, ValueError):
        buf_pct = 3.0
    day_floor = cap * ((hard_min_soc_pct + buf_pct) / 100.0)
    trip_kwh = cap * (BMS_TRIP_SOC_PCT / 100.0)
    try:
        p10_def = max(0.0, float(p10_deficit_kwh or 0.0))
    except (TypeError, ValueError):
        p10_def = 0.0
    try:
        planned_pv = float(planned_pv_remaining_kwh) if planned_pv_remaining_kwh is not None else 0.0
    except (TypeError, ValueError):
        planned_pv = 0.0
    planned_pv = max(0.0, planned_pv)
    today_slots = list(import_remaining_today or [])
    tom_slots = list(import_tomorrow or [])
    tomorrow_known = len(tom_slots) >= AGILE_TOMORROW_MIN_SLOTS
    combined = []
    for s in today_slots:
        row = dict(s)
        row.setdefault("day", "today")
        combined.append(row)
    for s in tom_slots:
        row = dict(s)
        row.setdefault("day", "tomorrow")
        combined.append(row)
    parsed = iter_buy_slots(combined, now=now, exclude_peak=True)
    try:
        peak_f = float(peak_import_gbp)
    except (TypeError, ValueError):
        peak_f = 0.40
    qualifying = [
        s
        for s in parsed
        if house_need_rate_ok(
            s["rate"],
            peak_import_gbp=peak_f,
            min_spread_gbp=min_spread_gbp,
        )
    ]
    today_qual = [s for s in qualifying if s["day"] == "today"]
    tom_qual = [s for s in qualifying if s["day"] == "tomorrow"]
    next_q = qualifying[0] if qualifying else None
    if not tomorrow_known:
        next_day = "today" if now_m < 16 * 60 + 5 else "tomorrow"
        next_start = 16 * 60 + 5 if next_day == "today" else 0
    elif next_q is not None:
        next_day = str(next_q["day"])
        next_start = int(next_q["start_m"])
    else:
        next_day = "tomorrow"
        next_start = None

    overnight_drain = overnight_after_midnight_kwh
    if overnight_drain is None:
        overnight_drain = overnight_use_kwh
    # Dummy 16:05 / 00:00 horizons are decision points, not recharges.
    dummy_horizon = not tomorrow_known
    proj = project_energy_until_cheap(
        energy_now_kwh=energy,
        planned_pv_remaining_kwh=planned_pv,
        load_remaining_today_kwh=float(load_remaining_today_kwh or 0.0),
        overnight_use_kwh=float(overnight_drain or 0.0),
        hours_left_today=hours_left_today,
        next_day=next_day,
        next_start_m=next_start,
        now_m=now_m,
        profile_kwh=profile_kwh,
        now_slot=now_slot,
        overnight_after_midnight_kwh=overnight_after_midnight_kwh,
        recharge_at_horizon=not dummy_horizon,
    )
    cover_gap = max(
        0.0, day_floor + COVER_BUFFER_KWH - float(proj["projected_kwh"])
    )
    cover_ok = cover_gap + 1e-12 < float(min_charge_kwh)

    zeros = [s for s in parsed if float(s["rate"]) <= 0]
    today_zero = [s for s in zeros if s["day"] == "today"]
    tom_zero = [s for s in zeros if s["day"] == "tomorrow"]
    best_today_zero = min(today_zero, key=lambda x: x["rate"]) if today_zero else None
    best_tom_zero = min(tom_zero, key=lambda x: x["rate"]) if tom_zero else None

    try:
        live_kw = float(live_drain_kw) if live_drain_kw is not None else None
        if live_kw is not None and live_kw < 0:
            live_kw = None
    except (TypeError, ValueError):
        live_kw = None
    live_hours = None
    live_trough_kwh = None
    live_hold = False
    live_target_m = None
    if live_kw is not None:
        if today_zero:
            live_target_m = int(today_zero[0]["start_m"])
            live_hours = hours_until_start_m(now_m, live_target_m, wrap_midnight=False)
        if live_hours is None and tom_zero:
            live_target_m = int(tom_zero[0]["start_m"])
            live_hours = hours_until_start_m(now_m, live_target_m, wrap_midnight=True)
        if live_hours is not None:
            live_trough_kwh = energy - live_kw * float(live_hours)
            live_hold = energy + 1e-12 > trip_kwh and live_trough_kwh + 1e-12 >= trip_kwh
    live_breach = (
        live_trough_kwh is not None
        and energy + 1e-12 > trip_kwh
        and live_trough_kwh + 1e-12 < trip_kwh
    )
    # Live runway to the next ≤0 (today or tomorrow) still clears 20% —
    # do not 15p-cover / soonest-buy. 19 Sep 20:01 had tonight ≤0 at 23:00
    # and still inherited a 100% fill onto 15–18p because today_zero
    # used to skip this gate.
    if live_hold and (today_zero or tom_zero):
        cover_gap = 0.0
        cover_ok = True

    # Cheapest published ≤0 wins by any amount. A tie keeps today (sooner).
    # The old 1.5p cushion left a dearer today ≤0 in front of a cheaper one.
    later_cheaper_zero = bool(
        best_today_zero is not None
        and best_tom_zero is not None
        and float(best_tom_zero["rate"]) + 1e-12 < float(best_today_zero["rate"])
    )
    today_best_zero = bool(best_today_zero is not None and not later_cheaper_zero)

    sub5 = [s for s in parsed if shortfall_fill_rate(s["rate"])]
    today_sub5 = [s for s in sub5 if s["day"] == "today"]
    tom_sub5 = [s for s in sub5 if s["day"] == "tomorrow"]
    best_today_sub5 = min(today_sub5, key=lambda x: x["rate"]) if today_sub5 else None
    best_tom_sub5 = min(tom_sub5, key=lambda x: x["rate"]) if tom_sub5 else None
    later_cheaper_sub5 = bool(
        best_today_sub5 is not None
        and best_tom_sub5 is not None
        and float(best_tom_sub5["rate"]) + 1e-12 < float(best_today_sub5["rate"])
    )
    today_best_sub5 = bool(best_today_sub5 is not None and not later_cheaper_sub5)
    # Positive sub-5p is only the fill when nothing ≤0 is published.
    material_shortfall = bool(
        weather_bridge_active and p10_def > HORIZON_DEFICIT_MATERIAL_KWH + 1e-12
    )
    shortfall_possible = bool(material_shortfall and not zeros and (today_sub5 or tom_sub5))

    fill_bridge = False
    shortfall_fill = False
    pending_shortfall_fill = False
    charge_kwh = 0.0
    window_day = None
    reason = "inactive"
    blockers: list[str] = []
    pending_tomorrow_fill = False
    fill_need = headroom  # paid-to-import: fill toward 100%, never above headroom
    if cover_gap + 1e-12 >= float(min_charge_kwh) and weather_bridge_active:
        # Known ≤0 beats every positive price, including a sub-5p cluster.
        # The cheapest ≤0 is the fill. If that window is tomorrow and a
        # today slot is still needed to stay above 20%, cover-slice now and
        # keep the ≤0 fill pending — do not fill the pack at the dearer price.
        if today_best_zero and best_today_zero is not None:
            fill_bridge = True
            charge_kwh = fill_need
            window_day = "today"
            reason = "fill_at_best_cheap"
            pending_tomorrow_fill = bool(tom_zero)
        elif best_tom_zero is not None and (later_cheaper_zero or not today_zero):
            if today_qual:
                charge_kwh = min(headroom, cover_gap)
                window_day = "today"
                reason = "cover_until_next_cheap"
                pending_tomorrow_fill = True
            else:
                fill_bridge = True
                charge_kwh = fill_need
                window_day = "tomorrow"
                reason = "wait_fill_tomorrow_cheap"
        elif shortfall_possible and today_best_sub5:
            fill_bridge = True
            shortfall_fill = True
            charge_kwh = fill_need
            window_day = "today"
            reason = "fill_shortfall_below_5p"
        elif today_qual:
            charge_kwh = min(headroom, cover_gap)
            window_day = "today"
            reason = "cover_until_next_cheap"
            pending_tomorrow_fill = bool(tom_zero)
            if shortfall_possible and tom_sub5 and not today_best_sub5:
                pending_tomorrow_fill = True
                pending_shortfall_fill = True
        elif shortfall_possible and best_tom_sub5 is not None:
            fill_bridge = True
            shortfall_fill = True
            charge_kwh = fill_need
            window_day = "tomorrow"
            reason = "fill_shortfall_below_5p"
        elif tom_qual or parsed:
            charge_kwh = min(headroom, cover_gap)
            window_day = "tomorrow"
            reason = "cover_until_next_cheap"
        else:
            blockers.append("no_buy_slot")
            charge_kwh = 0.0
            reason = "cover_needed_no_slot"
    elif today_best_zero and best_today_zero is not None:
        fill_bridge = True
        charge_kwh = fill_need
        window_day = "today"
        reason = "fill_at_best_cheap"
        pending_tomorrow_fill = bool(tom_zero)
    elif best_tom_zero is not None:
        fill_bridge = True
        charge_kwh = fill_need
        window_day = "tomorrow"
        reason = "wait_fill_tomorrow_cheap"
    elif shortfall_possible and today_best_sub5:
        fill_bridge = True
        shortfall_fill = True
        charge_kwh = fill_need
        window_day = "today"
        reason = "fill_shortfall_below_5p"
    elif shortfall_possible and best_tom_sub5 is not None:
        fill_bridge = True
        shortfall_fill = True
        charge_kwh = fill_need
        window_day = "tomorrow"
        reason = "fill_shortfall_below_5p"
    elif weather_bridge_active:
        reason = "wait_planned_pv_covers"
        blockers.append("cover_ok")
    else:
        blockers.append("no_weather_bridge")
        reason = "no_weather_bridge"

    # D30: never let the trough drop through 20%.
    later = None
    if tom_qual:
        later = tom_qual[0]
    elif tom_zero:
        later = tom_zero[0]
    next_is_today = bool(next_q is not None and str(next_q["day"]) == "today")
    if next_is_today and later is not None:
        bms_proj = project_energy_until_cheap(
            energy_now_kwh=energy,
            planned_pv_remaining_kwh=planned_pv,
            load_remaining_today_kwh=float(load_remaining_today_kwh or 0.0),
            overnight_use_kwh=float(overnight_drain or 0.0),
            hours_left_today=hours_left_today,
            next_day="tomorrow",
            next_start_m=int(later["start_m"]),
            now_m=now_m,
            profile_kwh=profile_kwh,
            now_slot=now_slot,
            overnight_after_midnight_kwh=overnight_after_midnight_kwh,
            recharge_at_horizon=True,
        )
        bms_path = "until_later_recharge"
    elif next_is_today or (not weather_bridge_active) or reason == "cover_needed_no_slot":
        # Morning + unpublished Agile: cover already walks to the 16:05
        # decision point. Projecting through overnight here books a paid
        # BMS slice while PV is still rising (Tue 22 Sep 08:26 @ 30p).
        # After 16:05 the dummy horizon is overnight — keep that path.
        if (
            dummy_horizon
            and now_m < 16 * 60 + 5
            and weather_bridge_active
            and reason == "wait_planned_pv_covers"
        ):
            bms_proj = proj
            bms_path = "same_as_cover_unpublished_morning"
        else:
            bms_proj = project_energy_until_cheap(
                energy_now_kwh=energy,
                planned_pv_remaining_kwh=planned_pv,
                load_remaining_today_kwh=float(load_remaining_today_kwh or 0.0),
                overnight_use_kwh=float(overnight_drain or 0.0),
                hours_left_today=hours_left_today,
                next_day="tomorrow",
                next_start_m=None,
                now_m=now_m,
                profile_kwh=profile_kwh,
                now_slot=now_slot,
                overnight_after_midnight_kwh=overnight_after_midnight_kwh,
                recharge_at_horizon=False,
            )
            bms_path = "through_overnight_no_later_buy"
    else:
        bms_proj = proj
        bms_path = str(proj.get("path") or "same_as_cover")
    try:
        bms_trough = float(bms_proj.get("projected_kwh") or 0.0)
    except (TypeError, ValueError):
        bms_trough = 0.0
    bms_need = max(0.0, day_floor + COVER_BUFFER_KWH - bms_trough)
    too_late = energy + 1e-12 <= trip_kwh or live_breach
    if live_hold:
        bms_trough = max(bms_trough, float(live_trough_kwh))
        bms_need = 0.0
        too_late = False
    elif live_breach and live_trough_kwh is not None:
        # Size the D30 slice from the live trough, not the smear (often 0
        # remaining-today after 20:00) and never inherit fill-to-100.
        bms_need = max(
            bms_need,
            max(0.0, day_floor + COVER_BUFFER_KWH - float(live_trough_kwh)),
        )
    if not too_late and not live_hold:
        # Compare against the next slot that can actually add energy, not
        # the 16:05 dummy horizon used when tomorrow Agile is incomplete.
        if next_q is not None:
            proj_to_q = project_energy_until_cheap(
                energy_now_kwh=energy,
                planned_pv_remaining_kwh=planned_pv,
                load_remaining_today_kwh=float(load_remaining_today_kwh or 0.0),
                overnight_use_kwh=float(overnight_drain or 0.0),
                hours_left_today=hours_left_today,
                next_day=str(next_q["day"]),
                next_start_m=int(next_q["start_m"]),
                now_m=now_m,
                profile_kwh=profile_kwh,
                now_slot=now_slot,
                overnight_after_midnight_kwh=overnight_after_midnight_kwh,
                recharge_at_horizon=True,
            )
            try:
                if float(proj_to_q.get("projected_kwh") or 0.0) + 1e-12 < trip_kwh:
                    too_late = True
            except (TypeError, ValueError):
                pass
        else:
            try:
                if float(proj.get("projected_kwh") or 0.0) + 1e-12 < trip_kwh:
                    too_late = True
            except (TypeError, ValueError):
                pass
    bms_emergency = bool(
        too_late or bms_need + 1e-12 >= float(min_charge_kwh)
    )
    allow_any_rate = False
    if (
        bms_emergency
        and fill_bridge
        and not too_late
        and charge_kwh + 1e-12 >= bms_need
    ):
        bms_emergency = False
    if bms_emergency:
        slice_kwh = min(headroom, max(bms_need, float(min_charge_kwh)))
        # too_late / allow_any_rate is a floor slice, not a weather-bridge
        # 100% fill pulled forward onto 18p hours.
        was_tomorrow_shortfall = bool(
            pending_shortfall_fill or (shortfall_fill and window_day == "tomorrow")
        )
        charge_kwh = slice_kwh if too_late else max(charge_kwh, slice_kwh)
        fill_bridge = False
        shortfall_fill = False
        if was_tomorrow_shortfall:
            pending_tomorrow_fill = True
            pending_shortfall_fill = True
        else:
            pending_tomorrow_fill = bool(tom_zero)
            pending_shortfall_fill = False
        if too_late:
            allow_any_rate = True
            if today_qual or today_slots or any(s.get("day") == "today" for s in parsed):
                window_day = "today"
            elif tom_qual or parsed:
                window_day = "tomorrow"
            else:
                window_day = "today"
            reason = "bms_floor_before_cheap"
        elif reason in (
            "wait_planned_pv_covers",
            "no_weather_bridge",
            "cover_needed_no_slot",
            "inactive",
            "charge_too_small",
        ) or not weather_bridge_active:
            allow_any_rate = not bool(today_qual or tom_qual)
            if today_qual or (allow_any_rate and today_slots):
                window_day = "today"
            elif tom_qual or parsed:
                window_day = "tomorrow"
            else:
                window_day = "today"
            reason = "bms_floor_overnight"
        blockers = [
            b
            for b in blockers
            if b not in ("cover_ok", "no_weather_bridge", "no_buy_slot", "charge_too_small")
        ]

    if charge_kwh + 1e-12 < float(min_charge_kwh):
        charge_kwh = 0.0
        fill_bridge = False
        shortfall_fill = False
        pending_shortfall_fill = False
        pending_tomorrow_fill = False
        bms_emergency = False
        allow_any_rate = False
        if reason in (
            "fill_at_best_cheap",
            "fill_shortfall_below_5p",
            "cover_until_next_cheap",
            "wait_fill_tomorrow_cheap",
            "bms_floor_overnight",
            "bms_floor_before_cheap",
        ):
            reason = "charge_too_small"
            blockers.append("charge_too_small")

    prefer = (
        (weather_bridge_active or bms_emergency or fill_bridge)
        and charge_kwh + 1e-12 >= float(min_charge_kwh)
        and not (reason in ("no_weather_bridge", "cover_needed_no_slot"))
    )
    next_rate = None
    if next_q is not None:
        next_rate = float(next_q["rate"])
    return {
        "prefer_charge": prefer,
        "charge_kwh": round(charge_kwh if prefer else 0.0, 2),
        "cover_gap_kwh": round(cover_gap, 2),
        "cover_ok": bool(cover_ok),
        "fill_bridge": bool(fill_bridge and prefer),
        "shortfall_fill": bool(shortfall_fill and prefer),
        "pending_shortfall_fill": bool(pending_shortfall_fill and prefer),
        "pending_tomorrow_fill": bool(pending_tomorrow_fill and prefer),
        "later_cheaper_zero": bool(later_cheaper_zero),
        "projected_kwh": proj["projected_kwh"],
        "project_path": proj["path"],
        "planned_pv_remaining_kwh": round(planned_pv, 2),
        "day_floor_kwh": round(day_floor, 2),
        "headroom_kwh": round(headroom, 2),
        "p10_deficit_kwh": round(p10_def, 2),
        "tomorrow_known": bool(tomorrow_known),
        "next_cheap_day": next_day if next_q or not tomorrow_known else None,
        "next_cheap_start_m": next_start,
        "next_cheap_rate": next_rate,
        "window_day": window_day if prefer else None,
        "qualifying_n": len(qualifying),
        "zero_n": len(zeros),
        "reason": reason if prefer else (reason if reason != "inactive" else "|".join(blockers) or "wait"),
        "blockers": blockers,
        "intent": "house_need",
        "p_charge_kw": p_charge_kw,
        "bms_emergency": bool(bms_emergency and prefer),
        "bms_need_kwh": round(bms_need, 2),
        "bms_trough_kwh": round(bms_trough, 2),
        "bms_trip_kwh": round(trip_kwh, 2),
        "bms_too_late": bool(too_late),
        "bms_path": bms_path,
        "allow_any_rate": bool(allow_any_rate and prefer),
        "live_hold": bool(live_hold),
        "extend_cheap": not bool(live_hold),
        "live_drain_kw": None if live_kw is None else round(float(live_kw), 4),
        "live_trough_kwh": None
        if live_trough_kwh is None
        else round(float(live_trough_kwh), 3),
        "live_hours_to_zero": None if live_hours is None else round(float(live_hours), 3),
    }


def apply_d19_d25_to_surplus(
    surplus: dict[str, Any],
    *,
    export_past: list | None = None,
    export_today_all: list | None = None,
    export_tomorrow: list | None = None,
    export_remaining: list | None = None,
    p_export_kw: float | None = None,
    peak_start: str = "16:00",
    peak_end: str = "19:00",
    local_tz: Any = None,
    min_sell_b_gbp: float | None = None,
    import_remaining_today: list | None = None,
    import_tomorrow: list | None = None,
    planned_pv_remaining_kwh: float | None = None,
    p_charge_kw: float | None = None,
    now: datetime | None = None,
    assumed_peak_import_gbp: float | None = None,
    min_charge_spread_gbp: float = 0.15,
    energy_now_kwh: float | None = None,
    capacity_kwh: float | None = None,
    hard_min_soc_pct: float | None = None,
    post_export_buffer_soc_pct: float | None = None,
    live_drain_kw: float | None = None,
) -> dict[str, Any]:
    """Compose D26 / D19 hold vs D25 split flags onto an existing surplus dict."""
    pb = surplus.get("pv_balance") or {}
    d26 = evaluate_horizon_deficit_hold(
        horizon_ok=bool(pb.get("horizon_ok", True)),
        horizon_reason=pb.get("horizon_reason"),
        horizon_deficit_kwh=float(pb.get("horizon_deficit_kwh") or 0.0),
        horizon_weak_days=pb.get("horizon_weak_days"),
        horizon_days_available=pb.get("horizon_days_available"),
    )
    reserve_d26 = bool(d26.get("horizon_reserve_active"))
    prefer_arb = bool(
        surplus.get("prefer_negative_arbitrage") or surplus.get("arbitrage_mode")
    )
    any_surplus = bool(surplus.get("any_surplus_clears"))
    spill_risk = bool(surplus.get("spill_risk") or pb.get("spill_risk"))
    if min_sell_b_gbp is None:
        min_sell_b_gbp = (surplus.get("tranches") or {}).get("min_export_rate_surplus")
    spare = float(
        pb.get("sellable_surplus_kwh") or pb.get("soc_spare_kwh") or 0.0
    )

    fwd = evaluate_forward_export(
        export_past_slots=export_past,
        export_today_all_slots=export_today_all,
        export_tomorrow_slots=export_tomorrow,
        horizon_ok=bool(pb.get("horizon_ok", True)),
        prefer_negative_arbitrage=prefer_arb,
        prefer_hold_for_horizon_deficit=False,
        spill_tomorrow_kwh=float(pb.get("spill_tomorrow_kwh") or 0.0),
        headroom_tight=bool(pb.get("headroom_tight")),
        spill_risk=spill_risk,
        peak_start=peak_start,
        peak_end=peak_end,
        local_tz=local_tz,
        spare_kwh=spare,
        p_export_kw=p_export_kw,
        export_remaining=export_remaining,
        min_sell_b_gbp=min_sell_b_gbp,
    )
    split = evaluate_split_sell(
        d19_candidate=bool(fwd.get("d19_candidate")),
        prefer_negative_arbitrage=prefer_arb,
        prefer_hold_for_horizon_deficit=False,
        spare_kwh=spare,
        spill_tomorrow_kwh=float(pb.get("spill_tomorrow_kwh") or 0.0),
        p_export_kw=p_export_kw,
        export_remaining=export_remaining,
        today_peak_avg_gbp=fwd.get("export_avg_past_gbp"),
        min_sell_b_gbp=min_sell_b_gbp,
        peak_start=peak_start,
        peak_end=peak_end,
        local_tz=local_tz,
    )
    prefer_split = bool(split.get("prefer_split_sell"))
    prefer_hold = bool(fwd.get("d19_candidate")) and not prefer_split

    weather_bridge = bool(
        pb.get("weather_bridge_active")
        or (pb.get("weather_bridge") or {}).get("weather_bridge_active")
    )
    spill_kwh = float(pb.get("spill_tomorrow_kwh") or 0.0)
    try:
        clip_kwh = float(
            pb.get("spill_clip_kwh")
            if pb.get("spill_clip_kwh") is not None
            else (pb.get("sellable_surplus_kwh") or spill_kwh)
        )
    except (TypeError, ValueError):
        clip_kwh = spill_kwh
    if weather_bridge:
        # D28: remainder is not for sale. Sell p10 clip via D25/D17 — not Hold.
        if prefer_split:
            try:
                tonight = float(split.get("sell_tonight_kwh") or 0.0)
            except (TypeError, ValueError):
                tonight = 0.0
            clip = min(tonight, clip_kwh)
            split = dict(split)
            split["sell_tonight_kwh"] = round(clip, 2)
            split["must_sell_kwh"] = round(min(float(split.get("must_sell_kwh") or 0.0), clip_kwh), 2)
            split["weather_bridge_clip_only"] = True
            if clip + 1e-12 < 0.5:
                prefer_split = False
                split["prefer_split_sell"] = False
                split["reason"] = "weather_bridge_no_clip"
        if clip_kwh + 1e-12 >= 0.5:
            prefer_hold = False
            surplus["prefer_export_surplus"] = True
        else:
            prefer_hold = True
            surplus["prefer_export_surplus"] = False
    elif prefer_hold:
        surplus["prefer_export_surplus"] = False
    elif prefer_split:
        surplus["prefer_export_surplus"] = True

    hold_for_empty_reserve = bool(
        (reserve_d26 and spare + 1e-12 < 0.5)
        or (weather_bridge and clip_kwh + 1e-12 < 0.5)
    )
    surplus["prefer_hold_for_horizon_deficit"] = hold_for_empty_reserve
    surplus["weather_bridge_active"] = weather_bridge
    surplus["horizon_reserve_active"] = reserve_d26 or weather_bridge
    surplus["horizon_deficit_hold"] = d26
    surplus["prefer_hold_for_better_export"] = prefer_hold and not weather_bridge
    surplus["forward_export_mode"] = prefer_hold
    surplus["prefer_split_sell"] = prefer_split
    surplus["forward_export"] = fwd
    surplus["split_sell"] = split
    surplus["sell_tonight_kwh"] = split.get("sell_tonight_kwh")
    surplus["export_max_tomorrow_gbp"] = fwd.get("export_max_tomorrow_gbp")
    surplus["export_avg_past_gbp"] = fwd.get("export_avg_past_gbp")

    hole_def = float(pb.get("p10_deficit_kwh") or pb.get("horizon_deficit_kwh") or 0.0)
    hole = evaluate_horizon_hole_charge(
        reserve_active=reserve_d26 or weather_bridge,
        horizon_deficit_kwh=hole_def,
        prefer_negative_arbitrage=prefer_arb,
        tomorrow_refill=surplus.get("tomorrow_refill") or {},
        energy_now_kwh=float(pb.get("morning_energy_kwh") or 0.0),
        capacity_kwh=None,
        headroom_kwh=float(pb.get("headroom_now_kwh") or 0.0),
        allow_non_negative=weather_bridge,
    )
    # Prefer live tomorrow_refill from surplus if packed later
    surplus["horizon_hole_charge"] = hole
    surplus["prefer_charge_horizon_hole"] = bool(hole.get("prefer_charge_horizon_hole"))

    # D29: on a weather-bridge, replace fill-to-100 sizing with cover-until-next-cheap.
    lf = surplus.get("load_forecast") or {}
    tom_imp = import_tomorrow
    if tom_imp is None:
        tom_imp = surplus.get("import_tomorrow") or (
            (surplus.get("tomorrow_refill") or {}).get("slots")
        )
    today_imp = import_remaining_today
    if today_imp is None:
        today_imp = surplus.get("import_remaining_today") or []
    peak_imp = assumed_peak_import_gbp
    if peak_imp is None:
        peak_imp = (surplus.get("tranches") or {}).get("assumed_peak_import_gbp") or 0.40
    try:
        peak_imp_f = float(peak_imp)
    except (TypeError, ValueError):
        peak_imp_f = 0.40
    peak_imp_f = live_agile_peak_import_gbp(
        today_imp, tom_imp, now=now, fallback=peak_imp_f
    )
    planned_pv = planned_pv_remaining_kwh
    if planned_pv is None:
        planned_pv = pb.get("pv_remaining_today_planned_kwh")
    hours_left = lf.get("hours_left_today")
    if hours_left is None:
        hours_left = 8.0
    overnight_use_kwh = lf.get("overnight_after_midnight_kwh")
    if overnight_use_kwh is None:
        overnight_use_kwh = lf.get("overnight_kwh_est")
    try:
        overnight_use_kwh = float(overnight_use_kwh or 0.0)
    except (TypeError, ValueError):
        overnight_use_kwh = 0.0
    if energy_now_kwh is None:
        energy_now_kwh = pb.get("energy_now_kwh")
    if capacity_kwh is None:
        capacity_kwh = surplus.get("capacity_kwh")
    if hard_min_soc_pct is None:
        hard_min_soc_pct = surplus.get("hard_min_soc_pct")
    if post_export_buffer_soc_pct is None:
        post_export_buffer_soc_pct = surplus.get("post_export_buffer_soc_pct")
    agile = evaluate_agile_buy_bridge(
        weather_bridge_active=weather_bridge,
        energy_now_kwh=float(energy_now_kwh or 0.0),
        capacity_kwh=float(capacity_kwh or 0.0) or 32.0,
        hard_min_soc_pct=clamp_hard_min_soc_pct(hard_min_soc_pct),
        post_export_buffer_soc_pct=float(post_export_buffer_soc_pct or 3.0),
        overnight_use_kwh=overnight_use_kwh,
        planned_pv_remaining_kwh=planned_pv,
        load_remaining_today_kwh=float(
            lf.get("remaining_today_kwh")
            or pb.get("load_remaining_today_kwh")
            or 0.0
        ),
        hours_left_today=float(hours_left or 8.0),
        p10_deficit_kwh=float(pb.get("p10_deficit_kwh") or hole_def or 0.0),
        import_remaining_today=list(today_imp or []),
        import_tomorrow=list(tom_imp or []),
        peak_import_gbp=peak_imp_f,
        min_spread_gbp=float(min_charge_spread_gbp or 0.15),
        p_charge_kw=p_charge_kw,
        now=now,
        profile_kwh=lf.get("profile_kwh"),
        now_slot=lf.get("now_slot"),
        overnight_after_midnight_kwh=lf.get("overnight_after_midnight_kwh"),
        live_drain_kw=live_drain_kw
        if live_drain_kw is not None
        else surplus.get("live_drain_kw"),
    )
    surplus["agile_buy"] = agile
    surplus["bms_floor"] = {
        "bms_emergency": bool(agile.get("bms_emergency")),
        "bms_need_kwh": agile.get("bms_need_kwh"),
        "bms_trough_kwh": agile.get("bms_trough_kwh"),
        "bms_trip_kwh": agile.get("bms_trip_kwh"),
        "bms_too_late": bool(agile.get("bms_too_late")),
        "bms_path": agile.get("bms_path"),
        "allow_any_rate": bool(agile.get("allow_any_rate")),
    }
    if weather_bridge:
        hole = dict(hole)
        hole["agile_buy_d29"] = True
        hole["cover_gap_kwh"] = agile.get("cover_gap_kwh")
        hole["cover_ok"] = agile.get("cover_ok")
        hole["fill_bridge"] = agile.get("fill_bridge")
        hole["pending_tomorrow_fill"] = agile.get("pending_tomorrow_fill")
        hole["reason"] = agile.get("reason")
        hole["day"] = agile.get("window_day") or hole.get("day")
        hole["bms_emergency"] = bool(agile.get("bms_emergency"))
        if agile.get("prefer_charge"):
            hole["prefer_charge_horizon_hole"] = True
            hole["charge_kwh"] = agile.get("charge_kwh")
            hole["blockers"] = []
        else:
            hole["prefer_charge_horizon_hole"] = False
            hole["charge_kwh"] = 0.0
            hole["blockers"] = list(agile.get("blockers") or ["d29_wait"])
        surplus["horizon_hole_charge"] = hole
        surplus["prefer_charge_horizon_hole"] = bool(hole.get("prefer_charge_horizon_hole"))
    elif agile.get("bms_emergency") and agile.get("prefer_charge"):
        hole = dict(hole)
        hole["bms_floor_d30"] = True
        hole["bms_emergency"] = True
        hole["prefer_charge_horizon_hole"] = True
        hole["charge_kwh"] = agile.get("charge_kwh")
        hole["day"] = agile.get("window_day") or "today"
        hole["reason"] = agile.get("reason")
        hole["blockers"] = []
        surplus["horizon_hole_charge"] = hole
        surplus["prefer_charge_horizon_hole"] = True
    elif agile.get("fill_bridge") and agile.get("prefer_charge"):
        # Paid-to-import fill even when D28 is off (≤0 always charges).
        hole = dict(hole)
        hole["agile_buy_d29"] = True
        hole["fill_bridge"] = True
        hole["prefer_charge_horizon_hole"] = True
        hole["charge_kwh"] = agile.get("charge_kwh")
        hole["day"] = agile.get("window_day") or "tomorrow"
        hole["reason"] = agile.get("reason")
        hole["blockers"] = []
        surplus["horizon_hole_charge"] = hole
        surplus["prefer_charge_horizon_hole"] = True

    if prefer_arb:
        hint = "export_and_charge_negative_arbitrage"
    elif prefer_split:
        hint = "split_sell_tonight"
    elif weather_bridge and clip_kwh + 1e-12 >= 0.5:
        hint = "export_surplus_today"
    elif weather_bridge and hold_for_empty_reserve:
        hint = "hold_for_horizon_reserve"
    elif weather_bridge and surplus.get("prefer_charge_horizon_hole"):
        hint = "charge_horizon_hole"
    elif prefer_hold and not weather_bridge:
        hint = "hold_for_tomorrow_export"
    elif surplus.get("prefer_export_surplus") or any_surplus:
        hint = "export_surplus_today"
    elif hold_for_empty_reserve:
        hint = "hold_for_horizon_reserve"
    elif surplus.get("prefer_charge_horizon_hole"):
        hint = "charge_horizon_hole"
    elif surplus.get("any_reserve_clears") and float(pb.get("soc_spare_kwh") or 0) >= 0.5:
        hint = "export_if_clears_reserve_gate"
    else:
        hint = "hold"
    surplus["recommended_mode_hint"] = hint
    return surplus


def evaluate_negative_arbitrage(
    *,
    energy_now_kwh: float,
    capacity_kwh: float,
    hard_min_soc_pct: float,
    post_export_buffer_soc_pct: float,
    tomorrow_refill: dict[str, Any] | None,
    horizon_ok: bool,
    prefer_hold_for_horizon_deficit: bool = False,
    weather_bridge_active: bool = False,
    p10_after_refill_ok: bool = False,
    export_remaining: list | None = None,
    p_export_kw: float | None = None,
    min_negative_hours: float = 1.0,
    min_sell_kwh: float = 0.5,
    drain_until_refill_kwh: float = 0.0,
) -> dict[str, Any]:
    """D18: deep-sell tonight + recharge tomorrow when import ≤0."""
    tr = tomorrow_refill or {}
    hard_min_soc_pct = clamp_hard_min_soc_pct(hard_min_soc_pct)
    try:
        buf_pct = float(post_export_buffer_soc_pct)
    except (TypeError, ValueError):
        buf_pct = 3.0
    arb_keep_pct = hard_min_soc_pct + buf_pct
    arb_keep_kwh = capacity_kwh * (arb_keep_pct / 100.0)
    trip_kwh = capacity_kwh * (BMS_TRIP_SOC_PCT / 100.0)
    try:
        drain = max(0.0, float(drain_until_refill_kwh or 0.0))
    except (TypeError, ValueError):
        drain = 0.0
    # D30: do not sell so far that drain until refill starts trips the BMS.
    arb_keep_kwh = max(arb_keep_kwh, trip_kwh + drain)
    if capacity_kwh > 0:
        arb_keep_pct = (arb_keep_kwh / capacity_kwh) * 100.0
    sellable_raw = max(0.0, energy_now_kwh - arb_keep_kwh)

    includes_neg = bool(tr.get("includes_negative"))
    neg_hours = float(tr.get("negative_hours") or 0.0)
    p_chg = tr.get("max_charge_power_kw")
    try:
        p_chg_f = float(p_chg) if p_chg is not None else None
    except (TypeError, ValueError):
        p_chg_f = None
    neg_potential = float(
        tr.get("negative_refill_potential_kwh")
        or tr.get("refill_potential_kwh")
        or 0.0
    )
    # Uncapped potential if only capped field present
    if neg_potential <= 0 and p_chg_f and neg_hours > 0:
        eff = float(tr.get("charge_eff") or ETA_CHARGE)
        neg_potential = neg_hours * p_chg_f * eff

    # Cap sell by how much we can rebuy on negative slots (η already in potential)
    sellable = min(sellable_raw, neg_potential) if neg_potential > 0 else 0.0
    # If potential unknown but negative hours exist, still allow raw (power may be known later)
    if sellable <= 0 and includes_neg and neg_hours >= min_negative_hours and sellable_raw >= min_sell_kwh:
        sellable = sellable_raw

    min_arb = 0.0
    n_export = 0
    max_r = None
    for slot in export_remaining or []:
        try:
            r = float(slot.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        max_r = r if max_r is None else max(max_r, r)
        if r + 1e-12 >= min_arb:
            n_export += 1

    reasons: list[str] = []
    if not includes_neg:
        reasons.append("no_negative_import_tomorrow")
    if neg_hours < min_negative_hours:
        reasons.append(f"negative_hours<{min_negative_hours}")
    if p_chg_f is None or p_chg_f <= 0:
        reasons.append("charge_power_unknown")
    if sellable < min_sell_kwh:
        reasons.append("sellable_too_small")
    if n_export <= 0:
        reasons.append("no_export_slots")
    # ≤0 refill replaces sold kWh. Later-day p10 is the same after that
    # fill — do not block tonight's sell on a weather-bridge when the
    # negative window can restore what we sell.
    can_rebuy_sold = (
        includes_neg
        and neg_hours + 1e-12 >= float(min_negative_hours)
        and neg_potential + 1e-12 >= max(float(min_sell_kwh), min(sellable_raw, sellable))
    )
    if (
        weather_bridge_active
        and not p10_after_refill_ok
        and not can_rebuy_sold
    ):
        reasons.append("p10_after_refill_not_covered")
    if p_export_kw is not None:
        try:
            if float(p_export_kw) <= 0:
                reasons.append("export_power_unknown")
        except (TypeError, ValueError):
            reasons.append("export_power_unknown")

    active = len(reasons) == 0
    return {
        "arbitrage_mode": active,
        "prefer_negative_arbitrage": active,
        "arbitrage_keep_soc_pct": round(arb_keep_pct, 2),
        "arbitrage_keep_kwh": round(arb_keep_kwh, 3),
        "sellable_arbitrage_kwh": round(sellable if active else sellable_raw, 2)
        if active
        else round(max(0.0, sellable_raw if includes_neg else 0.0), 2),
        "sellable_arbitrage_raw_kwh": round(sellable_raw, 2),
        "negative_hours": round(neg_hours, 3),
        "negative_refill_potential_kwh": round(neg_potential, 3),
        "export_slots_clear_arbitrage": n_export,
        "export_max_gbp": max_r,
        "min_export_rate_arbitrage": min_arb,
        "blockers": reasons,
        "reason": "negative_import_arbitrage" if active else ("|".join(reasons) or "inactive"),
    }


def _slot_rate_extrema(slots: list | None) -> tuple[float | None, float | None]:
    lo = hi = None
    for slot in slots or []:
        try:
            r = float(slot.get("gbp_per_kwh"))
        except (TypeError, ValueError, AttributeError):
            continue
        lo = r if lo is None else min(lo, r)
        hi = r if hi is None else max(hi, r)
    return lo, hi


def evaluate_buy_to_sell(
    *,
    export_remaining: list | None = None,
    export_tomorrow: list | None = None,
    import_now_gbp: float | None = None,
    import_tomorrow: list | None = None,
    min_gap_gbp: float = 0.15,
) -> dict[str, Any]:
    """D23: charge spare to export later only when export×η_c×η_d − import ≥ min_gap.

    House-need and D18 refill use different gates — this fact is only the
    buy-to-sell (charge-to-export) spread vs *export*, not vs peak self-use.
    """
    _tlo, today_max = _slot_rate_extrema(export_remaining)
    _nlo, tom_max = _slot_rate_extrema(export_tomorrow)
    exp_cands = [x for x in (today_max, tom_max) if x is not None]
    best_export = max(exp_cands) if exp_cands else None

    tom_min, _thi = _slot_rate_extrema(import_tomorrow)
    imp_cands: list[float] = []
    if import_now_gbp is not None:
        try:
            imp_cands.append(float(import_now_gbp))
        except (TypeError, ValueError):
            pass
    if tom_min is not None:
        imp_cands.append(tom_min)
    cheapest_import = min(imp_cands) if imp_cands else None

    gap = None
    if best_export is not None and cheapest_import is not None:
        # Round trip: 1 AC kWh bought returns η_c×η_d AC kWh at export.
        gap = float(best_export) * ETA_ROUND_TRIP - float(cheapest_import)

    min_gap = float(min_gap_gbp) if min_gap_gbp is not None else 0.15
    reasons: list[str] = []
    if best_export is None:
        reasons.append("export_unknown")
    if cheapest_import is None:
        reasons.append("import_unknown")
    if gap is not None and gap + 1e-12 < min_gap:
        reasons.append(f"gap<{min_gap:.2f}")

    eligible = gap is not None and gap + 1e-12 >= min_gap
    return {
        "min_gap_gbp": round(min_gap, 4),
        "best_export_gbp": round(best_export, 4) if best_export is not None else None,
        "cheapest_import_gbp": (
            round(cheapest_import, 4) if cheapest_import is not None else None
        ),
        "gap_gbp": round(gap, 4) if gap is not None else None,
        "eligible": bool(eligible),
        "reason": "buy_to_sell_gap_ok" if eligible else ("|".join(reasons) or "inactive"),
    }


def build_surplus_economics(
    *,
    energy_now_kwh: float,
    capacity_kwh: float,
    hard_min_soc_pct: float,
    overnight_use_soc_pct: float,
    post_export_buffer_soc_pct: float,
    soc_spare_kwh: float,
    pv_remaining_today_kwh: float | None,
    pv_tomorrow_kwh: float | None,
    assumed_daily_load_kwh: float | None,
    load_power_w_now: float | None,
    hours_left_today: float,
    assumed_peak_import_gbp: float,
    selfuse_weight_eff: float,
    min_export_spread_gbp: float,
    assumed_tomorrow_surplus_export_gbp: float,
    surplus_sell_enabled: bool = True,
    export_remaining: list | None = None,
    export_tomorrow: list | None = None,
    export_past: list | None = None,
    export_today_all: list | None = None,
    history_days: dict[str, float] | None = None,
    ref_date: date | None = None,
    history_daily_mean_kwh: float | None = None,
    history_days_sampled: int = 0,
    history_samples: list[float] | None = None,
    today_used_kwh: float | None = None,
    pv_horizon: dict[str, Any] | None = None,
    tomorrow_refill: dict[str, Any] | None = None,
    p_export_kw: float | None = None,
    power_history_rows: list[dict[str, Any]] | None = None,
    daily_slot_profiles: dict[str, list[float]] | None = None,
    now_slot: int | None = None,
    local_tz: Any = None,
    import_now_gbp: float | None = None,
    import_tomorrow: list | None = None,
    import_remaining_today: list | None = None,
    planned_pv_remaining_kwh: float | None = None,
    p_charge_kw: float | None = None,
    now: datetime | None = None,
    min_charge_spread_gbp: float = 0.15,
    peak_start: str = "16:00",
    peak_end: str = "19:00",
    live_soc_drop_pct: float | None = None,
    live_elapsed_h: float | None = None,
    live_drain_kw: float | None = None,
    import_rates_by_day: dict | None = None,
    load_context: dict | None = None,
) -> dict[str, Any]:
    """Full surplus block for context JSON (facts for sensors / fallback)."""
    load_forecast = estimate_load_forecast(
        overnight_use_soc_pct=overnight_use_soc_pct,
        capacity_kwh=capacity_kwh,
        assumed_daily_load_kwh=assumed_daily_load_kwh,
        load_power_w_now=load_power_w_now,
        hours_left_today=hours_left_today,
        history_days=history_days,
        ref_date=ref_date,
        history_daily_mean_kwh=history_daily_mean_kwh,
        history_days_sampled=history_days_sampled,
        history_samples=history_samples,
        today_used_kwh=today_used_kwh,
        power_history_rows=power_history_rows,
        daily_slot_profiles=daily_slot_profiles,
        now_slot=now_slot,
        local_tz=local_tz,
        import_rates_by_day=import_rates_by_day,
        load_context=load_context,
    )
    now = now or datetime.now()
    now_m = now.hour * 60 + now.minute
    house_w = mean_recent_load_w(power_history_rows, now=now, hours=2.0)
    house_obs = observe_live_drain_kw(
        house_load_w=house_w,
        instant_load_w=load_power_w_now,
    )
    pack_obs = observe_live_drain_kw(
        soc_drop_pct=live_soc_drop_pct,
        elapsed_h=live_elapsed_h,
        capacity_kwh=capacity_kwh,
        house_load_w=house_w,
        instant_load_w=load_power_w_now,
    )
    cont_obs = continuing_house_drain_kw(
        house_load_w=house_w,
        instant_load_w=load_power_w_now,
    )
    # Sell keep uses house W only (SOC drop while exporting includes the sell).
    live_house_drain_kw = house_obs.get("live_drain_kw")
    # D30 live_hold / too_late: continuing house, not a short SOC-drop burst.
    if live_drain_kw is None:
        live_drain_kw = cont_obs.get("live_drain_kw")
    pv_balance = compute_pv_balance(
        energy_now_kwh=energy_now_kwh,
        capacity_kwh=capacity_kwh,
        hard_min_soc_pct=hard_min_soc_pct,
        overnight_use_soc_pct=overnight_use_soc_pct,
        post_export_buffer_soc_pct=post_export_buffer_soc_pct,
        pv_remaining_today_kwh=pv_remaining_today_kwh,
        pv_tomorrow_kwh=pv_tomorrow_kwh,
        load_forecast=load_forecast,
        soc_spare_kwh=soc_spare_kwh,
        pv_horizon=pv_horizon,
    )
    gates = dual_tranche_gates(
        assumed_peak_import_gbp=assumed_peak_import_gbp,
        selfuse_weight_eff=selfuse_weight_eff,
        min_export_spread_gbp=min_export_spread_gbp,
        assumed_tomorrow_surplus_export_gbp=assumed_tomorrow_surplus_export_gbp,
        surplus_sell_enabled=surplus_sell_enabled,
    )

    export_remaining = export_remaining or []
    min_a = gates["min_export_rate_reserve"]
    min_b = gates["min_export_rate_surplus"]
    n_a = n_b = 0
    max_r = None
    for slot in export_remaining:
        try:
            r = float(slot.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        max_r = r if max_r is None else max(max_r, r)
        if r >= min_a:
            n_a += 1
        if r >= min_b:
            n_b += 1

    any_surplus_clears = bool(
        surplus_sell_enabled
        and pv_balance["surplus_mode"]
        and n_b > 0
        and pv_balance["sellable_surplus_kwh"] >= 0.5
    )
    any_reserve_clears = n_a > 0

    # True surplus that clears min_B → prefer sell at best remaining export (D17).
    # (spill_risk is informational; not required once surplus_mode + slots clear.)
    spill_risk = bool(pv_balance.get("spill_risk"))
    prefer_export_surplus = bool(any_surplus_clears)

    # D18 negative-import arbitrage (deeper sell + tomorrow charge)
    arb = evaluate_negative_arbitrage(
        energy_now_kwh=energy_now_kwh,
        capacity_kwh=capacity_kwh,
        hard_min_soc_pct=hard_min_soc_pct,
        post_export_buffer_soc_pct=post_export_buffer_soc_pct,
        tomorrow_refill=tomorrow_refill,
        horizon_ok=bool(pv_balance.get("horizon_ok", True)),
        prefer_hold_for_horizon_deficit=False,
        weather_bridge_active=bool(pv_balance.get("weather_bridge_active")),
        p10_after_refill_ok=bool(pv_balance.get("p10_after_refill_ok") or False),
        export_remaining=export_remaining,
        p_export_kw=p_export_kw,
        drain_until_refill_kwh=drain_until_refill_starts_kwh(
            remaining_today_kwh=float(load_forecast.get("remaining_today_kwh") or 0.0),
            overnight_after_midnight_kwh=load_forecast.get(
                "overnight_after_midnight_kwh"
            ),
            overnight_use_kwh=float(load_forecast.get("overnight_kwh_est") or 0.0),
            first_refill_start_m=(tomorrow_refill or {}).get("first_negative_start_m"),
            profile_kwh=load_forecast.get("profile_kwh"),
            planned_pv_remaining_kwh=float(
                pv_balance.get("pv_remaining_today_planned_kwh")
                or pv_balance.get("pv_remaining_today_kwh")
                or 0.0
            ),
            live_drain_kw=live_house_drain_kw,
            now_m=now_m,
        ),
    )
    prefer_negative_arbitrage = bool(arb.get("prefer_negative_arbitrage"))
    if prefer_negative_arbitrage:
        # Promote sellable / spare for rails using arbitrage depth
        sell_a = float(arb.get("sellable_arbitrage_kwh") or 0.0)
        pv_balance["sellable_arbitrage_kwh"] = sell_a
        pv_balance["arbitrage_keep_kwh"] = arb.get("arbitrage_keep_kwh")
        pv_balance["arbitrage_keep_soc_pct"] = arb.get("arbitrage_keep_soc_pct")
        # Effective sellable for window sizing = max(true surplus, arbitrage)
        base_sell = float(pv_balance.get("sellable_surplus_kwh") or 0.0)
        if sell_a > base_sell:
            pv_balance["sellable_surplus_kwh"] = round(sell_a, 2)
            pv_balance["soc_spare_kwh"] = round(
                max(float(pv_balance.get("soc_spare_kwh") or 0.0), sell_a), 2
            )

    # D23: buy-to-sell (charge spare → export later) needs export−import ≥ 15p
    bts = evaluate_buy_to_sell(
        export_remaining=export_remaining,
        export_tomorrow=export_tomorrow,
        import_now_gbp=import_now_gbp,
        import_tomorrow=import_tomorrow,
        min_gap_gbp=min_charge_spread_gbp,
    )

    out = {
        "load_forecast": load_forecast,
        "pv_balance": pv_balance,
        "tranches": gates,
        "export_slots_clear_reserve_gate": n_a,
        "export_slots_clear_surplus_gate": n_b,
        "export_max_gbp": max_r,
        "any_surplus_clears": any_surplus_clears,
        "any_reserve_clears": any_reserve_clears,
        "prefer_export_surplus": prefer_export_surplus,
        "prefer_negative_arbitrage": prefer_negative_arbitrage,
        "arbitrage_mode": prefer_negative_arbitrage,
        "sellable_arbitrage_kwh": arb.get("sellable_arbitrage_kwh"),
        "arbitrage": arb,
        "buy_to_sell": bts,
        "buy_to_sell_eligible": bool(bts.get("eligible")),
        "spill_risk": spill_risk,
        "tomorrow_refill": tomorrow_refill or {},
        "import_remaining_today": list(import_remaining_today or []),
        "import_tomorrow": list(import_tomorrow or []),
        "capacity_kwh": capacity_kwh,
        "hard_min_soc_pct": hard_min_soc_pct,
        "post_export_buffer_soc_pct": post_export_buffer_soc_pct,
        "energy_now_kwh": energy_now_kwh,
        "live_drain_kw": live_drain_kw,
        "live_house_drain_kw": live_house_drain_kw,
        "soc_drain_kw": pack_obs.get("live_drain_kw"),
        "live_drain_source": cont_obs.get("source") or pack_obs.get("source"),
    }
    # D19 hold vs D25 sized split (spill_force no longer sells the whole pack)
    apply_d19_d25_to_surplus(
        out,
        export_past=export_past,
        export_today_all=export_today_all,
        export_tomorrow=export_tomorrow,
        export_remaining=export_remaining,
        p_export_kw=p_export_kw,
        peak_start=peak_start,
        peak_end=peak_end,
        local_tz=local_tz,
        min_sell_b_gbp=min_b,
        import_remaining_today=import_remaining_today,
        import_tomorrow=import_tomorrow,
        planned_pv_remaining_kwh=planned_pv_remaining_kwh,
        p_charge_kw=p_charge_kw,
        now=now,
        assumed_peak_import_gbp=assumed_peak_import_gbp,
        min_charge_spread_gbp=min_charge_spread_gbp,
        energy_now_kwh=energy_now_kwh,
        capacity_kwh=capacity_kwh,
        hard_min_soc_pct=hard_min_soc_pct,
        post_export_buffer_soc_pct=post_export_buffer_soc_pct,
        live_drain_kw=live_drain_kw,
    )
    return out
