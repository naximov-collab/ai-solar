"""Forecast vs actual accuracy (D22 card + D24 PV site scale).

Ledger: /config/ai_solar/forecast_accuracy.json
Sensor: sensor.ai_solar_forecast_accuracy (numeric mean % → HA LTS)

Accuracy = 100 * (1 - |actual - forecast| / max(actual, forecast))
  → 10 vs 9 = 90%; 20 vs 15 = 75%.

PV display uses the *dampened* forecast the planner used.
Learning scales use actual / raw forecast so we do not double-dampen.

D24: PV site scale is replace-not-stack over last 14 completed days
(clip 0.50–1.10, ≥7 or 1.0). Tomorrow + Day 3–7 = site × raw.
Intra-day bias is today's remaining only, vs calibrated expected.
Load stays D22: up to 5 eligible days within a 14-day lookback
(clip 0.85–1.15, ≥2); holiday days settle for the card but skip load learn.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")

LEDGER_PATH = Path("/config/ai_solar/forecast_accuracy.json")
HISTORY_DIR = Path("/config/ai_solar/history")
KEEP_DAYS = 60
DISPLAY_DAYS = 5
MIN_LEARN_DAYS = 2
# Walk past holiday stretches when collecting D22 load ratios (training still skips holiday).
LOAD_LEARN_LOOKBACK = 14
LOAD_SCALE_CLIP = (0.85, 1.15)
PV_LEARN_DAYS = 14
MIN_PV_LEARN_DAYS = 7
PV_SCALE_CLIP = (0.50, 1.10)
INTRA_REMAINING_CLIP = (0.75, 1.15)
INTRA_COVER_CLIP = (0.50, 1.00)
EPS_KWH = 0.05
BUY_SHORTAGE_KWH = 0.3
BUY_EMERGENCY_KWH = 1.0
ACC_OK_PCT = 85.0
ACC_WARN_PCT = 70.0
CLEAR_SKY_SPREAD = 0.50
PV_BUCKETS = {
    "morning": (6, 11),
    "midday": (11, 15),
    "afternoon": (15, 20),
}


def _f(x: Any) -> float | None:
    try:
        if x in (None, "", "unknown", "unavailable"):
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def _clip(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def accuracy_pct(actual: Any, forecast: Any) -> float | None:
    """Symmetric accuracy: 100 when equal, 0 when one side is ~0 and the other is not."""
    a = _f(actual)
    f = _f(forecast)
    if a is None or f is None:
        return None
    a = abs(a)
    f = abs(f)
    if a < EPS_KWH and f < EPS_KWH:
        return 100.0
    denom = max(a, f)
    if denom < EPS_KWH:
        return 100.0
    return round(100.0 * (1.0 - abs(a - f) / denom), 1)


def empty_ledger() -> dict[str, Any]:
    return {
        "updated_at": None,
        "days": {},
        "rolling": {
            "load_scale": 1.0,
            "pv_scale": 1.0,
            "days_n": 0,
            "load_mean_pct": None,
            "pv_mean_pct": None,
        },
    }


def load_ledger(path: Path | None = None) -> dict[str, Any]:
    p = path or LEDGER_PATH
    if not p.is_file():
        return empty_ledger()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty_ledger()
    if not isinstance(raw, dict):
        return empty_ledger()
    days = raw.get("days")
    if not isinstance(days, dict):
        days = {}
    out = empty_ledger()
    out["days"] = {k: v for k, v in days.items() if isinstance(v, dict)}
    if isinstance(raw.get("rolling"), dict):
        out["rolling"].update(raw["rolling"])
    out["updated_at"] = raw.get("updated_at")
    return out


def save_ledger(ledger: dict[str, Any], path: Path | None = None) -> None:
    p = path or LEDGER_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(ledger)
    payload["updated_at"] = datetime.now(TZ).isoformat()
    p.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def prune_days(days: dict[str, Any], *, today: date, keep_days: int = KEEP_DAYS) -> dict[str, Any]:
    cutoff = (today - timedelta(days=keep_days)).isoformat()
    return {k: v for k, v in days.items() if str(k) >= cutoff}


def _day(ledger: dict[str, Any], day: str) -> dict[str, Any]:
    days = ledger.setdefault("days", {})
    rec = days.get(day)
    if not isinstance(rec, dict):
        rec = {"date": day}
        days[day] = rec
    rec["date"] = day
    return rec


def settle_actuals(
    ledger: dict[str, Any],
    *,
    load_by_day: dict[str, float] | None,
    pv_by_day: dict[str, float] | None,
    today: date,
) -> int:
    """Fill actuals + accuracy for completed days. Returns number of days updated."""
    n = 0
    today_s = today.isoformat()
    load_by_day = load_by_day or {}
    pv_by_day = pv_by_day or {}
    keys = set(ledger.get("days") or {}) | set(load_by_day) | set(pv_by_day)
    for day in keys:
        if day >= today_s:
            continue
        rec = _day(ledger, day)
        changed = False
        load_act = _f(load_by_day.get(day))
        if load_act is not None and load_act >= 1.0:
            rec["load_actual_kwh"] = round(load_act, 2)
            changed = True
        pv_act = _f(pv_by_day.get(day))
        if pv_act is not None and pv_act >= 0.5:
            rec["pv_actual_kwh"] = round(pv_act, 2)
            changed = True
        load_fc = _f(rec.get("load_forecast_kwh"))
        rec["load_accuracy_pct"] = accuracy_pct(rec.get("load_actual_kwh"), load_fc)
        # Display PV vs dampened (what the planner used); fall back to raw
        pv_fc = _f(rec.get("pv_forecast_dampened_kwh"))
        if pv_fc is None:
            pv_fc = _f(rec.get("pv_forecast_raw_kwh"))
        rec["pv_accuracy_pct"] = accuracy_pct(rec.get("pv_actual_kwh"), pv_fc)
        _settle_remaining_load(rec)
        _settle_clear_sky(rec)
        if changed:
            rec["settled_at"] = datetime.now(TZ).isoformat()
            n += 1
    return n


def _settle_remaining_load(rec: dict[str, Any]) -> None:
    """16:05 remaining vs (actual − used-so-far). Skip if used is missing."""
    used = _f(rec.get("load_used_1605_kwh"))
    fc_rem = _f(rec.get("load_fc_1605_remaining_kwh"))
    act = _f(rec.get("load_actual_kwh"))
    if used is None or act is None:
        return
    rem_act = max(0.0, float(act) - float(used))
    rec["load_remaining_actual_kwh"] = round(rem_act, 2)
    rec["load_remaining_accuracy_pct"] = accuracy_pct(rem_act, fc_rem)


def _settle_clear_sky(rec: dict[str, Any]) -> None:
    """Mark meteorologically clear days and copy PV accuracy onto that series."""
    p50 = _f(rec.get("pv_p50_kwh")) or _f(rec.get("pv_forecast_raw_kwh"))
    p10 = _f(rec.get("pv_p10_kwh"))
    p90 = _f(rec.get("pv_p90_kwh"))
    if p50 is None or p50 < 0.5 or p10 is None or p90 is None:
        rec.setdefault("pv_clear_sky", None)
        return
    spread = (float(p90) - float(p10)) / float(p50)
    rec["pv_spread"] = round(spread, 3)
    rec["pv_clear_sky"] = spread <= CLEAR_SKY_SPREAD
    if rec["pv_clear_sky"]:
        rec["pv_clear_accuracy_pct"] = rec.get("pv_accuracy_pct")
    else:
        rec["pv_clear_accuracy_pct"] = None


def hourly_kwh_by_day(
    rows: list[dict[str, Any]] | None,
    *,
    today: date | None = None,
) -> dict[str, dict[int, float]]:
    """Collapse period=hour LTS rows to {ISO date: {hour: kWh}}."""
    out: dict[str, dict[int, float]] = {}
    today_s = today.isoformat() if today else None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        start = row.get("start")
        if start is None:
            start = row.get("start_ts")
        dt: datetime | None = None
        if isinstance(start, (int, float)):
            ts = float(start)
            if ts > 1e12:
                ts /= 1000.0
            try:
                dt = datetime.fromtimestamp(ts, tz=TZ)
            except (OverflowError, OSError, ValueError):
                continue
        elif start is not None:
            try:
                raw = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
                dt = raw.replace(tzinfo=TZ) if raw.tzinfo is None else raw.astimezone(TZ)
            except ValueError:
                continue
        if dt is None:
            continue
        day = dt.date().isoformat()
        if today_s and day == today_s:
            continue
        val = _f(row.get("change"))
        if val is None or val < 0 or val > 20:
            continue
        hour = dt.hour
        bucket = out.setdefault(day, {})
        bucket[hour] = round(float(bucket.get(hour) or 0.0) + float(val), 3)
    return out


def settle_pv_buckets(
    ledger: dict[str, Any],
    hourly_by_day: dict[str, dict[int, float]] | None,
    *,
    today: date,
) -> int:
    """Fill pv_bucket_actual from hourly PV LTS. Returns days updated."""
    if not hourly_by_day:
        return 0
    n = 0
    today_s = today.isoformat()
    for day, hours in hourly_by_day.items():
        if str(day) >= today_s or not isinstance(hours, dict):
            continue
        actual = {k: 0.0 for k in PV_BUCKETS}
        for h, kwh in hours.items():
            try:
                hour = int(h)
            except (TypeError, ValueError):
                continue
            val = _f(kwh)
            if val is None:
                continue
            for name, (lo, hi) in PV_BUCKETS.items():
                if lo <= hour < hi:
                    actual[name] += float(val)
                    break
        if sum(actual.values()) < 0.5:
            continue
        rec = _day(ledger, str(day))
        rec["pv_bucket_actual"] = {k: round(v, 3) for k, v in actual.items()}
        n += 1
    return n


def bootstrap_used_1605(
    ledger: dict[str, Any],
    *,
    history_dir: Path | None = None,
) -> int:
    """Fill missing 16:05 remaining / used-so-far from primary-daily archives."""
    hist = history_dir or HISTORY_DIR
    if not hist.is_dir():
        return 0
    best: dict[str, tuple[int, Path]] = {}
    for fp in hist.glob("plan_*.json"):
        name = fp.name
        if len(name) < 20:
            continue
        day = name[5:15]
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        hhmm = name[16:20]
        if not hhmm.isdigit():
            continue
        hour = int(hhmm[:2])
        minute = int(hhmm[2:])
        if hour != 16:
            continue
        score = abs(hour * 60 + minute - (16 * 60 + 5))
        prev = best.get(day)
        if prev is None or score < prev[0]:
            best[day] = (score, fp)
    n = 0
    for day, (_score, fp) in best.items():
        try:
            rec = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict):
            continue
        sur = rec.get("surplus") if isinstance(rec.get("surplus"), dict) else {}
        lf = sur.get("load_forecast") if isinstance(sur.get("load_forecast"), dict) else {}
        pv = rec.get("pv") if isinstance(rec.get("pv"), dict) else {}
        row = _day(ledger, day)
        used = _f(lf.get("today_used_kwh"))
        rem = _f(lf.get("remaining_today_kwh"))
        changed = False
        if used is not None and row.get("load_used_1605_kwh") is None:
            row["load_used_1605_kwh"] = round(float(used), 3)
            changed = True
        if rem is not None and row.get("load_fc_1605_remaining_kwh") is None:
            row["load_fc_1605_remaining_kwh"] = round(float(rem), 3)
            changed = True
        p50 = _f(pv.get("solcast_today_kwh_raw") or pv.get("solcast_today_kwh"))
        p10 = _f(pv.get("estimate10_today_kwh") or (pv.get("horizon") or {}).get("p10_today_kwh"))
        p90 = _f(pv.get("estimate90_today_kwh"))
        if p50 is not None and row.get("pv_p50_kwh") is None:
            row["pv_p50_kwh"] = round(float(p50), 3)
            changed = True
        if p10 is not None and row.get("pv_p10_kwh") is None:
            row["pv_p10_kwh"] = round(float(p10), 3)
            changed = True
        if p90 is not None and row.get("pv_p90_kwh") is None:
            row["pv_p90_kwh"] = round(float(p90), 3)
            changed = True
        if changed:
            n += 1
    return n


def settle_energy(
    ledger: dict[str, Any],
    *,
    sold_by_day: dict[str, float] | None = None,
    bought_by_day: dict[str, float] | None = None,
    batt_charge_by_day: dict[str, float] | None = None,
    batt_discharge_by_day: dict[str, float] | None = None,
    today: date,
) -> int:
    """Fill daily export / import / battery energy from inverter LTS."""
    n = 0
    today_s = today.isoformat()
    maps = (
        (sold_by_day or {}, "sold_kwh", 0.0),
        (bought_by_day or {}, "bought_kwh", 0.0),
        (batt_charge_by_day or {}, "batt_charge_kwh", 0.0),
        (batt_discharge_by_day or {}, "batt_discharge_kwh", 0.0),
    )
    keys = set(ledger.get("days") or {})
    for src, _key, _lo in maps:
        keys.update(src)
    for day in keys:
        if day >= today_s:
            continue
        rec = _day(ledger, day)
        changed = False
        for src, key, lo in maps:
            val = _f(src.get(day))
            if val is None:
                continue
            if val < lo:
                continue
            rec[key] = round(val, 2)
            changed = True
        if changed:
            n += 1
    return n


def _plan_export(fp: Path) -> dict:
    """plan.export of one saved plan record, or {} when unreadable."""
    try:
        rec = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    plan = rec.get("plan") if isinstance(rec, dict) and isinstance(rec.get("plan"), dict) else {}
    exp = plan.get("export")
    return exp if isinstance(exp, dict) else {}


def attach_plan_outcomes(
    ledger: dict[str, Any],
    *,
    history_dir: Path | None = None,
) -> int:
    """Last plan of each calendar day → mode / planned export / planned charge."""
    hist = history_dir or HISTORY_DIR
    if not hist.is_dir():
        return 0
    last: dict[str, Path] = {}
    pre_peak: dict[str, Path] = {}  # last plan saved before 16:00 local
    for fp in sorted(hist.glob("plan_*.json")):
        name = fp.name
        if len(name) < 15:
            continue
        day = name[5:15]
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        last[day] = fp
        if name[16:22].isdigit() and name[16:22] < "160000":
            pre_peak[day] = fp
    n = 0
    for day, fp in last.items():
        try:
            rec = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict):
            continue
        plan = rec.get("plan") if isinstance(rec.get("plan"), dict) else {}
        exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
        meta = plan.get("meta") if isinstance(plan.get("meta"), dict) else {}
        if "cosy_sell" in meta and day in pre_peak and pre_peak[day] != fp:
            # Cosy sells 16:00-19:00, so the day's last plan (after 19:00) never
            # shows it; the booked sell is in the last plan made before 16:00.
            exp = _plan_export(pre_peak[day]) or exp
        chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
        row = _day(ledger, day)
        mode = str(plan.get("mode") or "hold").lower()
        row["plan_mode"] = mode
        row["plan_export_kwh"] = round(_f(exp.get("kwh")) or 0.0, 2)
        row["plan_charge_kwh"] = round(_f(chg.get("kwh")) or 0.0, 2)
        n += 1
    return n


def signed_diff(actual: Any, forecast: Any) -> tuple[float | None, float | None]:
    """Return (actual − forecast, 100 × that / forecast)."""
    a = _f(actual)
    f = _f(forecast)
    if a is None or f is None:
        return None, None
    delta = round(a - f, 2)
    if abs(f) < EPS_KWH:
        return delta, None
    return delta, round(100.0 * delta / f, 1)


def format_day_label(day: Any, *, long: bool = False) -> str:
    """'16th Aug' or '16th of August' — readable, no ISO year."""
    raw = str(day or "").strip()
    try:
        d = date.fromisoformat(raw[:10])
    except ValueError:
        return raw or "—"
    n = d.day
    if 10 <= (n % 100) <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    if long:
        return f"{n}{suf} of {d.strftime('%B')}"
    return f"{n}{suf} {d.strftime('%b')}"


def energy_flags(rec: dict[str, Any]) -> tuple[bool, bool, float]:
    """Unplanned grid import vs genuine house shortage.

    Buyback = import above the planned cheap charge (still shown).
    Shortage = leftover import that did *not* go into the battery.
    Buy-to-sell / overnight charge is import, not a hole.
    """
    bought = _f(rec.get("bought_kwh")) or 0.0
    planned = _f(rec.get("plan_charge_kwh")) or 0.0
    batt_chg = _f(rec.get("batt_charge_kwh")) or 0.0
    buyback = round(max(0.0, bought - planned), 2)
    absorbed = min(buyback, max(0.0, batt_chg))
    to_house = round(max(0.0, buyback - absorbed), 2)
    shortage = to_house >= BUY_SHORTAGE_KWH
    emergency = to_house >= BUY_EMERGENCY_KWH
    return shortage, emergency, buyback


def _history_days(
    ledger: dict[str, Any],
    *,
    today: date,
) -> list[dict[str, Any]]:
    """All completed days that have a load or PV forecast."""
    today_s = today.isoformat()
    rows: list[tuple[str, dict[str, Any]]] = []
    for day, rec in (ledger.get("days") or {}).items():
        if not isinstance(rec, dict) or str(day) >= today_s:
            continue
        if (
            rec.get("load_forecast_kwh") is None
            and rec.get("pv_forecast_dampened_kwh") is None
            and rec.get("pv_forecast_raw_kwh") is None
        ):
            continue
        rows.append((str(day), rec))
    rows.sort(key=lambda x: x[0], reverse=True)
    return [r[1] for r in rows]


def history_row(rec: dict[str, Any]) -> dict[str, Any]:
    """One table row: forecast vs actual plus energy / plan flags."""
    load_fc = _f(rec.get("load_forecast_kwh"))
    load_act = _f(rec.get("load_actual_kwh"))
    rem_fc = _f(rec.get("load_fc_1605_remaining_kwh"))
    rem_act = _f(rec.get("load_remaining_actual_kwh"))
    pv_fc = _f(rec.get("pv_forecast_dampened_kwh"))
    if pv_fc is None:
        pv_fc = _f(rec.get("pv_forecast_raw_kwh"))
    pv_act = _f(rec.get("pv_actual_kwh"))
    load_d, load_dp = signed_diff(load_act, load_fc)
    rem_d, rem_dp = signed_diff(rem_act, rem_fc)
    pv_d, pv_dp = signed_diff(pv_act, pv_fc)
    shortage, emergency, buyback = energy_flags(rec)
    mode = str(rec.get("plan_mode") or "")
    plan_exp = _f(rec.get("plan_export_kwh"))
    plan_chg = _f(rec.get("plan_charge_kwh"))
    plan_bits: list[str] = []
    if mode:
        plan_bits.append(mode.replace("_", " "))
    if plan_exp and plan_exp >= 0.1:
        plan_bits.append(f"sell {plan_exp:.1f}")
    if plan_chg and plan_chg >= 0.1:
        plan_bits.append(f"charge {plan_chg:.1f}")
    holiday = bool(rec.get("holiday"))
    date_label = format_day_label(rec.get("date"), long=True)
    date_short = format_day_label(rec.get("date"), long=False)
    if holiday:
        date_label = f"{date_label} (away)"
        date_short = f"{date_short} (away)"
    return {
        "date": rec.get("date"),
        "holiday": holiday,
        "load_forecast_kwh": load_fc,
        "load_actual_kwh": load_act,
        "load_diff_kwh": load_d,
        "load_diff_pct": load_dp,
        "load_accuracy_pct": rec.get("load_accuracy_pct"),
        "load_remaining_forecast_kwh": rem_fc,
        "load_remaining_actual_kwh": rem_act,
        "load_remaining_diff_kwh": rem_d,
        "load_remaining_diff_pct": rem_dp,
        "load_remaining_accuracy_pct": rec.get("load_remaining_accuracy_pct"),
        "pv_forecast_kwh": pv_fc,
        "pv_clear_sky": bool(rec.get("pv_clear_sky")) if rec.get("pv_clear_sky") is not None else None,
        "pv_clear_accuracy_pct": rec.get("pv_clear_accuracy_pct"),
        "pv_spread": rec.get("pv_spread"),
        "pv_actual_kwh": pv_act,
        "pv_diff_kwh": pv_d,
        "pv_diff_pct": pv_dp,
        "pv_accuracy_pct": rec.get("pv_accuracy_pct"),
        "generated_kwh": pv_act,
        "sold_kwh": _f(rec.get("sold_kwh")),
        "bought_kwh": _f(rec.get("bought_kwh")),
        "buyback_kwh": buyback,
        "shortage": shortage,
        "emergency_buy": emergency,
        "batt_charge_kwh": _f(rec.get("batt_charge_kwh")),
        "batt_discharge_kwh": _f(rec.get("batt_discharge_kwh")),
        "plan": " · ".join(plan_bits) if plan_bits else "—",
        "plan_mode": mode or None,
        "plan_export_kwh": plan_exp,
        "plan_charge_kwh": plan_chg,
        "date_label": date_label,
        "date_short": date_short,
    }


def _cell_num(val: Any, digits: int = 1) -> str:
    v = _f(val)
    if v is None:
        return "—"
    return f"{v:.{digits}f}"


def _acc_mark(accuracy: Any, diff_pct: Any) -> str:
    """HA markdown strips CSS, so colour is an emoji the card will keep."""
    acc = _f(accuracy)
    if acc is None:
        dp = _f(diff_pct)
        if dp is None:
            return "·"
        acc = max(0.0, 100.0 - abs(dp))
    if acc >= ACC_OK_PCT:
        return "🟢"
    if acc >= ACC_WARN_PCT:
        return "🟡"
    return "🔴"


def _md_cell(val: Any, digits: int = 1) -> str:
    return _cell_num(val, digits)


def _pair_cell(
    forecast: Any,
    actual: Any,
    diff_pct: Any,
    accuracy: Any,
) -> str:
    mark = _acc_mark(accuracy, diff_pct)
    fc = _md_cell(forecast)
    act = _md_cell(actual)
    dp = _f(diff_pct)
    pct = "—" if dp is None else f"{dp:+.0f}%"
    return f"{mark} {fc} → {act} ({pct})"


def format_history_html(rows: list[dict[str, Any]]) -> str:
    """Markdown tables for the Octopus Costs accuracy tab.

    Native HA markdown strips ``<style>`` and cell colours, so this is
    pipe-tables plus emoji — no HTML.
    """
    if not rows:
        return (
            "No completed forecast days yet. The table fills after each "
            "day settles (load + PV vs the prior-evening plan)."
        )
    acc_rows: list[str] = []
    en_rows: list[str] = []
    for rec in rows:
        label = rec.get("date_label") or format_day_label(
            rec.get("date"), long=True
        )
        emergency = bool(rec.get("emergency_buy"))
        shortage = bool(rec.get("shortage"))
        if emergency:
            s_txt = "🔴 Yes"
        elif shortage:
            s_txt = "🟡 Yes"
        else:
            s_txt = "🟢 No"
        batt = (
            f"{_md_cell(rec.get('batt_charge_kwh'))} in / "
            f"{_md_cell(rec.get('batt_discharge_kwh'))} out"
        )
        plan = str(rec.get("plan") or "—").replace("|", "/")
        pv_cell = _pair_cell(
            rec.get("pv_forecast_kwh"),
            rec.get("pv_actual_kwh"),
            rec.get("pv_diff_pct"),
            rec.get("pv_accuracy_pct"),
        )
        if rec.get("pv_clear_sky"):
            pv_cell += " ☀"
        acc_rows.append(
            f"| {label} | "
            f"{_pair_cell(rec.get('load_forecast_kwh'), rec.get('load_actual_kwh'), rec.get('load_diff_pct'), rec.get('load_accuracy_pct'))} | "
            f"{_pair_cell(rec.get('load_remaining_forecast_kwh'), rec.get('load_remaining_actual_kwh'), rec.get('load_remaining_diff_pct'), rec.get('load_remaining_accuracy_pct'))} | "
            f"{pv_cell} |"
        )
        en_rows.append(
            f"| {label} | {_md_cell(rec.get('generated_kwh'))} | "
            f"{_md_cell(rec.get('sold_kwh'))} | "
            f"{_md_cell(rec.get('bought_kwh'))} | {s_txt} | {batt} | {plan} |"
        )
    n = len(rows)
    return "\n".join(
        [
            f"**{n} completed day(s).** Forecast → actual (Δ%). "
            "🟢 within ~15% · 🟡 15–30% · 🔴 worse than 30%. "
            "Holiday / away days are labelled (away); actuals still settle.",
            "",
            "Import is all grid buy that day, including cheap charge and "
            "buy-to-sell. **Shortage** is only leftover import that did "
            "not go into the battery (a genuine hole). Buy-to-sell is "
            "shown in Import / Sold, not marked Shortage.",
            "",
            "### Load and PV forecast vs actual",
            "",
            "Load remaining is the 16:05 leftover vs (day actual − used-so-far). "
            "☀ = clear-sky day ((p90−p10)/p50 ≤ 0.50).",
            "",
            "| Date | Load 00:05 → actual | Load remaining 16:05 → actual | PV forecast → actual |",
            "| --- | --- | --- | --- |",
            *acc_rows,
            "",
            "### Generation, sold, import, battery",
            "",
            "| Date | Generated | Sold | Import | Shortage | Battery | Plan |",
            "| --- | ---: | ---: | ---: | --- | --- | --- |",
            *en_rows,
        ]
    )


def record_forecasts(
    ledger: dict[str, Any],
    *,
    plan_date: date,
    load_today_kwh: float | None,
    load_today_raw_kwh: float | None = None,
    load_tomorrow_kwh: float | None = None,
    load_tomorrow_raw_kwh: float | None = None,
    pv_today_raw_kwh: float | None = None,
    pv_today_dampened_kwh: float | None = None,
    pv_tomorrow_raw_kwh: float | None = None,
    pv_tomorrow_dampened_kwh: float | None = None,
) -> None:
    """Write today's same-day forecasts (if none from last night) + tomorrow prior-evening."""
    today_s = plan_date.isoformat()
    tom_s = (plan_date + timedelta(days=1)).isoformat()
    now_s = datetime.now(TZ).isoformat()

    today = _day(ledger, today_s)
    if today.get("load_forecast_source") != "prior_evening":
        if load_today_kwh is not None:
            today["load_forecast_kwh"] = round(float(load_today_kwh), 2)
            today["load_forecast_source"] = "same_day"
        if load_today_raw_kwh is not None:
            today["load_forecast_raw_kwh"] = round(float(load_today_raw_kwh), 2)
        if pv_today_raw_kwh is not None:
            today["pv_forecast_raw_kwh"] = round(float(pv_today_raw_kwh), 2)
        if pv_today_dampened_kwh is not None:
            today["pv_forecast_dampened_kwh"] = round(float(pv_today_dampened_kwh), 2)
            today["pv_forecast_source"] = "same_day"
        today["recorded_at"] = now_s

    tom = _day(ledger, tom_s)
    if load_tomorrow_kwh is not None:
        tom["load_forecast_kwh"] = round(float(load_tomorrow_kwh), 2)
        tom["load_forecast_source"] = "prior_evening"
    if load_tomorrow_raw_kwh is not None:
        tom["load_forecast_raw_kwh"] = round(float(load_tomorrow_raw_kwh), 2)
    if pv_tomorrow_raw_kwh is not None:
        tom["pv_forecast_raw_kwh"] = round(float(pv_tomorrow_raw_kwh), 2)
    if pv_tomorrow_dampened_kwh is not None:
        tom["pv_forecast_dampened_kwh"] = round(float(pv_tomorrow_dampened_kwh), 2)
        tom["pv_forecast_source"] = "prior_evening"
    tom["recorded_at"] = now_s


def _pv_ratio(rec: dict[str, Any]) -> float | None:
    pv_act = _f(rec.get("pv_actual_kwh"))
    pv_raw = _f(rec.get("pv_forecast_raw_kwh"))
    if pv_act is None or pv_raw is None or pv_raw < 1.0:
        return None
    return pv_act / pv_raw


def _load_ratio(rec: dict[str, Any]) -> float | None:
    if rec.get("holiday"):
        return None
    load_act = _f(rec.get("load_actual_kwh"))
    load_raw = _f(rec.get("load_forecast_raw_kwh"))
    if load_raw is None:
        load_raw = _f(rec.get("load_forecast_kwh"))
    if load_act is None or load_raw is None or load_raw < 1.0:
        return None
    return load_act / load_raw


def mark_holiday_days(
    ledger: dict[str, Any],
    days: list[str] | None,
) -> list[str]:
    """Persist holiday calendar days so D11/D22 never train on empty-house use."""
    store = ledger.setdefault("holiday_days", {})
    if not isinstance(store, dict):
        store = {}
        ledger["holiday_days"] = store
    marked: list[str] = []
    for raw in days or []:
        key = str(raw)[:10]
        if len(key) != 10:
            continue
        store[key] = True
        row = _day(ledger, key)
        row["holiday"] = True
        marked.append(key)
    return marked


def known_holiday_days(ledger: dict[str, Any] | None) -> set[str]:
    if not isinstance(ledger, dict):
        return set()
    out: set[str] = set()
    store = ledger.get("holiday_days") or {}
    if isinstance(store, dict):
        out.update(str(k)[:10] for k in store.keys())
    for day, rec in (ledger.get("days") or {}).items():
        if isinstance(rec, dict) and rec.get("holiday"):
            out.add(str(day)[:10])
    return {d for d in out if len(d) == 10}


def compute_rolling(
    ledger: dict[str, Any],
    *,
    today: date,
    n: int = DISPLAY_DAYS,
    pv_n: int = PV_LEARN_DAYS,
    load_lookback: int = LOAD_LEARN_LOOKBACK,
) -> dict[str, Any]:
    """Load scale from last ≤5 eligible days (look back past holidays); PV 14d; display last 5d."""
    display_rows = _completed_days(ledger, today=today, n=n)
    load_rows = _completed_days(
        ledger, today=today, n=max(n, int(load_lookback or LOAD_LEARN_LOOKBACK))
    )
    # PV learns from the last pv_n days that HAVE a PV ratio (audit fix 3, 13 Nov 2026):
    # load-only days (v2 archives carry no daily PV forecast) must not crowd PV days out
    # of the window and silently reset pv_scale to 1.0.
    pv_rows = [r for r in _completed_days(ledger, today=today, n=KEEP_DAYS) if _pv_ratio(r) is not None][:pv_n]
    load_ratios: list[float] = []
    pv_ratios: list[float] = []
    load_pcts: list[float] = []
    rem_pcts: list[float] = []
    pv_pcts: list[float] = []
    clear_pcts: list[float] = []
    for rec in load_rows:
        lr = _load_ratio(rec)
        if lr is not None:
            load_ratios.append(lr)
            if len(load_ratios) >= DISPLAY_DAYS:
                break
    for rec in display_rows:
        lp = _f(rec.get("load_accuracy_pct"))
        if lp is not None:
            load_pcts.append(lp)
        rp = _f(rec.get("load_remaining_accuracy_pct"))
        if rp is not None:
            rem_pcts.append(rp)
        pp = _f(rec.get("pv_accuracy_pct"))
        if pp is not None:
            pv_pcts.append(pp)
        if rec.get("pv_clear_sky"):
            cp = _f(rec.get("pv_clear_accuracy_pct"))
            if cp is not None:
                clear_pcts.append(cp)
    for rec in pv_rows:
        pr = _pv_ratio(rec)
        if pr is not None:
            pv_ratios.append(pr)

    load_scale = 1.0
    if len(load_ratios) >= MIN_LEARN_DAYS:
        load_scale = round(_clip(sum(load_ratios) / len(load_ratios), *LOAD_SCALE_CLIP), 3)
    pv_scale = 1.0
    if len(pv_ratios) >= MIN_PV_LEARN_DAYS:
        pv_scale = round(_clip(sum(pv_ratios) / len(pv_ratios), *PV_SCALE_CLIP), 3)

    rolling = {
        "load_scale": load_scale,
        "pv_scale": pv_scale,
        "days_n": len(display_rows),
        "load_ratio_n": len(load_ratios),
        "pv_ratio_n": len(pv_ratios),
        "pv_learn_days": pv_n,
        "load_mean_pct": round(sum(load_pcts) / len(load_pcts), 1) if load_pcts else None,
        "load_remaining_mean_pct": (
            round(sum(rem_pcts) / len(rem_pcts), 1) if rem_pcts else None
        ),
        "pv_mean_pct": round(sum(pv_pcts) / len(pv_pcts), 1) if pv_pcts else None,
        "pv_clear_mean_pct": (
            round(sum(clear_pcts) / len(clear_pcts), 1) if clear_pcts else None
        ),
        "pv_clear_days_n": len(clear_pcts),
    }
    ledger["rolling"] = rolling
    return rolling


def _completed_days(
    ledger: dict[str, Any],
    *,
    today: date,
    n: int = DISPLAY_DAYS,
) -> list[dict[str, Any]]:
    today_s = today.isoformat()
    rows: list[tuple[str, dict[str, Any]]] = []
    for day, rec in (ledger.get("days") or {}).items():
        if not isinstance(rec, dict) or str(day) >= today_s:
            continue
        if rec.get("load_accuracy_pct") is None and rec.get("pv_accuracy_pct") is None:
            continue
        rows.append((str(day), rec))
    rows.sort(key=lambda x: x[0], reverse=True)
    return [r[1] for r in rows[:n]]


def format_accuracy_line(
    ledger: dict[str, Any],
    *,
    today: date,
    n: int = DISPLAY_DAYS,
) -> str:
    """One completed day per line: 16th of August: load 90%, PV 75% …"""
    yesterday = (today - timedelta(days=1)).isoformat()
    bits: list[str] = []
    for rec in _completed_days(ledger, today=today, n=n):
        day = str(rec.get("date") or "")
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        label = format_day_label(day, long=True)
        if day == yesterday:
            label = f"{label} (yesterday)"
        if rec.get("holiday"):
            label = f"{label} (away)"
        parts: list[str] = []
        lp = _f(rec.get("load_accuracy_pct"))
        pp = _f(rec.get("pv_accuracy_pct"))
        if lp is not None:
            parts.append(f"load {lp:.0f}%")
        rp = _f(rec.get("load_remaining_accuracy_pct"))
        if rp is not None:
            parts.append(f"load remaining {rp:.0f}%")
        if pp is not None:
            kwh_bits: list[str] = []
            act = _f(rec.get("pv_actual_kwh"))
            damp = _f(rec.get("pv_forecast_dampened_kwh"))
            raw = _f(rec.get("pv_forecast_raw_kwh"))
            if act is not None:
                kwh_bits.append(f"{act:.1f}")
            if damp is not None:
                kwh_bits.append(f"{damp:.1f} damp")
            if raw is not None:
                kwh_bits.append(f"{raw:.1f} raw")
            extra = f" ({' / '.join(kwh_bits)})" if kwh_bits else ""
            parts.append(f"PV {pp:.0f}%{extra}")
        cp = _f(rec.get("pv_clear_accuracy_pct"))
        if rec.get("pv_clear_sky") and cp is not None:
            parts.append(f"PV clear-sky {cp:.0f}%")
        if parts:
            bits.append(f"{label}: {', '.join(parts)}")
    if not bits:
        return "Accuracy: not enough completed days yet."
    return "Accuracy:\n" + "\n".join(bits)


def apply_load_accuracy_scale(lf: dict[str, Any], scale: float) -> dict[str, Any]:
    """Scale classical load forecast. Skip explicit config override."""
    lf = dict(lf or {})
    sc = _f(scale)
    if sc is None or sc <= 0:
        sc = 1.0
    sc = _clip(sc, *LOAD_SCALE_CLIP)
    lf["accuracy_scale"] = round(sc, 3)
    if str(lf.get("load_method") or "") == "config_override":
        lf["accuracy_scale_applied"] = False
        return lf
    if abs(sc - 1.0) < 0.02:
        lf["accuracy_scale_applied"] = False
        return lf

    def _keep_raw(key: str) -> None:
        raw_key = f"accuracy_raw_{key}"
        if lf.get(raw_key) is None and lf.get(key) is not None:
            lf[raw_key] = lf.get(key)

    for key in (
        "assumed_daily_load_kwh",
        "full_day_today_kwh",
        "tomorrow_kwh",
        "overnight_kwh_est",
        "peak_band_today_kwh",
        "history_daily_mean_kwh",
        "history_centre_tomorrow_kwh",
    ):
        _keep_raw(key)
        val = _f(lf.get(key))
        if val is not None:
            lf[key] = round(val * sc, 2)

    used = _f(lf.get("today_used_kwh"))
    full = _f(lf.get("full_day_today_kwh"))
    if full is not None and used is not None:
        # Never publish a full-day below the meter (late-day down-scale)
        if full < used:
            full = used
            lf["full_day_today_kwh"] = round(full, 2)
            lf["assumed_daily_load_kwh"] = round(full, 2)
        lf["remaining_today_kwh"] = round(max(0.0, full - used), 2)
    else:
        _keep_raw("remaining_today_kwh")
        rem = _f(lf.get("remaining_today_kwh"))
        if rem is not None:
            lf["remaining_today_kwh"] = round(rem * sc, 2)

    fwd = lf.get("forward_day_loads")
    if isinstance(fwd, dict):
        lf["accuracy_raw_forward_day_loads"] = dict(fwd)
        lf["forward_day_loads"] = {
            k: round(float(v) * sc, 2) for k, v in fwd.items() if _f(v) is not None
        }
    lf["accuracy_scale_applied"] = True
    return lf


def apply_pv_accuracy_scale(pv: dict[str, Any], rolling_scale: float) -> dict[str, Any]:
    """D24 replace-not-stack: tomorrow/horizon = site scale × raw (× df if <1).

    Intra-day bias adjusts today's remaining only, versus already-calibrated
    expected so-far. Do not multiply packager site_bias into tomorrow.
    """
    pv = dict(pv or {})
    rs = _f(rolling_scale)
    if rs is None or rs <= 0:
        rs = 1.0
    rs = _clip(rs, *PV_SCALE_CLIP)
    pv["accuracy_scale"] = round(rs, 3)

    df = _f(pv.get("dampen_factor"))
    if df is None or df <= 0 or df >= 1.0:
        df_use = 1.0
    else:
        df_use = float(df)
    fwd_scale = max(0.05, df_use * rs)

    raw_today = pv.get("solcast_today_kwh_raw")
    if raw_today is None:
        raw_today = pv.get("solcast_today_kwh")
    raw_tom = pv.get("solcast_tomorrow_kwh_raw")
    if raw_tom is None:
        raw_tom = pv.get("solcast_tomorrow_kwh")
    raw_rem = pv.get("solcast_remaining_today_kwh_raw")
    if raw_rem is None:
        raw_rem = pv.get("solcast_remaining_today_kwh")

    rem_scale = fwd_scale
    meta = pv.get("site_bias_meta") if isinstance(pv.get("site_bias_meta"), dict) else {}
    intra = None
    if meta.get("applied"):
        etoday = _f(pv.get("pv_etoday_kwh"))
        exp_raw = _f(meta.get("expected_so_far_kwh"))
        if exp_raw is None:
            rt = _f(raw_today)
            rr = _f(raw_rem) or 0.0
            if rt is not None:
                exp_raw = max(0.0, rt - rr)
        if etoday is not None and exp_raw is not None and exp_raw >= 0.5:
            cal_exp = exp_raw * fwd_scale
            if cal_exp >= 0.5:
                intra = _clip(etoday / cal_exp, *INTRA_REMAINING_CLIP)
                rem_scale = fwd_scale * intra

    def _d(raw: Any, scale: float) -> float | None:
        v = _f(raw)
        if v is None:
            return None
        return round(max(0.0, v * scale), 3)

    def _blend_p10(damp: float | None, p10: Any) -> float | None:
        if damp is None:
            return None
        p = _f(p10)
        if p is None or p <= 0 or p >= damp:
            return damp
        return round(0.75 * damp + 0.25 * p, 3)

    pv["solcast_today_kwh_dampened"] = _d(raw_today, fwd_scale)
    tom_planned = _d(raw_tom, fwd_scale)
    rem_planned = _d(raw_rem, rem_scale)
    pv["solcast_tomorrow_kwh_planned"] = tom_planned
    pv["solcast_remaining_today_kwh_planned"] = rem_planned
    rem_cover = rem_planned
    if intra is not None:
        etoday_c = _f(pv.get("pv_etoday_kwh"))
        exp_raw_c = _f(meta.get("expected_so_far_kwh"))
        if exp_raw_c is None:
            rt_c = _f(raw_today)
            rr_c = _f(raw_rem) or 0.0
            if rt_c is not None:
                exp_raw_c = max(0.0, rt_c - rr_c)
        if etoday_c is not None and exp_raw_c is not None and exp_raw_c >= 0.5:
            cal_exp_c = exp_raw_c * fwd_scale
            if cal_exp_c >= 0.5:
                intra_cover = _clip(etoday_c / cal_exp_c, *INTRA_COVER_CLIP)
                rem_cover = _d(raw_rem, fwd_scale * intra_cover)
    pv["solcast_remaining_today_kwh_planned_cover"] = rem_cover
    pv["solcast_tomorrow_kwh_dampened"] = _blend_p10(
        tom_planned, pv.get("estimate10_tomorrow_kwh")
    )
    pv["solcast_remaining_today_kwh_dampened"] = _blend_p10(
        rem_planned, pv.get("estimate10_remaining_kwh")
    )
    if intra is not None:
        pv["intraday_remaining_bias"] = round(intra, 3)
    pv["scale_applied"] = round(fwd_scale, 4)
    pv["remaining_scale_applied"] = round(rem_scale, 4)
    pv["accuracy_scale_applied"] = abs(rs - 1.0) >= 0.02
    return pv


def forecasts_from_archive(rec: dict[str, Any]) -> tuple[date | None, dict[str, Any]]:
    """Pull plan-date + load/PV forecasts from a plan_*.json archive."""
    saved = rec.get("saved_at") or ""
    plan_d: date | None = None
    try:
        dt = datetime.fromisoformat(str(saved).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        plan_d = dt.astimezone(TZ).date()
    except (TypeError, ValueError):
        plan_d = None
    sur = rec.get("surplus") if isinstance(rec.get("surplus"), dict) else {}
    lf = sur.get("load_forecast") if isinstance(sur.get("load_forecast"), dict) else {}
    if not lf:
        # v2 archives (plan_*_v2.json, Oct 2026 on) keep the load forecast under
        # facts_summary.load and carry no daily PV forecast (audit fix 3).
        fs = rec.get("facts_summary") if isinstance(rec.get("facts_summary"), dict) else {}
        lf = fs.get("load") if isinstance(fs.get("load"), dict) else {}
    pv = rec.get("pv") if isinstance(rec.get("pv"), dict) else {}
    load_today = _f(lf.get("full_day_today_kwh") or lf.get("assumed_daily_load_kwh"))
    load_tomorrow = _f(lf.get("tomorrow_kwh"))
    return plan_d, {
        "load_today": load_today,
        "load_tomorrow": load_tomorrow,
        "load_today_raw": _f(lf.get("accuracy_raw_full_day_today_kwh")) or load_today,
        "load_tomorrow_raw": _f(lf.get("accuracy_raw_tomorrow_kwh")) or load_tomorrow,
        "pv_today_raw": _f(pv.get("solcast_today_kwh_raw") or pv.get("solcast_today_kwh")),
        "pv_today_damp": _f(pv.get("solcast_today_kwh_dampened")),
        "pv_tomorrow_raw": _f(
            pv.get("solcast_tomorrow_kwh_raw") or pv.get("solcast_tomorrow_kwh")
        ),
        "pv_tomorrow_damp": _f(pv.get("solcast_tomorrow_kwh_dampened")),
    }


def bootstrap_from_archives(
    ledger: dict[str, Any],
    *,
    history_dir: Path | None = None,
    only_dates: set[str] | None = None,
) -> int:
    """Seed missing forecasts from plan archives. Later files overwrite earlier.

    only_dates: read only archives whose filename date is in this set (plan days)."""
    hist = history_dir or HISTORY_DIR
    if not hist.is_dir():
        return 0
    n = 0
    files = sorted(hist.glob("plan_*.json"))
    if only_dates is not None:
        files = [fp for fp in files if fp.name[5:15] in only_dates]
    for fp in files:
        try:
            rec = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict):
            continue
        plan_d, fc = forecasts_from_archive(rec)
        if plan_d is None:
            # filename plan_YYYY-MM-DD_HHMMSS.json
            name = fp.name
            if len(name) >= 15:
                try:
                    plan_d = date.fromisoformat(name[5:15])
                except ValueError:
                    continue
            else:
                continue
        before = json.dumps(_day(ledger, (plan_d + timedelta(days=1)).isoformat()), sort_keys=True)
        record_forecasts(
            ledger,
            plan_date=plan_d,
            load_today_kwh=fc.get("load_today"),
            load_today_raw_kwh=fc.get("load_today_raw") or fc.get("load_today"),
            load_tomorrow_kwh=fc.get("load_tomorrow"),
            load_tomorrow_raw_kwh=fc.get("load_tomorrow_raw") or fc.get("load_tomorrow"),
            pv_today_raw_kwh=fc.get("pv_today_raw"),
            pv_today_dampened_kwh=fc.get("pv_today_damp"),
            pv_tomorrow_raw_kwh=fc.get("pv_tomorrow_raw"),
            pv_tomorrow_dampened_kwh=fc.get("pv_tomorrow_damp"),
        )
        after = json.dumps(_day(ledger, (plan_d + timedelta(days=1)).isoformat()), sort_keys=True)
        if after != before:
            n += 1
    return n


def missing_load_forecast_days(
    ledger: dict[str, Any], *, today: date, lookback: int = LOAD_LEARN_LOOKBACK
) -> list[str]:
    """Completed days in the last `lookback` days with no recorded load forecast."""
    days = ledger.get("days") or {}
    out = []
    for i in range(1, lookback + 1):
        d = (today - timedelta(days=i)).isoformat()
        r = days.get(d)
        if not isinstance(r, dict) or r.get("load_forecast_kwh") is None:
            out.append(d)
    return out


def archive_dates_for(days: list[str]) -> set[str]:
    """Plan-archive dates that hold forecasts for these days: the day itself
    (same-day forecast) and the day before (prior-evening forecast)."""
    out: set[str] = set()
    for d in days:
        try:
            dd = date.fromisoformat(d)
        except ValueError:
            continue
        out.add(dd.isoformat())
        out.add((dd - timedelta(days=1)).isoformat())
    return out


def refresh_accuracy(
    *,
    load_by_day: dict[str, float] | None,
    pv_by_day: dict[str, float] | None,
    today: date,
    ledger_path: Path | None = None,
    history_dir: Path | None = None,
    persist: bool = True,
    sold_by_day: dict[str, float] | None = None,
    bought_by_day: dict[str, float] | None = None,
    batt_charge_by_day: dict[str, float] | None = None,
    batt_discharge_by_day: dict[str, float] | None = None,
    pv_hourly_by_day: dict[str, dict[int, float]] | None = None,
) -> dict[str, Any]:
    """Load ledger, bootstrap if thin, settle actuals, compute scales, persist."""
    path = ledger_path or LEDGER_PATH
    ledger = load_ledger(path)
    days = ledger.get("days") or {}
    scored = sum(
        1
        for d, r in days.items()
        if isinstance(r, dict)
        and str(d) < today.isoformat()
        and (r.get("load_forecast_kwh") is not None or r.get("pv_forecast_raw_kwh") is not None)
    )
    if scored < PV_LEARN_DAYS:
        bootstrap_from_archives(ledger, history_dir=history_dir)
    else:
        gap = missing_load_forecast_days(ledger, today=today)
        if gap:
            bootstrap_from_archives(ledger, history_dir=history_dir, only_dates=archive_dates_for(gap))
    bootstrap_used_1605(ledger, history_dir=history_dir)
    settle_actuals(
        ledger, load_by_day=load_by_day, pv_by_day=pv_by_day, today=today
    )
    settle_pv_buckets(ledger, pv_hourly_by_day, today=today)
    settle_energy(
        ledger,
        sold_by_day=sold_by_day,
        bought_by_day=bought_by_day,
        batt_charge_by_day=batt_charge_by_day,
        batt_discharge_by_day=batt_discharge_by_day,
        today=today,
    )
    attach_plan_outcomes(ledger, history_dir=history_dir)
    ledger["days"] = prune_days(ledger.get("days") or {}, today=today)
    rolling = compute_rolling(ledger, today=today)
    line = format_accuracy_line(ledger, today=today)
    completed = _completed_days(ledger, today=today)
    history = [history_row(r) for r in _history_days(ledger, today=today)]
    html = format_history_html(history)
    if persist:
        try:
            save_ledger(ledger, path)
        except OSError:
            pass
    mean_parts = [p for p in (rolling.get("load_mean_pct"), rolling.get("pv_mean_pct")) if p is not None]
    mean_pct = round(sum(mean_parts) / len(mean_parts), 1) if mean_parts else None
    return {
        "ledger": ledger,
        "rolling": rolling,
        "line": line,
        "days": completed,
        "history": history,
        "history_table_html": html,
        "mean_pct": mean_pct,
        "load_scale": rolling.get("load_scale") or 1.0,
        "pv_scale": rolling.get("pv_scale") or 1.0,
    }


def sensor_payload(acc: dict[str, Any]) -> dict[str, Any]:
    """HA sensor state + attributes. Numeric state enables LTS."""
    mean = acc.get("mean_pct")
    line = acc.get("line") or ""
    rolling = acc.get("rolling") or {}
    days_out = []
    for rec in acc.get("days") or []:
        if not isinstance(rec, dict):
            continue
        days_out.append(
            {
                "date": rec.get("date"),
                "date_label": format_day_label(rec.get("date"), long=True),
                "load_forecast_kwh": rec.get("load_forecast_kwh"),
                "load_actual_kwh": rec.get("load_actual_kwh"),
                "load_accuracy_pct": rec.get("load_accuracy_pct"),
                "load_fc_1605_remaining_kwh": rec.get("load_fc_1605_remaining_kwh"),
                "load_remaining_actual_kwh": rec.get("load_remaining_actual_kwh"),
                "load_remaining_accuracy_pct": rec.get("load_remaining_accuracy_pct"),
                "pv_forecast_dampened_kwh": rec.get("pv_forecast_dampened_kwh"),
                "pv_forecast_raw_kwh": rec.get("pv_forecast_raw_kwh"),
                "pv_actual_kwh": rec.get("pv_actual_kwh"),
                "pv_accuracy_pct": rec.get("pv_accuracy_pct"),
                "pv_clear_sky": rec.get("pv_clear_sky"),
                "pv_clear_accuracy_pct": rec.get("pv_clear_accuracy_pct"),
            }
        )
    yest = days_out[0] if days_out else {}
    history = acc.get("history") or []
    html = acc.get("history_table_html") or format_history_html(history)
    return {
        "state": mean if mean is not None else "unknown",
        "attributes": {
            "friendly_name": "AI Solar — Forecast accuracy (5 day)",
            "unit_of_measurement": "%",
            "icon": "mdi:target",
            "state_class": "measurement",
            "accuracy_line": line,
            "days": days_out,
            "history": history,
            "history_n": len(history),
            "history_table_html": html,
            "load_scale": rolling.get("load_scale"),
            "pv_scale": rolling.get("pv_scale"),
            "days_n": rolling.get("days_n"),
            "pv_ratio_n": rolling.get("pv_ratio_n"),
            "yesterday_load_pct": yest.get("load_accuracy_pct"),
            "yesterday_load_remaining_pct": yest.get("load_remaining_accuracy_pct"),
            "yesterday_pv_pct": yest.get("pv_accuracy_pct"),
            "load_remaining_mean_pct": rolling.get("load_remaining_mean_pct"),
            "pv_clear_mean_pct": rolling.get("pv_clear_mean_pct"),
            "pv_clear_days_n": rolling.get("pv_clear_days_n"),
            "note": (
                "Display vs used forecast (PV dampened, last 5). "
                "Load 00:05 + remaining 16:05; PV also scored on clear-sky days. "
                "Load scale 5d; PV site scale 14d actual/raw (replace-not-stack). "
                "history_table_html = all scored days + sold/buyback."
            ),
        },
    }


if __name__ == "__main__":
    assert accuracy_pct(10, 9) == 90.0
    assert accuracy_pct(20, 15) == 75.0
    assert accuracy_pct(20, 19.8) == 99.0
    assert accuracy_pct(None, 10) is None
    led = empty_ledger()
    today = date(2026, 8, 11)
    # Seed 5 completed days
    for i, (ld_f, ld_a, pv_f, pv_a) in enumerate(
        [
            (12.5, 11.25, 20.0, 15.0),
            (12.0, 10.44, 18.0, 17.82),
            (13.0, 12.0, 16.0, 12.0),
            (11.5, 11.5, 22.0, 16.5),
            (12.2, 11.0, 19.0, 14.25),
        ]
    ):
        d = today - timedelta(days=5 - i)
        rec = _day(led, d.isoformat())
        rec["load_forecast_kwh"] = ld_f
        rec["load_forecast_raw_kwh"] = ld_f
        rec["load_actual_kwh"] = ld_a
        rec["pv_forecast_raw_kwh"] = pv_f
        rec["pv_forecast_dampened_kwh"] = pv_f * 0.95
        rec["pv_actual_kwh"] = pv_a
    settle_actuals(led, load_by_day={}, pv_by_day={}, today=today)
    roll = compute_rolling(led, today=today)
    line = format_accuracy_line(led, today=today)
    assert "yesterday" in line or "of August" in line
    assert "load" in line and "PV" in line
    assert "damp" in line and "raw" in line
    assert LOAD_SCALE_CLIP[0] <= roll["load_scale"] <= LOAD_SCALE_CLIP[1]
    # Only 5 completed days — below MIN_PV_LEARN_DAYS so PV site scale stays 1.0
    assert roll["pv_scale"] == 1.0
    assert roll["pv_ratio_n"] == 5
    lf = apply_load_accuracy_scale(
        {"full_day_today_kwh": 10.0, "tomorrow_kwh": 10.0, "today_used_kwh": 4.0,
         "remaining_today_kwh": 6.0, "load_method": "weighted_hh_profile"},
        1.10,
    )
    assert lf["full_day_today_kwh"] == 11.0
    assert lf["remaining_today_kwh"] == 7.0
    lf2 = apply_load_accuracy_scale(
        {
            "full_day_today_kwh": 12.0,
            "assumed_daily_load_kwh": 12.0,
            "today_used_kwh": 11.9,
            "remaining_today_kwh": 0.1,
            "load_method": "weighted_hh_profile",
        },
        0.85,
    )
    assert lf2["full_day_today_kwh"] >= 11.9
    assert lf2["remaining_today_kwh"] == 0.0
    pv = apply_pv_accuracy_scale(
        {
            "solcast_tomorrow_kwh_raw": 20.0,
            "dampen_factor": 1.0,
            "site_bias": 1.0,
            "site_bias_meta": {"bias": 1.0},
        },
        0.80,
    )
    assert pv["solcast_tomorrow_kwh_dampened"] == 16.0
    # D24: intra-day 0.7 must not stack onto tomorrow
    stacked = apply_pv_accuracy_scale(
        {
            "solcast_tomorrow_kwh_raw": 20.0,
            "dampen_factor": 1.0,
            "site_bias": 0.7,
            "site_bias_meta": {"bias": 0.7, "applied": True, "expected_so_far_kwh": 10.0},
            "pv_etoday_kwh": 7.0,
            "solcast_today_kwh_raw": 20.0,
            "solcast_remaining_today_kwh_raw": 10.0,
        },
        0.55,
    )
    assert stacked["solcast_tomorrow_kwh_dampened"] == 11.0
    dlt, dpct = signed_diff(11.2, 11.09)
    assert dlt == 0.11 and dpct == 1.0
    rec_e = {"bought_kwh": 6.7, "plan_charge_kwh": 0.0}
    sh, em, bb = energy_flags(rec_e)
    assert sh and em and bb == 6.7
    rec_ok = {"bought_kwh": 7.2, "plan_charge_kwh": 7.0}
    sh2, em2, bb2 = energy_flags(rec_ok)
    assert (not sh2) and (not em2) and bb2 == 0.2
    rec_arb = {
        "bought_kwh": 21.7,
        "plan_charge_kwh": 0.0,
        "sold_kwh": 18.9,
        "batt_charge_kwh": 30.7,
    }
    sh3, em3, bb3 = energy_flags(rec_arb)
    assert (not sh3) and (not em3) and bb3 == 21.7
    rec_chg = {"bought_kwh": 6.0, "plan_charge_kwh": 0.0, "batt_charge_kwh": 15.0}
    sh4, em4, bb4 = energy_flags(rec_chg)
    assert (not sh4) and (not em4) and bb4 == 6.0
    settle_energy(
        led,
        sold_by_day={(today - timedelta(days=1)).isoformat(): 3.6},
        bought_by_day={(today - timedelta(days=1)).isoformat(): 0.0},
        batt_charge_by_day={(today - timedelta(days=1)).isoformat(): 8.4},
        batt_discharge_by_day={(today - timedelta(days=1)).isoformat(): 5.5},
        today=today,
    )
    hist = [history_row(r) for r in _history_days(led, today=today)]
    html = format_history_html(hist)
    assert "Load and PV" in html and "Import" in html
    assert "<style>" not in html and "style=" not in html
    print("ok", line, roll)
