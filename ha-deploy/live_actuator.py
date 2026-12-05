"""Phase 2 SolarSynk writer — overlay on the site's existing timer table.

Never rewrite sellTime1–6. The six windows stay:

    00:00, 05:00, 10:00, 14:00, 16:00, 20:00

That matches the live SunSynk Connect page and the proven HA dashboard
automations. Changing times is rejected by the portal / lands out of order.

Proven write method (already live on this house):

    Sell   = Work Mode Selling First (swm:0) during a HA time window,
             Limited to Home (swm:2) otherwise. Stops when SOC hits
             export_schedule_min_soc.
             Automation: export_schedule_start_selling_first

    Charge = raise caps c1–c4 and c6 to the target; c5 stays 10%
             (16:00–20:00 peak). Grid-charge checkboxes stay as they are.
             Automation: force_grid_charge_enforce_schedule

    Hold   = both helpers off; swm:2; caps 10%.

Direct settings-entity writes are only the tiny proven payloads, and only
as a fail-safe (the automations normally emit them):

    v2#swm:0
    v2#swm:2
    v2#c1:10;c2:10;c3:10;c4:10;c5:10;c6:10
    v2#c1:N;c2:N;c3:N;c4:N;c5:10;c6:N

The settings helper on this site is max 100 characters — not 255.
Never write peakAndVallery, energyMode, sellTime*, Pac, or genTime*.
Never apply Grok inverter keys.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

_TZ = ZoneInfo("Europe/London")

SWM_SELLING_FIRST = "0"
SWM_LIMITED_TO_HOME = "2"

# Site helper is 100 chars (HA input_text max). Not the 255 docs ceiling.
SETTINGS_MAX = 100

DEFAULT_SETTINGS_ENTITY = "input_text.solarsynkv3_0000000000_settings"
SERIAL = "0000000000"
PREFIX = f"sensor.solarsynkv3_{SERIAL}"

FIXED_SLOT_TIMES = ("00:00", "05:00", "10:00", "14:00", "16:00", "20:00")

# System-mode keys we are allowed to emit ourselves. Times / timer-master /
# energy pattern / power limiter are forbidden — they must stay as on the
# inverter page (Use Timer ON, Priority Load, 8000 W, fixed windows).
ALLOWED_DIRECT = {"sysWorkMode": "swm", "cap1": "c1", "cap2": "c2", "cap3": "c3",
                  "cap4": "c4", "cap5": "c5", "cap6": "c6"}

FORBIDDEN_SHORT = {
    "s1", "s2", "s3", "s4", "s5", "s6",
    "s1p", "s2p", "s3p", "s4p", "s5p", "s6p",
    "pav", "em", "pml", "msp", "zep",
    "ge1", "ge2", "ge3", "ge4", "ge5", "ge6",
    "ss",
}

EXPORT_ENABLED = "input_boolean.export_schedule_enabled"
EXPORT_START = "input_datetime.export_start_time"
EXPORT_END = "input_datetime.export_end_time"
EXPORT_DATE = "input_datetime.export_schedule_valid_date"
EXPORT_MIN_SOC = "input_number.export_schedule_min_soc"
EXPORT_AUTOMATION = "automation.export_schedule_start_selling_first"

CHARGE_ENABLED = "input_boolean.force_battery_charge"
CHARGE_START = "input_datetime.force_grid_charge_start"
CHARGE_END = "input_datetime.force_grid_charge_end"
CHARGE_DATE = "input_datetime.force_grid_charge_valid_date"
CHARGE_TARGET = "input_number.force_grid_charge_target_soc"
CHARGE_STOP = "input_select.force_grid_charge_stop_mode"
CHARGE_AUTOMATION = "automation.force_grid_charge_enforce_schedule"

AI_EXPORT_GATE = "input_boolean.ai_solar_export_enabled"
AI_CHARGE_GATE = "input_boolean.ai_solar_charge_enabled"
AI_CEILING = "input_number.ai_solar_charge_soc_ceiling"

COMPETING_WRITERS = (
    "automation.predbat_solarsynkv3_daily_charge_plan_push_advanced_solar_roi_optimised",
    "automation.octopus_zero_negative_rate_force_battery_charge_robust_v2",
    "automation.daily_14_30_low_soc_top_up_slot_4_if_rate_positive",
)

# Keep SYSTEM_SHORT for format_v2_system allow-list (direct keys only).
SYSTEM_SHORT = dict(ALLOWED_DIRECT)


def _hhmm(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("none", "null", "unknown", "unavailable"):
        return None
    parts = s.split(":")
    if len(parts) < 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return f"{h:02d}:{m:02d}"
    except ValueError:
        return None
    return None


def _hhmmss(hhmm: str) -> str:
    return f"{hhmm}:00"


def _as_int(val: Any, default: int, lo: int = 0, hi: int = 100) -> int:
    try:
        n = int(float(val))
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def _as_date(val: Any) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def may_write_inverter(
    *,
    phase: str | None,
    kill_on: bool,
    plan_ok: bool,
    actuator_writes_enabled: bool,
) -> tuple[bool, str]:
    """Triple lock. All must pass before any settings or helper write."""
    if not actuator_writes_enabled:
        return False, "apps actuator_writes_enabled=false (Phase 2 armed off)"
    if (phase or "").strip() != "inverter_live":
        return False, f"phase={phase!r} (need inverter_live)"
    if not kill_on:
        return False, "kill switch OFF"
    if not plan_ok:
        return False, "plan not valid (rails)"
    return True, "all gates open"


def format_v2_system(settings: dict[str, str], *, max_len: int = SETTINGS_MAX) -> str:
    """Build a tiny v2# payload. Fail closed if over the helper max."""
    if not settings:
        return ""
    parts: list[str] = []
    for key, val in settings.items():
        short = ALLOWED_DIRECT.get(key, key)
        if short not in ALLOWED_DIRECT.values():
            continue
        parts.append(f"{short}:{val}")
    if not parts:
        return ""
    out = f"v2#{';'.join(parts)}"
    if len(out) > max_len:
        return ""
    if any(tok.split(":")[0] in FORBIDDEN_SHORT for tok in parts):
        return ""
    return out


def payload_is_safe(payload: str) -> bool:
    if not payload:
        return True
    if not payload.startswith("v2#") or len(payload) > SETTINGS_MAX:
        return False
    body = payload[3:]
    for part in body.split(";"):
        if not part:
            continue
        key = part.split(":", 1)[0].strip()
        if key in FORBIDDEN_SHORT:
            return False
        if key not in ALLOWED_DIRECT.values():
            return False
    return True


# Idle Force-Grid caps. c5 (16:00–20:00) always stays 10 even when charging.
IDLE_CAP_PCT = 10
CHARGE_ARM_LEAD_MIN = 2
IDLE_CAPS_PAYLOAD = "v2#c1:10;c2:10;c3:10;c4:10;c5:10;c6:10"
PEAK_CAP_INDEX = 4  # c5


def idle_caps_payload() -> str:
    return IDLE_CAPS_PAYLOAD


def parse_cap_payload(payload: str) -> dict[str, int] | None:
    """Parse v2#c1:N;c2:N;… . None if not a cap-only payload."""
    if not payload or not str(payload).startswith("v2#"):
        return None
    out: dict[str, int] = {}
    for part in str(payload)[3:].split(";"):
        if not part or ":" not in part:
            return None
        key, raw = part.split(":", 1)
        key = key.strip()
        if key not in {"c1", "c2", "c3", "c4", "c5", "c6"}:
            return None
        try:
            out[key] = int(float(raw))
        except (TypeError, ValueError):
            return None
    return out if out else None


def high_cap_payload_blocked(
    payload: str,
    *,
    in_charge_window: bool,
    planned_target: int | None = None,
) -> str | None:
    """Block blanket high-SoC writes unless a live planned charge is in window.

    The 18/19 Aug incident wrote v2#c1:90;c2:90;c3:90;c4:90;c5:10;c6:90
    while Force Grid was armed for a later slot (or on helper-off). That
    raises every slot except 16:00–20:00 and the inverter charges overnight.
    """
    caps = parse_cap_payload(payload)
    if caps is None:
        return None
    high = [caps.get(f"c{i}", IDLE_CAP_PCT) for i in (1, 2, 3, 4, 6)]
    c5 = caps.get("c5", IDLE_CAP_PCT)
    if all(v <= IDLE_CAP_PCT for v in high) and c5 <= IDLE_CAP_PCT:
        return None
    if c5 > IDLE_CAP_PCT:
        return "c5 (16:00-20:00) must stay 10"
    if not in_charge_window:
        return (
            f"unplanned high SoC caps {max(high)}% outside live charge window "
            "(all slots except 16:00-20:00)"
        )
    if planned_target is not None:
        over = [v for v in high if v > int(planned_target)]
        if over:
            return f"cap {max(over)}% above planned target {int(planned_target)}%"
    return None


def live_cap_values(live: dict[str, Any] | None = None, hass: Any = None) -> list[int]:
    raw: list[Any]
    if live and live.get("caps"):
        raw = list(live.get("caps") or [])
    elif hass is not None:
        raw = [hass.get_state(f"{PREFIX}_cap{i}") for i in range(1, 7)]
    else:
        raw = []
    out: list[int] = []
    for v in raw[:6]:
        try:
            out.append(int(float(v)))
        except (TypeError, ValueError):
            out.append(IDLE_CAP_PCT)
    while len(out) < 6:
        out.append(IDLE_CAP_PCT)
    return out


def unplanned_high_caps(
    caps: list[int], *, in_charge_window: bool
) -> bool:
    if in_charge_window:
        return False
    for i, v in enumerate(caps[:6]):
        if i == PEAK_CAP_INDEX:
            continue
        if v > IDLE_CAP_PCT:
            return True
    return False


def charge_window_live(start: Any, end: Any, now: datetime, *, lead_min: int = 0) -> bool:
    """True if clock is inside the window, or within lead_min before start."""
    now_m = now.hour * 60 + now.minute
    if lead_min > 0:
        s_m = _mins_hhmm(start)
        e_m = _mins_hhmm(end)
        if s_m is None or e_m is None:
            return False
        lead = max(0, s_m - int(lead_min))
        if s_m <= e_m:
            return lead <= now_m < e_m
        return now_m >= lead or now_m < e_m
    return _clock_in(now_m, start, end)


def read_live_timer_table(hass: Any) -> dict[str, Any]:
    """Read the six SunSynk slots + mode from HA sensors."""
    if hass is None:
        return {"ok": False, "reason": "no hass"}
    times: list[str] = []
    caps: list[str] = []
    for i in range(1, 7):
        times.append(_hhmm(hass.get_state(f"{PREFIX}_selltime{i}")) or "")
        caps.append(str(hass.get_state(f"{PREFIX}_cap{i}") or ""))
    live = {
        "times": times,
        "caps": caps,
        "swm": str(hass.get_state(f"{PREFIX}_sysworkmode") or ""),
        "pav": str(hass.get_state(f"{PREFIX}_peakandvallery") or ""),
        "em": str(hass.get_state(f"{PREFIX}_energymode") or ""),
        "solar_sell": str(hass.get_state(f"{PREFIX}_solarsell") or ""),
        "soc": hass.get_state(f"{PREFIX}_battery_soc"),
    }
    live["ok"] = live["times"] == list(FIXED_SLOT_TIMES)
    live["reason"] = (
        "slots match site table"
        if live["ok"]
        else f"live times {live['times']} != fixed {list(FIXED_SLOT_TIMES)}"
    )
    return live


def _keep_soc(plan: dict[str, Any], ctx: dict[str, Any]) -> int:
    b = ctx.get("battery") or {}
    sur = ctx.get("surplus") or {}
    pb = sur.get("pv_balance") or {}
    arb = bool(
        b.get("arbitrage_mode")
        or (plan.get("meta") or {}).get("arbitrage_mode")
        or sur.get("prefer_negative_arbitrage")
        or sur.get("arbitrage_mode")
        or (sur.get("arbitrage") or {}).get("prefer_negative_arbitrage")
    )
    weather_bridge = bool(
        sur.get("weather_bridge_active") or pb.get("weather_bridge_active")
    )
    if weather_bridge and not arb:
        try:
            energy = float(b.get("energy_kwh") or pb.get("energy_now_kwh") or 0.0)
            cap = float(b.get("capacity_kwh") or 32.0) or 32.0
        except (TypeError, ValueError):
            energy, cap = 0.0, 32.0
        wb = pb.get("weather_bridge") or {}
        try:
            floor = float(
                pb.get("overnight_floor_kwh")
                if pb.get("overnight_floor_kwh") is not None
                else 0.0
            )
        except (TypeError, ValueError):
            floor = 0.0
        try:
            raw_clip = float(
                wb.get("sellable_clip_kwh")
                if wb.get("sellable_clip_kwh") is not None
                else (
                    pb.get("spill_clip_kwh")
                    if pb.get("spill_clip_kwh") is not None
                    else (pb.get("sellable_surplus_kwh") or 0.0)
                )
            )
        except (TypeError, ValueError):
            raw_clip = 0.0
        sellable = max(0.0, raw_clip)
        if floor > 0:
            sellable = min(sellable, max(0.0, energy - floor))
        end_energy = max(0.0, energy - sellable)
        if floor > 0:
            end_energy = max(end_energy, floor)
        end_pct = (end_energy / cap) * 100.0 if cap else 20.0
        floor_pct = int(round((floor / cap) * 100.0)) if cap and floor > 0 else 20
        return _as_int(end_pct, max(20, floor_pct), max(20, floor_pct), 100)
    src = (
        (
            b.get("arbitrage_keep_soc_pct")
            or pb.get("arbitrage_keep_soc_pct")
            or (sur.get("arbitrage") or {}).get("arbitrage_keep_soc_pct")
        )
        if arb
        else b.get("post_export_target_soc_pct")
    ) or b.get("hard_min_soc_pct") or 20
    # D30: never write min_soc below the 20% drain floor.
    return _as_int(src, 20, 20, 80)


def _charge_ceiling(ctx: dict[str, Any], hass: Any = None) -> int:
    cons = ctx.get("constraints") or {}
    sur = ctx.get("surplus") or {}
    fill = bool((sur.get("agile_buy") or {}).get("fill_bridge"))
    src = cons.get("charge_soc_ceiling")
    if src is None and fill:
        src = 100
    if src is None and hass is not None:
        src = hass.get_state(AI_CEILING)
    return _as_int(src, 100 if fill else 90, 50, 100)


def _charge_target(plan: dict[str, Any], ctx: dict[str, Any]) -> int:
    """Sized plan end-SOC wins. 90/100 is only the ceiling, never a default dump."""
    chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    ceiling = _charge_ceiling(ctx)
    for key in ("soc_end_pct", "target_soc", "target"):
        if chg.get(key) is None:
            continue
        return _as_int(chg.get(key), ceiling, IDLE_CAP_PCT, ceiling)
    return ceiling


def _charge_day(chg: dict[str, Any], now: datetime) -> date:
    """Resolve the calendar day a charge window belongs to.

    Last evening's day=tomorrow (morning window starting before noon) becomes
    today after midnight until that window ends. An explicit charge.date wins
    when it is today or tomorrow.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=_TZ)
    else:
        now = now.astimezone(_TZ)
    today = now.date()
    now_m = now.hour * 60 + now.minute
    start_m = _mins_hhmm(chg.get("start"))
    end_m = _mins_hhmm(chg.get("end"))
    explicit = _as_date(chg.get("date") or chg.get("on_date"))
    if explicit:
        if explicit == today:
            return explicit
        if explicit == today + timedelta(days=1):
            return explicit
        if (
            explicit == today - timedelta(days=1)
            and start_m is not None
            and start_m < 12 * 60
            and end_m is not None
            and now_m < end_m
        ):
            return today
        return explicit
    tag = str(chg.get("day") or "today").strip().lower()
    if tag in ("tomorrow", "next", "next_day"):
        if (
            start_m is not None
            and start_m < 12 * 60
            and end_m is not None
            and now_m < end_m
        ):
            return today
        return today + timedelta(days=1)
    return today


def build_overlay_program(
    plan: dict[str, Any],
    ctx: dict[str, Any],
    *,
    now: datetime | None = None,
    live: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Map plan windows onto the existing 6 slots. Never emit time keys."""
    now = now or datetime.now(_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_TZ)
    else:
        now = now.astimezone(_TZ)
    notes: list[str] = []
    batt = ctx.get("battery") or {}
    if batt.get("soc_deferred") or batt.get("soc_valid") is False:
        notes.append(
            "REFUSE: SOC deferred/unusable — holding overlay "
            f"({batt.get('soc_deferred_reason') or 'soc_invalid'})"
        )
        return {
            "kind": "overlay",
            "ok": False,
            "ok_format": False,
            "settings": {},
            "payload": "",
            "payload_len": 0,
            "notes": notes,
            "export": {"arm": False},
            "charge": {"arm": False, "pending": False},
            "live_slots_ok": False,
            "live_slots": (live or {}).get("times") if live else None,
        }

    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    export_on = bool(exp.get("enabled"))
    charge_on = bool(chg.get("enabled"))

    exp_s = _hhmm(exp.get("start")) if export_on else None
    exp_e = _hhmm(exp.get("end")) if export_on else None
    if export_on and (not exp_s or not exp_e):
        notes.append("export enabled but start/end invalid — not arming sell")
        export_on = False
        exp_s = exp_e = None

    ch_s = _hhmm(chg.get("start")) if charge_on else None
    ch_e = _hhmm(chg.get("end")) if charge_on else None
    if charge_on and (not ch_s or not ch_e):
        notes.append("charge enabled but start/end invalid — not arming charge")
        charge_on = False
        ch_s = ch_e = None

    keep_i = _keep_soc(plan, ctx)
    ceil_i = _charge_target(plan, ctx)
    charge_on_date = _charge_day(chg, now) if charge_on else None
    charge_is_today = bool(charge_on_date and charge_on_date == now.date())
    charge_is_tomorrow = bool(charge_on_date and charge_on_date > now.date())
    charge_imminent = bool(
        charge_on
        and ch_s
        and ch_e
        and charge_window_live(ch_s, ch_e, now, lead_min=CHARGE_ARM_LEAD_MIN)
    )

    if live and live.get("ok") is False:
        notes.append(f"REFUSE: {live.get('reason')}")
        return {
            "kind": "overlay",
            "ok": False,
            "ok_format": False,
            "settings": {},
            "payload": "",
            "payload_len": 0,
            "notes": notes,
            "export": {"arm": False},
            "charge": {"arm": False, "pending": False},
            "live_slots_ok": False,
            "live_slots": (live or {}).get("times"),
        }

    if live and live.get("pav") and str(live.get("pav")) != "1":
        notes.append("live Use Timer (pav) is not 1 — refuse rather than rewrite it")
        return {
            "kind": "overlay",
            "ok": False,
            "ok_format": False,
            "settings": {},
            "payload": "",
            "payload_len": 0,
            "notes": notes,
            "export": {"arm": False},
            "charge": {"arm": False, "pending": False},
            "live_slots_ok": False,
            "live_slots": (live or {}).get("times"),
        }

    export_spec = {
        "arm": bool(export_on and exp_s and exp_e),
        "start": exp_s,
        "end": exp_e,
        "min_soc": keep_i,
        "date": now.date().isoformat(),
        "payload_when_on": "v2#swm:0",
        "payload_when_off": "v2#swm:2",
    }
    reserved_today = bool(
        charge_on and charge_is_today and ch_s and ch_e and not charge_imminent
    )
    on_payload = IDLE_CAPS_PAYLOAD
    block_on = None
    if charge_on and ch_s and ch_e:
        on_payload = (
            f"v2#c1:{ceil_i};c2:{ceil_i};c3:{ceil_i};c4:{ceil_i};c5:10;c6:{ceil_i}"
        )
        block_on = high_cap_payload_blocked(
            on_payload, in_charge_window=charge_imminent, planned_target=ceil_i
        )
        if block_on:
            notes.append(f"FAILSAFE blocked charge-on payload: {block_on}")
            on_payload = IDLE_CAPS_PAYLOAD
    charge_spec = {
        "arm": bool(charge_on and charge_is_today and charge_imminent and not block_on),
        "pending": bool(
            (charge_on and charge_is_tomorrow and ch_s and ch_e) or reserved_today
        ),
        "reserved_today": reserved_today,
        "start": ch_s,
        "end": ch_e,
        "target": ceil_i,
        "date": charge_on_date.isoformat() if charge_on_date else None,
        "stop_mode": "Whichever first",
        "payload_when_on": on_payload,
        "payload_when_off": IDLE_CAPS_PAYLOAD,
    }

    if export_spec["arm"]:
        notes.append(
            f"sell via existing export schedule {exp_s}–{exp_e} "
            f"swm 0/2 min_soc={keep_i}% (times untouched)"
        )
    else:
        notes.append("sell off — Limited to Home, existing slots unchanged")

    if charge_spec["arm"]:
        notes.append(
            f"charge via existing force-grid {ch_s}–{ch_e} "
            f"caps→{ceil_i}% (c5 stays 10, in-window only)"
        )
    elif reserved_today:
        notes.append(
            f"charge reserved today {ch_s}–{ch_e} target={ceil_i}% — "
            f"helper stays OFF until {CHARGE_ARM_LEAD_MIN} min before start "
            "(do not raise overnight caps)"
        )
    elif charge_spec["pending"]:
        notes.append(
            f"charge is tomorrow {charge_on_date} {ch_s}–{ch_e} — "
            "defer arm until that calendar day (force-charge is today-only)"
        )
    else:
        notes.append("charge helper off")

    notes.append("never write sellTime / pav / energyMode / Pac")

    # Direct payload is only a hold fail-safe (swm:2). Export/charge timing
    # is owned by the existing automations so we do not flip mode early.
    settings: dict[str, str] = {}
    if not export_spec["arm"]:
        live_swm = str((live or {}).get("swm") or "")
        if live_swm and live_swm != SWM_LIMITED_TO_HOME:
            settings["sysWorkMode"] = SWM_LIMITED_TO_HOME
            notes.append("direct fail-safe v2#swm:2 (live mode was not Limited to Home)")

    payload = format_v2_system(settings)
    if settings and not payload:
        notes.append("direct payload rejected")
    if payload and not payload_is_safe(payload):
        notes.append("direct payload unsafe — dropped")
        payload = ""
        settings = {}

    return {
        "kind": "overlay",
        "ok": True,
        "ok_format": True,
        "settings": settings,
        "payload": payload,
        "payload_len": len(payload),
        "notes": notes,
        "export": export_spec,
        "charge": charge_spec,
        "keep_soc": keep_i,
        "live_slots_ok": True if live is None else bool(live.get("ok", True)),
        "live_slots": list(FIXED_SLOT_TIMES) if live is None else live.get("times"),
        "fixed_slots": list(FIXED_SLOT_TIMES),
    }


def build_system_mode_proposal(plan: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Public mapper used by tests and run_actuator. Overlay, not chronological."""
    return build_overlay_program(plan, ctx)


def build_proposal_from_grok_meta(plan: dict[str, Any]) -> dict[str, Any] | None:
    """Grok must never author inverter keys."""
    return None


def _st(hass: Any, entity_id: str) -> str:
    try:
        return str(hass.get_state(entity_id) or "")
    except Exception:
        return ""


def _call(hass: Any, domain_service: str, **kwargs) -> None:
    hass.call_service(domain_service, **kwargs)


def _set_time(hass: Any, entity_id: str, hhmm: str) -> None:
    _call(hass, "input_datetime/set_datetime", entity_id=entity_id, time=_hhmmss(hhmm))


def _set_date(hass: Any, entity_id: str, day: str) -> None:
    _call(hass, "input_datetime/set_datetime", entity_id=entity_id, date=day)


def _set_number(hass: Any, entity_id: str, value: int) -> None:
    _call(hass, "input_number/set_value", entity_id=entity_id, value=int(value))


def _set_select(hass: Any, entity_id: str, option: str) -> None:
    _call(hass, "input_select/select_option", entity_id=entity_id, option=option)


def _turn(hass: Any, entity_id: str, on: bool) -> None:
    svc = "input_boolean/turn_on" if on else "input_boolean/turn_off"
    _call(hass, svc, entity_id=entity_id)


def _bool_on(hass: Any, entity_id: str) -> bool:
    return _st(hass, entity_id) == "on"


def disable_competing_writers(hass: Any) -> list[str]:
    """Turn off Predbat / Octopus-cap / 14:30 writers so they cannot fight."""
    done: list[str] = []
    for eid in COMPETING_WRITERS:
        if _st(hass, eid) == "on":
            _call(hass, "automation/turn_off", entity_id=eid)
            done.append(eid)
    return done


def _mins_hhmm(val: Any) -> int | None:
    hh = _hhmm(val)
    if not hh:
        return None
    h, m = hh.split(":")
    return int(h) * 60 + int(m)


def _clock_in(now_m: int, start: Any, end: Any) -> bool:
    s_m = _mins_hhmm(start)
    e_m = _mins_hhmm(end)
    if s_m is None or e_m is None:
        return False
    if s_m <= e_m:
        return s_m <= now_m < e_m
    return now_m >= s_m or now_m < e_m


def apply_overlay(
    hass: Any, program: dict[str, Any], now: datetime | None = None
) -> dict[str, Any]:
    """Program the existing dashboard helpers. Optional tiny fail-safe write."""
    applied: list[str] = []
    errors: list[str] = []

    if not program.get("ok"):
        return {"applied": applied, "errors": ["program not ok"], "wrote_settings": False}

    export_gate = _bool_on(hass, AI_EXPORT_GATE)
    charge_gate = _bool_on(hass, AI_CHARGE_GATE)
    exp = program.get("export") or {}
    chg = program.get("charge") or {}

    want_export = bool(exp.get("arm")) and export_gate
    want_charge = bool(chg.get("arm")) and charge_gate

    now = now or datetime.now(_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_TZ)
    else:
        now = now.astimezone(_TZ)
    now_m = now.hour * 60 + now.minute
    today = now.date().isoformat()
    export_live = (
        _bool_on(hass, EXPORT_ENABLED)
        and str(_st(hass, EXPORT_DATE) or "")[:10] == today
        and _clock_in(now_m, _st(hass, EXPORT_START), _st(hass, EXPORT_END))
    )
    pin_export = bool(export_live)
    if pin_export:
        want_export = False
        applied.append("pinned live export window — not moving/disarming mid-slot")

    # A live sell owns the settings helper — Force Grid must not stay armed.
    if export_live and _bool_on(hass, CHARGE_ENABLED):
        want_charge = False
        applied.append("force-grid off during live sell (shared settings helper)")

    charge_live = (
        _bool_on(hass, CHARGE_ENABLED)
        and str(_st(hass, CHARGE_DATE) or "")[:10] == today
        and _clock_in(now_m, _st(hass, CHARGE_START), _st(hass, CHARGE_END))
        and not export_live
    )
    new_charge_same_today = bool(
        want_charge
        and str(chg.get("date") or today)[:10] == today
        and _hhmm(chg.get("start"))
        and _hhmm(chg.get("end"))
        and (_mins_hhmm(chg.get("end")) or 0) > now_m
    )
    # Pin only while the new plan still wants this live window. A wait /
    # tomorrow / later-≤0 plan must disarm — 19 Sep 20:40 kept the 15p
    # Force Grid armed after surplus switched to live_hold.
    new_charge_live_now = bool(
        new_charge_same_today
        and _clock_in(now_m, chg.get("start"), chg.get("end"))
    )
    pin_charge = charge_live and new_charge_live_now
    if pin_charge:
        want_charge = False
        applied.append("pinned live charge window — not moving/disarming")

    if exp.get("arm") and not export_gate:
        applied.append("export planned but ai_solar_export_enabled is OFF — not arming sell")
    if chg.get("arm") and not charge_gate:
        applied.append("charge planned but ai_solar_charge_enabled is OFF — not arming charge")

    if want_export and _st(hass, EXPORT_AUTOMATION) != "on":
        errors.append("export automation is OFF — refuse to arm sell")
        want_export = False
    if want_charge and _st(hass, CHARGE_AUTOMATION) != "on":
        errors.append("force-charge automation is OFF — refuse to arm charge")
        want_charge = False

    silenced = disable_competing_writers(hass)
    if silenced:
        applied.append("disabled competing writers: " + ",".join(silenced))

    # Export helper program — set values before enabling so the automation
    # sees the new window on the same trigger.
    if want_export:
        try:
            min_soc = int(exp["min_soc"])
            if export_live:
                try:
                    cur_min = int(float(_st(hass, EXPORT_MIN_SOC) or min_soc))
                except (TypeError, ValueError):
                    cur_min = min_soc
                # Never deepen a live sell (lower keep). Raising keep is allowed
                # so a later live-drain / D30 floor can stop an oversell.
                if min_soc < cur_min:
                    applied.append(
                        f"min_soc held at {cur_min}% (plan wanted {min_soc}%)"
                    )
                    min_soc = cur_min
            _set_time(hass, EXPORT_START, str(exp["start"]))
            _set_time(hass, EXPORT_END, str(exp["end"]))
            _set_number(hass, EXPORT_MIN_SOC, min_soc)
            _set_date(hass, EXPORT_DATE, str(exp["date"]))
            _turn(hass, EXPORT_ENABLED, True)
            applied.append(
                f"export helpers {exp['start']}–{exp['end']} min_soc={min_soc}"
            )
        except Exception as e:
            errors.append(f"export helpers failed: {e}")
            try:
                _turn(hass, EXPORT_ENABLED, False)
            except Exception:
                pass
    elif not pin_export:
        try:
            if _bool_on(hass, EXPORT_ENABLED):
                _turn(hass, EXPORT_ENABLED, False)
                applied.append("export helper OFF")
        except Exception as e:
            errors.append(f"export off failed: {e}")

    if want_charge:
        try:
            _set_time(hass, CHARGE_START, str(chg["start"]))
            _set_time(hass, CHARGE_END, str(chg["end"]))
            _set_number(hass, CHARGE_TARGET, int(chg["target"]))
            _set_date(hass, CHARGE_DATE, str(chg["date"]))
            _set_select(hass, CHARGE_STOP, str(chg.get("stop_mode") or "Whichever first"))
            _turn(hass, CHARGE_ENABLED, True)
            applied.append(
                f"charge helpers {chg['start']}–{chg['end']} target={chg['target']}"
            )
        except Exception as e:
            errors.append(f"charge helpers failed: {e}")
            try:
                _turn(hass, CHARGE_ENABLED, False)
            except Exception:
                pass
    else:
        if chg.get("reserved_today") or chg.get("pending"):
            try:
                if chg.get("start") and chg.get("end"):
                    _set_time(hass, CHARGE_START, str(chg["start"]))
                    _set_time(hass, CHARGE_END, str(chg["end"]))
                if chg.get("target") is not None:
                    _set_number(hass, CHARGE_TARGET, int(chg["target"]))
                if chg.get("date"):
                    _set_date(hass, CHARGE_DATE, str(chg["date"]))
                applied.append(
                    f"charge reserved {chg.get('start')}–{chg.get('end')} "
                    f"target={chg.get('target')} helper OFF until window"
                )
            except Exception as e:
                errors.append(f"reserve charge helpers failed: {e}")
        if not pin_charge:
            try:
                if _bool_on(hass, CHARGE_ENABLED):
                    _turn(hass, CHARGE_ENABLED, False)
                    applied.append("charge helper OFF")
            except Exception as e:
                errors.append(f"charge off failed: {e}")
            idle = chg.get("payload_when_off") or IDLE_CAPS_PAYLOAD
            if high_cap_payload_blocked(idle, in_charge_window=False):
                idle = IDLE_CAPS_PAYLOAD
            if unplanned_high_caps(live_cap_values(hass=hass), in_charge_window=False) or (
                "charge helper OFF" in applied
            ):
                if payload_is_safe(idle) and not high_cap_payload_blocked(
                    idle, in_charge_window=False
                ):
                    try:
                        _call(
                            hass,
                            "input_text/set_value",
                            entity_id=DEFAULT_SETTINGS_ENTITY,
                            value=idle,
                        )
                        applied.append("FAILSAFE idle caps 10% (no live charge window)")
                    except Exception as e:
                        errors.append(f"failsafe idle caps failed: {e}")

    wrote_settings = False
    payload = program.get("payload") or ""
    if export_live and payload and "swm:2" in str(payload):
        applied.append("suppressed swm:2 during live export")
        payload = ""
    cap_block = high_cap_payload_blocked(
        payload,
        in_charge_window=bool(want_charge and _clock_in(now_m, chg.get("start"), chg.get("end"))),
        planned_target=int(chg["target"]) if chg.get("target") is not None else None,
    )
    if cap_block:
        applied.append(f"FAILSAFE dropped payload: {cap_block}")
        payload = ""
    if payload and payload_is_safe(payload):
        try:
            _call(
                hass,
                "input_text/set_value",
                entity_id=DEFAULT_SETTINGS_ENTITY,
                value=payload,
            )
            wrote_settings = True
            applied.append(f"settings {payload}")
        except Exception as e:
            errors.append(f"settings write failed: {e}")
    elif payload:
        errors.append("direct payload failed safety check — not written")

    return {
        "applied": applied,
        "errors": errors,
        "wrote_settings": wrote_settings,
        "export_armed": want_export,
        "charge_armed": want_charge,
        "pending_charge": dict(chg) if chg.get("pending") else None,
    }


def _disarm_commands(hass: Any, settings_entity: str) -> dict[str, Any]:
    """Send-commands is off. Leave helpers and the settings mailbox alone."""
    return {"applied": [], "errors": [], "wrote_settings": False}


def run_actuator(
    hass: Any,
    *,
    plan: dict[str, Any],
    ctx: dict[str, Any],
    plan_ok: bool,
    settings_entity: str = DEFAULT_SETTINGS_ENTITY,
    actuator_writes_enabled: bool = False,
) -> dict[str, Any]:
    """Propose (and optionally apply) the overlay. Default = dry-run only."""
    phase = hass.get_state("input_select.ai_solar_control_phase") if hass else None
    kill = (
        hass.get_state("input_boolean.ai_solar_inverter_control_enabled") == "on"
        if hass
        else False
    )
    allowed, gate_reason = may_write_inverter(
        phase=phase,
        kill_on=kill,
        plan_ok=plan_ok,
        actuator_writes_enabled=bool(actuator_writes_enabled),
    )

    live = read_live_timer_table(hass) if hass else {"ok": True, "times": list(FIXED_SLOT_TIMES)}
    now = datetime.now(_TZ)
    proposal = build_overlay_program(plan, ctx, now=now, live=live)

    result: dict[str, Any] = {
        "allowed": allowed,
        "gate_reason": gate_reason,
        "phase": phase,
        "kill": kill,
        "actuator_writes_enabled": bool(actuator_writes_enabled),
        "wrote": False,
        "dry_run": True,
        "settings_entity": settings_entity,
        "proposal": proposal,
        "mode": plan.get("mode"),
        "apply": None,
    }

    if (
        not kill
        and bool(actuator_writes_enabled)
        and (str(phase or "").strip() == "inverter_live")
        and hass is not None
    ):
        disarm = _disarm_commands(hass, settings_entity)
        result["status"] = "killed"
        result["message"] = "send-commands off — helpers left alone"
        result["dry_run"] = True
        result["apply"] = disarm
        result["wrote"] = False
        return result

    if not proposal.get("ok"):
        result["status"] = "proposal_invalid"
        result["message"] = "; ".join(proposal.get("notes") or ["overlay refused"])
        return result

    if not allowed:
        result["status"] = "dry_run_blocked"
        result["message"] = f"No write: {gate_reason}"
        result["dry_run"] = True
        return result

    apply_res = apply_overlay(hass, proposal, now=now)
    live_after = read_live_timer_table(hass) if hass else live
    chg_live = bool(
        (proposal.get("charge") or {}).get("arm")
        and charge_window_live(
            (proposal.get("charge") or {}).get("start"),
            (proposal.get("charge") or {}).get("end"),
            now,
            lead_min=0,
        )
    )
    if unplanned_high_caps(live_cap_values(live_after, hass), in_charge_window=chg_live):
        idle = IDLE_CAPS_PAYLOAD
        try:
            _call(
                hass,
                "input_text/set_value",
                entity_id=settings_entity,
                value=idle,
            )
            (apply_res.setdefault("applied", [])).append(
                "FAILSAFE watchdog: live caps >10% with no in-window charge — reverted to 10%"
            )
            apply_res["failsafe_reverted"] = True
            apply_res["wrote_settings"] = True
        except Exception as e:
            (apply_res.setdefault("errors", [])).append(f"failsafe watchdog failed: {e}")
    result["apply"] = apply_res
    result["failsafe_reverted"] = bool(apply_res.get("failsafe_reverted"))
    result["dry_run"] = False
    result["wrote"] = bool(
        apply_res.get("export_armed")
        or apply_res.get("charge_armed")
        or apply_res.get("wrote_settings")
        or apply_res.get("applied")
    )
    if apply_res.get("errors"):
        result["status"] = "write_failed"
        result["message"] = "; ".join(apply_res["errors"])
        result["wrote"] = False
    else:
        result["status"] = "written"
        result["message"] = "; ".join(apply_res.get("applied") or ["helpers already matched"])
    return result
