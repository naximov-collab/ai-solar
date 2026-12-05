"""v2 Facts — one 96-slot HH grid for today+tomorrow.

Pure data. No decisions. Shared packager/surplus numbers stay on ``ctx``
so policy can compose the same D-rules without a second HA read.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
SLOTS_PER_DAY = 48
GRID_SLOTS = 96  # typical; DST days are 94 (spring) or 98 (autumn)
DRAIN_FLOOR_PCT = 20.0
HISTORY_CACHE_TTL_S = 30 * 60
NEGATIVE_CACHE_TTL_S = 5 * 60
PV_SCALE_CLIP = (0.50, 1.10)
PV_SCALE_MIN_DAYS = 7
PV_SCALE_LOOKBACK = 14
LEDGER_DEFAULT = Path("/config/ai_solar/forecast_accuracy.json")
COVER_FACTOR = 0.95
LOAD_BIAS_CLIP = (0.70, 1.20)
P10_SCALE_LOOKBACK = 28
P10_SCALE_MIN_DAYS = 14
PV_INTRADAY_BIAS_CLIP = (0.50, 1.50)
PV_INTRADAY_MIN_ELAPSED = 3
PV_BUCKETS = {
    "morning": (6 * 60, 11 * 60),
    "midday": (11 * 60, 15 * 60),
    "afternoon": (15 * 60, 20 * 60),
}
SPREAD_LEAN_LO = 0.35
SPREAD_LEAN_HI = 0.80
SPREAD_LEAN_MIN = 0.90
CLEAR_SKY_SPREAD = 0.50
V2_SAME_WD_ONLY_MIN = 4
V2_DAY_TYPE_SAME = 1.0
V2_DAY_TYPE_LIKE = 0.6
V2_DAY_TYPE_CROSS = 0.2

# Live ctx keys that must exist for a non-blind plan. Tests may satisfy
# pv energy via remaining_today_kwh / tomorrow_kwh; production uses Solcast.
REQUIRED_CTX_KEYS = (
    "battery",
    "battery.soc_pct",
    "battery.energy_kwh",
    "battery.capacity_kwh",
    "pv",
    "rates",
)
_PV_ENERGY_KEYS = (
    "hh",
    "solcast_remaining_today_kwh_planned",
    "solcast_tomorrow_kwh_planned",
    "remaining_today_kwh",
    "tomorrow_kwh",
    "today_kwh",
    "solcast_today_kwh",
)


def _traj():
    """HA package name is trajectory; local pytest uses live_trajectory."""
    try:
        return __import__("ai_solar.trajectory", fromlist=["*"])
    except ImportError:
        try:
            return __import__("trajectory")
        except ImportError:
            return __import__("live_trajectory")


def _f(val: Any, default: float | None = None) -> float | None:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _hhmm(mins: int) -> str:
    mins = int(mins) % (24 * 60)
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _parse_slot_start_m(slot: dict[str, Any]) -> int | None:
    raw = slot.get("start") or slot.get("from")
    if isinstance(raw, (int, float)) and 0 <= raw < 24 * 60:
        return int(raw)
    text = str(slot.get("start") or slot.get("from") or "")
    if "T" in text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            else:
                dt = dt.astimezone(TZ)
            return dt.hour * 60 + dt.minute
        except ValueError:
            return None
    parts = text.replace(".", ":").split(":")
    if len(parts) >= 2:
        try:
            return int(parts[0]) * 60 + int(parts[1])
        except ValueError:
            return None
    return None


def _rate(slot: dict[str, Any]) -> float | None:
    for key in ("gbp_per_kwh", "rate"):
        v = _f(slot.get(key))
        if v is not None:
            return v
    return None


def _nested_get(ctx: dict[str, Any], dotted: str) -> Any:
    cur: Any = ctx
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _pv_energy_present(pv: dict[str, Any]) -> bool:
    if not isinstance(pv, dict):
        return False
    if pv.get("hh"):
        return True
    return any(_f(pv.get(k)) is not None for k in _PV_ENERGY_KEYS if k != "hh")


def validate_ctx(ctx: dict[str, Any]) -> list[str]:
    """Missing live keys. Empty list = ok. Never invent a 0 for a missing PV series."""
    missing: list[str] = []
    if not isinstance(ctx, dict):
        return ["ctx"]
    for key in REQUIRED_CTX_KEYS:
        if _nested_get(ctx, key) is None:
            missing.append(key)
    pv = ctx.get("pv") if isinstance(ctx.get("pv"), dict) else {}
    if not _pv_energy_present(pv):
        missing.append("pv.energy")
    return missing


def _slot_iso_date(slot: dict[str, Any]) -> Any:
    text = str(slot.get("start") or slot.get("from") or "")
    if "T" not in text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        else:
            dt = dt.astimezone(TZ)
        return dt.date()
    except ValueError:
        return None


def _hh_rows(pv: dict[str, Any], key: str) -> list[dict[str, Any]]:
    hh = pv.get("hh") if isinstance(pv.get("hh"), dict) else {}
    rows = hh.get(key) if isinstance(hh, dict) else None
    return [r for r in (rows or []) if isinstance(r, dict)]


def _hh_match(rows: list[dict[str, Any]], local: datetime) -> dict[str, Any] | None:
    want = local.replace(second=0, microsecond=0)
    for row in rows:
        raw = row.get("start") or row.get("period_start")
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            else:
                dt = dt.astimezone(TZ)
        except ValueError:
            continue
        if dt.replace(second=0, microsecond=0) == want:
            return row
    return None


def p10_scale_from_ledger(
    ledger: dict[str, Any] | None,
    site_scale: float,
    *,
    lookback: int = P10_SCALE_LOOKBACK,
    min_days: int = P10_SCALE_MIN_DAYS,
) -> float:
    """10th percentile of actual / (raw × site_scale) over settled days."""
    days = (ledger or {}).get("days") or {}
    ratios: list[float] = []
    scale = max(1e-6, float(site_scale or 1.0))
    for _day, rec in sorted(days.items(), reverse=True):
        if not isinstance(rec, dict):
            continue
        act = _f(rec.get("pv_actual_kwh"))
        raw = _f(rec.get("pv_forecast_raw_kwh")) or _f(rec.get("pv_forecast_kwh"))
        if act is None or raw is None or raw <= 0:
            continue
        ratios.append(float(act) / (float(raw) * scale))
        if len(ratios) >= lookback:
            break
    if len(ratios) < min_days:
        return 1.0
    ratios.sort()
    idx = int(0.10 * (len(ratios) - 1))
    return max(0.0, float(ratios[idx]))


def load_bias_14d(ledger: dict[str, Any] | None) -> float:
    """Σ actual / Σ v2 midnight slot-sum; clip 0.7–1.2. <7 days → 1.0.

    The denominator is only ``load_fc_v2_unbiased_kwh``: the sum of the v2
    expected profile before bias and before the D31 residual. The older
    00:05 key is the v1 full-day figure. Dividing by that, then multiplying
    onto the smaller v2 profile, shrinks a walk that is already low.
    A day without the new key is skipped. Fewer than seven matching days
    leaves the profile unscaled.
    """
    days = (ledger or {}).get("days") or {}
    pairs: list[tuple[float, float]] = []
    for _day, rec in sorted(days.items(), reverse=True):
        if not isinstance(rec, dict) or rec.get("holiday"):
            continue
        act = _f(rec.get("load_actual_kwh"))
        fc = _f(rec.get("load_fc_v2_unbiased_kwh"))
        if act is None or fc is None or fc <= 0:
            continue
        pairs.append((float(act), float(fc)))
        if len(pairs) >= 14:
            break
    if len(pairs) < 7:
        return 1.0
    bias = sum(a for a, _ in pairs) / sum(f for _, f in pairs)
    lo, hi = LOAD_BIAS_CLIP
    return max(lo, min(hi, bias))


def _weighted_items(pairs: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(float(v), float(w)) for v, w in pairs if w > 0]


def _weighted_median(pairs: list[tuple[float, float]]) -> float | None:
    items = _weighted_items(pairs)
    if not items:
        return None
    items.sort(key=lambda x: x[0])
    total = sum(w for _, w in items)
    acc = 0.0
    half = total / 2.0
    for v, w in items:
        acc += w
        if acc >= half:
            return v
    return items[-1][0]


def _weighted_mean(pairs: list[tuple[float, float]]) -> float | None:
    items = _weighted_items(pairs)
    if not items:
        return None
    total = sum(w for _, w in items)
    if total <= 0:
        return None
    return sum(v * w for v, w in items) / total


def _weighted_quantile(pairs: list[tuple[float, float]], q: float) -> float | None:
    """Smallest value at which the cumulative weight reaches ``q`` of the total."""
    items = _weighted_items(pairs)
    if not items:
        return None
    items.sort(key=lambda x: x[0])
    total = sum(w for _, w in items)
    if total <= 0:
        return None
    acc = 0.0
    mark = max(0.0, min(1.0, float(q))) * total
    for v, w in items:
        acc += w
        if acc + 1e-12 >= mark:
            return v
    return items[-1][0]


def _in_season_doy(sample, ref, half_window: int = 45) -> bool:
    delta = abs(sample.timetuple().tm_yday - ref.timetuple().tm_yday)
    if delta > 183:
        delta = 366 - delta
    return delta <= int(half_window)


def _day_type_weight_v2(
    sample_wd: int,
    ref_wd: int,
    *,
    same_wd_n: int,
    same_wd_only_min: int = V2_SAME_WD_ONLY_MIN,
) -> float:
    if same_wd_n >= same_wd_only_min:
        return 1.0 if sample_wd == ref_wd else 0.0
    if sample_wd == ref_wd:
        return V2_DAY_TYPE_SAME
    s_we = sample_wd >= 5
    r_we = ref_wd >= 5
    if s_we == r_we:
        return V2_DAY_TYPE_LIKE
    return V2_DAY_TYPE_CROSS


def v2_hh_profile_for_day(
    slots_by_day: dict | None,
    *,
    ref_day,
    holiday_days: set[str] | None = None,
    season_days: int = 45,
    min_days: int = 3,
    same_wd_only_min: int = V2_SAME_WD_ONLY_MIN,
    rates_by_day: dict | None = None,
    how: str = "mean",
    drop_high: bool = True,
    min_used: int | None = None,
) -> list[float] | None:
    """Per-slot recency × day-type profile. v2 only; v1 unchanged.

    ``how="mean"`` is expected slot energy. ``how="p75"`` is the floor
    path and keeps the highest day. ``how="median"`` remains for comparison.

    Days with a ≤0 half-hour or a sub-5p run are left out of the baseline
    when `rates_by_day` is supplied. One or two ordinary days still return
    a profile; an empty ordinary set keeps the unfiltered sample.
    """
    if not isinstance(slots_by_day, dict) or not slots_by_day:
        return None
    holiday_days = {str(x)[:10] for x in (holiday_days or set())}
    parsed: list[tuple[Any, list[float]]] = []
    for k, slots in slots_by_day.items():
        if hasattr(k, "weekday") and hasattr(k, "isoformat") and not isinstance(k, str):
            d = k
            key = d.isoformat()[:10]
        else:
            key = str(k)[:10]
            try:
                d = datetime.strptime(key, "%Y-%m-%d").date()
            except ValueError:
                continue
        if key in holiday_days or d == ref_day:
            continue
        if not isinstance(slots, (list, tuple)) or len(slots) != SLOTS_PER_DAY:
            continue
        try:
            vec = [max(0.0, float(x or 0.0)) for x in slots]
        except (TypeError, ValueError):
            continue
        if sum(vec) <= 0:
            continue
        if not _in_season_doy(d, ref_day, season_days):
            continue
        parsed.append((d, vec))
    if len(parsed) < 1:
        return None
    allow_thin = False
    if isinstance(rates_by_day, dict) and rates_by_day:
        mark = getattr(_traj(), "day_is_opportunistic", None)
        if mark is not None:
            ordinary = []
            for d, vec in parsed:
                rates = rates_by_day.get(d.isoformat())
                if rates is None:
                    rates = rates_by_day.get(str(d.isoformat())[:10])
                if rates is not None and mark(rates):
                    continue
                ordinary.append((d, vec))
            if ordinary:
                parsed = ordinary
                allow_thin = True
    if len(parsed) < 1:
        return None
    parsed.sort(key=lambda x: sum(x[1]))
    if drop_high and len(parsed) >= 5:
        parsed = parsed[1:-1]
    elif len(parsed) >= 4:
        parsed = parsed[1:]
    ref_wd = ref_day.weekday()
    same_wd_n = sum(1 for d, _ in parsed if d.weekday() == ref_wd)
    per_slot: list[list[tuple[float, float]]] = [[] for _ in range(SLOTS_PER_DAY)]
    used = 0
    for d, slots in parsed:
        age = float(max(0, (ref_day - d).days))
        recency = max(0.1, min(1.0, 0.93 - 0.03 * age))
        w = _day_type_weight_v2(d.weekday(), ref_wd, same_wd_n=same_wd_n, same_wd_only_min=same_wd_only_min) * recency
        if w <= 0:
            continue
        used += 1
        for i in range(SLOTS_PER_DAY):
            per_slot[i].append((slots[i], w))
    if used < 1:
        return None
    if min_used is not None and used < int(min_used):
        return None
    if not allow_thin and used < min(min_days, 2) and used < 2:
        return None
    profile = []
    for i in range(SLOTS_PER_DAY):
        pairs = per_slot[i]
        if how == "p75":
            val = _weighted_quantile(pairs, 0.75)
        elif how == "median":
            val = _weighted_median(pairs)
        else:
            val = _weighted_mean(pairs)
        profile.append(0.0 if val is None else max(0.0, float(val)))
    if sum(profile) < 1.0:
        return None
    return profile


def v2_cheap_uplift_for_day(
    slots_by_day: dict | None,
    rates_by_day: dict | None,
    *,
    ref_day,
    holiday_days: set[str] | None = None,
) -> list[float] | None:
    """Extra kWh per clock slot on cheap days, above the ordinary baseline.

    Applied later only on future half-hours that are themselves ≤0 or
    strictly below 5p. Fewer than two cheap days → no uplift.
    """
    if not isinstance(slots_by_day, dict) or not isinstance(rates_by_day, dict):
        return None
    mark = getattr(_traj(), "day_is_opportunistic", None)
    if mark is None:
        return None
    cheap: dict = {}
    ordinary: dict = {}
    for k, vec in slots_by_day.items():
        key = str(k)[:10]
        rates = rates_by_day.get(key)
        if rates is None:
            rates = rates_by_day.get(k)
        if rates is not None and mark(rates):
            cheap[key] = vec
        else:
            ordinary[key] = vec
    if len(cheap) < 2 or not ordinary:
        return None
    base = v2_hh_profile_for_day(
        ordinary, ref_day=ref_day, holiday_days=holiday_days, rates_by_day=None
    )
    high = v2_hh_profile_for_day(
        cheap, ref_day=ref_day, holiday_days=holiday_days, rates_by_day=None
    )
    if not base or not high or len(base) != len(high):
        return None
    uplift = [max(0.0, float(c) - float(b)) for c, b in zip(high, base)]
    if sum(uplift) < 0.05:
        return None
    return uplift


def bucket_for_minutes(start_m: int) -> str | None:
    m = int(start_m) % (24 * 60)
    for name, (a, b) in PV_BUCKETS.items():
        if a <= m < b:
            return name
    return None


def bucket_sums_from_hh(rows: list[dict[str, Any]] | None) -> dict[str, float]:
    out = {k: 0.0 for k in PV_BUCKETS}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw = row.get("start") or row.get("period_start")
        start_m = None
        if raw is not None:
            start_m = _parse_slot_start_m({"start": raw})
        if start_m is None:
            continue
        name = bucket_for_minutes(start_m)
        if not name:
            continue
        out[name] += _f(row.get("kwh"), 0.0) or 0.0
    return {k: round(v, 3) for k, v in out.items()}


def pv_spread_lean(p50: float | None, p10: float | None, p90: float | None) -> float:
    """Lean expected PV down on high (p90−p10)/p50 days. Cover stays on p10."""
    if p50 is None or p50 <= 0.05 or p10 is None or p90 is None:
        return 1.0
    if p90 < p10:
        return 1.0
    spread = (float(p90) - float(p10)) / float(p50)
    if spread <= SPREAD_LEAN_LO:
        return 1.0
    if spread >= SPREAD_LEAN_HI:
        return SPREAD_LEAN_MIN
    t = (spread - SPREAD_LEAN_LO) / (SPREAD_LEAN_HI - SPREAD_LEAN_LO)
    return 1.0 - (1.0 - SPREAD_LEAN_MIN) * t


def site_scale_by_bucket(
    ledger: dict[str, Any] | None,
    *,
    daily_scale: float,
    lookback: int = PV_SCALE_LOOKBACK,
    min_days: int = PV_SCALE_MIN_DAYS,
    clip: tuple[float, float] = PV_SCALE_CLIP,
) -> dict[str, Any]:
    """Per-bucket Σactual/Σraw. Thin bucket falls back to the daily site scale."""
    days = (ledger or {}).get("days") or {}
    acc: dict[str, list[tuple[float, float]]] = {k: [] for k in PV_BUCKETS}
    for _day, rec in sorted(days.items(), reverse=True):
        if not isinstance(rec, dict):
            continue
        raw_b = rec.get("pv_bucket_raw") if isinstance(rec.get("pv_bucket_raw"), dict) else {}
        act_b = rec.get("pv_bucket_actual") if isinstance(rec.get("pv_bucket_actual"), dict) else {}
        used = False
        for name in PV_BUCKETS:
            a = _f(act_b.get(name))
            r = _f(raw_b.get(name))
            if a is None or r is None or r < 0.3:
                continue
            acc[name].append((float(a), float(r)))
            used = True
        if used and all(len(acc[n]) >= lookback for n in PV_BUCKETS):
            break
    lo, hi = clip
    scales: dict[str, float] = {}
    ns: dict[str, int] = {}
    for name in PV_BUCKETS:
        pairs = acc[name][:lookback]
        ns[name] = len(pairs)
        if len(pairs) < min_days:
            scales[name] = float(daily_scale)
            continue
        scale = sum(a for a, _ in pairs) / sum(r for _, r in pairs)
        scales[name] = max(lo, min(hi, scale))
    return {"scales": scales, "n": ns, "fallback": float(daily_scale)}


def v2_unbiased_for_ledger(extras: dict | None) -> float | None:
    """v2 slot-sum for the midnight bias key. None on a cheap day.

    A cheap day is left out of the new key entirely. Dropping it from the
    old v1-denominator ratio would shrink the walk further.
    """
    box = extras if isinstance(extras, dict) else {}
    if box.get("today_opportunistic"):
        return None
    val = _f(box.get("load_v2_unbiased_kwh"))
    if val is None or val <= 0:
        return None
    return float(val)


def record_v2_load_forecast(
    path: str | Path | None,
    day_iso: str,
    *,
    trigger: str,
    load_fc_kwh: float | None,
    load_fc_remaining_kwh: float | None,
    load_profile_source: str | None,
    load_used_kwh: float | None = None,
    load_fc_v2_unbiased_kwh: float | None = None,
    pv_p50_kwh: float | None = None,
    pv_p10_kwh: float | None = None,
    pv_p90_kwh: float | None = None,
    pv_bucket_raw: dict[str, float] | None = None,
    pv_remaining_kwh: float | None = None,
) -> None:
    """v2-only ledger keys. Does not touch v1 record_forecasts."""
    p = Path(path) if path else LEDGER_DEFAULT
    try:
        raw = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {"days": {}}
    except (OSError, json.JSONDecodeError):
        raw = {"days": {}}
    days = raw.setdefault("days", {})
    if not isinstance(days, dict):
        days = {}
        raw["days"] = days
    rec = dict(days.get(day_iso) or {})
    if load_fc_kwh is not None and str(trigger) == "midnight_arm":
        rec["load_fc_0005_unbiased_kwh"] = round(float(load_fc_kwh), 3)
        rec["load_fc_0005_kwh"] = rec["load_fc_0005_unbiased_kwh"]
    if load_fc_v2_unbiased_kwh is not None and str(trigger) == "midnight_arm":
        rec["load_fc_v2_unbiased_kwh"] = round(float(load_fc_v2_unbiased_kwh), 3)
    if load_fc_remaining_kwh is not None and str(trigger) == "primary_daily":
        rec["load_fc_1605_remaining_kwh"] = round(float(load_fc_remaining_kwh), 3)
        if load_used_kwh is not None:
            rec["load_used_1605_kwh"] = round(float(load_used_kwh), 3)
    if load_profile_source:
        rec["load_profile_source"] = str(load_profile_source)
    if str(trigger) == "midnight_arm":
        if pv_p50_kwh is not None:
            rec["pv_p50_kwh"] = round(float(pv_p50_kwh), 3)
        if pv_p10_kwh is not None:
            rec["pv_p10_kwh"] = round(float(pv_p10_kwh), 3)
        if pv_p90_kwh is not None:
            rec["pv_p90_kwh"] = round(float(pv_p90_kwh), 3)
        if isinstance(pv_bucket_raw, dict) and pv_bucket_raw:
            rec["pv_bucket_raw"] = {k: round(float(v), 3) for k, v in pv_bucket_raw.items() if _f(v) is not None}
    if pv_remaining_kwh is not None and str(trigger) == "extra_solcast_morning":
        rec["pv_fc_0630_remaining_kwh"] = round(float(pv_remaining_kwh), 3)
    days[day_iso] = rec
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(raw, indent=2, default=str), encoding="utf-8")
    except OSError:
        return


def _pv_fallback_total(pv: dict[str, Any], *, today: bool) -> float:
    horizon = pv.get("horizon") or {}
    if today:
        return (
            _f(pv.get("solcast_remaining_today_kwh_planned"))
            or _f(pv.get("remaining_today_kwh"))
            or _f(pv.get("today_kwh"))
            or 0.0
        )
    return (
        _f(pv.get("solcast_tomorrow_kwh_planned"))
        or _f(pv.get("tomorrow_kwh"))
        or _f(horizon.get("day2_kwh"))
        or 0.0
    )


def _p10_fallback_total(pv: dict[str, Any], *, today: bool, planned: float) -> float:
    horizon = pv.get("horizon") or {}
    if today:
        return (
            _f(horizon.get("p10_remaining_today_kwh"))
            or _f(horizon.get("p10_today_kwh"))
            or _f(pv.get("estimate10_remaining_kwh"))
            or planned
        )
    return (
        _f(horizon.get("p10_tomorrow_kwh"))
        or _f(horizon.get("p10_day2_kwh"))
        or _f(pv.get("estimate10_tomorrow_kwh"))
        or planned
    )


@dataclass
class Slot:
    index: int
    start_utc: float
    start_local: str
    day: str
    import_p: float | None = None
    export_p: float | None = None
    pv_exp_kwh: float = 0.0
    pv_p10_kwh: float = 0.0
    load_kwh: float = 0.0
    # Floor path only. None means "same as load_kwh". Never below load_kwh.
    load_high_kwh: float | None = None


@dataclass
class LiveWindow:
    kind: str
    start: str
    end: str
    date: str
    helper_on: bool = False
    target: int | None = None
    keep_soc: int | None = None


@dataclass
class Facts:
    now_iso: str
    today: str
    slots: list[Slot]
    soc_pct: float | None
    energy_kwh: float
    capacity_kwh: float
    p_charge_kw: float
    p_export_kw: float
    soc_valid: bool
    floor_pct: float
    gates: dict[str, Any]
    data_quality: dict[str, Any]
    live_windows: dict[str, Any]
    surplus: dict[str, Any]
    ctx: dict[str, Any]
    trigger: str
    cache_day: str
    fingerprint: str
    extras: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("ctx", None)
        return d


# Open slot plus the next three half-hours, then four half-hours back to the median.
LIVE_LOAD_FULL_HH = 4
LIVE_LOAD_DECAY_HH = 4


def apply_live_load_ceiling(slots: list, now: datetime, watts: float | None) -> None:
    """Raise the next two hours of load when the house is using more than the shape.

    The expected ``load_kwh`` is not rewritten. ``load_high_kwh`` is a ceiling
    for the 20% walk only. A value already stored on the slot (the 75th
    percentile profile) is kept. A quiet reading does not shrink a slot.
    The live reading does not raise tomorrow. The excess fades across the
    following four half-hours so a short spike does not buy the whole afternoon.
    """
    live_hh = 0.0
    try:
        if watts is not None and float(watts) > 0:
            live_hh = float(watts) / 1000.0 * 0.5
    except (TypeError, ValueError):
        live_hh = 0.0
    now_utc = now.timestamp()
    live_i = None
    for i, slot in enumerate(slots):
        try:
            utc = float(getattr(slot, "start_utc"))
        except (TypeError, ValueError):
            continue
        if utc <= now_utc < utc + 1800.0:
            live_i = i
            break
    if live_i is None:
        for i, slot in enumerate(slots):
            try:
                utc = float(getattr(slot, "start_utc"))
            except (TypeError, ValueError):
                continue
            if utc >= now_utc:
                live_i = i
                break
    live_day = str(getattr(slots[live_i], "day", "") or "") if live_i is not None else ""
    for i, slot in enumerate(slots):
        try:
            base = max(0.0, float(getattr(slot, "load_kwh") or 0.0))
        except (TypeError, ValueError):
            base = 0.0
        prior = getattr(slot, "load_high_kwh", None)
        try:
            prior_f = float(prior) if prior is not None else base
        except (TypeError, ValueError):
            prior_f = base
        start = max(base, prior_f)
        same_day = live_i is not None and str(getattr(slot, "day", "") or "") == live_day
        offset = i - live_i if live_i is not None else -1
        weight = 0.0
        if same_day and offset >= 0 and live_hh > start:
            if offset < LIVE_LOAD_FULL_HH:
                weight = 1.0
            elif offset < LIVE_LOAD_FULL_HH + LIVE_LOAD_DECAY_HH:
                step = offset - LIVE_LOAD_FULL_HH + 1
                weight = max(0.0, 1.0 - step / float(LIVE_LOAD_DECAY_HH))
        high = start + max(0.0, live_hh - start) * weight
        slot.load_high_kwh = round(max(start, high), 4)


def slot_index_for(now: datetime) -> int:
    return now.hour * 2 + (1 if now.minute >= 30 else 0)


def _day_start(d, tz=TZ) -> datetime:
    return datetime(d.year, d.month, d.day, 0, 0, tzinfo=tz)


def iter_local_hh(start: datetime, end: datetime):
    """Yield real local HH instants (94/96/98 across a DST fold).

    Step 1800 UTC seconds, not 30 wall-clock minutes — otherwise the
    repeated autumn hour is skipped and the missing spring hour is faked.
    """
    t = start
    end_ts = end.timestamp()
    for _ in range(200):
        if t.timestamp() >= end_ts - 1e-6:
            return
        yield t
        t = datetime.fromtimestamp(t.timestamp() + 1800.0, TZ)


def build_slots(
    ctx: dict[str, Any],
    now: datetime,
    *,
    site_scale: float = 1.0,
    p10_scale: float = 1.0,
    load_bias: float = 1.0,
    bucket_scales: dict[str, float] | None = None,
    meta: dict[str, Any] | None = None,
) -> list[Slot]:
    """Today+tomorrow HH grid on UTC-epoch (C9). 96 typical; 94/98 on DST."""
    today = now.date()
    tom = today + timedelta(days=1)
    rates = ctx.get("rates") or {}
    import_today = list(rates.get("import_remaining_today") or rates.get("import_today") or [])
    import_tom = list(rates.get("tomorrow_import") or [])
    export_today = list(rates.get("export_remaining_today") or rates.get("export_today") or [])
    export_tom = list(rates.get("export_tomorrow") or [])
    pv = ctx.get("pv") or {}
    load = ((ctx.get("surplus") or {}).get("load_forecast") or {})
    profile = [float(x or 0.0) for x in list(load.get("profile_kwh") or [])]
    daily_slots = load.get("daily_slot_profiles")
    if not isinstance(daily_slots, dict):
        daily_slots = (ctx.get("surplus") or {}).get("daily_slot_profiles")
    hol: set[str] = set()
    for src in (load.get("holiday_days"), (ctx.get("surplus") or {}).get("holiday_days")):
        if isinstance(src, (list, tuple, set)):
            hol.update(str(x)[:10] for x in src)
    hist_rates = load.get("import_rates_by_day")
    if not isinstance(hist_rates, dict):
        hist_rates = None
    v2_today = (
        v2_hh_profile_for_day(
            daily_slots, ref_day=today, holiday_days=hol, rates_by_day=hist_rates
        )
        if isinstance(daily_slots, dict)
        else None
    )
    v2_tom = (
        v2_hh_profile_for_day(
            daily_slots, ref_day=tom, holiday_days=hol, rates_by_day=hist_rates
        )
        if isinstance(daily_slots, dict)
        else None
    )
    v2_floor_today = (
        v2_hh_profile_for_day(
            daily_slots,
            ref_day=today,
            holiday_days=hol,
            rates_by_day=hist_rates,
            how="p75",
            drop_high=False,
            min_used=4,
        )
        if isinstance(daily_slots, dict)
        else None
    )
    v2_floor_tom = (
        v2_hh_profile_for_day(
            daily_slots,
            ref_day=tom,
            holiday_days=hol,
            rates_by_day=hist_rates,
            how="p75",
            drop_high=False,
            min_used=4,
        )
        if isinstance(daily_slots, dict)
        else None
    )
    uplift_today = (
        v2_cheap_uplift_for_day(daily_slots, hist_rates, ref_day=today, holiday_days=hol)
        if isinstance(daily_slots, dict) and hist_rates
        else None
    )
    uplift_tom = (
        v2_cheap_uplift_for_day(daily_slots, hist_rates, ref_day=tom, holiday_days=hol)
        if isinstance(daily_slots, dict) and hist_rates
        else None
    )
    used_v2 = bool(v2_today)

    def _map(slots: list, fallback_day: str) -> dict[tuple, float]:
        """Key by ISO date on start; list label only when start has no date."""
        out: dict[tuple, float] = {}
        for s in slots:
            if not isinstance(s, dict):
                continue
            m = _parse_slot_start_m(s)
            r = _rate(s)
            if m is None or r is None:
                continue
            iso = _slot_iso_date(s)
            if iso is not None:
                if iso == today:
                    day_i = 0
                elif iso == tom:
                    day_i = 1
                else:
                    continue
            else:
                tag = str(s.get("day") or fallback_day).lower()
                day_i = 1 if tag in ("tomorrow", "next", "next_day") else (0 if fallback_day == "today" else 1)
            out[(day_i, m)] = r
        return out

    imp: dict[tuple, float] = {}
    imp.update(_map(import_today, "today"))
    imp.update(_map(import_tom, "tomorrow"))
    exp: dict[tuple, float] = {}
    exp.update(_map(export_today, "today"))
    exp.update(_map(export_tom, "tomorrow"))

    tm = _traj()
    allocate_remaining_pv = tm.allocate_remaining_pv
    apply_d31_residual = getattr(tm, "apply_d31_residual", None)

    now_m = now.hour * 60 + now.minute
    now_slot = min(47, now_m // 30)

    def _above(base: list[float] | None, floor: list[float] | None) -> list[float] | None:
        if not base:
            return list(floor) if floor else None
        if not floor or len(floor) != len(base):
            return list(base)
        return [max(float(a or 0.0), float(b or 0.0)) for a, b in zip(base, floor)]

    floor_profile: list[float] | None = None
    floor_tomorrow: list[float] | None = None
    if v2_today:
        profile = list(v2_today)
        shape = list(v2_today)
        if meta is not None:
            meta["load_v2_unbiased_kwh"] = round(sum(profile), 3)
        floor_profile = _above(profile, v2_floor_today)
    else:
        # Recover D22 slow-scale if surplus smeared the HH shape with inday.
        inday = _f(load.get("inday_scale"), 1.0) or 1.0
        if profile and abs(inday - 1.0) > 1e-9:
            profile = [max(0.0, v / inday) for v in profile]
        shape = list(profile)
    # Expected load is the mean profile × load_bias_14d × signed D31.
    # The floor profile is the 75th percentile, raise-only, and a negative
    # residual does not shrink it. Do not rem-calibrate either profile to
    # the v1 surplus remaining_today_kwh or full_day_today_kwh blobs.
    rem_calibrated = False
    tomorrow_profile = list(v2_tom) if v2_tom else list(shape)
    if v2_today:
        floor_tomorrow = _above(tomorrow_profile, v2_floor_tom if v2_tom else floor_profile)
    bias = float(load_bias or 1.0)
    if abs(bias - 1.0) > 1e-9:
        if profile:
            profile = [max(0.0, v * bias) for v in profile]
        if tomorrow_profile:
            tomorrow_profile = [max(0.0, v * bias) for v in tomorrow_profile]
        if floor_profile:
            floor_profile = [max(0.0, v * bias) for v in floor_profile]
        if floor_tomorrow:
            floor_tomorrow = [max(0.0, v * bias) for v in floor_tomorrow]
    if meta is not None and used_v2 and tomorrow_profile:
        meta["load_v2_later_day_kwh"] = round(sum(tomorrow_profile), 3)
    residual = 0.0
    actual_3h = _f(load.get("last_3h_kwh"))
    fc_3h = None
    if profile and now_slot > 0:
        lo = max(0, now_slot - 6)
        fc_3h = sum(profile[lo:now_slot])
    if actual_3h is not None and fc_3h is not None:
        residual_fn = getattr(tm, "d31_residual_from_meter", None)
        if residual_fn is not None:
            residual = float(residual_fn(actual_3h, fc_3h) or 0.0)
        else:
            residual = (float(actual_3h) - float(fc_3h)) / 6.0
    positive_until = _cheap_residual_cut(imp, now_slot) if residual > 0 else None
    if profile and apply_d31_residual is not None:
        profile = apply_d31_residual(
            list(profile),
            now_slot=now_slot,
            residual_kwh_per_hh=residual,
            positive_until_slot=positive_until,
        )
        if floor_profile and residual > 0:
            floor_profile = apply_d31_residual(
                list(floor_profile),
                now_slot=now_slot,
                residual_kwh_per_hh=residual,
                positive_until_slot=positive_until,
            )

    hh_today = _hh_rows(pv, "today")
    hh_tom = _hh_rows(pv, "tomorrow")
    has_hh = bool(hh_today or hh_tom)
    pv_today = _pv_fallback_total(pv, today=True)
    pv_tom = _pv_fallback_total(pv, today=False)
    p10_today = _p10_fallback_total(pv, today=True, planned=pv_today)
    p10_tom = _p10_fallback_total(pv, today=False, planned=pv_tom)
    scale = max(0.0, float(site_scale or 1.0))
    p10_s = max(0.0, float(p10_scale or 1.0))
    bscales = bucket_scales if isinstance(bucket_scales, dict) else {}

    def _scale_for(start_m: int) -> float:
        name = bucket_for_minutes(start_m)
        if name and name in bscales:
            return max(0.0, float(bscales[name]))
        return scale

    etoday = _f(pv.get("pv_etoday_kwh"))
    planned_so_far = 0.0
    elapsed_daylight = 0
    if has_hh and etoday is not None:
        for row in hh_today:
            raw = row.get("start") or row.get("period_start")
            try:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=TZ)
                else:
                    dt = dt.astimezone(TZ)
            except (TypeError, ValueError):
                continue
            if dt.date() != today or dt >= now:
                continue
            row_m = dt.hour * 60 + dt.minute
            planned_so_far += (_f(row.get("kwh"), 0.0) or 0.0) * _scale_for(row_m)
            elapsed_daylight += 1
    intra = 1.0
    if elapsed_daylight >= PV_INTRADAY_MIN_ELAPSED and planned_so_far > 0.05 and etoday is not None:
        lo, hi = PV_INTRADAY_BIAS_CLIP
        intra = max(lo, min(hi, float(etoday) / planned_so_far))

    start = _day_start(today)
    end = _day_start(today + timedelta(days=2))
    slots: list[Slot] = []
    for i, local in enumerate(iter_local_hh(start, end)):
        day = "today" if local.date() == today else "tomorrow"
        start_m = local.hour * 60 + local.minute
        day_i = 0 if day == "today" else 1
        slot_i = min(start_m // 30, max(0, len(profile) - 1)) if profile else start_m // 30
        load_kwh = 0.0
        src = profile if day == "today" else tomorrow_profile
        high_src = floor_profile if day == "today" else floor_tomorrow
        if src and 0 <= slot_i < len(src):
            try:
                load_kwh = float(src[slot_i] or 0.0)
            except (TypeError, ValueError):
                load_kwh = 0.0
        floor_kwh = load_kwh
        if high_src and 0 <= slot_i < len(high_src):
            try:
                floor_kwh = float(high_src[slot_i] or 0.0)
            except (TypeError, ValueError):
                floor_kwh = load_kwh
        up = uplift_today if day == "today" else uplift_tom
        rate_now = imp.get((day_i, start_m))
        cheap_fn = getattr(tm, "future_slot_cheap", None)
        if (
            up
            and local >= now
            and 0 <= slot_i < len(up)
            and cheap_fn is not None
            and cheap_fn(rate_now, start_m)
        ):
            add = float(up[slot_i] or 0.0)
            load_kwh += add
            floor_kwh += add
        floor_kwh = max(load_kwh, floor_kwh)
        hh_src = hh_today if day == "today" else hh_tom
        hit = _hh_match(hh_src, local) if hh_src else None
        if hit is not None:
            raw_kwh = _f(hit.get("kwh"), 0.0) or 0.0
            raw_p10 = _f(hit.get("p10_kwh"), raw_kwh)
            if raw_p10 is None:
                raw_p10 = raw_kwh
            raw_p90 = _f(hit.get("p90_kwh"))
            scale_b = _scale_for(start_m)
            lean = pv_spread_lean(raw_kwh, raw_p10, raw_p90)
            pv_slot = raw_kwh * scale_b * lean
            p10_slot = min(pv_slot, raw_p10 * scale_b * p10_s)
            if day == "today":
                if local + timedelta(minutes=30) <= now:
                    pv_slot = 0.0
                    p10_slot = 0.0
                elif local < now:
                    frac = (local + timedelta(minutes=30) - now).total_seconds() / 1800.0
                    pv_slot *= max(0.0, min(1.0, frac))
                    p10_slot *= max(0.0, min(1.0, frac))
                if local >= now:
                    pv_slot *= intra
                    p10_slot = min(pv_slot, p10_slot * intra)
        else:
            pv_day = pv_today if day == "today" else pv_tom
            p10_day = p10_today if day == "today" else p10_tom
            pv_slot = allocate_remaining_pv(pv_day, now_m=now_m, day=day, start_m=start_m)
            p10_slot = allocate_remaining_pv(p10_day, now_m=now_m, day=day, start_m=start_m)
            p10_slot = min(pv_slot, p10_slot * p10_s)
        slots.append(
            Slot(
                index=i,
                start_utc=local.timestamp(),
                start_local=_hhmm(start_m),
                day=day,
                import_p=imp.get((day_i, start_m)),
                export_p=exp.get((day_i, start_m)),
                pv_exp_kwh=round(max(0.0, pv_slot), 4),
                pv_p10_kwh=round(max(0.0, p10_slot), 4),
                load_kwh=round(max(0.0, load_kwh), 4),
                load_high_kwh=round(max(0.0, floor_kwh), 4),
            )
        )
    if meta is not None:
        meta["load_shape"] = "v2_weighted_mean" if used_v2 else "v1_weighted_mean"
        mark = getattr(tm, "day_is_opportunistic", None)
        if mark is not None:
            today_rates = [imp.get((0, i * 30)) for i in range(SLOTS_PER_DAY)]
            meta["today_opportunistic"] = bool(mark(today_rates))
        meta["pv_bucket_scales"] = dict(bscales)
        meta["site_scale"] = scale
        meta["rem_calibrated"] = rem_calibrated
        meta["d31_residual_kwh_per_hh"] = residual
        meta["d31_positive_until_slot"] = positive_until
        meta["cheap_uplift"] = bool(uplift_today or uplift_tom)
    return slots


def _cheap_residual_cut(imp: dict, now_slot: int) -> int | None:
    """First slot where a positive D31 residual from a cheap window must stop.

    None when the last three hours were not mostly ≤0 or strictly below 5p.
    """
    cheap_fn = getattr(_traj(), "future_slot_cheap", None)
    if cheap_fn is None:
        return None
    seen = 0
    cheap = 0
    for s in range(max(0, int(now_slot) - 6), int(now_slot)):
        rate = imp.get((0, s * 30))
        if rate is None:
            continue
        seen += 1
        if cheap_fn(rate, s * 30):
            cheap += 1
    if seen < 3 or cheap < 3:
        return None
    for s in range(int(now_slot), 48):
        rate = imp.get((0, s * 30))
        if rate is None or not cheap_fn(rate, s * 30):
            return s
    return 48


def _outdoor_at(outdoor: dict, slot: Any) -> float | None:
    try:
        day = datetime.fromtimestamp(float(slot.start_utc), TZ).date().isoformat()
    except (TypeError, ValueError, OSError):
        return None
    bucket = outdoor.get(day)
    if not isinstance(bucket, dict):
        return None
    return _f(bucket.get(str(getattr(slot, "start_local", ""))[:5]))


def _in_heat_clock(slot: Any) -> bool:
    text = str(getattr(slot, "start_local", ""))[:5]
    if len(text) < 4 or ":" not in text:
        return False
    try:
        hour, minute = text.split(":")
        mins = int(hour) * 60 + int(minute)
    except ValueError:
        return False
    return 8 * 60 <= mins < 22 * 60


def _apply_prewindow_heat(
    slots: list,
    lf: dict,
    *,
    energy: float,
    cap: float,
    floor: float,
    now: datetime,
) -> int:
    """Add heating kWh only after the no-heat path has climbed through 45%.

    Once armed, heating stays in the forecast until that path falls below 40%.
    A slow charge that merely touches 40% does not turn the adder on and off.
    Stops at the next ≤0 window. Does not buy energy in order to turn the
    heating on, and does not add a second round after the buy.
    """
    ufh = _f(lf.get("ufh_kwh_per_hh"))
    outdoor = lf.get("outdoor_c")
    if not ufh or ufh <= 0 or not isinstance(outdoor, dict) or not slots:
        return 0
    tm = _traj()
    pre = tm.project(
        slots, energy_kwh=energy, capacity_kwh=cap, floor_pct=floor, now=now, use_p10=False
    )
    zero_i, _ = tm.next_zero_fill(slots, now_utc=now.timestamp())
    path = list(getattr(pre, "path_kwh", None) or [])
    now_utc = now.timestamp()
    added = 0
    armed = False
    arm_kwh = cap * 0.45
    hold_kwh = cap * 0.40
    for i, slot in enumerate(slots):
        if zero_i is not None and i >= zero_i:
            break
        if float(slot.start_utc) + 1.0 < now_utc:
            continue
        start_e = energy if i == 0 else (path[i - 1] if i - 1 < len(path) else energy)
        if float(start_e) + 1e-9 >= arm_kwh:
            armed = True
        elif float(start_e) < hold_kwh - 1e-9:
            armed = False
        if not armed or not _in_heat_clock(slot):
            continue
        temp = _outdoor_at(outdoor, slot)
        if temp is None or temp >= 15.0:
            continue
        slot.load_kwh = round(float(slot.load_kwh) + float(ufh), 4)
        added += 1
    return added


def _stamp_post_fill_heat(
    slots: list,
    lf: dict,
    traj_exp: Any,
    traj_p10: Any,
    *,
    energy: float,
    cap: float,
    floor: float,
    now: datetime,
    project: Any,
) -> None:
    """Heating the free fill turns on stays in the post-fill gap, not the paid buy."""
    ufh = _f(lf.get("ufh_kwh_per_hh"))
    outdoor = lf.get("outdoor_c")
    if not ufh or ufh <= 0 or not isinstance(outdoor, dict) or not slots:
        return
    tm = _traj()
    zero_i, _ = tm.next_zero_fill(slots, now_utc=now.timestamp())
    if zero_i is None:
        return
    saved = [float(s.load_kwh) for s in slots]
    touched = False
    for i, slot in enumerate(slots):
        if i <= zero_i:
            continue
        if not _in_heat_clock(slot):
            continue
        temp = _outdoor_at(outdoor, slot)
        if temp is None or temp >= 15.0:
            continue
        slot.load_kwh = round(float(slot.load_kwh) + float(ufh), 4)
        touched = True
    if not touched:
        return
    try:
        exp2 = project(
            slots, energy_kwh=energy, capacity_kwh=cap, floor_pct=floor, now=now, use_p10=False
        )
        p102 = project(
            slots, energy_kwh=energy, capacity_kwh=cap, floor_pct=floor, now=now, use_p10=True
        )
        traj_exp.post_fill_need_kwh = exp2.post_fill_need_kwh
        traj_p10.post_fill_need_kwh = p102.post_fill_need_kwh
        traj_exp.notes.append("post_fill_includes_heat")
    finally:
        for slot, prev in zip(slots, saved):
            slot.load_kwh = prev


def site_scale_ratio_of_sums(
    ledger: dict[str, Any] | None,
    *,
    lookback: int = PV_SCALE_LOOKBACK,
    min_days: int = PV_SCALE_MIN_DAYS,
    clip: tuple[float, float] = PV_SCALE_CLIP,
) -> dict[str, Any]:
    """D24 display/planning scale from the accuracy ledger — ratio of sums.

    Does not write forecast_accuracy.py. <min_days → 1.0.
    """
    days = (ledger or {}).get("days") or {}
    pairs: list[tuple[float, float]] = []
    for _day, rec in sorted(days.items(), reverse=True):
        if not isinstance(rec, dict):
            continue
        act = _f(rec.get("pv_actual_kwh"))
        raw = _f(rec.get("pv_forecast_raw_kwh"))
        if raw is None:
            raw = _f(rec.get("pv_forecast_kwh"))
        if act is None or raw is None or raw <= 0:
            continue
        pairs.append((float(act), float(raw)))
        if len(pairs) >= lookback:
            break
    lo, hi = clip
    if len(pairs) < min_days:
        return {
            "pv_scale": 1.0,
            "clipped": False,
            "clip_bound": None,
            "n": len(pairs),
            "clip_streak_days": 0,
        }
    scale = sum(a for a, _ in pairs) / sum(r for _, r in pairs)
    clipped = scale < lo - 1e-12 or scale > hi + 1e-12
    bound = lo if scale < lo else (hi if scale > hi else None)
    scale_c = max(lo, min(hi, scale))
    streak = 0
    for _day, rec in sorted(days.items(), reverse=True):
        if not isinstance(rec, dict):
            continue
        act = _f(rec.get("pv_actual_kwh"))
        raw = _f(rec.get("pv_forecast_raw_kwh")) or _f(rec.get("pv_forecast_kwh"))
        if act is None or raw is None or raw <= 0:
            break
        ratio = act / raw
        if bound is None:
            break
        if abs(max(lo, min(hi, ratio)) - bound) < 1e-9 or ratio <= lo or ratio >= hi:
            streak += 1
        else:
            break
    return {
        "pv_scale": round(scale_c, 4),
        "raw_ratio": round(scale, 4),
        "clipped": clipped,
        "clip_bound": bound,
        "n": len(pairs),
        "clip_streak_days": streak,
    }


def load_accuracy_ledger(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else LEDGER_DEFAULT
    try:
        if not p.is_file():
            return {"days": {}}
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {"days": {}}
    except json.JSONDecodeError:
        return {"days": {}}
    except OSError:
        return {"days": {}}


def _horizon_days_unique(
    days: list[dict[str, Any]],
    remaining_today_load: float | None,
) -> list[dict[str, Any]]:
    """One row per offset_days. Offset 0 is today *remaining*, never full-day.

    Live packager/planner can emit two offset-0 rows (remaining + full-day
    both labelled "today remaining"). Summing both inflates D28 load.
    """
    by_off: dict[int, dict[str, Any]] = {}
    for row in days:
        try:
            off = int(row["offset_days"]) if row.get("offset_days") is not None else 0
        except (TypeError, ValueError):
            continue
        prev = by_off.get(off)
        if prev is None:
            by_off[off] = row
            continue
        if off != 0:
            continue
        prev_load = _f(prev.get("load_kwh"))
        cur_load = _f(row.get("load_kwh"))
        if remaining_today_load is not None:
            prev_d = 1e9 if prev_load is None else abs(prev_load - remaining_today_load)
            cur_d = 1e9 if cur_load is None else abs(cur_load - remaining_today_load)
            if cur_d < prev_d:
                by_off[off] = row
        elif cur_load is not None and (prev_load is None or cur_load < prev_load):
            by_off[off] = row
    if remaining_today_load is not None and 0 in by_off:
        chosen = dict(by_off[0])
        load = _f(chosen.get("load_kwh"))
        if load is None or load > remaining_today_load + 0.5:
            chosen["load_kwh"] = remaining_today_load
            by_off[0] = chosen
    return [by_off[k] for k in sorted(by_off)]


def compute_owned_horizon(
    ctx: dict[str, Any],
    *,
    site_scale: float,
    v2_remaining_kwh: float | None = None,
    v2_later_day_kwh: float | None = None,
) -> dict[str, Any]:
    """One horizon object (C5/C6). p10 = Solcast p10 × site_scale once.

    No 75/25 blend. Missing load or missing p10 series → unknown (fail closed).
    ``bad`` = solcast missing. ``ok`` + p10 does not cover → D28 on.
    """
    pv = ctx.get("pv") or {}
    hz = pv.get("horizon") or {}
    raw_days = [d for d in (hz.get("days") or []) if isinstance(d, dict)]
    lf = (ctx.get("surplus") or {}).get("load_forecast") or {}
    rem_load = _f(lf.get("remaining_today_kwh"))
    days = _horizon_days_unique(raw_days, rem_load)
    if v2_remaining_kwh is not None or v2_later_day_kwh is not None:
        stamped: list[dict[str, Any]] = []
        for row in days:
            row = dict(row)
            try:
                off = int(row["offset_days"]) if row.get("offset_days") is not None else 0
            except (TypeError, ValueError):
                off = 0
            if off <= 0 and v2_remaining_kwh is not None:
                row["load_kwh"] = round(max(0.0, float(v2_remaining_kwh)), 3)
            elif off > 0 and v2_later_day_kwh is not None:
                row["load_kwh"] = round(max(0.0, float(v2_later_day_kwh)), 3)
            stamped.append(row)
        days = stamped
    solcast_ok = bool(
        pv.get("tomorrow_kwh") not in (None, "")
        or pv.get("solcast_tomorrow_kwh_planned") not in (None, "")
        or pv.get("ok")
        or (isinstance(pv.get("hh"), dict) and pv["hh"].get("tomorrow"))
    )
    empty = {
        "state": "unknown",
        "p10_deficit_kwh": 0.0,
        "mean_deficit_kwh": 0.0,
        "mean_deficit_2d_kwh": 0.0,
        "p10_net_deficit_kwh": 0.0,
        "mean_net_deficit_kwh": 0.0,
        "p10_kwh": 0.0,
        "mean_kwh": 0.0,
        "load_kwh": 0.0,
        "days": 0,
        "p10_covers": False,
        "mean_covers": False,
        "pv_scale": site_scale,
    }
    if not solcast_ok and not days:
        return {**empty, "state": "bad"}
    if not days:
        # Tomorrow-only pack without a day list: not a D28 hole, not a D17
        # cover. state=ok + p10_covers=false armed a fake weather-bridge.
        # unknown fail-closes the hole; D18/D29/D30 stay on the walk.
        return {
            **empty,
            "state": "unknown",
            "p10_covers": False,
            "mean_covers": False,
            "days": 0,
            "reason": "no_day_rows",
        }

    p10_def = 0.0
    mean_def = 0.0
    mean_def_2d = 0.0
    p10_tot = 0.0
    mean_tot = 0.0
    load_tot = 0.0
    n = 0
    n2 = 0
    missing_load = False
    missing_p10 = False
    for row in days:
        load = _f(row.get("load_kwh"))
        if load is None:
            missing_load = True
            continue
        raw = _f(row.get("raw_kwh"))
        planned = _f(row.get("planned_kwh"))
        if planned is None and raw is not None:
            planned = max(0.0, float(raw) * float(site_scale))
        raw_p10 = _f(row.get("estimate10_kwh"))
        if raw_p10 is None:
            missing_p10 = True
            continue
        # C5: scale ONCE. Ignore packager p10_kwh (may already be scaled + blended).
        p10_use = max(0.0, float(raw_p10) * float(site_scale))
        mean_use = max(0.0, float(planned or 0.0))
        p10_def += max(0.0, load - p10_use)
        hole = max(0.0, load - mean_use)
        mean_def += hole
        if n2 < 2:
            mean_def_2d += hole
            n2 += 1
        p10_tot += p10_use
        mean_tot += mean_use
        load_tot += load
        n += 1

    if missing_load or n == 0 or missing_p10:
        return {**empty, "state": "unknown", "days": n}
    p10_covers = p10_tot + 1e-9 >= load_tot * COVER_FACTOR if load_tot > 0 else True
    mean_covers = mean_tot + 1e-9 >= load_tot * COVER_FACTOR if load_tot > 0 else True
    return {
        "state": "ok",
        "p10_deficit_kwh": round(p10_def, 2),
        "mean_deficit_kwh": round(mean_def, 2),
        "mean_deficit_2d_kwh": round(mean_def_2d, 2),
        "p10_net_deficit_kwh": round(max(0.0, load_tot - p10_tot), 2),
        "mean_net_deficit_kwh": round(max(0.0, load_tot - mean_tot), 2),
        "p10_kwh": round(p10_tot, 2),
        "mean_kwh": round(mean_tot, 2),
        "load_kwh": round(load_tot, 2),
        "days": n,
        "p10_covers": p10_covers,
        "mean_covers": mean_covers,
        "pv_scale": site_scale,
    }


def apply_horizon_override(ctx: dict[str, Any], horizon: dict[str, Any]) -> dict[str, Any]:
    """Rewrite surplus weather-bridge flags from the owned horizon (v2 ctx only).

    C5: D28 is on iff state==ok AND p10 does not cover. unknown/bad fail
    closed (no sell) — they are **not** a fill-toward-100 weather-bridge.
    When owned p10 covers, drop the leftover packager hole-hold soup so
    v2 cannot inherit a fake D28 fill. D29 ``fill_bridge`` and D30 BMS
    stay; D26 hole-charge uses owned mean deficit only.
    Need walk: p10 morning-cut only when mean also misses. A p10-only
    miss on a mean-sunny week still blocks D17 but sizes D30 on expected
    tonight (Aug 18 evening knife-edge).
    """
    sur = dict(ctx.get("surplus") or {})
    pb = dict(sur.get("pv_balance") or {})
    agile = dict(sur.get("agile_buy") or {})
    hole = dict(sur.get("horizon_hole_charge") or {})
    state = str(horizon.get("state") or "unknown")
    p10_covers = bool(horizon.get("p10_covers"))
    try:
        mean_def = float(horizon.get("mean_deficit_kwh") or 0.0)
    except (TypeError, ValueError):
        mean_def = 0.0
    try:
        load_tot = float(horizon.get("load_kwh") or 0.0)
        p10_tot = float(horizon.get("p10_kwh") or 0.0)
        net_p10 = max(0.0, load_tot - p10_tot)
    except (TypeError, ValueError):
        net_p10 = 0.0
    pb["p10_deficit_kwh"] = horizon.get("p10_deficit_kwh")
    pb["p10_net_deficit_kwh"] = horizon.get("p10_net_deficit_kwh", round(net_p10, 2))
    pb["horizon_deficit_kwh"] = horizon.get("mean_deficit_kwh")
    pb["owned_horizon"] = True
    pb["horizon_state"] = state
    bms = bool(agile.get("bms_emergency") or hole.get("bms_emergency"))
    fill_bridge = bool(agile.get("fill_bridge"))
    hint = str(sur.get("recommended_mode_hint") or "")

    if state in ("unknown", "bad"):
        pb["horizon_ok"] = False
        pb["horizon_reason"] = "horizon_unknown" if state == "unknown" else "solcast_missing"
        sur["weather_bridge_active"] = False
        sur["prefer_hold_for_horizon_deficit"] = True
        sur["horizon_reserve_active"] = True
        if not bms:
            sur["prefer_charge_horizon_hole"] = False
        if hint in ("hold_for_horizon_reserve", "hold_for_horizon_deficit", ""):
            sur["recommended_mode_hint"] = "hold_horizon_fail_closed"
    elif state == "ok" and not p10_covers:
        pb["horizon_ok"] = False
        pb["horizon_reason"] = "cloudy_or_deficit_ahead"
        sur["weather_bridge_active"] = True
        sur["prefer_hold_for_horizon_deficit"] = True
        sur["horizon_reserve_active"] = True
    else:
        pb["horizon_ok"] = True
        pb["horizon_reason"] = "horizon_covers_load"
        sur["weather_bridge_active"] = False
        sur["prefer_hold_for_horizon_deficit"] = False
        sur["horizon_reserve_active"] = mean_def >= 0.5
        if not bms and not fill_bridge:
            if mean_def >= 0.5:
                sur["prefer_charge_horizon_hole"] = True
                hole["charge_kwh"] = mean_def
                sur["horizon_hole_charge"] = hole
            else:
                sur["prefer_charge_horizon_hole"] = False
        if hint in ("hold_for_horizon_reserve", "hold_for_horizon_deficit"):
            sur["recommended_mode_hint"] = None

    pb["weather_bridge_active"] = bool(sur.get("weather_bridge_active"))
    sur["pv_balance"] = pb
    if agile:
        sur["agile_buy"] = agile
    ctx["surplus"] = sur
    return ctx


def _data_quality(ctx: dict[str, Any], horizon: dict[str, Any]) -> dict[str, Any]:
    rates = ctx.get("rates") or {}
    batt = ctx.get("battery") or {}
    pv = ctx.get("pv") or {}
    tom_imp = rates.get("tomorrow_import") or []
    tom_exp = rates.get("export_tomorrow") or []
    pv_quality = "ok"
    if not _pv_energy_present(pv):
        pv_quality = "missing"
    elif not (isinstance(pv.get("hh"), dict) and (pv["hh"].get("today") or pv["hh"].get("tomorrow"))):
        pv_quality = "shape_fallback"
    return {
        "agile_tomorrow_complete": bool(len(tom_imp) >= 12 and len(tom_exp) >= 12),
        "agile_import_n": len(tom_imp),
        "agile_export_n": len(tom_exp),
        "solcast_ok": bool(
            pv.get("tomorrow_kwh") not in (None, "")
            or pv.get("solcast_tomorrow_kwh_planned") not in (None, "")
            or pv.get("ok")
        ),
        "soc_valid": bool(batt.get("soc_valid", True)) and not batt.get("soc_deferred"),
        "horizon": horizon,
        "horizon_state": horizon.get("state"),
        "pv": pv_quality,
    }


def cache_lookup_hist(
    cache: dict,
    key: tuple,
    now_mono: float,
    *,
    full_ttl_s: float = HISTORY_CACHE_TTL_S,
    empty_ttl_s: float = NEGATIVE_CACHE_TTL_S,
    allow_empty: bool = False,
):
    """Hit including empty rows when allow_empty (v2 F-24, 5 min)."""
    if not isinstance(cache, dict):
        return None
    ent = cache.get(key)
    if not ent:
        return None
    try:
        ts, rows = ent
        age = float(now_mono) - float(ts)
    except (TypeError, ValueError):
        cache.pop(key, None)
        return None
    ttl = empty_ttl_s if (allow_empty and isinstance(rows, list) and not rows) else full_ttl_s
    if age > float(ttl) or age < 0:
        cache.pop(key, None)
        return None
    if not isinstance(rows, list):
        cache.pop(key, None)
        return None
    if not rows and not allow_empty:
        cache.pop(key, None)
        return None
    return list(rows)


def cache_store_hist(
    cache: dict,
    key: tuple,
    rows: list,
    now_mono: float,
    *,
    allow_empty: bool = False,
) -> None:
    if not isinstance(cache, dict):
        return
    if not rows and not allow_empty:
        return
    cache[key] = (float(now_mono), list(rows or []))


def _gates(ctx: dict[str, Any]) -> dict[str, Any]:
    c = ctx.get("constraints") or {}
    derived = ctx.get("derived") or {}
    return {
        "floor_pct": _f(c.get("soc_floor_pct") or c.get("hard_min_soc_pct"), DRAIN_FLOOR_PCT)
        or DRAIN_FLOOR_PCT,
        "spread_gbp": _f(c.get("min_export_spread_gbp"), 0.15) or 0.15,
        "peak_import_gbp": _f(c.get("assumed_peak_import_gbp"), 0.40) or 0.40,
        "kill_on": bool((derived.get("gates") or {}).get("kill_on", True)),
        "phase": str((derived.get("gates") or {}).get("phase") or c.get("phase") or ""),
        "export_enabled": bool((derived.get("gates") or {}).get("export_enabled", True)),
        "charge_enabled": bool((derived.get("gates") or {}).get("charge_enabled", True)),
        "writes_enabled": bool((derived.get("gates") or {}).get("writes_enabled", True)),
    }


def _live_windows(ctx: dict[str, Any]) -> dict[str, Any]:
    live = (ctx.get("derived") or {}).get("live_windows") or ctx.get("live_windows") or {}
    return {
        "sell": live.get("sell"),
        "charge": live.get("charge"),
    }


def facts_fingerprint(ctx: dict[str, Any], slots: list[Slot]) -> str:
    """Decision-relevant hash — extras skip when this is unchanged and HOLD."""
    batt = ctx.get("battery") or {}
    sur = ctx.get("surplus") or {}
    rates = ctx.get("rates") or {}
    blob = {
        "soc": round(_f(batt.get("soc_pct"), 0.0) or 0.0, 1),
        "mode_hints": [
            bool(sur.get("prefer_negative_arbitrage") or sur.get("arbitrage_mode")),
            bool(sur.get("prefer_split_sell")),
            bool(sur.get("prefer_hold_for_better_export")),
            bool(sur.get("prefer_export_surplus") or sur.get("any_surplus_clears")),
            bool(sur.get("prefer_charge_horizon_hole")),
            bool(sur.get("weather_bridge_active")),
            bool(sur.get("prefer_hold_for_horizon_deficit")),
            bool((sur.get("agile_buy") or {}).get("fill_bridge")),
            bool((sur.get("agile_buy") or {}).get("bms_emergency")),
        ],
        "imp_n": len(rates.get("tomorrow_import") or []),
        "exp_n": len(rates.get("export_tomorrow") or []),
        "pv_tom": round(_f((ctx.get("pv") or {}).get("tomorrow_kwh"), 0.0) or 0.0, 2),
        "slot_imp": [
            (s.index, None if s.import_p is None else round(s.import_p, 4))
            for s in slots[::4]
        ],
    }
    raw = json.dumps(blob, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _agile_forecast_view(ctx: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Plunge cut from a payload already on ctx. No network here."""
    empty = {"ok": False, "plunge": False, "cut_utc": None, "clock": None, "later_dearer": False}
    payload = ctx.get("agile_forecast") if isinstance(ctx, dict) else None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return empty
    try:
        from ai_solar.agile_forecast import assess
    except ImportError:
        try:
            from agile_forecast import assess
        except ImportError:
            return empty
    return assess(payload, now)


def build_facts(
    ctx: dict[str, Any],
    *,
    trigger: str = "manual",
    now: datetime | None = None,
    live_windows: dict[str, Any] | None = None,
) -> Facts:
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    else:
        now = now.astimezone(TZ)
    batt = ctx.get("battery") or {}
    pwr = ctx.get("power") or {}
    missing = validate_ctx(ctx)
    gates = _gates(ctx)
    live = live_windows if live_windows is not None else _live_windows(ctx)
    ctx_copy = dict(ctx)
    if live_windows is not None:
        ctx_copy.setdefault("derived", {})
        if isinstance(ctx_copy["derived"], dict):
            ctx_copy["derived"] = dict(ctx_copy["derived"])
            ctx_copy["derived"]["live_windows"] = live
    ledger = None
    extras_in = ctx.get("forecast_accuracy_ledger")
    if isinstance(extras_in, dict) and extras_in.get("days") is not None:
        ledger = extras_in
    else:
        ledger_path = ctx.get("forecast_accuracy_path")
        ledger = load_accuracy_ledger(ledger_path)
    scale_info = site_scale_ratio_of_sums(ledger)
    site_scale = float(scale_info["pv_scale"])
    p10_scale = p10_scale_from_ledger(ledger, site_scale)
    load_bias = load_bias_14d(ledger)
    bucket_info = site_scale_by_bucket(ledger, daily_scale=site_scale)
    slot_meta: dict[str, Any] = {}
    slots = build_slots(
        ctx_copy,
        now,
        site_scale=site_scale,
        p10_scale=p10_scale,
        load_bias=load_bias,
        bucket_scales=bucket_info.get("scales"),
        meta=slot_meta,
    )
    energy = _f(batt.get("energy_kwh"), 0.0) or 0.0
    cap = _f(batt.get("capacity_kwh"), 32.0) or 32.0
    floor = max(DRAIN_FLOOR_PCT, float(gates["floor_pct"]))
    lf = ((ctx_copy.get("surplus") or {}).get("load_forecast") or {})
    _apply_prewindow_heat(slots, lf, energy=energy, cap=cap, floor=floor, now=now)
    v2_remaining = None
    v2_later = None
    if slot_meta.get("load_shape") == "v2_weighted_mean":
        now_utc = now.timestamp()
        v2_remaining = 0.0
        for slot in slots:
            if slot.day != "today":
                continue
            try:
                start = float(slot.start_utc)
            except (TypeError, ValueError):
                continue
            if start + 1800.0 <= now_utc:
                continue
            v2_remaining += float(slot.load_kwh or 0.0)
        later = slot_meta.get("load_v2_later_day_kwh")
        if later is not None:
            v2_later = float(later)
    horizon = compute_owned_horizon(
        ctx_copy,
        site_scale=site_scale,
        v2_remaining_kwh=v2_remaining,
        v2_later_day_kwh=v2_later,
    )
    horizon["pv_scale"] = site_scale
    horizon["clip_streak_days"] = int(scale_info.get("clip_streak_days") or 0)
    horizon["clipped"] = bool(scale_info.get("clipped"))
    horizon["p10_scale_empirical"] = round(p10_scale, 4)
    p10_solcast = 0.0
    for s in slots:
        p10_solcast += float(s.pv_p10_kwh or 0.0)
    horizon["p10_solcast_kwh"] = round(p10_solcast, 3)
    apply_horizon_override(ctx_copy, horizon)
    dq = _data_quality(ctx_copy, horizon)
    if "pv.energy" in missing:
        dq["pv"] = "missing"
    agile_fc = _agile_forecast_view(ctx_copy, now)
    cut_utc = agile_fc.get("cut_utc") if agile_fc.get("plunge") else None
    traj_project = _traj().project
    traj_exp = traj_project(
        slots, energy_kwh=energy, capacity_kwh=cap, floor_pct=floor, now=now,
        use_p10=False, forecast_cut_utc=cut_utc,
    )
    traj_p10 = traj_project(
        slots, energy_kwh=energy, capacity_kwh=cap, floor_pct=floor, now=now,
        use_p10=True, forecast_cut_utc=cut_utc,
    )
    hz_state = str(horizon.get("state") or "")
    # Owned D28: ok + real day-rows + p10 miss. Do not read leftover v1 surplus.
    owned_d28 = (
        hz_state == "ok"
        and int(horizon.get("days") or 0) > 0
        and not bool(horizon.get("p10_covers"))
    )
    # p10 morning-cut only on a real cloudy stretch (mean also misses).
    use_safe = (owned_d28 and not bool(horizon.get("mean_covers"))) or hz_state != "ok"
    _stamp_post_fill_heat(
        slots, lf, traj_exp, traj_p10,
        energy=energy, cap=cap, floor=floor, now=now, project=traj_project,
    )
    load_box = ctx_copy.get("load") if isinstance(ctx_copy.get("load"), dict) else {}
    live_w = load_box.get("power_w_now")
    apply_live_load_ceiling(slots, now, live_w)
    slot_meta["live_load_w"] = live_w
    traj = traj_p10 if use_safe else traj_exp
    tdict = traj.to_dict()
    tdict["need_expected"] = round(traj_exp.need_kwh, 3)
    tdict["need_p10"] = round(traj_p10.need_kwh, 3)
    tdict["path_used"] = "p10" if use_safe else "expected"
    return Facts(
        now_iso=now.isoformat(),
        today=now.date().isoformat(),
        slots=slots,
        soc_pct=_f(batt.get("soc_pct")),
        energy_kwh=energy,
        capacity_kwh=cap,
        p_charge_kw=_f(pwr.get("p_charge_kw"), 8.0) or 8.0,
        p_export_kw=_f(pwr.get("p_export_kw"), 8.0) or 8.0,
        soc_valid=bool(batt.get("soc_valid", True)) and not batt.get("soc_deferred"),
        floor_pct=floor,
        gates=gates,
        data_quality=dq,
        live_windows=live,
        surplus=dict(ctx_copy.get("surplus") or {}),
        ctx=ctx_copy,
        trigger=str(trigger or "manual"),
        cache_day=now.date().isoformat(),
        fingerprint=facts_fingerprint(ctx_copy, slots),
        extras={
            "history_cache_ttl_s": HISTORY_CACHE_TTL_S,
            "negative_cache_ttl_s": NEGATIVE_CACHE_TTL_S,
            "pv_scale": scale_info["pv_scale"],
            "clip_streak_days": horizon.get("clip_streak_days"),
            "horizon": horizon,
            "agile_forecast": agile_fc,
            "trajectory": tdict,
            "trajectory_expected": traj_exp.to_dict(),
            "trajectory_p10": traj_p10.to_dict(),
            "load_bias_14d": load_bias,
            "live_load_w": slot_meta.get("live_load_w"),
            "load_shape": slot_meta.get("load_shape"),
            "load_v2_unbiased_kwh": slot_meta.get("load_v2_unbiased_kwh"),
            "today_opportunistic": bool(slot_meta.get("today_opportunistic")),
            "pv_bucket_scales": slot_meta.get("pv_bucket_scales") or bucket_info.get("scales"),
            "pv_bucket_n": bucket_info.get("n"),
            "ctx_missing": missing,
            "d31": {
                "inday_scale": lf.get("inday_scale"),
                "so_far_profile_kwh": lf.get("so_far_profile_kwh"),
                "residual_hours": 4.0,
                "rem_calibrated": bool(slot_meta.get("rem_calibrated")),
                "residual_kwh_per_hh": slot_meta.get("d31_residual_kwh_per_hh"),
            },
        },
    )


def should_invalidate_day_cache(trigger: str) -> bool:
    return str(trigger) in ("primary_daily", "midnight_arm")


def plan_record_to_ctx(rec: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Rebuild a Facts ctx from a saved plan_*.json (live keys, no v1 invent)."""
    sur = dict(rec.get("surplus") or {})
    pv = dict(rec.get("pv") or {})
    hs = rec.get("helpers_snapshot") or {}
    fs = rec.get("facts_summary") or {}
    if isinstance(fs.get("pv_hh"), dict) and not pv.get("hh"):
        pv["hh"] = fs["pv_hh"]
    rates_fs = fs.get("rates") or {}
    return {
        "meta": {"generated_at": rec.get("saved_at"), "replay": True},
        "battery": rec.get("battery") or {},
        "power": rec.get("power") or {},
        "pv": pv,
        "surplus": sur,
        "rates": {
            "import_remaining_today": list(
                sur.get("import_remaining_today") or rates_fs.get("import_remaining_today") or []
            ),
            "tomorrow_import": list(sur.get("import_tomorrow") or rates_fs.get("tomorrow_import") or []),
            "export_remaining_today": list(
                sur.get("export_remaining_today") or rates_fs.get("export_remaining_today") or []
            ),
            "export_tomorrow": list(sur.get("export_tomorrow") or rates_fs.get("export_tomorrow") or []),
        },
        "constraints": {
            "soc_floor_pct": _f(hs.get("soc_floor"), 20.0) or 20.0,
            "assumed_peak_import_gbp": _f(hs.get("peak_import"), 0.3) or 0.3,
            "min_export_spread_gbp": _f(hs.get("min_export_spread"), 0.01) or 0.01,
        },
        "derived": {
            "gates": {
                "kill_on": True,
                "phase": "inverter_live",
                "export_enabled": True,
                "charge_enabled": True,
                "writes_enabled": True,
            }
        },
        "forecast_accuracy_ledger": rec.get("forecast_accuracy_ledger") or {"days": {}},
    }
