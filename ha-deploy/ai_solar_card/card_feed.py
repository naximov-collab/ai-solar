"""Display-only feed for the solar battery card.

Reads the newest plan archive and Home Assistant state. Publishes
sensor.ai_solar_card. Does not import the planner and does not call
any service except set_state on that sensor.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import appdaemon.plugins.hass.hassapi as hass
except ImportError:
    hass = None

TZ = ZoneInfo("Europe/London")
HIST_DIR = Path("/config/ai_solar/history")
WRITER_STATE_FILE = Path("/config/ai_solar/v2_writer_state.json")  # refreshed by the 5-min sync tick
IMPORT_RATE_ENTITY = "sensor.octopus_energy_electricity_00x0000000_1000000000001_current_rate"
ARCHIVE_MAX_AGE = timedelta(minutes=40)
APPLY_STALE_S = 20 * 60
FLOOR_PCT = 20.0
FILL_CEILING = 93.0
try:
    from ai_solar.efficiency import ETA_CHARGE as CHARGE_ETA
except ImportError:  # pragma: no cover - planner package not importable
    CHARGE_ETA = 0.92
ENTITY = "sensor.ai_solar_card"

INTENT_ENTITY = "sensor.ai_solar_intent"
MODE_ENTITY = "sensor.ai_solar_plan_mode"
SUMMARY_ENTITY = "sensor.ai_solar_plan_summary"
SOC_ENTITY = "sensor.solarsynkv3_0000000000_battery_soc"
ENERGY_ENTITY = "sensor.battery_soc_kwh"
POWER_ENTITY = "sensor.ai_solar_export_power_kw"
BATTERY_W_ENTITY = "sensor.solarsynkv3_0000000000_battery_power"
PV_TODAY_ENTITY = "sensor.solarsynkv3_0000000000_pv_etoday"  # inverter PV generated today, resets ~00:00
SOLCAST_LEFT_ENTITY = "sensor.solcast_pv_forecast_forecast_remaining_today"  # raw rest of today; only scaled, never shown
# SunSynk battery_power is positive while the pack is discharging.
# A real grid charge is well below a few hundred watts in that sign.
CHARGE_WATTS = -1500.0
COMMANDS = "input_boolean.ai_solar_inverter_control_enabled"
PLANNER = "input_boolean.ai_solar_planner_enabled"
CHARGE_GATE = "input_boolean.ai_solar_charge_enabled"
EXPORT_GATE = "input_boolean.ai_solar_export_enabled"
PHASE = "input_select.ai_solar_control_phase"
ARCH = "input_select.ai_solar_architecture"
HOLIDAY = "input_boolean.ai_solar_holiday_mode"
PLAN_TIME = "input_datetime.ai_solar_primary_run_time"


def _num(value):
    try:
        if value is None or value == "" or value == "unavailable" or value == "unknown":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _round1(value):
    if value is None:
        return None
    return round(float(value) + 0.0, 1)


def _as_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _minutes(clock):
    if not isinstance(clock, str) or ":" not in clock:
        return None
    parts = clock.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


def _half_hours(start, end) -> int:
    sm = _minutes(start)
    em = _minutes(end)
    if sm is None or em is None:
        return 0
    if em <= sm:
        em += 24 * 60
    return max(0, (em - sm) // 30)


def _parse_stamp(name: str, now: datetime):
    # plan_YYYY-MM-DD_HHMMSS_v2.json
    stem = name.replace("plan_", "").replace("_v2.json", "")
    try:
        local = datetime.strptime(stem, "%Y-%m-%d_%H%M%S").replace(tzinfo=TZ)
    except ValueError:
        return None
    return local.astimezone(now.tzinfo or TZ)


def load_newest_plan(hist_dir: Path, now: datetime):
    """Return (record or None, filename or None, age_note)."""
    if not hist_dir.is_dir():
        return None, None, "missing"
    names = sorted(p.name for p in hist_dir.glob("plan_*_v2.json"))
    if not names:
        return None, None, "missing"
    name = names[-1]
    stamped = _parse_stamp(name, now)
    if stamped is None or now - stamped > ARCHIVE_MAX_AGE:
        return None, name, "stale"
    try:
        record = json.loads((hist_dir / name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, name, "unreadable"
    if not isinstance(record, dict):
        return None, name, "unreadable"
    return record, name, "ok"


def read_plan_file(hist_dir: Path, name):
    """The named archive (used for the last known plan when it is stale), or None."""
    if not name:
        return None
    try:
        record = json.loads((Path(hist_dir) / name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return record if isinstance(record, dict) else None


def read_writer_file(path: Path) -> dict:
    """v2_writer_state.json: the writer's own state, updated by every sync tick."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_fp(record):
    if not isinstance(record, dict):
        return None
    return ((record.get("intent") or {}).get("fingerprint")
            or ((record.get("plan") or {}).get("meta") or {}).get("intent_fingerprint"))


def held_plan_current(record, writer_file: dict, now: datetime) -> bool:
    """True when an older archive is still the plan being carried out.

    The planner does not re-plan inside a live charge or hold window (extra
    triggers skip it), so a 7-hour 19:00-02:00 hold has no new archive. The plan
    is still current while the writer's 5-min sync tick is fresh, a window is
    live or booked, and the writer runs the same intent fingerprint."""
    if not isinstance(record, dict) or not writer_file:
        return False
    if str(writer_file.get("charge_state") or "") not in ("live", "armed", "reserved") and \
            str(writer_file.get("sell_state") or "") not in ("live", "armed"):
        return False
    fp = _record_fp(record)
    if not fp or writer_file.get("intent_fp") != fp:
        return False
    last = _ex_dt(writer_file.get("last_apply_iso"))
    return last is not None and (now - last).total_seconds() <= APPLY_STALE_S


def unique_horizon_days(days, remaining_today):
    """One row per offset 0, 1 and 2. Offset 0 keeps the remaining-today load."""
    if not isinstance(days, list):
        return []
    by_off = {}
    for row in days:
        if not isinstance(row, dict):
            continue
        try:
            off = int(row.get("offset_days") or 0)
        except (TypeError, ValueError):
            continue
        if off < 0 or off > 2:
            continue
        prev = by_off.get(off)
        if prev is None:
            by_off[off] = row
            continue
        if off != 0:
            continue
        prev_load = _num(prev.get("load_kwh"))
        cur_load = _num(row.get("load_kwh"))
        if remaining_today is not None:
            prev_d = 1e9 if prev_load is None else abs(prev_load - remaining_today)
            cur_d = 1e9 if cur_load is None else abs(cur_load - remaining_today)
            if cur_d < prev_d:
                by_off[off] = row
        elif cur_load is not None and (prev_load is None or cur_load < prev_load):
            by_off[off] = row
    out = []
    for off in sorted(by_off):
        chosen = dict(by_off[off])
        if off == 0 and remaining_today is not None:
            load = _num(chosen.get("load_kwh"))
            if load is None or load > remaining_today + 0.5:
                chosen["load_kwh"] = remaining_today
        out.append(chosen)
    return out


def _sun_kwh(row):
    planned = row.get("planned_kwh")
    if planned is None:
        planned = row.get("raw_kwh")
    return _num(planned)


def _day_label(off: int, row: dict) -> str:
    if off == 0:
        return "Rest of today"
    if off == 1:
        return "Tomorrow"
    label = str(row.get("label") or "").strip()
    if label.lower().startswith("saturday"):
        return "Sat " + label.split()[-2] if "Oct" in label or any(ch.isdigit() for ch in label) else "Day after"
    # "Saturday 17 Oct" → "Sat 17"
    parts = label.split()
    if len(parts) >= 2 and parts[1][:2].isdigit():
        return parts[0][:3] + " " + parts[1]
    return label or "Day after"


def build_days(record):
    fs = (record or {}).get("facts_summary") or {}
    load = fs.get("load") if isinstance(fs.get("load"), dict) else {}
    remaining = _num(load.get("remaining_today_kwh"))
    horizon = ((fs.get("pv") or {}).get("horizon") or {}) if isinstance(fs.get("pv"), dict) else {}
    rows = unique_horizon_days(horizon.get("days") if isinstance(horizon, dict) else None, remaining)
    days = []
    for row in rows:
        try:
            off = int(row.get("offset_days") or 0)
        except (TypeError, ValueError):
            off = 0
        house = _num(row.get("load_kwh"))
        sun = _sun_kwh(row)
        short = None
        if house is not None and sun is not None:
            short = max(0.0, house - sun)
        days.append(
            {
                "offset": off,
                "label": _day_label(off, row),
                "house": _round1(house),
                "sun": _round1(sun),
                "short": _round1(short),
                "dull": bool(short is not None and short > 0.5),
            }
        )
    return days


def _battery(record, live_soc, live_energy):
    batt = ((record or {}).get("facts_summary") or {}).get("battery") or {}
    cap = _num(batt.get("capacity_kwh")) or 32.0
    energy = _num(live_energy)
    if energy is None:
        energy = _num(batt.get("energy_kwh"))
    soc = _num(live_soc)
    if soc is None:
        soc = _num(batt.get("soc_pct"))
    if energy is None and soc is not None:
        energy = cap * soc / 100.0
    if soc is None and energy is not None and cap:
        soc = energy / cap * 100.0
    return soc, energy, cap


def _meta(record):
    plan = (record or {}).get("plan") or {}
    intent = (record or {}).get("intent") or {}
    meta = {}
    if isinstance(intent.get("meta"), dict):
        meta.update(intent["meta"])
    if isinstance(plan.get("meta"), dict):
        meta.update(plan["meta"])
    reasons = intent.get("reasons") or []
    if not isinstance(reasons, list):
        reasons = [str(reasons)]
    charge = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    export = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    return meta, [str(r) for r in reasons], charge, export


def _live_buy(intent_body, writer):
    charge = intent_body.get("charge") if isinstance(intent_body.get("charge"), dict) else {}
    export = intent_body.get("export") if isinstance(intent_body.get("export"), dict) else {}
    if charge.get("enabled"):
        return {
            "start": charge.get("start"),
            "end": charge.get("end"),
            "day": charge.get("day") or "today",
            "date": charge.get("date"),
            "kwh": _num(charge.get("kwh")),
            "rate": _num(charge.get("avg_rate_gbp")),
            "cost": _num(charge.get("cost_gbp")),
            "soc_end": _num(charge.get("soc_end_pct")),
            "kind": charge.get("kind"),
            "tag": writer.get("charge_state") or "booked",
            "source": "intent",
        }
    if writer.get("pending_charge_start"):
        return {
            "start": writer.get("pending_charge_start"),
            "end": writer.get("pending_charge_end"),
            "day": "today",
            "date": writer.get("pending_charge_date"),
            "kwh": None,
            "rate": None,
            "cost": None,
            "soc_end": _num(writer.get("pending_charge_target")),
            "kind": writer.get("pending_charge_kind"),
            "tag": "waiting",
            "source": "pending",
        }
    state = str(writer.get("charge_state") or "")
    if state in ("live", "armed", "reserved") and writer.get("charge_start"):
        return {
            "start": writer.get("charge_start"),
            "end": writer.get("charge_end"),
            "day": "today",
            "date": writer.get("charge_date"),
            "kwh": None,
            "rate": None,
            "cost": None,
            "soc_end": _num(writer.get("charge_target")),
            "kind": writer.get("charge_kind"),
            "tag": state,
            "source": "writer",
        }
    return None


def _shown_kwh(buy, slot_fits, room):
    asked = None if buy is None else buy.get("kwh")
    caps = [v for v in (asked, slot_fits, room) if v is not None and v >= 0]
    if asked is None:
        return None, None
    shown = min(caps) if caps else asked
    note = None
    if shown + 0.05 < asked:
        note = f"Plan asked for {_round1(asked)} kWh."
    return shown, note


def _apply_walk(days, walk):
    """Show the house energy the decision walk subtracts.

    Today is the remaining walk. Every later day is the one later-day
    figure that walk uses. Sun stays the forecast already on the row.
    """
    if not isinstance(walk, dict):
        return days
    left = _num(walk.get("left_today_kwh"))
    later = _num(walk.get("tomorrow_kwh"))
    out = []
    for day in days:
        row = dict(day)
        house = row.get("house")
        if row.get("offset") == 0 and left is not None:
            house = left
        elif int(row.get("offset") or 0) > 0 and later is not None:
            house = later
        sun = row.get("sun")
        short = None
        if house is not None and sun is not None:
            short = max(0.0, float(house) - float(sun))
        row["house"] = _round1(house) if house is not None else None
        row["short"] = _round1(short) if short is not None else None
        row["dull"] = bool(short is not None and short > 0.5)
        out.append(row)
    return out


def _active_rule(buy, meta, reasons):
    kind = str((buy or {}).get("kind") or "")
    rate = (buy or {}).get("rate")
    text = " ".join(reasons)
    if buy is None and meta.get("forecast_plunge_hold"):
        return "free_power_forecast_wait"
    if buy is None:
        return "hold"
    if meta.get("price_ladder") or kind == "price_ladder":
        return "price_rise"
    if meta.get("opportunity_fill") or kind == "opportunity":
        return "cheap_slot"
    if meta.get("best_price_fill") or (kind == "fill_bridge" and rate is not None and rate > 0):
        return "dull_spell"
    if kind == "fill_bridge" and rate is not None and rate <= 0:
        return "free_power"
    if kind in ("bms_slice", "cover", "hole") or "D30 BMS" in text or "C16 cheapest-slot" in text:
        return "just_enough"
    return "hold"


def _rules(active, meta, weather_on):
    rung = meta.get("price_ladder_pct")
    rise = "Tomorrow's cheapest price outside 4pm–8pm is at least 3p higher than today's cheap price, so buy a little extra and hold nearer 25%."
    if rung in (30, 30.0, "30"):
        rise = "Tomorrow's cheapest price outside 4pm–8pm is at least 3p higher, and the day after still looks dearer, so buy a little extra and hold nearer 30%."
    dull = "At least two of the next three days are short of sun, so buy that shortfall at the cheapest price we can see, when that price is today."
    if active == "hold" and weather_on:
        dull = dull + " Waiting: the cheapest price is not today, or a cheaper price is still forecast."
    specs = [
        ("free_power", "A price of 0p or less is published, so fill up to 93%."),
        ("dull_spell", dull),
        ("price_rise", rise),
        ("cheap_slot", "Buy on the cheapest published slot still open before 4pm, enough for the battery to stay above 20% until the next cheap slot. The check uses a heavier house figure than the average, so a quiet hour does not shrink it."),
        ("just_enough", "A cheaper price is later, or the forecast still shows free power, so buy only enough to stay above 20%. That check uses a heavier house figure than the average, so a quiet hour does not shrink it."),
        ("always", "Always: never buy 4pm–8pm. Never plan below 20%. Never charge above 93%."),
    ]
    if active == "free_power_forecast_wait":
        clock = meta.get("forecast_plunge_clock") or "later"
        specs[0] = (
            "free_power",
            f"The forecast still shows free power from {clock}, so wait and then fill up to 93%.",
        )
    out = []
    for rid, text in specs:
        if rid == "always":
            state = "always"
        elif rid == active or (active == "free_power_forecast_wait" and rid == "free_power"):
            state = "active"
        else:
            state = "off"
        if (
            state == "active"
            and rid in ("cheap_slot", "just_enough", "price_rise")
            and meta.get("live_load_ceiling")
        ):
            text = (
                text
                + " The house is using more than usual right now, so this charge is sized to keep the battery above 20%."
            )
        out.append({"id": rid, "text": text, "state": state})
    return out


def _when_buy(buy, now: datetime) -> str:
    start = buy.get("start") or "—"
    end = buy.get("end") or "—"
    date = str(buy.get("date") or "")
    today = now.astimezone(TZ).date().isoformat()
    tomorrow = (now.astimezone(TZ).date() + timedelta(days=1)).isoformat()
    if date == today or (not date and str(buy.get("day") or "") == "today"):
        prefix = "Today "
    elif date == tomorrow or str(buy.get("day") or "") == "tomorrow":
        prefix = "Tomorrow "
    elif date:
        prefix = date[8:10] + " "
    else:
        prefix = ""
    return f"{prefix}{start}–{end}"


def _buy_text(buy, shown, note) -> str:
    bits = ["Buy"]
    if shown is not None:
        bits.append(f"{_round1(shown)} kWh")
    rate = buy.get("rate")
    if rate is not None:
        pence = _round1(rate * 100.0)
        cost = buy.get("cost")
        if shown is not None and buy.get("kwh"):
            cost = rate * shown
        cost_bit = f" (about £{cost:.2f})" if cost is not None else ""
        bits.append(f"at {pence}p{cost_bit}")
    if buy.get("soc_end") is not None:
        bits.append(f"→ battery about {_round1(buy.get('soc_end'))}%")
    text = " ".join(bits)
    if note:
        text = text + " " + note
    return text


def _tag(buy, now: datetime) -> str:
    state = str(buy.get("tag") or "")
    if state == "live":
        return "charging"
    if state in ("waiting", "reserved", "armed"):
        return "booked"
    start = _minutes(str(buy.get("start") or ""))
    now_m = now.astimezone(TZ).hour * 60 + now.astimezone(TZ).minute
    if start is not None and now_m >= start and state not in ("idle", ""):
        return "charging"
    return "booked"


def _events(buy, now: datetime, shown, note, plan_clock: str):
    local = now.astimezone(TZ)
    now_m = local.hour * 60 + local.minute
    events = []
    if buy is None:
        events.append({"when": "Now", "text": "Battery runs the house.", "tag": ""})
    else:
        start_m = _minutes(str(buy.get("start") or ""))
        if start_m is not None and now_m < start_m and str(buy.get("tag") or "") != "live":
            events.append(
                {"when": f"Now–{buy.get('start')}", "text": "Battery runs the house.", "tag": ""}
            )
        events.append(
            {
                "when": _when_buy(buy, now),
                "text": _buy_text(buy, shown, note),
                "tag": _tag(buy, now),
            }
        )
    if now_m < 20 * 60:
        events.append(
            {"when": "16:00–20:00", "text": "Peak price: never buys. Battery runs the house.", "tag": ""}
        )
    events.append(
        {
            "when": "Overnight",
            "text": "No further buy booked. At 20% the house switches to the grid.",
            "tag": "",
        }
    )
    clock = (plan_clock or "16:05:00")[:5]
    plan_m = _minutes(clock) or (16 * 60 + 5)
    when = "Today " + clock if now_m < plan_m else "Tomorrow " + clock
    events.append({"when": when, "text": "Prices are checked and the plan is looked at again.", "tag": ""})
    return events


def _sums(days, energy, cap, sun_left, stretch, room, slot_fits, buy, active="hold"):
    dull_short = [d["short"] for d in days if d.get("dull") and d.get("short") is not None]
    stored = None
    if energy is not None and cap:
        stored = max(0.0, energy - cap * FLOOR_PCT / 100.0)
    lines = []
    # The shortfall sum is the dull-spell buy. Another rule must not present it as this purchase.
    if active == "dull_spell" and dull_short and stored is not None:
        total = sum(dull_short)
        lines.append(
            f"Short in total {_round1(total)} − {_round1(stored)} already in the battery above 20% = {_round1(max(0.0, total - stored))}."
        )
    if room is not None:
        sun_bit = f" − sun still due today {_round1(sun_left)}" if sun_left is not None else ""
        lines.append(f"Can buy at most: room up to 93% {_round1(room)}{sun_bit}.")
    if buy is not None and slot_fits is not None:
        lines.append(f"This slot can fit {_round1(slot_fits)} kWh.")
    elif active == "dull_spell" and stretch is not None and not buy:
        lines.append(f"Dull-spell amount, after energy above 20%, is {_round1(stretch)} kWh. No buy is booked.")
    return " ".join(lines)


def _status(flags):
    reasons = []
    if flags.get("plan_valid") is False:
        reasons.append("the plan is not valid")
    if flags.get("soc_deferred"):
        reasons.append("the battery reading was deferred")
    if flags.get("writer_ok") is False:
        reasons.append("the last command did not apply")
    if flags.get("apply_stale"):
        reasons.append("the last command is more than 20 minutes old")
    if flags.get("soc") is None:
        reasons.append("the battery reading is missing")
    if reasons:
        return "attention", "🔴", "Needs a look: " + "; ".join(reasons)
    if not flags.get("commands_on") or flags.get("phase") != "inverter_live":
        return "advice", "⚪", "Advice only: not sending commands"
    notes = []
    if flags.get("planner_on") is False:
        notes.append("the planner is switched off")
    if not flags.get("charge_on"):
        notes.append("charging is switched off")
    if not flags.get("export_on"):
        notes.append("selling is switched off")
    if flags.get("holiday"):
        notes.append("holiday mode is on")
    if flags.get("archive") != "ok":
        notes.append("the saved plan is missing or older than 40 minutes")
    if flags.get("architecture") not in (None, "", "v2", "unknown", "unavailable"):
        if flags.get("architecture") != "v2":
            notes.append("the planner is not on v2")
    if notes:
        return "note", "🟠", "Running, with a note: " + "; ".join(notes)
    return "ok", "🟢", "All normal"


def _window_starts_in_peak(start) -> bool:
    mins = _minutes(start)
    return mins is not None and 16 * 60 <= mins < 20 * 60


def _now_text(writer, buy, battery_w=None) -> str:
    sell_state = str(writer.get("sell_state") or "")
    charge_state = str(writer.get("charge_state") or "")
    if charge_state == "live" and (writer.get("charge_end") or (buy or {}).get("end")):
        end = writer.get("charge_end") or (buy or {}).get("end")
        start = writer.get("charge_start") or (buy or {}).get("start")
        if _window_starts_in_peak(start):
            return (
                f"The {start}–{end} slot cannot charge. "
                "The battery is not taking a charge."
            )
        watts = _num(battery_w)
        if watts is not None and watts <= CHARGE_WATTS:
            return f"Charging from the grid until {end}."
        return "Command is on. The battery is not taking a charge."
    if sell_state in ("live", "armed") and writer.get("sell_end"):
        return f"Selling to the grid until {writer.get('sell_end')}."
    return "Battery is powering the house. Not buying, not selling."


def _fmt_num(value):
    if value is None:
        return "—"
    return f"{_round1(value)}"


def _safety(flags, last_apply, now: datetime) -> str:
    def mark(on):
        return "✓" if on else "○"

    last = "—"
    if isinstance(last_apply, str) and last_apply:
        try:
            dt = datetime.fromisoformat(last_apply)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            last = dt.astimezone(TZ).strftime("%H:%M")
        except ValueError:
            last = "—"
    return (
        f"{mark(flags.get('commands_on'))} Commands on  "
        f"{mark(flags.get('charge_on'))} Charging allowed  "
        f"{mark(flags.get('export_on'))} Selling allowed  "
        f"{mark(flags.get('plan_valid') is not False)} Plan valid.  "
        f"Last command sent: {last}."
    )


def _flux_explain(record, archive_note):
    """plan.meta.explain from a fresh archive when the plan is Flux, else None."""
    if archive_note != "ok" or not isinstance(record, dict):
        return None
    ex = ((record.get("plan") or {}).get("meta") or {}).get("explain")
    if isinstance(ex, dict) and ex.get("strategy") == "flux":
        return ex
    return None


def _ex_dt(value):
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=TZ)).astimezone(TZ)


def _ex_when(ev, now: datetime) -> str:
    now = now.astimezone(TZ)
    st, en = _ex_dt(ev.get("start")), _ex_dt(ev.get("end"))
    if st is None or st <= now or ev.get("when_kind") == "now_until":
        return f"Now–{en.strftime('%H:%M')}" if en is not None else "Now"
    d = st.date()
    if d == now.date():
        word = "Today "
    elif d == now.date() + timedelta(days=1):
        word = "Tomorrow "
    else:
        word = st.strftime("%a ")
    return f"{word}{st.strftime('%H:%M')}" + (f"–{en.strftime('%H:%M')}" if en is not None else "")


def _ex_tag(ev, writer, now: datetime) -> str:
    kind = str(ev.get("kind") or "")
    if kind not in ("flux_backup", "flux_floor", "flux_cheap"):
        return ""
    st, en = _ex_dt(ev.get("start")), _ex_dt(ev.get("end"))
    start = st.strftime("%H:%M") if st else None
    state = str(writer.get("charge_state") or "")
    if writer.get("charge_start") == start and str(writer.get("charge_kind") or kind) == kind:
        if state == "live":
            return "holding" if kind == "flux_floor" else "charging"
        if state in ("armed", "reserved"):
            return "booked"
    if writer.get("pending_charge_start") == start and str(writer.get("pending_charge_kind") or kind) == kind:
        return "booked"
    return "planned"


def _flux_events(ex, writer, now: datetime):
    out = []
    for ev in ex.get("events") or []:
        en = _ex_dt(ev.get("end"))
        if en is not None and en <= now:
            continue
        out.append({"when": _ex_when(ev, now), "text": ev.get("text") or "", "tag": _ex_tag(ev, writer, now)})
    out.append({"when": "Every 10 min", "text": "The plan is checked again. Flux prices are fixed bands.", "tag": ""})
    return out


def _flux_now_text(writer, buy, battery_w):
    if str(writer.get("charge_state") or "") == "live" and str(writer.get("charge_kind") or "") == "flux_floor":
        target = writer.get("charge_target")
        bit = f" at {target}%" if target is not None else ""
        return f"Holding{bit} until {writer.get('charge_end') or '—'}: the house runs from the grid. Not charging."
    return _now_text(writer, buy, battery_w)


def _apply_flux(card, ex, writer, buy, snapshot, energy, cap, days, slot_fits, now):
    """Flux overrides on top of the Agile card. Agile output is untouched."""
    ceil = float(ex.get("ceiling_pct") or 100.0)
    room = None if energy is None or not cap else max(0.0, cap * ceil / 100.0 - energy)
    load = ex.get("load") or {}
    walk = {"left_today_kwh": load.get("plan_left_today_kwh"), "tomorrow_kwh": load.get("plan_tomorrow_kwh")}
    card["days"] = [
        {"label": d["label"], "house": _fmt_num(d["house"]), "sun": _fmt_num(d["sun"]),
         "short": _fmt_num(d["short"]), "dull": "Yes" if d["dull"] else "No"}
        for d in _apply_walk(days, walk)
    ]
    rules = [dict(r) for r in ex.get("rules") or []]
    active = next((r["id"] for r in rules if r.get("state") == "active"), "hold")
    sums = []
    if room is not None:
        sums.append(f"Room up to {ceil:.0f}%: {_round1(room)} kWh.")
    if ex.get("topup_text"):
        sums.append(str(ex["topup_text"]))
    if buy is not None and slot_fits is not None and str(buy.get("kind") or "") != "flux_floor":
        sums.append(f"This slot can fit {_round1(slot_fits)} kWh.")
    card.update({
        "strategy": "flux",
        "tariff_text": ex.get("tariff_text"),
        "bands_text": ex.get("bands_text"),
        "rules_title": ex.get("rules_title") or "Rules (Flux)",
        "ceiling_pct": ceil,
        "room_to_ceiling": _round1(room),
        "now_text": _flux_now_text(writer, buy, snapshot.get("battery_w")),
        "next_events": _flux_events(ex, writer, now),
        "rules": rules,
        "active_rule": active,
        "sums_text": " ".join(sums),
        "holding": not any(e.get("kind") in ("flux_backup", "flux_floor", "flux_cheap")
                           for e in ex.get("events") or []),
        "max_buy": None,
        "stretch": None,
    })
    return card


def _hm(value) -> str:
    d = _ex_dt(value)
    return d.strftime("%H:%M") if d is not None else "—"


def _doing_now(card, writer, buy) -> str:
    """Line 1 of card 1: what the battery is doing now, in a few words."""
    charge_state = str(writer.get("charge_state") or "")
    kind = str(writer.get("charge_kind") or (buy or {}).get("kind") or "")
    end = writer.get("charge_end") or (buy or {}).get("end")
    if charge_state == "live" and kind == "flux_floor":
        t = writer.get("charge_target")
        return f"Holding{f' at {t}%' if t is not None else ''} until {end or '—'}, house on the grid"
    now_text = str(card.get("now_text") or "")
    if now_text.startswith("Charging from the grid"):
        return f"Charging from the grid until {end or '—'}"
    if now_text.startswith("Selling"):
        return f"Selling until {writer.get('sell_end') or '—'}"
    if charge_state == "live":
        return "Charge window open, battery not taking a charge"
    return "Battery running the house"


_ZERO_KWH = __import__("re").compile(r"(?<![\d.])\+?0(?:\.0+)? kWh")


def _zero_charge(ev) -> bool:
    """A charge/top-up event that adds nothing (0.0 kWh, £0.00): not worth a line."""
    kind = str(ev.get("kind") or "").replace("flux_", "")
    if kind not in ("backup", "cheap"):
        return False
    return bool(_ZERO_KWH.search(str(ev.get("short") or ev.get("text") or "")))


def _timeline_flux(ex, now: datetime):
    out = []
    for ev in ex.get("events") or []:
        if ev.get("kind") in ("drain", "gate") or _zero_charge(ev):
            continue
        st, en = _ex_dt(ev.get("start")), _ex_dt(ev.get("end"))
        if en is not None and en <= now:
            continue
        live = st is not None and st <= now
        when = f"{'Now' if live else _hm(ev.get('start'))}–{_hm(ev.get('end'))}"
        out.append({"when": when, "text": str(ev.get("short") or ev.get("text") or "")})
    if any(e.get("kind") == "gate" for e in ex.get("events") or []):
        out.append({"when": "", "text": "Grid charging is switched off"})
    return out[:6]


def _timeline_agile(buy, shown, now: datetime):
    local = now.astimezone(TZ)
    now_m = local.hour * 60 + local.minute
    out = []
    if buy is not None and not (shown is not None and shown < 0.05):
        bits = ["Charge"]
        if shown is not None:
            bits.append(f"+{_round1(shown)} kWh")
        if buy.get("soc_end") is not None:
            bits.append(f"→ {_round1(buy.get('soc_end')):.0f}%")
        text = " ".join(bits)
        rate = buy.get("rate")
        if rate is not None and shown is not None:
            cost = rate * shown
            text += f" · grid pays £{abs(cost):.2f}" if cost < 0 else f" · £{cost:.2f}"
        out.append({"when": _when_buy(buy, now).replace("Today ", ""), "text": text})
    if now_m < 20 * 60:
        out.append({"when": "16:00–20:00", "text": "Peak · no charging"})
    out.append({"when": "Overnight", "text": "Battery runs the house; grid below 20%"})
    return out


def _compact(card, ex, writer, buy, shown, record, archive_note, now: datetime):
    """Short card text (22 Oct). The long attributes stay for debugging."""
    head = f"{card.get('status_mark') or ''} {card.get('battery_line') or '—'} · {_doing_now(card, writer, buy)}"
    card["headline"] = head.strip()
    card["status_note"] = "" if card.get("state") in ("ok", "advice") else str(card.get("status_text") or "")
    card["commands_warning"] = "" if card.get("commands_text") == "ON" else "⚠️ Sending commands is OFF: advice only"
    card["timeline"] = _timeline_flux(ex, now) if ex is not None else _timeline_agile(buy, shown, now)
    br = None
    if archive_note == "ok" and isinstance(record, dict):
        br = ((record.get("plan") or {}).get("meta") or {}).get("brief")
    if isinstance(br, dict):
        card["plan_title"] = str(br.get("title") or "")
        card["plan_text"] = "\n".join(str(x) for x in br.get("lines") or [])
    else:
        card["plan_title"] = ""
        card["plan_text"] = ""
    card["doing"] = _doing_now(card, writer, buy)
    _combined(card, ex, now, [str(x) for x in (br or {}).get("lines") or []] if isinstance(br, dict) else [])
    return card


# One combined card (22 Oct, 12:26): structured fields the dashboard template renders.
_ICON = {"floor": "⏸️", "backup": "🔌", "cheap": "🌙", "peak": "🔴", "gate": "⛔", "sell": "💷", "battery": "🔋"}


def _tidy_step(text: str) -> str:
    return (text.replace(" · house on the grid", "")
                .replace("battery runs the house", "battery")).strip()


def _first_hour(when: str):
    import re as _re
    m = _re.search(r"(\d{1,2}):\d{2}", when or "")
    return int(m.group(1)) if m else None


def _steps(card, ex, now: datetime, brief_lines):
    out = []
    if ex is not None:
        for ev in ex.get("events") or []:
            kind = ev.get("kind")
            if kind in ("drain", "gate"):
                continue
            st, en = _ex_dt(ev.get("start")), _ex_dt(ev.get("end"))
            if en is not None and en <= now:
                continue
            if _zero_charge(ev):
                continue
            live = st is not None and st <= now
            when = f"{'Now' if live else _hm(ev.get('start'))}–{_hm(ev.get('end'))}"
            out.append({"icon": _ICON.get(str(kind or "").replace("flux_", ""), "•"), "when": when,
                        "text": _tidy_step(str(ev.get("short") or ev.get("text") or ""))})
        out = out[:6]
        if any(e.get("kind") == "gate" for e in ex.get("events") or []):
            out.append({"icon": _ICON["gate"], "when": "", "text": "Grid charging is switched off"})
    else:
        for t in card.get("timeline") or []:
            when, text = str(t.get("when") or ""), str(t.get("text") or "")
            if text.startswith("Charge"):
                h = _first_hour(when)
                icon = _ICON["cheap"] if h is not None and h < 7 else _ICON["backup"]
            elif text.startswith("Peak"):
                icon = _ICON["peak"]
            elif when == "Overnight" or text.startswith("Battery"):
                icon = _ICON["battery"]
            else:
                icon = "•"
            out.append({"icon": icon, "when": when, "text": _tidy_step(text)})
    # A sell is only in the brief's what-line: keep that fact as a step.
    for line in brief_lines:
        if " · sell " in f" {line}" or "· sell" in line:
            when, _, rest = line.partition(" · ")
            out.insert(0, {"icon": _ICON["sell"], "when": when.strip(), "text": rest[:1].upper() + rest[1:]})
    return out


def _kwh_txt(v: float) -> str:
    return f"{v:.0f}" if v >= 10 else f"{v:.1f}"


def today_kwh(full, now: datetime):
    """kWh from a daily-energy or today-forecast sensor, or None when it cannot be
    trusted: unavailable, not a number, not updated today (before the midnight
    reset it still shows yesterday), or an unknown unit."""
    if not isinstance(full, dict):
        return None
    try:
        v = float(full.get("state"))
    except (TypeError, ValueError):
        return None
    attrs = full.get("attributes") or {}
    unit = str(attrs.get("unit_of_measurement") or "kWh")
    if unit == "Wh":
        v /= 1000.0
    elif unit != "kWh":
        return None
    when = _ex_dt(full.get("last_updated") or full.get("last_changed"))
    if when is None or when.astimezone(TZ).date() != now.astimezone(TZ).date():
        return None
    if v < 0 or v > 200:
        return None
    return v


def planner_sun_left(record, solcast_left_now):
    """The planner's rest-of-today sun (kWh), from the newest plan archive.

    The archive keeps raw and dampened rest-of-today; the planner's ratio is applied
    to Solcast's live raw rest-of-today so the figure keeps step with the PV meter
    between plans. Without the live value the archived dampened figure is used.
    None when the archive has neither (the brief's figure is used then)."""
    hz = (((record or {}).get("facts_summary") or {}).get("pv") or {}).get("horizon")
    days = hz.get("days") if isinstance(hz, dict) else None
    d0 = next((d for d in days or [] if isinstance(d, dict) and d.get("offset_days") == 0), None)
    if d0 is None:
        return None
    damp, raw = _num(d0.get("dampened_kwh")), _num(d0.get("raw_kwh"))
    if damp is None:
        return None
    if solcast_left_now is not None and raw and raw > 0:
        return max(0.0, solcast_left_now * damp / raw)
    return max(0.0, damp)


def last_plan_text(record, source_file, now: datetime) -> str:
    """'Last plan 14:52' (date added when not today), from the plan's own save time."""
    when = _ex_dt((record or {}).get("saved_at")) if isinstance(record, dict) else None
    if when is None and source_file:
        when = _parse_stamp(str(source_file), now)
        when = when.astimezone(TZ) if when is not None else None
    if when is None:
        return ""
    if when.date() == now.astimezone(TZ).date():
        return f"Last plan {when:%H:%M}"
    return f"Last plan {when:%H:%M} {when:%a} {when.day} {when:%b}"


def _combined(card, ex, now: datetime, brief_lines):
    import re as _re
    use = next((l for l in brief_lines if l.startswith("Rest of today:")), "")
    rest = [l for l in brief_lines if l and not l.startswith("Rest of today:")]
    reason = rest[-1] if rest else ""
    if len(rest) == 1 and (" · buy " in reason or " · sell " in reason):
        reason = ""
    reason = reason.replace(": this tops up so the", ", so the").replace(", not on ", ", not ")
    # The planner's sun/use in the reason are the rest of today: say so, so it does
    # not read against the Today line's "generated of whole day".
    card["reason"] = _re.sub(r"^(Low sun|Sun) \((\S+) kWh\) vs (\S+) kWh use",
                             r"\1 (\2 kWh to go) vs \3 kWh use", reason)
    m = _re.match(r"Rest of today: house (\S+) kWh, sun (\S+) kWh · Tomorrow: house (\S+) kWh, sun (\S+) kWh", use)
    pv_now = card.pop("_pv_today_kwh", None)
    sun_left = card.pop("_sun_left_kwh", None)
    if sun_left is None and m:
        try:
            sun_left = float(m.group(2))
        except ValueError:
            sun_left = None
    if m and pv_now is not None and sun_left is not None:
        # Planner's whole day: generated so far + the planner's (dampened) rest of today.
        card["use_today"] = (f"house {m.group(1)} kWh to go · "
                             f"sun {_kwh_txt(pv_now)} of {_kwh_txt(pv_now + sun_left)} kWh")
    else:
        # Fallback: forecast only (both figures are the rest of today).
        card["use_today"] = f"house {m.group(1)} kWh to go · sun {m.group(2)} kWh to go" if m else ""
    card["use_tomorrow"] = f"house {m.group(3)} kWh · sun {m.group(4)} kWh" if m else ""
    soc = card.pop("soc_pct_raw", None)
    card["soc_pct"] = f"{float(soc):.0f}%" if isinstance(soc, (int, float)) else ""
    card["battery_kwh"] = card.pop("battery_kwh_raw", "") or ""
    card["steps"] = _steps(card, ex, now, brief_lines)
    return card


def build_card(snapshot: dict, record, source_file, archive_note: str, now: datetime) -> dict:
    intent_body = _as_dict(snapshot.get("intent"))
    writer = _as_dict(snapshot.get("writer"))
    writer_file = _as_dict(snapshot.get("writer_file"))
    last_known = record if isinstance(record, dict) else _as_dict(snapshot.get("last_record")) or None
    if archive_note == "stale" and held_plan_current(last_known, writer_file, now):
        # Same plan still being carried out (a long hold/charge window): not stale.
        record, archive_note = last_known, "ok"
    meta, reasons, plan_charge, _plan_export = _meta(record)
    if not intent_body.get("charge") and plan_charge.get("enabled") and archive_note == "ok":
        # The sensor body is the live charge. Fall back to the archive only
        # when the sensor has no charge block at all.
        if snapshot.get("intent") in (None, "", {}):
            intent_body = {"charge": plan_charge, "export": (record or {}).get("plan", {}).get("export") or {}}
    buy = _live_buy(intent_body, writer)
    if buy is None and archive_note == "ok" and plan_charge.get("enabled"):
        # Live sensor not populated yet; the fresh archive is the plan.
        if snapshot.get("charge_state") in (None, "", "unknown", "unavailable"):
            buy = _live_buy({"charge": plan_charge}, writer)
    if buy is not None and archive_note == "ok" and plan_charge.get("enabled"):
        same_clock = buy.get("start") == plan_charge.get("start") and buy.get("end") == plan_charge.get("end")
        if same_clock or buy.get("source") == "intent":
            for key, src in (("kind", "kind"), ("kwh", "kwh"), ("rate", "avg_rate_gbp"), ("cost", "cost_gbp"), ("soc_end", "soc_end_pct")):
                if buy.get(key) is None and plan_charge.get(src) is not None:
                    buy[key] = _num(plan_charge.get(src)) if key != "kind" else plan_charge.get(src)

    soc, energy, cap = _battery(record if archive_note == "ok" else None, snapshot.get("soc"), snapshot.get("energy"))
    days = build_days(record) if archive_note == "ok" else []
    days_raw = list(days)
    if archive_note == "ok" and isinstance(record, dict):
        walk = ((record.get("plan") or {}).get("meta") or {}).get("walk_load")
        days = _apply_walk(days, walk)
    stored = None
    room = None
    if energy is not None and cap:
        stored = max(0.0, energy - cap * FLOOR_PCT / 100.0)
        room = max(0.0, cap * FILL_CEILING / 100.0 - energy)
    dull_gaps = [d["short"] for d in days if d.get("dull") and d.get("short") is not None]
    stretch = 0.0
    if len(dull_gaps) >= 2 and stored is not None:
        stretch = max(0.0, sum(dull_gaps) - stored)
    sun_left = _num(meta.get("sun_left_kwh")) if archive_note == "ok" else None
    max_buy = None
    if room is not None:
        capped = room
        if sun_left is not None:
            capped = room - min(room, sun_left)
        max_buy = min(room, stretch, max(0.0, capped)) if stretch else 0.0

    p_charge = _num(snapshot.get("p_charge_kw")) or 8.0
    slot_fits = None
    if buy and buy.get("start") and buy.get("end"):
        n = _half_hours(buy.get("start"), buy.get("end"))
        if n:
            slot_fits = n * p_charge * 0.5 * CHARGE_ETA
    shown, asked_note = _shown_kwh(buy, slot_fits, room)

    weather = False
    if archive_note == "ok":
        flags_s = ((record or {}).get("facts_summary") or {}).get("surplus_flags") or {}
        weather = bool(flags_s.get("weather_bridge_active") or meta.get("weather_bridge_d28"))
    if snapshot.get("weather_bridge") in (True, "true", "True", "on"):
        weather = True

    active = _active_rule(buy, meta if archive_note == "ok" else {}, reasons if archive_note == "ok" else [])
    rules = _rules(active, meta if archive_note == "ok" else {}, weather)

    last_apply = writer.get("last_apply_iso")
    file_apply = writer_file.get("last_apply_iso")
    if _ex_dt(file_apply) is not None and (_ex_dt(last_apply) is None or _ex_dt(file_apply) > _ex_dt(last_apply)):
        # The sensor attribute only moves on a plan run; the writer file also
        # moves on every 5-min sync apply, so it is the real "last command".
        last_apply = file_apply
    apply_stale = True
    if isinstance(last_apply, str) and last_apply:
        try:
            dt = datetime.fromisoformat(last_apply)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            apply_stale = (now - dt).total_seconds() > APPLY_STALE_S
        except ValueError:
            apply_stale = True

    plan_valid = snapshot.get("plan_valid")
    if isinstance(plan_valid, str):
        plan_valid = plan_valid.lower() == "true"
    writer_ok = snapshot.get("writer_ok")
    if isinstance(writer_ok, str):
        writer_ok = writer_ok.lower() == "true"

    flags = {
        "plan_valid": True if plan_valid is None else plan_valid,
        "soc_deferred": bool(snapshot.get("soc_deferred")),
        "writer_ok": True if writer_ok is None else writer_ok,
        "apply_stale": apply_stale,
        "soc": soc,
        "commands_on": snapshot.get("commands_on") is True,
        "planner_on": snapshot.get("planner_on") is not False,
        "phase": snapshot.get("phase"),
        "charge_on": snapshot.get("charge_on") is True,
        "export_on": snapshot.get("export_on") is True,
        "holiday": snapshot.get("holiday") is True,
        "archive": archive_note,
        "architecture": snapshot.get("architecture"),
    }
    state, mark, status_text = _status(flags)
    local = now.astimezone(TZ)
    battery_line = "—"
    if soc is not None and energy is not None:
        battery_line = f"{_round1(soc)}% ({_round1(energy)} kWh)"
    elif soc is not None:
        battery_line = f"{_round1(soc)}%"

    sums = _sums(days, energy, cap, sun_left, stretch, room, slot_fits, buy, active)
    if asked_note and asked_note not in sums:
        sums = (sums + " " + asked_note).strip()

    saved = None
    if archive_note == "ok" and isinstance(record, dict):
        saved = record.get("saved_at")

    card = {
        "state": state,
        "status_mark": mark,
        "status_text": status_text,
        "updated_text": local.strftime("%H:%M %a %d %b"),
        "battery_line": battery_line,
        "soc_pct_raw": soc,
        "battery_kwh_raw": f"{_round1(energy)} kWh" if energy is not None else "",
        "commands_text": "ON" if flags["commands_on"] else "OFF",
        "now_text": _now_text(writer, buy, snapshot.get("battery_w")),
        "next_events": _events(buy, now, shown, asked_note, str(snapshot.get("plan_clock") or "")),
        "days": [
            {
                "label": d["label"],
                "house": _fmt_num(d["house"]),
                "sun": _fmt_num(d["sun"]),
                "short": _fmt_num(d["short"]),
                "dull": "Yes" if d["dull"] else "No",
            }
            for d in days
        ],
        "stored_above_20": _round1(stored),
        "stretch": _round1(stretch),
        "room_to_93": _round1(room),
        "sun_left": _round1(sun_left),
        "max_buy": _round1(max_buy) if max_buy is not None else None,
        "slot_fits": _round1(slot_fits),
        "shown_kwh": _round1(shown),
        "active_rule": active,
        "rules": rules,
        "sums_text": sums,
        "safety_text": _safety(flags, last_apply, now),
        "plan_saved_at": saved,
        "source_file": source_file,
        "holding": active == "hold",
    }
    ex = _flux_explain(record, archive_note)
    stale_flux = False
    if ex is None and archive_note != "ok":
        # Planner has not saved a plan lately. On Flux show the last known Flux
        # timeline (ended events drop out), never the Agile fallback text.
        ex = _flux_explain(last_known, "ok")
        stale_flux = ex is not None or _is_flux_tariff(snapshot.get("tariff"))
    if ex is not None and not stale_flux:
        _apply_flux(card, ex, writer, buy, snapshot, energy, cap, days_raw, slot_fits, now)
    else:
        card["strategy"] = "agile"
    card["_pv_today_kwh"] = today_kwh(snapshot.get("pv_today"), now)
    card["_sun_left_kwh"] = planner_sun_left(record if archive_note == "ok" else None,
                                            today_kwh(snapshot.get("solcast_left"), now))
    card["last_plan"] = last_plan_text(record if isinstance(record, dict) else last_known, source_file, now)
    _compact(card, ex, writer, buy, shown, record, archive_note, now)
    if archive_note != "ok":
        _stale_note(card, last_known, source_file, now)
    if stale_flux:
        card["strategy"] = "flux"
        card["timeline"] = _timeline_flux(ex, now) if ex is not None else []
        card["steps"] = _steps(card, ex, now, []) if ex is not None else []
        if not card["steps"]:
            card["steps"] = [{"icon": "•", "when": "", "text": "Waiting for the next plan"}]
    cosy = _cosy_meta(record) if archive_note == "ok" else None
    if cosy is not None:
        apply_cosy(card, cosy, record, writer, snapshot, now)
    elif archive_note != "ok" and _cosy_meta(last_known) is not None:
        apply_cosy(card, _cosy_meta(last_known), last_known, writer, snapshot, now, stale=True)
    return card


# --- Cosy (12 Nov 2026) ---------------------------------------------------------
# Octopus Cosy: cheap 04:00-07:00, 13:00-16:00, 22:00-00:00; peak 16:00-19:00;
# standard otherwise. The card lists every Cosy period of the next 24 hours from the
# planner's own cosy_policy output (plan.meta.cosy_windows / cosy_topup).
COSY_PERIODS = (  # (start_min, end_min, band)
    (0, 4 * 60, "standard"), (4 * 60, 7 * 60, "cheap"), (7 * 60, 13 * 60, "standard"),
    (13 * 60, 16 * 60, "cheap"), (16 * 60, 19 * 60, "peak"), (19 * 60, 22 * 60, "standard"),
    (22 * 60, 24 * 60, "cheap"),
)
COSY_CHEAP_GBP = 0.142724
COSY_MIN_KWH = 0.1


def _cosy_meta(record):
    """plan.meta of a Cosy plan (with its window list), else None."""
    if not isinstance(record, dict):
        return None
    meta = ((record.get("plan") or {}).get("meta") or {})
    if str(meta.get("strategy") or "").lower() != "cosy" or not isinstance(meta.get("cosy_windows"), list):
        return None
    return meta


def _cosy_rate(meta, day) -> float:
    for key in ("cosy_rates_today", "cosy_rates_tomorrow"):
        v = _num((meta.get(key) or {}).get("cheap"))
        if v and 0.0 < v < 1.0:
            return v
    return COSY_CHEAP_GBP


def _cosy_booked(record, writer):
    """Start datetimes (local) of the windows the planner has handed to the writer."""
    out = set()
    plan = (record or {}).get("plan") or {}
    intent = (record or {}).get("intent") or {}
    for w in (plan.get("charge"), intent.get("charge"), intent.get("pending_charge")):
        if isinstance(w, dict) and w.get("start"):
            out.add((str(w.get("date") or ""), str(w.get("start"))[:5]))
    for k in ("charge", "pending_charge"):
        if writer.get(f"{k}_start"):
            out.add((str(writer.get(f"{k}_date") or ""), str(writer.get(f"{k}_start"))[:5]))
    return out


def _cosy_find(meta, start: datetime):
    for w in meta.get("cosy_windows") or []:
        st = _ex_dt(w.get("start"))
        if st is not None and abs((st - start).total_seconds()) < 60:
            return w
    return None


def _cosy_charge_text(kwh, pct, rate, est: bool) -> str:
    grid = kwh / CHARGE_ETA
    t = "~" if est else ""
    return f"Charge {t}+{kwh:.1f} kWh → {t}{pct:.0f}% · {t}£{grid * rate:.2f}"


COSY_SELL_ETA = 0.90  # battery kWh -> grid kWh (efficiency.ETA_DISCHARGE)
_COSY_NO_SELL = {
    "reserve_leaves_nothing_to_sell": "nothing spare to sell",
    "house_cover_to_22:00_needs_the_whole_battery": "nothing spare to sell",
    "no_profitable_export_price": "export price too low to sell",
    "export_gate_off": "selling is switched off",
    "peak_sell_switched_off": "selling is switched off",
}


def _cosy_sell(meta, st: datetime, en: datetime):
    """plan.meta.cosy_sell when it is about the peak [st, en), else None."""
    sell = meta.get("cosy_sell") if isinstance(meta.get("cosy_sell"), dict) else None
    if not sell:
        return None
    s_end = _ex_dt(sell.get("end"))
    if s_end is None or not (st < s_end <= en):
        return None
    return sell


def _cosy_peak_text(meta, st: datetime, en: datetime, now: datetime) -> str:
    """Peak row: the planned battery sell (Agile Outgoing), or why there is none."""
    base = "Peak · battery only, no grid import"
    sell = _cosy_sell(meta, st, en)
    if sell is None:
        # Only the peak of the plan's own day is sized; a later one is sized on its day.
        return base if st <= now else base + " · any sell is sized on the day"
    if sell.get("enabled"):
        kwh = (_num(sell.get("kwh")) or 0.0) * COSY_SELL_ETA
        price = _num(sell.get("export_gbp")) or 0.0
        keep = _num(sell.get("keep_soc_pct"))
        s0, s1 = _ex_dt(sell.get("start")), _ex_dt(sell.get("end"))
        span = f"{s0.strftime('%H:%M')}–{s1.strftime('%H:%M')}" if s0 and s1 else "16:00–19:00"
        keep_txt = f", keeps {keep:.0f}% for the house" if keep is not None else ""
        return (f"Peak · sell ~{kwh:.1f} kWh {span} at ~{price * 100:.0f}p · ~£{kwh * price:.2f}"
                f"{keep_txt} · no grid import")
    why = _COSY_NO_SELL.get(str(sell.get("why") or ""))
    return base + (f" · no sell: {why}" if why else "")


def cosy_periods(meta, record, writer, now: datetime):
    """Every Cosy period that ends after now and starts within 24 h, in order:
    [{'when','text','band','kind','start','end','kwh','pct','charge_start'}]."""
    now = now.astimezone(TZ)
    cap = _num((meta.get("flux_limits") or {}).get("capacity_kwh")) or 32.0
    topup = meta.get("cosy_topup") if isinstance(meta.get("cosy_topup"), dict) else {}
    booked = _cosy_booked(record, writer)
    day0 = now.date()
    # One full Cosy day from the period now running: no period is listed twice.
    m_now = now.hour * 60 + now.minute
    cur_a = next(a for a, b, _ in COSY_PERIODS if a <= m_now < b)
    horizon = (datetime(day0.year, day0.month, day0.day, tzinfo=TZ) + timedelta(days=1, minutes=cur_a)).astimezone(TZ)
    out = []
    for off in (0, 1):
        d = day0 + timedelta(days=off)
        for a, b, band in COSY_PERIODS:
            st = datetime(d.year, d.month, d.day, tzinfo=TZ) + timedelta(minutes=a)
            en = datetime(d.year, d.month, d.day, tzinfo=TZ) + timedelta(minutes=b)
            st = st.astimezone(TZ)
            en = en.astimezone(TZ)
            if en <= now or st >= horizon:
                continue
            live = st <= now
            when = f"{'Now' if live else st.strftime('%H:%M')}–{en.strftime('%H:%M')}"
            row = {"when": when, "band": band, "start": st.isoformat(), "end": en.isoformat(),
                   "kind": band, "kwh": None, "pct": None, "charge_start": None}
            if band == "peak":
                row["text"] = _cosy_peak_text(meta, st, en, now)
                if row["text"].startswith("Peak · sell"):
                    row["kind"] = "sell"
            elif band == "standard":
                row["text"] = "Battery runs the house"
                row["kind"] = "battery"
            else:
                w = _cosy_find(meta, st)
                rate = _cosy_rate(meta, d)
                kwh = pct = None
                c_start = None
                if w is not None:
                    e_s, tgt = _num(w.get("e_start_kwh")), _num(w.get("target_kwh"))
                    if e_s is not None and tgt is not None:
                        kwh = max(0.0, tgt - e_s)
                        pct = math.ceil(100.0 * tgt / cap - 1e-9) if kwh >= COSY_MIN_KWH else 100.0 * tgt / cap
                    # Today's 13:00 window: the top-up the planner actually sized (live SOC).
                    if a == 13 * 60 and st.date() == day0 and topup:
                        _ts = _ex_dt(topup.get("start"))
                        if topup.get("needed") and _num(topup.get("kwh")) is not None:
                            kwh = _num(topup.get("kwh"))
                            pct = _num(topup.get("soc_end_pct")) or pct
                            c_start = _ts
                        elif topup.get("needed") is False:
                            kwh = 0.0
                            e_t = _num(topup.get("e_start_kwh"))
                            pct = 100.0 * e_t / cap if e_t is not None else pct
                est = (st.date().isoformat(), st.strftime("%H:%M")) not in booked and not live
                if c_start is not None:
                    est = est and (c_start.date().isoformat(), c_start.strftime("%H:%M")) not in booked
                if w is None:
                    row["text"] = "Cheap · charge sized nearer the time"
                    row["kind"] = "cheap_hold"
                elif kwh is not None and kwh >= COSY_MIN_KWH and pct is not None:
                    row["text"] = _cosy_charge_text(kwh, pct, rate, est)
                    if c_start is not None and c_start > max(st, now):
                        row["text"] += f" · from {c_start.strftime('%H:%M')}"
                    row.update({"kind": "cheap" if a != 13 * 60 else "backup", "kwh": round(kwh, 2),
                                "pct": pct, "charge_start": c_start.isoformat() if c_start else None})
                else:
                    hold = f" · battery holds at {pct:.0f}%" if pct is not None else ""
                    row["text"] = f"Cheap · house on the grid{hold}"
                    row["kind"] = "cheap_hold"
            out.append(row)
    return out


_COSY_ICON = {"cheap": "🌙", "backup": "🔌", "cheap_hold": "⏸️", "peak": "🔴", "battery": "🔋", "sell": "💷"}


def _cosy_doing(card, writer, periods, snapshot, now: datetime) -> str:
    """Line 1 on Cosy: what the battery is doing now."""
    cur = next((p for p in periods if (_ex_dt(p["start"]) or now) <= now), None)
    watts = _num(snapshot.get("battery_w"))
    charging = watts is not None and watts <= CHARGE_WATTS
    end = (cur or {}).get("end")
    end_txt = _hm(end) if end else "—"
    if charging:
        return f"Charging from the grid until {writer.get('charge_end') or end_txt}"
    if str(card.get("now_text") or "").startswith("Selling"):
        return f"Selling until {writer.get('sell_end') or '—'}"
    if cur is not None and cur["band"] == "cheap":
        soc = card.get("soc_pct_raw")
        if soc is None:
            soc = _num(str(card.get("soc_pct") or "").rstrip("%"))
        soc_txt = f" at {float(soc):.0f}%" if isinstance(soc, (int, float)) else ""
        cs = _ex_dt(cur.get("charge_start"))
        if cs is not None and cs > now:
            return f"Holding{soc_txt}, house on the grid · charge starts {cs.strftime('%H:%M')}"
        pct = cur.get("pct")
        if cur.get("kwh") and isinstance(soc, (int, float)) and pct is not None and float(soc) + 0.5 < float(pct):
            if str(writer.get("charge_state") or "") == "live":
                return f"Charge window open, battery not taking a charge (target {float(pct):.0f}%)"
            return f"Holding{soc_txt}, house on the grid · charge not sent yet"
        return f"Holding{soc_txt} until {end_txt}, house on the grid"
    if cur is not None and cur["band"] == "peak":
        if cur.get("kind") == "sell":
            return "Peak: battery running the house, sell booked, no grid import"
        return "Peak: battery running the house, no grid"
    return "Battery running the house"


def _cosy_brief(periods, meta, now: datetime):
    """(title, reason) for the plan line, from the next cheap window."""
    nxt = next((p for p in periods if p["band"] == "cheap"), None)
    if nxt is None:
        return "", ""
    rate = _cosy_rate(meta, now.date())
    st = _ex_dt(nxt["start"])
    covers = {4: "13:00", 13: "22:00", 22: "04:00"}.get(st.hour if st else -1, "the next cheap slot")
    if nxt.get("kwh"):
        reason = f"Buying enough at {rate * 100:.1f}p to run on the battery until {covers}"
        if covers == "22:00":
            reason += ", covering the 16:00–19:00 peak"
            sell = meta.get("cosy_sell") if isinstance(meta.get("cosy_sell"), dict) else {}
            if sell.get("enabled") and (_ex_dt(sell.get("end")) or now).date() == now.date():
                reason += f", plus ~{(_num(sell.get('kwh')) or 0.0) * COSY_SELL_ETA:.1f} kWh to sell at the peak"
        return "Charge from cheap grid", reason + "."
    return ("Battery runs the house",
            f"No charge needed: the battery lasts until the {covers} cheap slot; "
            f"the house uses the grid at {rate * 100:.1f}p while it is cheap.")


def apply_cosy(card, meta, record, writer, snapshot, now: datetime, stale: bool = False):
    """Cosy overrides on the compact card. Flux and Agile output are untouched."""
    periods = cosy_periods(meta, record, writer, now)
    card["strategy"] = "cosy"
    card["timeline"] = [{"when": p["when"], "text": p["text"]} for p in periods]
    card["steps"] = [{"icon": _COSY_ICON.get(p["kind"], "•"), "when": p["when"], "text": p["text"]}
                     for p in periods]
    card["cosy_periods"] = periods
    if not stale:
        doing = _cosy_doing(card, writer, periods, snapshot, now)
        card["doing"] = doing
        card["headline"] = f"{card.get('status_mark') or ''} {card.get('battery_line') or '—'} · {doing}".strip()
        title, reason = _cosy_brief(periods, meta, now)
        if title:
            card["plan_title"], card["reason"] = title, reason
    card["tariff_text"] = "Cosy import · export Agile Outgoing"
    card["bands_text"] = ("Prices: 04:00–07:00, 13:00–16:00, 22:00–00:00 cheap · 16:00–19:00 peak · "
                          "other times standard")
    return card


def _is_flux_tariff(code) -> bool:
    c = str(code or "").upper()
    return "FLUX" in c and "INTELLI" not in c


def _stale_note(card, last_known, source_file, now: datetime):
    """'Planner hasn't run since HH:MM' replaces the generic archive note."""
    when = _ex_dt((last_known or {}).get("saved_at")) if isinstance(last_known, dict) else None
    if when is None and source_file:
        when = _parse_stamp(str(source_file), now)
        when = when.astimezone(TZ) if when is not None else None
    if when is None:
        head = "Planner has no saved plan"
    elif when.date() == now.astimezone(TZ).date():
        head = f"Planner hasn't run since {when:%H:%M}"
    else:
        head = f"Planner hasn't run since {when:%H:%M} {when:%a}"
    other = str(card.get("status_text") or "")
    extra = other[len("Needs a look: "):] if other.startswith("Needs a look: ") else ""
    card["status_note"] = head + (f"; {extra}" if extra else "")


def visible_text(card: dict) -> str:
    parts = [
        card.get("status_text") or "",
        card.get("now_text") or "",
        card.get("sums_text") or "",
        card.get("safety_text") or "",
        card.get("battery_line") or "",
    ]
    for ev in card.get("next_events") or []:
        parts.append(str(ev.get("when") or ""))
        parts.append(str(ev.get("text") or ""))
    for rule in card.get("rules") or []:
        parts.append(str(rule.get("text") or ""))
    for day in card.get("days") or []:
        parts.append(str(day.get("label") or ""))
    return "\n".join(parts)


class CardFeed(hass.Hass if hass else object):
    """Publish sensor.ai_solar_card. Read-only apart from that sensor."""

    def initialize(self):
        self._publish({})
        self.listen_state(self._publish, INTENT_ENTITY)
        self.listen_state(self._publish, INTENT_ENTITY, attribute="all")
        for entity in (
            COMMANDS, PLANNER, CHARGE_GATE, EXPORT_GATE, PHASE, ARCH, HOLIDAY,
            SOC_ENTITY, MODE_ENTITY, BATTERY_W_ENTITY,
        ):
            self.listen_state(self._publish, entity)
        self.run_every(self._publish, self.datetime() + timedelta(minutes=5), 5 * 60)
        self.log("solar battery card feed ready")

    def _full(self, entity):
        try:
            return self.get_state(entity, attribute="all")
        except Exception:  # noqa: BLE001 - a missing sensor falls back to the forecast
            return None

    def _on(self, entity) -> bool:
        return self.get_state(entity) == "on"

    def _publish(self, *args, **kwargs):
        now = datetime.now(TZ)
        record, name, note = load_newest_plan(HIST_DIR, now)
        intent_attr = self.get_state(INTENT_ENTITY, attribute="intent")
        writer_attr = self.get_state(INTENT_ENTITY, attribute="writer")
        snapshot = {
            "intent": intent_attr,
            "writer": writer_attr,
            "charge_state": self.get_state(INTENT_ENTITY, attribute="charge_state"),
            "writer_ok": self.get_state(INTENT_ENTITY, attribute="writer_ok"),
            "soc": self.get_state(SOC_ENTITY),
            "energy": self.get_state(ENERGY_ENTITY),
            "p_charge_kw": self.get_state(POWER_ENTITY, attribute="p_charge_kw"),
            "battery_w": self.get_state(BATTERY_W_ENTITY),
            "commands_on": self._on(COMMANDS),
            "planner_on": self._on(PLANNER),
            "charge_on": self._on(CHARGE_GATE),
            "export_on": self._on(EXPORT_GATE),
            "phase": self.get_state(PHASE),
            "architecture": self.get_state(ARCH),
            "holiday": self._on(HOLIDAY),
            "plan_valid": self.get_state(MODE_ENTITY, attribute="valid"),
            "soc_deferred": self.get_state(SUMMARY_ENTITY, attribute="soc_deferred") in (True, "true", "True"),
            "plan_clock": self.get_state(PLAN_TIME),
            "weather_bridge": self.get_state("sensor.ai_solar_sellable_surplus_kwh", attribute="weather_bridge_active"),
            "pv_today": self._full(PV_TODAY_ENTITY),
            "solcast_left": self._full(SOLCAST_LEFT_ENTITY),
        }
        snapshot["writer_file"] = read_writer_file(WRITER_STATE_FILE)
        snapshot["tariff"] = self.get_state(IMPORT_RATE_ENTITY, attribute="tariff")
        if record is None and note == "stale":
            snapshot["last_record"] = read_plan_file(HIST_DIR, name)
        card = build_card(snapshot, record, name, note, now)
        state = card.pop("state")
        self.set_state(ENTITY, state=state, attributes=card)
        self.log(f"solar battery card {state} rule={card.get('active_rule')} archive={note}")
