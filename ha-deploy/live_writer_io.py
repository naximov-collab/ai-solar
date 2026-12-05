"""Writer clock / persist helpers — imported by live_writer.py."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
IDLE_CAP_PCT = 10
PREFIX = "sensor.solarsynkv3_0000000000"
try:
    from ai_solar.limits import FLUX_PEAK_FLOOR_PCT, FLUX_FLOOR_PCT
except ImportError:
    try:
        from limits import FLUX_PEAK_FLOOR_PCT, FLUX_FLOOR_PCT
    except ImportError:
        try:
            from live_limits import FLUX_PEAK_FLOOR_PCT, FLUX_FLOOR_PCT
        except ImportError:
            FLUX_PEAK_FLOOR_PCT = FLUX_FLOOR_PCT = 18
try:
    from ai_solar.limits import FLUX_EVENING_HOLD_PCT
except ImportError:
    try:
        from limits import FLUX_EVENING_HOLD_PCT
    except ImportError:
        try:
            from live_limits import FLUX_EVENING_HOLD_PCT
        except ImportError:
            FLUX_EVENING_HOLD_PCT = 20
KIND_FLUX_FLOOR = "flux_floor"


def atomic_write_json(path: str | Path, data: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _hhmm(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("none", "null", "unknown", "unavailable"):
        return None
    parts = s.replace(".", ":").split(":")
    try:
        h, m = int(parts[0]), int(parts[1] if len(parts) > 1 else 0)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return f"{h:02d}:{m:02d}"
        if h == 24 and m == 0:
            return "23:59"
    except (ValueError, IndexError):
        return None
    return None


def _mins(val: Any) -> int | None:
    hh = _hhmm(val)
    if not hh:
        return None
    h, m = hh.split(":")
    return int(h) * 60 + int(m)


def _clock_in(now_m: int, start: Any, end: Any) -> bool:
    s_m, e_m = _mins(start), _mins(end)
    if s_m is None or e_m is None:
        return False
    if s_m <= e_m:
        return s_m <= now_m < e_m
    return now_m >= s_m or now_m < e_m


def first_pass_of_repeat(now: datetime) -> bool:
    """True in the first (BST) pass of the hour that repeats when the clocks go back."""
    try:
        return now.tzinfo is not None and now.fold == 0 and now.replace(fold=1).utcoffset() != now.utcoffset()
    except Exception:  # noqa: BLE001
        return False


def arm_lead(now: datetime, lead_min: int) -> int:
    """No early arm in the first pass of a repeated hour (24 Oct 2026: 01:58 BST is an
    hour before 02:00 GMT); the arm then lands at the real 01:58 GMT."""
    return 0 if first_pass_of_repeat(now) else int(lead_min)


def seconds_until_wall(now: datetime, mins: int, *, wrap_next_day: bool = False) -> float:
    """Real seconds from now to today's wall-clock mins (DST-aware: a repeated wall time
    takes its next pass; a skipped one is the instant of the jump)."""
    if now.tzinfo is None:
        delay = mins * 60 - (now.hour * 3600 + now.minute * 60 + now.second)
        return float(delay + 86400 if delay < 0 and wrap_next_day else delay)
    base = now.replace(microsecond=0)
    nu = base.astimezone(ZoneInfo("UTC"))
    out = []
    for add in ((0, 1) if wrap_next_day else (0,)):
        d = base.date() + timedelta(days=add)
        for fold in (0, 1):
            t = datetime(d.year, d.month, d.day, (mins // 60) % 24, mins % 60, tzinfo=now.tzinfo, fold=fold)
            if mins >= 24 * 60:
                t = t + timedelta(days=1)
            out.append((t.astimezone(ZoneInfo("UTC")) - nu).total_seconds())
        pos = [x for x in out if x > 0]
        if pos:
            return float(min(pos))
    return float(max(out))


def in_window(start: Any, end: Any, now: datetime, *, lead_min: int = 0) -> bool:
    lead_min = arm_lead(now, lead_min) if lead_min > 0 else lead_min
    now_m = now.hour * 60 + now.minute
    if lead_min <= 0:
        return _clock_in(now_m, start, end)
    s_m, e_m = _mins(start), _mins(end)
    if s_m is None or e_m is None:
        return False
    lead = max(0, s_m - int(lead_min))
    if s_m <= e_m:
        return lead <= now_m < e_m
    return now_m >= lead or now_m < e_m


def _read_cap_pct(hass: Any, entity_id: str) -> int | None:
    """One cap percent, or None when the sensor cannot be read.

    unavailable / unknown is not 10%. A cloud outage must not look idle.
    """
    try:
        raw = hass.get_state(entity_id)
    except Exception:
        return None
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text or text in ("none", "null", "unknown", "unavailable"):
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def cap_readings(hass: Any = None) -> list[int | None] | None:
    if hass is None:
        return None
    return [_read_cap_pct(hass, f"{PREFIX}_cap{i}") for i in range(1, 7)]


def live_cap_values(hass: Any = None) -> list[int] | None:
    """Six cap percents, or None when any sensor cannot be read."""
    if hass is None:
        return [IDLE_CAP_PCT] * 6
    slots = cap_readings(hass)
    if slots is None or any(v is None for v in slots):
        return None
    return [int(v) for v in slots if v is not None]


def caps_above_idle(slots: list[int | None] | None) -> bool:
    if not slots:
        return False
    return any(
        v is not None and float(v) > IDLE_CAP_PCT
        for i, v in enumerate(slots)
        if i != 4
    )


def c5_off_idle(slots: list[int | None] | None) -> bool:
    if not slots or len(slots) < 5 or slots[4] is None:
        return False
    return abs(float(slots[4]) - IDLE_CAP_PCT) > 0.5


def filled_caps(fresh: list[int] | None, hass: Any) -> list[int]:
    if fresh is not None:
        return fresh
    raw = cap_readings(hass) or []
    return [IDLE_CAP_PCT if v is None else int(v) for v in raw]


def caps_for_watchdog(
    hass: Any, caps: list[int] | None, applied: list[str], charge_live: bool
) -> tuple[list[int] | None, dict[str, Any] | None]:
    """(caps, None) to continue, or (None, result) when the tick must stop.

    Missing readings are not 10%. A cap that still reads above idle, or a
    readable c5 that is not 10, is filled and left for the normal revert.
    """
    if caps is not None:
        return list(caps), None
    slots = cap_readings(hass)
    if not caps_above_idle(slots) and not c5_off_idle(slots):
        out = note_unreadable_caps(hass, applied)
        out["charge_live"] = charge_live
        return None, out
    return [IDLE_CAP_PCT if v is None else int(v) for v in (slots or [])], None


def note_unreadable_caps(hass: Any, applied: list[str]) -> dict[str, Any]:
    """Log and ask the next watchdog tick to read again. Do not write."""
    msg = "cap sensors unreadable — retry next tick"
    applied.append(msg)
    log = getattr(hass, "log", None)
    if callable(log):
        try:
            log("watchdog: " + msg, level="WARNING")
        except TypeError:
            try:
                log("watchdog: " + msg)
            except Exception:
                pass
        except Exception:
            pass
    return {"applied": applied, "caps": None, "caps_unreadable": True}


def _wraps_midnight(start: Any, end: Any) -> bool:
    s_m, e_m = _mins(start), _mins(end)
    return s_m is not None and e_m is not None and s_m > e_m


def _clock_prewindow(start: Any, now_m: int, lead_min: int) -> bool:
    s = _mins(start)
    return s is not None and (s - int(lead_min)) <= now_m < s


def _wrap_morning_piece(start: Any, end: Any, now_m: int) -> bool:
    return _wraps_midnight(start, end) and (_mins(end) is not None) and now_m < int(_mins(end) or 0)


def _is_yesterday(on_date: str, today: str) -> bool:
    try:
        return date.fromisoformat(str(on_date)[:10]) + timedelta(days=1) == date.fromisoformat(str(today)[:10])
    except ValueError:
        return False


def _restamp_still_live(date_s: Any, start: Any, end: Any, today: str, now_m: int) -> bool:
    if _wraps_midnight(start, end):
        return False
    start_m, end_m = _mins(start), _mins(end)
    if start_m != 0 or end_m is None or end_m > 12 * 60 or now_m >= end_m:
        return False
    day = str(date_s or "")[:10]
    return day == today or _is_yesterday(day, today)


def _yesterday_wrap_still_live(on: Any, start: Any, end: Any, today: str, now_m: int) -> bool:
    return _wrap_morning_piece(start, end, now_m) and _is_yesterday(str(on or "")[:10], today)


def split_midnight_crossing(start: str | None, end: str | None, on_date: str) -> list[tuple[str, str, str]]:
    s, e = _mins(start), _mins(end)
    if s is None or e is None or not start or not end:
        return []
    if s < e:
        return [(str(on_date)[:10], start, end)]
    try:
        d0 = date.fromisoformat(str(on_date)[:10])
    except ValueError:
        d0 = datetime.now(TZ).date()
    return [(d0.isoformat(), start, "23:59"), ((d0 + timedelta(days=1)).isoformat(), "00:00", end)]


def helper_window_today(
    start: str | None, end: str | None, on_date: str, today: str,
    now: datetime | None = None, *, live: bool = True,
) -> tuple[str, str] | None:
    on = str(on_date or today)[:10]
    now_m = now.hour * 60 + now.minute if now is not None else None
    if _wraps_midnight(start, end) and on == today:
        if now_m is not None and _wrap_morning_piece(start, end, now_m):
            return ("00:00", end) if live else None
        return (start, end)
    for d, s, e in split_midnight_crossing(start, end, on_date):
        if d == today:
            return (s, e)
    if now_m is not None and _restamp_still_live(on, start, end, today, now_m):
        return (start, end)
    return None


def _span_pairs(start: Any, end: Any) -> list[tuple[int, int]]:
    s, e = _mins(start), _mins(end)
    if s is None or e is None:
        return []
    return [(s, e)] if s < e else [(s, 24 * 60), (0, e)]


def _same_or_tighten(new_s, new_e, new_d, live_s, live_e, live_d, today: str, now: datetime):
    """Same live session, I4 tighten, or a different window (False)."""
    new_on, live_on = str(new_d or today)[:10], str(live_d or today)[:10]
    if new_on != live_on:
        wrap_cont = (_wraps_midnight(new_s, new_e) or _wraps_midnight(live_s, live_e)) and (
            _is_yesterday(new_on, live_on) or _is_yesterday(live_on, new_on)
        )
        ns, ne, ls, le = _mins(new_s), _mins(new_e), _mins(live_s), _mins(live_e)
        restamp = (
            ns == 0 and ls == 0 and ne is not None and le is not None
            and ne <= 12 * 60 and le <= 12 * 60
            and (_is_yesterday(new_on, live_on) or _is_yesterday(live_on, new_on))
        )
        if not wrap_cont and not restamp:
            return False
    np = helper_window_today(new_s, new_e, str(new_d or today)[:10], today, now=now)
    lp = helper_window_today(live_s, live_e, str(live_d or today)[:10], today, now=now)
    if lp and np == lp:
        return True
    new_m = _mins(new_s)
    if new_m is not None and ((lp and _clock_in(new_m, lp[0], lp[1])) or _clock_in(new_m, live_s, live_e)):
        return True
    if np and lp and np[0] == lp[0]:
        new_end_m, live_end_m, now_m = _mins(np[1]), _mins(lp[1]), now.hour * 60 + now.minute
        if new_end_m is not None and live_end_m is not None and now_m < new_end_m < live_end_m:
            return "tighten"
        return True
    for a, b in _span_pairs(new_s, new_e):
        for c, d in _span_pairs(live_s, live_e):
            if a < d and c < b:
                return True
    return False


def _sell_overlaps_charge(sell: Any, charge: Any, today: Any = None) -> bool:
    if sell is None or charge is None:
        return False
    s_on = str(getattr(sell, "date", None) or today or "")[:10]
    c_on = str(getattr(charge, "date", None) or today or "")[:10]
    if s_on and c_on and s_on != c_on:
        if not (_wraps_midnight(getattr(sell, "start", None), getattr(sell, "end", None)) or _wraps_midnight(getattr(charge, "start", None), getattr(charge, "end", None))):
            return False
        try:
            if abs((date.fromisoformat(s_on) - date.fromisoformat(c_on)).days) > 1:
                return False
        except ValueError:
            pass
    for a, b in _span_pairs(getattr(sell, "start", None), getattr(sell, "end", None)):
        for c, d in _span_pairs(getattr(charge, "start", None), getattr(charge, "end", None)):
            if a < d and c < b:
                return True
    return False


# Hold-at-target windows ("Time window"): the slot cap is the target for the
# whole window, so once the battery reaches it it stops discharging and the
# house imports directly. Reaching the target must not close them.
#  - flux_floor (rule 5): hold at floor + 1 %.
#  - flux_backup (23 Oct 2026): the top-up target is the level needed AT 16:00,
#    so the battery is held there until 16:00 instead of draining between the
#    moment it is reached and the peak.
#  - flux_cheap (owner 25 Oct 2026): the 02:00-05:00 cheap charge is time-bound: target
#    100 % (the ceiling), it runs the whole window and ends at 05:00 by the clock, never
#    at a predicted / target SOC.
HOLD_KINDS = frozenset({"flux_floor", "flux_backup", "flux_cheap"})


def holds_at_target(kind: Any) -> bool:
    return str(kind or "") in HOLD_KINDS


def stop_mode_for(kind: Any) -> str:
    return "Time window" if holds_at_target(kind) else "Whichever first"


def pinned_charge_target(live_chg: Any, composed: Any, live_target: Any, live_kind: Any, notes: list,
                         *, afternoon_recheck: bool = False) -> None:
    """Target of the pinned live charge: the WriterState target (never cut by a
    replan); a running flux_backup may be raised (raise_live_backup_target)."""
    if live_target is not None and getattr(live_chg, "soc_end", None) is not None:
        live_chg.soc_end = min(float(live_target), float(live_chg.soc_end))
    raise_live_backup_target(live_chg, composed, live_kind, notes)
    if afternoon_recheck:  # Cosy plans only (Intent meta cosy_recheck_live)
        raise_live_afternoon_window(live_chg, composed, live_kind, notes)


AFTERNOON_LIVE_KINDS = frozenset({"flux_floor", "flux_backup", "flux_cheap"})
AFTERNOON_CHARGE_KINDS = frozenset({"flux_backup", "flux_cheap"})


def raise_live_afternoon_window(live_chg: Any, composed: Any, live_kind: Any, notes: list) -> None:
    """Cosy 13:00-16:00 recheck (12 Nov 2026): a live hold, top-up or cheap charge that
    started at or after 13:00 may be turned into / raised to a charge ending 16:00 when a
    same-start replan asks strictly more. Never lowered, never past 16:00.
    flux_backup -> flux_backup stays with raise_live_backup_target."""
    if live_chg is None or composed is None:
        return
    lk, ck = str(live_kind or ""), str(getattr(composed, "kind", "") or "")
    if lk not in AFTERNOON_LIVE_KINDS or ck not in AFTERNOON_CHARGE_KINDS:
        return
    if lk == "flux_backup" and ck == "flux_backup":
        return
    s = str(getattr(live_chg, "start", "") or "")[:5]
    le = str(getattr(live_chg, "end", "") or "")[:5]
    if s != str(getattr(composed, "start", "") or "")[:5] or not ("13:00" <= s < le <= "16:00"):
        return
    if str(getattr(composed, "end", "") or "")[:5] != "16:00":
        return
    try:
        cur = float(live_chg.soc_end) if live_chg.soc_end is not None else 0.0
        ask = float(composed.soc_end)
    except (TypeError, ValueError):
        return
    if ask > cur + 0.5:
        live_chg.soc_end, live_chg.kind, live_chg.end = ask, ck, "16:00"
        notes.append(f"live {lk} {s}-{le} -> {ck} {s}-16:00 target {cur:.0f}->{ask:.0f}% (cosy recheck, raise only)")


def raise_live_backup_target(live_chg: Any, composed: Any, live_kind: Any, notes: list) -> None:
    """A running Flux top-up (flux_backup) may only be raised by a replan, never cut.

    The writer pins the live window with its own target; a same-session
    flux_backup asking strictly more lifts it (23 Oct 2026: 35 % booked on a
    lagging meter reading, ~42 % needed).
    """
    if live_chg is None or composed is None or str(live_kind or "") != "flux_backup":
        return
    if str(getattr(composed, "kind", "") or "") != "flux_backup":
        return
    if str(getattr(composed, "start", "") or "")[:5] != str(getattr(live_chg, "start", "") or "")[:5]:
        return
    try:
        cur, ask = float(live_chg.soc_end), float(composed.soc_end)
    except (TypeError, ValueError):
        return
    if ask > cur + 0.5:
        live_chg.soc_end = ask
        notes.append(f"live top-up target raised {cur:.0f}->{ask:.0f}% (raise only)")


# --- Flux peak floor (slot 5 cap) -------------------------------------------
# Sticky tariff family (audit C1, 24 Oct 2026): the last DEFINITE tariff read
# (auto Flux/Agile or an apps.yaml override) is kept in memory and on disk, so a
# restart, an Octopus outage, a fallback/hold plan or a missing intent never
# drops a Flux house back to Agile 10 % caps.
TARIFF_FAMILY_PATH = "/config/ai_solar/v2_tariff_family.json"
FAMILIES = ("flux", "agile", "cosy")
# Families that use the Flux caps (18 % idle, slot 5 = max(10, min(18, SOC))). Cosy
# (12 Nov 2026) keeps the Flux caps and window kinds.
FLUX_CAP_FAMILIES = ("flux", "cosy")


def tariff_family(hass: Any) -> str | None:
    """Last definite tariff family ("flux"/"agile"), memory first, then disk."""
    h = getattr(hass, "_h", hass)
    fam = getattr(h, "_tariff_family", None) if h is not None else None
    if fam in FAMILIES:
        return fam
    try:
        with open(TARIFF_FAMILY_PATH, encoding="utf-8") as fh:
            fam = (json.load(fh) or {}).get("family")
    except (OSError, ValueError, AttributeError):
        return None
    if fam not in FAMILIES:
        return None
    if h is not None:
        try:
            h._tariff_family = fam
        except Exception:  # noqa: BLE001
            pass
    return fam


def remember_tariff_family(hass: Any, family: Any, reason: str = "") -> bool:
    """Persist a definite family (call before any inverter write). Never raises."""
    if family not in FAMILIES:
        return False
    h = getattr(hass, "_h", hass)
    if h is not None:
        try:
            h._tariff_family = family
        except Exception:  # noqa: BLE001
            pass
    if h is not None and getattr(h, "_tariff_family_saved", None) == family:
        return False
    try:
        atomic_write_json(TARIFF_FAMILY_PATH, {"family": family, "reason": str(reason)[:200],
                                               "at": datetime.now(TZ).isoformat()})
        if h is not None:
            h._tariff_family_saved = family
        return True
    except Exception:  # noqa: BLE001
        return False


def flux_active(hass: Any) -> bool:
    """Flux caps apply. A definite Flux plan -> True; a definite Agile plan -> False;
    anything else (no intent yet, fallback, hold, exception) -> the sticky family."""
    h = getattr(hass, "_h", hass)  # writer._DedupHass wraps the app
    meta = getattr(getattr(h, "_v2_last_intent", None), "meta", None) or {}
    if not isinstance(meta, dict):
        meta = {}
    strat, why = meta.get("strategy"), str(meta.get("strategy_reason") or "")
    if strat in FLUX_CAP_FAMILIES and not why.startswith("fallback"):
        return True
    if strat == "agile" and (why.startswith("auto:") or why.startswith("override:")):
        return False
    return tariff_family(hass) in FLUX_CAP_FAMILIES


LOW_BATT_TRIGGER_PCT = 13  # inverter low-battery grid recharge (13 -> 35 %), its own logic
PEAK_CAP_MIN_PCT = IDLE_CAP_PCT  # 10: the pre-audit minimum, kept (owner 25 Oct: never above SOC)


def _soc_floor(soc: Any) -> int | None:
    try:
        v = float(soc)
    except (TypeError, ValueError):
        return None
    return int(v + 1e-9) if v == v and v >= 0 else None


def _read_soc(hass: Any) -> Any:
    try:
        return getattr(hass, "get_state")(f"{PREFIX}_battery_soc")
    except Exception:  # noqa: BLE001
        return None


def peak_cap_pct(hass: Any, soc: Any = None, floor_pct: Any = None) -> int:
    """Slot 5 (16:00-19:00) cap. Agile: 10. Flux (owner 25 Oct: "never grid-charge in the
    peak, cap never above current SOC"): max(10, min(18, floor(SOC))). Rounded DOWN, so
    the cap is never above the SOC and a ticked slot 5 grid charge has nothing to do; the
    battery stops discharging at the cap. 10 is the pre-audit minimum (SOC < 10 -> 10).
    SOC unknown: the last cap set from a known SOC (else 18) -- display / modelling only;
    every writer leaves c5 untouched while SOC is unknown (peak_cap_for_write)."""
    if not flux_active(hass):
        return IDLE_CAP_PCT
    h = getattr(hass, "_h", hass)
    fl = int(FLUX_PEAK_FLOOR_PCT if floor_pct is None else floor_pct)
    if soc is None:
        soc = _read_soc(hass)
    s = _soc_floor(soc)
    if s is None:
        last = getattr(h, "_last_peak_cap", None)
        return int(last) if isinstance(last, int) and PEAK_CAP_MIN_PCT <= last <= fl else fl
    cap = max(PEAK_CAP_MIN_PCT, min(fl, s))
    try:
        h._last_peak_cap = cap
    except Exception:  # noqa: BLE001
        pass
    return cap


def peak_cap_for_write(hass: Any, soc: Any = None) -> int | None:
    """c5 for a mailbox payload. Flux with SOC unknown: None = leave c5 out, so the
    inverter keeps the cap it was given from the last known SOC. That cap was <= SOC when
    written and the battery stops discharging at it, so it can never end up above the SOC:
    no lowering on missing data and no grid charge. Never guesses 18 (could exceed SOC)."""
    if hass is None:
        return IDLE_CAP_PCT
    if flux_active(hass) and not soc_known(hass, soc):
        return None
    return peak_cap_pct(hass, soc)


def soc_known(hass: Any, soc: Any = None) -> bool:
    return _soc_floor(_read_soc(hass) if soc is None else soc) is not None


def idle_cap_pct(hass: Any = None) -> int:
    """Idle cap for slots 1-4 and 6. Flux: FLUX_FLOOR_PCT (18) so the battery
    never sits below the inverter's 13 % low-battery trigger; Agile: 10."""
    return int(FLUX_FLOOR_PCT) if hass is not None and flux_active(hass) else IDLE_CAP_PCT


def idle_caps_want(hass: Any = None, soc: Any = None) -> list[int]:
    """[c1..c6]; c5 None = leave slot 5 out of the payload (Flux, SOC unknown)."""
    t = idle_cap_pct(hass)
    c5 = peak_cap_for_write(hass, soc) if hass is not None else IDLE_CAP_PCT
    return [t, t, t, t, c5, t]


def caps_payload(want: list) -> str:
    return "v2#" + ";".join(f"c{i + 1}:{v}" for i, v in enumerate(want) if v is not None)


def idle_caps_payload(hass: Any = None, soc: Any = None) -> str:
    return caps_payload(idle_caps_want(hass, soc))


def caps_off_idle(hass: Any, caps: list | None, soc: Any = None) -> bool:
    """Idle caps need a write. Agile: any of c1-4/c6 above 10 (as before).
    Flux: any readable c1-4/c6 other than the 18 % idle cap (above or below);
    c5 is left to sync_c5 (a c5-only write)."""
    if not caps:
        return False
    if not flux_active(hass):
        return caps_above_idle(caps)
    want = idle_caps_want(hass, soc)
    return any(v is not None and i != 4 and abs(float(v) - want[i]) > 0.5 for i, v in enumerate(caps[:6]))


def idle_sync(hass: Any, caps: list, applied: list[str], soc: Any, charge_live: bool,
              idle_writer: Any, call: Any, entity: str) -> list:
    """Watchdog: no charge live and caps off idle -> one full idle write
    (Flux 18s + peak c5, Agile 10s); otherwise keep c5 in step (sync_c5)."""
    floor_guard(hass, caps, soc, charge_live, call, applied)
    if not charge_live and caps_off_idle(hass, caps, soc):
        msg = idle_writer(hass, reason="watchdog")
        if msg:
            applied.append(msg)
        return filled_caps(live_cap_values(hass), hass)
    return sync_c5(hass, caps, applied, soc, idle_writer, call, entity)


FLOOR_GUARD_NOTE = "ai_solar_floor_guard"


def warn_window_changes(hass: Any, intent: Any, notes: list[str]) -> None:
    """Every window the plan post-processing dropped or clipped (DST fold, ...) is a
    WARNING with its reason, once per plan fingerprint. A dropped Flux hold is covered by
    the writer's 18 % idle caps (floor_guard), never left as a 10 % gap."""
    meta = getattr(intent, "meta", None)
    ch = meta.get("window_changes") if isinstance(meta, dict) else None
    if not ch:
        return
    for c in ch:
        msg = f"plan window {c.get('action')}: {c.get('slot')} {c.get('kind') or ''} {c.get('window')}" + (
            f" -> {c['now']}" if c.get("now") else "") + f" ({c.get('reason')})"
        notes.append(msg)
    fp = getattr(intent, "fingerprint", None)
    if hass is not None and fp and getattr(hass, "_window_change_fp", None) == fp:
        return
    if hass is not None:
        hass._window_change_fp = fp
        for n in notes[-len(ch):]:
            _wlog(hass, n)


def _wlog(hass: Any, msg: str, level: str = "WARNING") -> None:
    try:
        hass.log(msg, level=level)
    except Exception:  # noqa: BLE001
        pass


def floor_guard(hass: Any, caps: list | None, soc: Any, charge_live: bool, call: Any, applied: list[str]) -> bool:
    """Flux invariant (owner 24 Oct 22:10), every watchdog tick: with no charge live,
    c1-4/c6 must sit on the 18 % floor; c5 is checked against peak_cap_pct = max(10, min(18,
    floor SOC)), so a c5 below 18 because the SOC is lower is correct, not a gap. The watchdog rewrites
    them; a gap still there on the next tick (write lost / overwritten / plan gap) is a
    WARNING plus an HA persistent notification. Cleared (dismissed) once caps match."""
    if not flux_active(hass) or charge_live or not caps:
        return False
    want = idle_caps_want(hass, soc)
    low = [f"c{i + 1}={int(float(v))}<{want[i]}" for i, v in enumerate(caps[:6])
           if v is not None and want[i] is not None and float(v) < want[i] - 0.5]
    n = int(getattr(hass, "_floor_gap_ticks", 0) or 0)
    if not low:
        if n >= 2:
            _wlog(hass, "floor guard: caps back on the Flux floor", "INFO")
            try:
                call(hass, "persistent_notification/dismiss", notification_id=FLOOR_GUARD_NOTE)
            except Exception:  # noqa: BLE001
                pass
        hass._floor_gap_ticks = 0
        return False
    hass._floor_gap_ticks = n + 1
    text = (f"caps below the Flux floor outside a charge ({int(FLUX_FLOOR_PCT)} %, slot 5 min(18, SOC)): "
            f"{', '.join(low)} (soc {soc})")
    applied.append(f"floor guard: {text}")
    if n + 1 >= 2:
        _wlog(hass, f"floor guard WARNING (tick {n + 1}): {text} -- rewriting the floor")
        try:
            call(hass, "persistent_notification/create", notification_id=FLOOR_GUARD_NOTE,
                 title="AI Solar: battery floor not held",
                 message=f"{text}. The writer re-applies the floor every 5 min; check the inverter caps / mailbox.")
        except Exception:  # noqa: BLE001
            pass
    return True


def sync_c5(hass: Any, caps: list, applied: list[str], soc: Any, idle_writer: Any, call: Any, entity: str) -> list:
    """Watchdog: keep c5 at peak_cap_pct. Agile keeps the old full idle write;
    Flux writes c5 alone. Returns fresh caps after a write."""
    if len(caps) < 5 or caps[4] is None:
        return caps
    if flux_active(hass) and not soc_known(hass, soc):
        return caps  # audit C2: SOC unknown -> keep the last c5, never lower it
    want = peak_cap_pct(hass, soc)
    if abs(float(caps[4]) - want) <= 0.5:
        return caps
    if not flux_active(hass):
        msg = idle_writer(hass, reason="watchdog_c5")
    else:
        try:
            call(hass, "input_text/set_value", entity_id=entity, value=f"v2#c5:{want}")
            msg = f"c5 peak floor {int(float(caps[4]))}->{want} (soc {soc})"
        except Exception as e:  # noqa: BLE001
            msg = f"c5 peak floor write failed: {e}"
    if msg:
        applied.append(msg)
    return filled_caps(live_cap_values(hass), hass)


EVENING_HOLD_START_M = 19 * 60  # slot 6 start; the Flux evening hold runs 19:00 -> 02:00
EVENING_HOLD_END_M = 2 * 60


def is_evening_hold(kind: Any, start: Any) -> bool:
    """Flux evening hold (flux_floor starting 19:00..02:00)."""
    if str(kind or "") != KIND_FLUX_FLOOR:
        return False
    try:
        h, m = (int(x) for x in str(start or "")[:5].split(":"))
    except (TypeError, ValueError):
        return False
    t = h * 60 + m
    return t >= EVENING_HOLD_START_M or t < EVENING_HOLD_END_M


def flux_floor_hold_target(kind: Any, target: Any, soc: Any, start: Any = None, prior: Any = None) -> Any:
    """A Flux floor hold stops discharge; it never grid-charges up to its target.

    Day hold: min(target, max(18, floor SOC)) as before.
    Evening hold 19:00 -> 02:00 (owner 2 Nov 2026, was: hold the 19:00 SOC): the battery
    keeps supplying the house down to 20 % (FLUX_EVENING_HOLD_PCT) and holds there until the
    02:00 charge, so the cap is min(20, max(18, floor live SOC)). At or below 20 % that is
    max(18, floor SOC), exactly as before. The plan's predicted target is ignored.
    prior = the target of the hold already live: never raised (no chasing SOC upward
    overnight), only lowered when SOC really reads below it (so the slot 1 grid-charge flag
    never tops it back up). SOC unknown: prior, else 18 (never a guess above the real SOC)."""
    if str(kind or "") != KIND_FLUX_FLOOR or target is None:
        return target
    s = _soc_floor(soc)
    if is_evening_hold(kind, start):
        p = None
        try:
            p = int(prior) if prior is not None else None
        except (TypeError, ValueError):
            p = None
        if s is None:
            return max(int(FLUX_FLOOR_PCT), p) if p is not None else int(FLUX_FLOOR_PCT)
        want = min(int(FLUX_EVENING_HOLD_PCT), max(int(FLUX_FLOOR_PCT), s))
        return min(p, want) if p is not None and p >= int(FLUX_FLOOR_PCT) else want
    if s is None:
        return target
    return min(int(target), max(int(FLUX_FLOOR_PCT), s))


# --- Floor helper for HA automations (audit C4) ------------------------------
FLOOR_SENSOR = "sensor.ai_solar_idle_caps"


def publish_floor(hass: Any, soc: Any = None) -> str | None:
    """sensor.ai_solar_idle_caps: state = idle cap for c1-4/c6 (Flux 18, Agile 10),
    attribute c5 = slot 5 cap, payload = the full idle payload. Force Grid Charge -
    Enforce Schedule uses it instead of hardcoded 10s. Published on change only."""
    h = getattr(hass, "_h", hass)
    if h is None or not callable(getattr(h, "set_state", None)):
        return None
    try:
        fam = "flux" if flux_active(hass) else "agile"  # Cosy uses the Flux caps: published as "flux"
        want = idle_caps_want(hass, soc)
        payload = caps_payload(want)
        key = (fam, payload)
        try:
            present = h.get_state(FLOOR_SENSOR) not in (None, "", "unknown", "unavailable")
        except Exception:  # noqa: BLE001
            present = False
        if present and getattr(h, "_floor_published", None) == key:
            return None  # unchanged and still in HA (an HA restart drops it -> republish)
        h.set_state(FLOOR_SENSOR, state=str(want[0]), attributes={
            "friendly_name": "AI Solar idle caps", "unit_of_measurement": "%",
            "c5": want[4], "payload": payload, "family": fam,
            "updated": datetime.now(TZ).isoformat(timespec="seconds"),
        })
        h._floor_published = key
        return payload
    except Exception:  # noqa: BLE001
        return None


# --- One-slot mailbox guard (audit fix 1, 13 Nov 2026) ----------------------
# The SolarSynk settings text is read and cleared by the add-on 25-60 s after each
# write. Four writers share it (Force Grid, Export, solarSell automations and this
# writer), so a write while it still holds an unread payload overwrites that payload.
class MailboxBusy(RuntimeError):
    """The add-on has not read the previous mailbox payload yet."""


def mailbox_busy(hass: Any, entity: str) -> bool:
    """True while the mailbox holds an unread payload. Unknown/unavailable -> free."""
    try:
        v = hass.get_state(entity)
    except Exception:  # noqa: BLE001
        return False
    return isinstance(v, str) and v.strip() not in ("", "unknown", "unavailable")


def guard_mailbox(hass: Any, domain_service: str, kwargs: dict, entity: str) -> Any:
    """Return hass for the call, or raise MailboxBusy instead of overwriting an unread
    payload; callers already catch write errors and the watchdog retries next tick."""
    if domain_service == "input_text/set_value" and kwargs.get("entity_id") == entity and mailbox_busy(hass, entity):
        raise MailboxBusy("mailbox busy (previous payload not read yet), retry next tick")
    return hass
