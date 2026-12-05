"""v2 orchestrator — facts → policy → rails → writer → present.

The planner always calls this module. The architecture helper is not a
plan switch. Exception → hold Intent + ok=False (F-10).
"""

from __future__ import annotations

import time as _time
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

LOAD_TOTAL_USED = "sensor.solarsynkv3_0000000000_load_total_used"
LAST_STATUS = "input_text.ai_solar_last_status"
RESUME_STATUS_PREFIX = "resume|"

TZ = ZoneInfo("Europe/London")
# P9-04: on after G15 (G1′ −£2.22, G2 5≤7, G13/G14 pass, 2026-09-14).
# Replay still sets policy.CHOOSER_ENABLED from --chooser only.
CHOOSER_ENABLED = True
RETRY_BACKOFF = (15, 30, 60)  # minutes; stop 18:00


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


def control_resumed(old: Any, new: Any) -> bool:
    """True only when a control switch goes off → on.

    Repeating on, or turning off, does not replan. The off side writes nothing.
    """
    return str(new or "") == "on" and str(old or "") != "on"


def inverter_writes_allowed(hass: Any) -> bool:
    """False while Planner is off, or while a resume recalculation is in progress.

    Callers with no `_planner_enabled` (tests, older fakes) stay allowed.
    A missing status is not a hold.
    """
    fn = getattr(hass, "_planner_enabled", None)
    if callable(fn):
        try:
            if not fn():
                return False
        except Exception:
            return False
    if hass is None:
        return True
    try:
        status = str(hass.get_state(LAST_STATUS) or "")
    except Exception:
        status = ""
    return not status.startswith(RESUME_STATUS_PREFIX)


def _log(hass: Any, msg: str, level: str = "INFO") -> None:
    if hass is None:
        return
    try:
        hass.log(msg, level=level)
    except TypeError:
        hass.log(msg)


def _owned_session(
    state: Any,
    kind: str,
    start: Any,
    end: Any,
    *,
    helper_on: bool = False,
) -> bool:
    """WriterState owns this session. Leftover helper ON is not ownership."""
    if kind == "sell":
        owned = state is not None and str(getattr(state, "sell_state", "") or "") in (
            "armed",
            "live",
        )
        st_s, st_e = getattr(state, "sell_start", None), getattr(state, "sell_end", None)
    else:
        owned = state is not None and str(getattr(state, "charge_state", "") or "") in (
            "reserved",
            "live",
        )
        st_s, st_e = getattr(state, "charge_start", None), getattr(state, "charge_end", None)
    if not owned:
        return False
    if st_s and st_e:
        return str(st_s or "")[:5] == str(start or "")[:5] and str(st_e or "")[:5] == str(
            end or ""
        )[:5]
    return bool(helper_on)


def _live_windows_from_hass(
    hass: Any, now: datetime | None = None, state: Any = None
) -> dict[str, Any]:
    writer = _imp("writer")
    now = now or datetime.now(TZ)
    snap = writer.helpers_snapshot(hass, now)
    if state is None:
        try:
            state = writer.load_state()
        except Exception:
            state = None
    live = {"sell": None, "charge": None}
    if (snap.get("sell_live") or snap.get("sell_armed")) and _owned_session(
        state,
        "sell",
        snap.get("export_start"),
        snap.get("export_end"),
        helper_on=bool(snap.get("sell_live") or snap.get("export_on")),
    ):
        live["sell"] = {
            "kind": "sell",
            "start": snap.get("export_start"),
            "end": snap.get("export_end"),
            "date": snap.get("export_date"),
            "helper_on": bool(snap.get("sell_live")),
            "armed": bool(snap.get("sell_armed")),
            "keep_soc": snap.get("export_keep"),
        }
    if (
        snap.get("charge_live") or snap.get("charge_reserved") or snap.get("charge_armed")
    ) and _owned_session(
        state,
        "charge",
        snap.get("charge_start"),
        snap.get("charge_end"),
        helper_on=bool(snap.get("charge_live") or snap.get("charge_on")),
    ):
        live["charge"] = {
            "kind": "charge",
            "start": snap.get("charge_start"),
            "end": snap.get("charge_end"),
            "date": snap.get("charge_date"),
            "helper_on": bool(snap.get("charge_live")),
            "armed": bool(snap.get("charge_armed")),
            "target": snap.get("charge_target"),
            # WriterState kind of the owned window (flux_policy: a running
            # flux_backup may be re-planned raise-only until 15:55).
            "owned_kind": getattr(state, "charge_kind", None),
        }
    return live


def _cancel_handle(hass: Any, attr: str) -> None:
    handle = getattr(hass, attr, None)
    if handle is not None:
        try:
            hass.cancel_timer(handle)
        except Exception:
            pass
        setattr(hass, attr, None)


def schedule_v2_retry(hass: Any, *, now: datetime | None = None) -> None:
    """F-05: single _retry_timer, cancel-before-schedule, 15→30→60 backoff."""
    if hass is None:
        return
    now_t = (now or datetime.now(TZ)).time()
    try:
        until = hass._parse_hhmm(hass.ENTITY_RETRY_UNTIL, time(18, 0))
    except Exception:
        until = time(18, 0)
    if now_t >= until:
        _log(hass, "v2 retry stop: past retry_until")
        return
    step = int(getattr(hass, "_v2_retry_step", 0) or 0)
    mins = RETRY_BACKOFF[min(step, len(RETRY_BACKOFF) - 1)]
    _cancel_handle(hass, "_retry_timer")
    hass._retry_timer = hass.run_in(hass._run_plan_cb, mins * 60, trigger="retry_rates")
    hass._v2_retry_step = step + 1
    _log(hass, f"v2 retry scheduled in {mins} min step={hass._v2_retry_step}")


def reset_v2_retry(hass: Any) -> None:
    hass._v2_retry_step = 0
    _cancel_handle(hass, "_retry_timer")


def restore_writer_timers(hass: Any, now: datetime | None = None) -> dict[str, Any]:
    """E8: re-derive arm/end/restamp from saved WriterState without a new plan."""
    if hass is None:
        return {}
    writer = _imp("writer")
    try:
        st = writer.load_state()
        timers = writer.derive_timers(st, now or datetime.now(TZ))
        _schedule_writer_timers(hass, timers)
        return timers
    except Exception as e:
        _log(hass, f"v2 restore timers failed: {e}", "WARNING")
        return {}


def _schedule_writer_timers(hass: Any, timers: dict[str, Any]) -> None:
    _cancel_handle(hass, "_v2_arm_timer")
    _cancel_handle(hass, "_v2_end_timer")
    _cancel_handle(hass, "_v2_end_charge_timer")
    _cancel_handle(hass, "_v2_end_sell_timer")
    _cancel_handle(hass, "_v2_restamp_timer")
    arm = timers.get("arm_charge")
    end_c = timers.get("end_charge")
    end_s = timers.get("end_sell")
    restamp = timers.get("restamp")
    if arm:
        hass._v2_arm_timer = hass.run_in(
            hass._run_plan_cb, float(arm), trigger="reserved_arm"
        )
        _log(hass, f"v2 reserved_arm in {float(arm):.0f}s")
    # I17: sell and charge extra_tail independently. min() dropped the
    # later window when extra_tail at the sooner end was lost.
    if end_c:
        hass._v2_end_charge_timer = hass.run_in(
            hass._run_plan_cb, float(end_c), trigger="extra_tail"
        )
        _log(hass, f"v2 end charge timer in {float(end_c):.0f}s")
    if end_s:
        hass._v2_end_sell_timer = hass.run_in(
            hass._run_plan_cb, float(end_s), trigger="extra_tail"
        )
        _log(hass, f"v2 end sell timer in {float(end_s):.0f}s")
    hass._v2_end_timer = getattr(hass, "_v2_end_charge_timer", None) or getattr(
        hass, "_v2_end_sell_timer", None
    )
    if restamp:
        trig = str(timers.get("restamp_trigger") or "midnight_arm")
        if trig not in ("midnight_arm", "pending_promote"):
            trig = "midnight_arm"
        hass._v2_restamp_timer = hass.run_in(
            hass._run_plan_cb, float(restamp), trigger=trig
        )


def ensure_watchdog(hass: Any) -> None:
    if getattr(hass, "_v2_watchdog", None) is not None:
        return
    writer = _imp("writer")

    def _tick(kwargs=None):
        writes = bool(getattr(hass, "args", {}).get("actuator_writes_enabled", False))
        if not writes:
            return
        if not inverter_writes_allowed(hass):
            return
        try:
            st = writer.load_state()
            plan_end = None
            last = getattr(hass, "_v2_last_intent", None)
            if last is not None and getattr(last, "charge", None) is not None:
                plan_end = getattr(last.charge, "soc_end", None)
            writer.watchdog_tick(hass, st, writes_enabled=writes, plan_soc_end=plan_end)
        except Exception as e:
            _log(hass, f"v2 watchdog failed: {e}", "WARNING")

    start = datetime.now(TZ) + timedelta(seconds=150)
    hass._v2_watchdog = hass.run_every(_tick, start, writer.WATCHDOG_S)
    _log(hass, "v2 watchdog every 5 min offset +150s")
    ensure_sync_tick(hass)


SYNC_S = 300

# Cosy 13:00-16:00 recheck (owner 12 Nov 2026): on Cosy days a raise-only replan at about
# :28/:58 through 15:25, whatever the live window is (hold, top-up or cheap charge), so a
# hold-only window can still add a late top-up. The trigger is not an "extra", so the
# live-window skip does not apply; cosy_policy.recheck_live and writer_io keep it raise-only.
COSY_RECHECK_TIMES = ((13, 28), (13, 58), (14, 28), (14, 58), (15, 25))
COSY_RECHECK_TRIGGER = "cosy_recheck"
COSY_RECHECK_FROM_M, COSY_RECHECK_UNTIL_M = 13 * 60, 15 * 60 + 30


def cosy_family(hass: Any) -> bool:
    meta = getattr(getattr(hass, "_v2_last_intent", None), "meta", None) or {}
    if isinstance(meta, dict) and meta.get("strategy") in ("cosy", "flux", "agile"):
        return meta.get("strategy") == "cosy"
    try:
        return _imp("writer_io").tariff_family(hass) == "cosy"
    except Exception:
        return False


def cosy_recheck_skip(hass: Any, now: datetime | None = None) -> str | None:
    now = now or datetime.now(TZ)
    m = now.hour * 60 + now.minute
    if not (COSY_RECHECK_FROM_M <= m < COSY_RECHECK_UNTIL_M):
        return "outside_13_1530"
    if not cosy_family(hass):
        return "not_cosy"
    if not inverter_writes_allowed(hass):
        return "held"
    if getattr(hass, "_plan_busy", False):
        return "plan_busy"
    return None


def run_cosy_recheck(hass: Any, now: datetime | None = None) -> bool:
    skip = cosy_recheck_skip(hass, now)
    if skip:
        _log(hass, f"v2 {COSY_RECHECK_TRIGGER} skipped reason={skip}")
        return False
    _log(hass, f"v2 {COSY_RECHECK_TRIGGER}: raise-only 13:00-16:00 replan")
    hass.run_plan(trigger=COSY_RECHECK_TRIGGER)
    return True


def next_cosy_recheck(now: datetime) -> datetime:
    for h, m in COSY_RECHECK_TIMES:
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if t > now:
            return t
    h, m = COSY_RECHECK_TIMES[0]
    return (now + timedelta(days=1)).replace(hour=h, minute=m, second=0, microsecond=0)


def ensure_cosy_recheck(hass: Any) -> None:
    if getattr(hass, "_v2_cosy_recheck", None):
        return
    if not callable(getattr(hass, "run_daily", None)):
        return

    def _cb(kwargs=None):
        try:
            run_cosy_recheck(hass)
        except Exception as e:  # noqa: BLE001
            _log(hass, f"v2 {COSY_RECHECK_TRIGGER} failed: {e}", "WARNING")

    try:
        hass._v2_cosy_recheck = [hass.run_daily(_cb, time(h, m)) for h, m in COSY_RECHECK_TIMES]
        nxt = next_cosy_recheck(datetime.now(TZ))
        _log(hass, "v2 cosy recheck daily at "
                   + " ".join(f"{h:02d}:{m:02d}" for h, m in COSY_RECHECK_TIMES)
                   + f" (Cosy only, raise-only); next {nxt.strftime('%Y-%m-%d %H:%M')}")
    except Exception as e:  # noqa: BLE001
        _log(hass, f"v2 cosy recheck schedule failed: {e}", "WARNING")


SOLCAST_TODAY = "sensor.solcast_pv_forecast_forecast_today"
SOLCAST_TOMORROW = "sensor.solcast_pv_forecast_forecast_tomorrow"
D31_REPLAN_ABS_KWH = 0.8
D31_REPLAN_DELTA = 0.4
D31_MAX_PER_DAY = 6
# A running Flux top-up (WriterState charge_kind flux_backup, live) may be
# re-planned raise-only until 15:55; the tick asks for one every 15 min.
BACKUP_KIND = "flux_backup"
BACKUP_REPLAN_UNTIL_M = 15 * 60 + 55
BACKUP_REPLAN_EVERY_S = 15 * 60
BACKUP_REPLAN_TRIGGER = "extra_backup"


def backup_replan_open(state: Any, now: datetime | None = None) -> bool:
    """True while WriterState owns a live flux_backup today and it is before 15:55."""
    if state is None:
        return False
    if str(getattr(state, "charge_state", "") or "") != "live":
        return False
    if str(getattr(state, "charge_kind", "") or "") != BACKUP_KIND:
        return False
    now = now or datetime.now(TZ)
    if str(getattr(state, "charge_date", "") or "")[:10] != now.date().isoformat():
        return False
    return now.hour * 60 + now.minute < BACKUP_REPLAN_UNTIL_M


def request_backup_replan(hass: Any, now: datetime | None = None, state: Any = None) -> bool:
    """From the 5-min tick: ask for a raise-only replan of a running top-up.

    The battery holds flat at the target, so no SOC extra fires; the meter
    hour that just ended is only seen by a fresh plan. Never raises.
    """
    try:
        now = now or datetime.now(TZ)
        if state is None:
            state = _imp("writer").load_state()
        if not backup_replan_open(state, now):
            return False
        last = float(getattr(hass, "_last_plan_mono", 0.0) or 0.0)
        if last and _time.monotonic() - last < BACKUP_REPLAN_EVERY_S:
            return False
        if getattr(hass, "_extra_timer", None) is not None or getattr(hass, "_plan_busy", False):
            return False
        req = getattr(hass, "_request_extra_plan", None)
        if not callable(req):
            return False
        _log(hass, f"v2 {BACKUP_REPLAN_TRIGGER}: running top-up, raise-only replan requested")
        req(BACKUP_REPLAN_TRIGGER)
        return True
    except Exception as e:  # noqa: BLE001 - a tick helper must never break the tick
        _log(hass, f"v2 {BACKUP_REPLAN_TRIGGER} request failed: {e}", "WARNING")
        return False


def solcast_hh_from_detailed(raw: Any) -> list[dict[str, Any]]:
    """kW average × 0.5 → kWh per HH. Ignore dampening_factor (D24 scale)."""
    out: list[dict[str, Any]] = []
    for row in raw or []:
        if not isinstance(row, dict):
            continue
        est = row.get("pv_estimate")
        if est is None:
            continue
        try:
            kwh = float(est) * 0.5
        except (TypeError, ValueError):
            continue
        p10 = row.get("pv_estimate10")
        p90 = row.get("pv_estimate90")
        try:
            p10_kwh = None if p10 is None else float(p10) * 0.5
        except (TypeError, ValueError):
            p10_kwh = None
        try:
            p90_kwh = None if p90 is None else float(p90) * 0.5
        except (TypeError, ValueError):
            p90_kwh = None
        out.append(
            {
                "start": row.get("period_start") or row.get("start"),
                "kwh": round(kwh, 4),
                "p10_kwh": None if p10_kwh is None else round(p10_kwh, 4),
                "p90_kwh": None if p90_kwh is None else round(p90_kwh, 4),
            }
        )
    return out


def enrich_pv_hh(hass: Any, ctx: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """v2-only Solcast per-HH series. v1 never reads ``pv.hh``."""
    ctx = dict(ctx or {})
    pv = dict(ctx.get("pv") or {})
    hh = pv.get("hh") if isinstance(pv.get("hh"), dict) else {}
    if hh.get("today") or hh.get("tomorrow"):
        ctx["pv"] = pv
        return ctx
    now = now or datetime.now(TZ)

    def _attr(eid: str) -> Any:
        try:
            return hass.get_state(eid, attribute="detailedForecast")
        except TypeError:
            st = hass.get_state(eid)
            attrs = getattr(st, "attributes", None)
            if attrs is None and isinstance(st, dict):
                attrs = st.get("attributes") or st
            return (attrs or {}).get("detailedForecast") if isinstance(attrs, dict) else None
        except Exception:
            return None

    today = solcast_hh_from_detailed(_attr(SOLCAST_TODAY))
    tom = solcast_hh_from_detailed(_attr(SOLCAST_TOMORROW))
    if today or tom:
        pv["hh"] = {
            "today": today,
            "tomorrow": tom,
            "fetched_at": now.isoformat(),
            "source": "solcast_detailedForecast",
        }
    ctx["pv"] = pv
    return ctx


def d31_should_replan(
    residual_per_hh: float | None,
    last_residual: float | None,
    fires_today: int,
) -> bool:
    if fires_today >= D31_MAX_PER_DAY:
        return False
    r = float(residual_per_hh or 0.0)
    if abs(r * 8.0) < D31_REPLAN_ABS_KWH:
        return False
    if last_residual is None:
        return True
    last = float(last_residual)
    if (r > 0) != (last > 0):
        return True
    return abs(r - last) > D31_REPLAN_DELTA


def _d31_residual_from_ctx(ctx: dict[str, Any], now: datetime) -> float:
    lf = ((ctx.get("surplus") or {}).get("load_forecast") or {})
    profile = [float(x or 0.0) for x in list(lf.get("profile_kwh") or [])]
    now_slot = min(47, now.hour * 2 + (1 if now.minute >= 30 else 0))
    actual = lf.get("last_3h_kwh")
    fc = sum(profile[max(0, now_slot - 6) : now_slot]) if profile else None
    try:
        actual_f = None if actual is None else float(actual)
        fc_f = None if fc is None else float(fc)
    except (TypeError, ValueError):
        return 0.0
    tm = _imp("trajectory")
    fn = getattr(tm, "d31_residual_from_meter", None)
    if fn is not None:
        return float(fn(actual_f, fc_f) or 0.0)
    if actual_f is None or fc_f is None:
        return 0.0
    return (actual_f - fc_f) / 6.0


def last_3h_kwh_from_hourly_change(rows: list, now: datetime) -> float | None:
    """Sum hourly `change` whose hour-start is in (now−3h, now]."""
    cutoff = now - timedelta(hours=3)
    total = 0.0
    n = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw_t = row.get("start") or row.get("start_ts") or row.get("last_reset")
        ch = row.get("change")
        if ch is None:
            ch = row.get("value")
        try:
            ch_f = float(ch)
        except (TypeError, ValueError):
            continue
        ts = None
        if isinstance(raw_t, datetime):
            ts = raw_t
        elif isinstance(raw_t, (int, float)):
            ts = datetime.fromtimestamp(float(raw_t), tz=TZ)
        elif isinstance(raw_t, str):
            try:
                ts = datetime.fromisoformat(raw_t.replace("Z", "+00:00"))
            except ValueError:
                continue
        if ts is None:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=TZ)
        else:
            ts = ts.astimezone(TZ)
        if cutoff <= ts <= now:
            total += ch_f
            n += 1
    if n == 0:
        return None
    return round(total, 3)


def _row_hour_start(row: Any) -> datetime | None:
    if not isinstance(row, dict):
        return None
    raw_t = row.get("start") or row.get("start_ts") or row.get("last_reset")
    ts = None
    if isinstance(raw_t, datetime):
        ts = raw_t
    elif isinstance(raw_t, (int, float)):
        v = float(raw_t)
        ts = datetime.fromtimestamp(v / 1000.0 if v > 1e11 else v, tz=TZ)
    elif isinstance(raw_t, str):
        try:
            ts = datetime.fromisoformat(raw_t.replace("Z", "+00:00"))
        except ValueError:
            return None
    if ts is None:
        return None
    ts = ts.replace(tzinfo=TZ) if ts.tzinfo is None else ts.astimezone(TZ)
    if ts.minute or ts.second or ts.microsecond:
        return None  # not an hourly statistics row (e.g. the get_history fallback)
    return ts


def recorded_hours_from_hourly_change(rows: list, now: datetime, n: int = 3) -> dict[str, Any] | None:
    """House use over the newest <= n COMPLETE hours actually recorded.

    last_3h_kwh assumes the hour that just ended is already in the (cached,
    up to 30 min old) hourly statistics; at 15:00 on 23 Oct 2026 it was not,
    so 2.8 kWh was read as 13:00-15:00 (true 4.5 kWh). This figure names its
    own span: the newest run of consecutive recorded hours ending <= now,
    starting no earlier than floor_hour(now) - 4 h.
    """
    lo = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=4)
    by_h: dict[datetime, float] = {}
    for row in rows or []:
        ts = _row_hour_start(row)
        if ts is None or ts < lo or ts + timedelta(hours=1) > now:
            continue
        ch = row.get("change")
        if ch is None:
            ch = row.get("value")
        try:
            by_h[ts] = float(ch)
        except (TypeError, ValueError):
            continue
    if not by_h:
        return None
    hs = sorted(by_h)
    run = [hs[-1]]
    for h in reversed(hs[:-1]):
        if len(run) >= n or run[-1] - h != timedelta(hours=1):
            break
        run.append(h)
    run.reverse()
    s0, s1 = run[0], run[-1] + timedelta(hours=1)
    return {"kwh": round(sum(by_h[h] for h in run), 3), "start": s0.isoformat(),
            "end": s1.isoformat(), "hours": len(run)}


def stamp_recorded_3h(hass: Any, ctx: dict[str, Any], now: datetime) -> dict[str, Any]:
    """load_forecast.recorded_3h beside last_3h_kwh (whose meaning is unchanged). Never raises."""
    try:
        rec = recorded_hours_from_hourly_change(_hourly_rows_from_hass(hass, now), now)
    except Exception as e:  # noqa: BLE001 - advisory figure; never blocks a plan
        _log(hass, f"v2 recorded_3h stamp failed: {e}", "WARNING")
        rec = None
    if rec is not None:
        lf = (ctx.get("surplus") or {}).get("load_forecast")
        if isinstance(lf, dict):
            lf["recorded_3h"] = rec
    return ctx


def stamp_last_3h_kwh(ctx: dict[str, Any], last_3h: float | None) -> dict[str, Any]:
    sur = dict(ctx.get("surplus") or {})
    lf = dict(sur.get("load_forecast") or {})
    if last_3h is not None:
        lf["last_3h_kwh"] = round(float(last_3h), 3)
    sur["load_forecast"] = lf
    ctx["surplus"] = sur
    return ctx


def _pull_hourly_load_change(hass: Any, now: datetime) -> list[dict[str, Any]]:
    fn = getattr(hass, "_fetch_statistics_daily", None)
    if callable(fn):
        try:
            stats = fn(LOAD_TOTAL_USED, days=1, types=["change"], period="hour")
            if stats:
                return [r for r in stats if isinstance(r, dict)]
        except Exception:
            pass
    start = (now - timedelta(hours=4)).replace(minute=0, second=0, microsecond=0)
    raw = None
    try:
        raw = hass.get_history(entity_id=LOAD_TOTAL_USED, start_time=start, end_time=now)
    except TypeError:
        try:
            raw = hass.get_history(LOAD_TOTAL_USED, start, now)
        except Exception:
            raw = None
    except Exception:
        raw = None
    rows: list[dict[str, Any]] = []
    if isinstance(raw, list):
        seq = raw[0] if raw and isinstance(raw[0], list) else raw
        for item in seq or []:
            if isinstance(item, dict):
                rows.append(item)
            else:
                st = getattr(item, "last_changed", None) or getattr(item, "last_updated", None)
                try:
                    val = float(getattr(item, "state", None))
                except (TypeError, ValueError):
                    continue
                rows.append({"start": st, "change": val})
    return rows


def _last_3h_from_hass(hass: Any, now: datetime) -> float | None:
    return last_3h_kwh_from_hourly_change(_hourly_rows_from_hass(hass, now), now)


def _hourly_rows_from_hass(hass: Any, now: datetime) -> list:
    facts_m = _imp("facts")
    cache = getattr(hass, "_v2_hist_cache", None)
    if cache is None:
        hass._v2_hist_cache = {}
        cache = hass._v2_hist_cache
    key = ("load_total_used", "hour", 3)
    now_mono = _time.monotonic()
    rows = facts_m.cache_lookup_hist(cache, key, now_mono)
    if rows is None:
        rows = _pull_hourly_load_change(hass, now)
        facts_m.cache_store_hist(cache, key, rows or [], now_mono, allow_empty=True)
    return rows or []


def stamp_tariff(hass: Any, ctx: dict[str, Any]) -> dict[str, Any]:
    """Put the live tariff codes in ctx["tariff"] for strategy.decide. Never raises."""
    try:
        ctx["tariff"] = _imp("tariff").read_tariff(hass)
    except Exception as e:
        ctx["tariff"] = {"error": str(e)}
        _log(hass, f"v2 tariff read failed: {e}", "WARNING")
    # Audit C1: persist a definite tariff before anything can write the inverter, and
    # hand the last definite family to strategy.decide (unknown tariff on Flux -> hold).
    try:
        wio = _imp("writer_io")
        name, reason, _det = _imp("tariff").select_strategy(ctx["tariff"])
        if not str(reason).startswith("fallback"):
            if wio.remember_tariff_family(hass, name, reason):
                _log(hass, f"v2 tariff family saved: {name} ({reason})")
        ctx["tariff"]["sticky_family"] = wio.tariff_family(hass)
    except Exception as e:  # noqa: BLE001
        _log(hass, f"v2 tariff family persist failed: {e}", "WARNING")
    return ctx


def _decide(hass: Any, facts: Any, *, quiet: bool = False) -> Any:
    """Tariff strategy switch (strategy.py): Agile policy or Flux policy.

    quiet (5-min compute ticks) logs warnings only.
    """
    def log(msg: str, level: str = "INFO") -> None:
        if not quiet or level != "INFO":
            _log(hass, f"v2 {msg}", level)

    try:
        strategy_m = _imp("strategy")
    except ImportError as e:  # half-deployed share: plan as before
        _log(hass, f"v2 strategy module missing ({e}); agile policy", "WARNING")
        return _imp("policy").decide(facts)
    return strategy_m.decide(facts, log=log)


def run_v2_shadow_compute(
    hass: Any,
    ctx: dict[str, Any] | None = None,
    trigger: str = "extra_d31",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Residual re-decide. Never writer.apply and never a v1 comparison."""
    now = now or datetime.now(TZ)
    if ctx is None:
        try:
            ctx = hass.build_context()
        except Exception as e:
            _log(hass, f"v2 shadow compute ctx failed: {e}", "WARNING")
            ctx = {}
    ctx = dict(ctx or {})
    try:
        ctx = enrich_pv_hh(hass, ctx, now=now)
    except Exception:
        pass
    try:
        stamp_last_3h_kwh(ctx, _last_3h_from_hass(hass, now))
        stamp_recorded_3h(hass, ctx, now)
    except Exception as e:
        _log(hass, f"v2 last_3h stamp failed: {e}", "WARNING")
    stamp_tariff(hass, ctx)
    facts_m = _imp("facts")
    policy_m = _imp("policy")
    rails_m = _imp("rails")
    policy_m.CHOOSER_ENABLED = bool(CHOOSER_ENABLED)
    try:
        live = _live_windows_from_hass(hass)
    except Exception:
        live = {}
    try:
        facts = facts_m.build_facts(ctx, trigger=trigger, live_windows=live, now=now)
        intent = _decide(hass, facts, quiet=True)
        rails_m.apply(intent, facts)
        hass._v2_d31_residual = _d31_residual_from_ctx(ctx, now)
    except Exception as e:
        _log(hass, f"v2 extra_d31 compute failed: {e}", "WARNING")
        return {"ok": False, "skipped": True, "shadow": True, "reason": str(e)}
    return {"ok": True, "skipped": False, "shadow": True}


def check_tariff_change(hass: Any, now: datetime | None = None, *, source: str = "tick") -> dict[str, Any]:
    """Tariff state check (tariff_watch.py): replan once when the strategy the
    live tariff picks differs from the one the last completed plan used.

    The request goes through hass._request_extra_plan, so the usual extra-plan
    guards (single-flight, 16:05 defer, live-window skip, debounce) apply; a
    planner-off or resume hold asks for nothing. Never raises.
    """
    now = now or datetime.now(TZ)
    out: dict[str, Any] = {"fired": False, "source": source}
    try:
        tw = _imp("tariff_watch")
        tariff_m = _imp("tariff")
    except ImportError as e:
        out["reason"] = f"module_missing:{e}"
        return out
    try:
        st = getattr(hass, "_v2_tariff_watch", None)
        if not isinstance(st, tw.WatchState):
            st = tw.WatchState()
            hass._v2_tariff_watch = st
        info = tariff_m.read_tariff(hass)
        pick, reason, det = tw.definite_pick(info)
        last = getattr(hass, "_v2_last_strategy", None)
        before = st.candidate
        fire = tw.observe(st, now, pick, last)
        out.update({"pick": pick, "last": last, "reason": reason, "candidate": st.candidate})
        if st.candidate and st.candidate != before:
            _log(hass, f"v2 tariff_change candidate {last}->{st.candidate} source={source} "
                       f"import={det.get('import_code')} export={det.get('export_code')} (confirming)")
            if source == "listen" and callable(getattr(hass, "run_in", None)):
                hass.run_in(lambda kwargs=None: check_tariff_change(hass, source="confirm"),
                            tw.STABLE_S + 10)
        if not fire:
            return out
        if not inverter_writes_allowed(hass):
            _log(hass, f"v2 tariff_change {last}->{pick} not requested — planner off or resume in progress")
            out["reason"] = "held"
            return out
        _log(hass, f"v2 tariff_change {last}->{pick} reason={reason} import={det.get('import_code')} "
                   f"export={det.get('export_code')} source={source} — requesting replan")
        req = getattr(hass, "_request_extra_plan", None)
        if callable(req):
            req(tw.TRIGGER)
        else:
            hass.run_plan(trigger=tw.TRIGGER)
        out["fired"] = True
    except Exception as e:  # noqa: BLE001 - a tariff check must never break the tick
        _log(hass, f"v2 tariff_change check failed: {e}", "WARNING")
        out["error"] = str(e)
    return out


def ensure_tariff_watch(hass: Any) -> None:
    """Listen on the import current_rate `tariff` attribute (fast path). The
    5-min sync tick is the state check that always runs."""
    if getattr(hass, "_v2_tariff_listen", None) is not None:
        return
    try:
        eid = _imp("tariff").IMPORT_NOW
    except ImportError:
        return

    def _on_tariff(entity, attribute, old, new, kwargs):
        if new in (None, "", old, "unknown", "unavailable"):
            return
        check_tariff_change(hass, source="listen")

    try:
        hass._v2_tariff_listen = hass.listen_state(_on_tariff, eid, attribute="tariff")
        _log(hass, f"v2 tariff watch: 5-min state check + listen {eid} attribute=tariff")
    except Exception as e:
        _log(hass, f"v2 tariff watch listen failed: {e}", "WARNING")


def run_sync_tick(hass: Any, now: datetime | None = None) -> dict[str, Any]:
    """One 5-min tick: last_3h + extra_d31 compute, then a sync apply.

    extra_d31 is residual-band re-decide. It returns before writer.apply.
    The architecture helper does not skip the sync apply.
    """
    now = now or datetime.now(TZ)
    out: dict[str, Any] = {"extra_d31": False, "applied": False, "shadow": False}
    out["tariff"] = check_tariff_change(hass, now, source="tick")
    out["backup_replan"] = request_backup_replan(hass, now)
    try:
        ctx0 = hass.build_context()
    except Exception:
        ctx0 = {}
    try:
        stamp_last_3h_kwh(ctx0 or {}, _last_3h_from_hass(hass, now))
        stamp_recorded_3h(hass, ctx0 or {}, now)
    except Exception as e:
        _log(hass, f"v2 last_3h stamp failed: {e}", "WARNING")
    residual = _d31_residual_from_ctx(ctx0 or {}, now)
    fires = getattr(hass, "_v2_d31_fires", None)
    if not isinstance(fires, dict):
        fires = {}
    day = now.date().isoformat()
    last_r = getattr(hass, "_v2_d31_residual", None)
    if d31_should_replan(residual, last_r, int(fires.get(day) or 0)):
        _log(hass, f"v2 extra_d31 residual={residual:.3f} last={last_r}")
        try:
            result = run_v2_shadow_compute(
                hass, ctx0, trigger="extra_d31", now=now
            )
        except Exception as e:
            _log(hass, f"v2 extra_d31 failed: {e}", "WARNING")
            out["error"] = str(e)
            return out
        out["extra_d31"] = True
        out["shadow"] = True
        if not (result or {}).get("skipped"):
            fires[day] = int(fires.get(day) or 0) + 1
            hass._v2_d31_fires = fires
            hass._v2_d31_residual = residual
            _log(hass, f"v2 extra_d31 fired fires={fires[day]}")
        return out
    last = getattr(hass, "_v2_last_intent", None)
    if last is None:
        return out
    if not inverter_writes_allowed(hass):
        _log(hass, "v2 c16 sync skipped — inverter writes held")
        out["held"] = True
        return out
    writer = _imp("writer")
    writes = bool(getattr(hass, "args", {}).get("actuator_writes_enabled", False))
    try:
        wr = writer.apply(
            hass, last, trigger="sync", writes_enabled=writes
        )
        _schedule_writer_timers(hass, wr.get("timers") or {})
        _log(hass, "v2 c16 sync apply")
        out["applied"] = True
    except Exception as e:
        _log(hass, f"v2 c16 sync failed: {e}", "WARNING")
        out["error"] = str(e)
    return out


def ensure_sync_tick(hass: Any) -> None:
    """C16: every 5 min. extra_d31 re-decide is compute-only on v1 and v2.

    writer.apply sync stays v2-only so leftover helper clocks die only
    when the selector owns the inverter.
    """
    ensure_tariff_watch(hass)
    ensure_cosy_recheck(hass)
    if getattr(hass, "_v2_sync", None) is not None:
        return

    def _tick(kwargs=None):
        run_sync_tick(hass)

    hass._v2_sync = hass.run_every(_tick, datetime.now(TZ), SYNC_S)
    _log(hass, "v2 c16 sync every 5 min")


def extra_skip_live_window(
    trigger: str,
    live: dict[str, Any] | None,
    state: Any = None,
    now: datetime | None = None,
    snap: dict[str, Any] | None = None,
) -> bool:
    """I5: skip full decide only for owned live or owned armed tonight sell.

    Leftover helper ON is apply (overwrite). Never skip the 5 min sync.
    Reserved charge with Force Grid ON before start−2 is leftover — apply.
    """
    _ = snap
    t = str(trigger or "")
    if t in ("sync", "c16_sync", "extra_solcast_morning"):
        return False
    if not t.startswith("extra") or t == "extra_tail":
        return False
    live = live or {}
    sell = live.get("sell") or {}
    chg = live.get("charge") or {}
    sell_armed = bool(sell.get("armed"))
    chg_armed = bool(chg.get("armed"))
    sell_on = bool(sell.get("helper_on"))
    chg_on = bool(chg.get("helper_on"))
    if state is None:
        # I5: skip only while WriterState owns the window. Missing state
        # is leftover — apply, do not skip.
        return False

    sell_st = str(getattr(state, "sell_state", "") or "")
    chg_st = str(getattr(state, "charge_state", "") or "")
    if sell_on and sell_st not in ("armed", "live"):
        return False
    if chg_on and chg_st not in ("live",):
        return False
    if chg_st == "reserved" and chg_on:
        return False
    if sell_st in ("armed", "live") and (sell_on or sell_armed):
        return True
    if chg_st == "live" and chg_on:
        # A running Flux top-up is re-planned raise-only (writer pins the
        # live window and only lifts its target) until 15:55.
        return not backup_replan_open(state, now)
    return False


def fingerprint_skip(
    hass: Any,
    trigger: str,
    intent_fp: str,
    mode: str,
) -> bool:
    """Hold extra repeating the last fingerprint. Caller skips the archive only.

    writer.apply still runs. primary_daily and midnight_arm never match,
    and those are the only ROI triggers.
    """
    t = str(trigger or "")
    if t in (
        "primary_daily",
        "midnight_arm",
        "pending_promote",
        "reserved_arm",
        "startup",
        "button_state",
        "run_now",
        "architecture_switch",
        "tariff_change",
        "extra_tail",
        "extra_solcast_morning",
    ):
        return False
    last = getattr(hass, "_v2_last_fingerprint", None)
    if last and last == intent_fp and str(mode).lower() == "hold":
        return True
    return False


def record_plan_forecasts(hass: Any, ctx: dict) -> bool:
    """Audit fix 3 (13 Nov 2026): save today's/tomorrow's load and PV forecasts into the
    accuracy ledger on every v2 plan, as the v1 plan body did. Without this the D22/D24
    load and PV scales stopped learning on 13 Oct 2026. Never blocks the plan."""
    fn = getattr(hass, "_record_forecast_accuracy", None)
    if not callable(fn):
        return False
    try:
        fn(ctx)
        return True
    except Exception as e:  # noqa: BLE001
        _log(hass, f"v2 forecast record failed: {e}", "WARNING")
        return False


def run_v2_plan(hass: Any, trigger: str = "manual") -> dict[str, Any]:
    facts_m = _imp("facts")
    policy_m = _imp("policy")
    rails_m = _imp("rails")
    writer_m = _imp("writer")
    present_m = _imp("present")
    policy_m.CHOOSER_ENABLED = bool(CHOOSER_ENABLED)

    _log(hass, f"run_plan v2 trigger={trigger}")
    if str(trigger) in ("primary_daily", "midnight_arm"):
        try:
            hass._invalidate_history_cache(str(trigger))
        except Exception:
            pass
        reset_v2_retry(hass)

    if not hass._planner_enabled():
        _log(hass, "planner disabled — skip")
        restore_writer_timers(hass)
        ensure_watchdog(hass)
        try:
            hass.call_service(
                "input_text/set_value",
                entity_id="input_text.ai_solar_last_status",
                value="disabled|planner off|arch=v2",
            )
        except Exception:
            pass
        return {"ok": False, "reason": "disabled", "architecture": "v2"}

    try:
        ctx = hass.build_context()
        ctx = enrich_pv_hh(hass, ctx)
    except Exception as e:
        _log(hass, f"v2 build_context failed: {e}", "WARNING")
        intent = policy_m.hold_intent(f"exception: {e}", ok=False)
        return _finish_hold(hass, intent, {}, trigger, ok=False)
    try:
        stamp_last_3h_kwh(ctx, _last_3h_from_hass(hass, datetime.now(TZ)))
        stamp_recorded_3h(hass, ctx, datetime.now(TZ))
    except Exception as e:
        _log(hass, f"v2 last_3h stamp failed: {e}", "WARNING")
    record_plan_forecasts(hass, ctx)
    stamp_tariff(hass, ctx)
    missing = facts_m.validate_ctx(ctx)
    if missing:
        _log(hass, f"v2 ctx missing {missing}", "WARNING")

    batt0 = ctx.get("battery") or {}
    if batt0.get("soc_deferred") or not batt0.get("soc_valid", True):
        reason = batt0.get("soc_deferred_reason") or "soc_unusable"
        _log(hass, f"v2 soc deferred reason={reason}", "WARNING")
        restore_writer_timers(hass)
        ensure_watchdog(hass)
        try:
            hass._publish_soc_waiting(ctx, trigger=trigger, reason=reason)
        except Exception as e:
            _log(hass, f"v2 soc waiting publish failed: {e}", "WARNING")
        try:
            hass._schedule_soc_retry(trigger)
        except Exception as e:
            _log(hass, f"v2 soc retry schedule failed: {e}", "WARNING")
        return {"ok": False, "reason": reason, "architecture": "v2"}

    try:
        hass._soc_retry_count = 0
        hass._remember_plan_inputs(ctx)
    except Exception:
        pass

    live = _live_windows_from_hass(hass)
    try:
        skip_state = writer_m.load_state()
    except Exception:
        skip_state = None
    try:
        skip_snap = writer_m.helpers_snapshot(hass)
    except Exception:
        skip_snap = None
    if extra_skip_live_window(trigger, live, skip_state, snap=skip_snap):
        _log(hass, f"v2 I5 skip extra trigger={trigger} live window")
        restore_writer_timers(hass)
        ensure_watchdog(hass)
        return {
            "ok": True,
            "architecture": "v2",
            "skipped": True,
            "reason": "live_window",
        }
    facts = facts_m.build_facts(ctx, trigger=trigger, live_windows=live)
    try:
        hass._v2_d31_residual = _d31_residual_from_ctx(ctx, datetime.now(TZ))
    except Exception:
        pass
    try:
        lf = ((ctx.get("surplus") or {}).get("load_forecast") or {})
        hh = ((ctx.get("pv") or {}).get("hh") or {})
        today_hh = hh.get("today") if isinstance(hh, dict) else None
        buckets = None
        p50 = p10 = p90 = None
        if str(trigger) == "midnight_arm" and today_hh:
            buckets = facts_m.bucket_sums_from_hh(today_hh)
            p50 = sum(float(r.get("kwh") or 0.0) for r in today_hh if isinstance(r, dict))
            p10 = sum(
                float(r.get("p10_kwh") or 0.0) for r in today_hh if isinstance(r, dict)
            )
            p90 = sum(
                float(r.get("p90_kwh") or 0.0) for r in today_hh if isinstance(r, dict)
            )
        pv_rem = None
        if str(trigger) == "extra_solcast_morning":
            pv_rem = sum(
                float(s.pv_exp_kwh or 0.0) for s in facts.slots if s.day == "today"
            )
        facts_m.record_v2_load_forecast(
            ctx.get("forecast_accuracy_path"),
            facts.today,
            trigger=trigger,
            load_fc_kwh=lf.get("full_day_today_kwh") or lf.get("assumed_daily_load_kwh"),
            load_fc_v2_unbiased_kwh=facts_m.v2_unbiased_for_ledger(facts.extras),
            load_fc_remaining_kwh=lf.get("remaining_today_kwh"),
            load_profile_source=str(
                (facts.extras or {}).get("load_shape")
                or lf.get("load_method")
                or lf.get("source")
                or ""
            ),
            load_used_kwh=lf.get("today_used_kwh"),
            pv_p50_kwh=p50 if p50 else None,
            pv_p10_kwh=p10 if p10 else None,
            pv_p90_kwh=p90 if p90 else None,
            pv_bucket_raw=buckets,
            pv_remaining_kwh=pv_rem,
        )
    except Exception:
        pass
    try:
        present_m = _imp("present")
        present_m.maybe_clip_notification(hass, facts)
    except Exception:
        pass
    ctx.setdefault("derived", {})
    if isinstance(ctx["derived"], dict):
        ctx["derived"]["live_windows"] = live

    try:
        intent = _decide(hass, facts)
    except Exception as e:
        _log(hass, f"v2 policy exception: {e}", "WARNING")
        intent = policy_m.hold_intent(f"exception: {e}", facts=facts, ok=False)
        try:
            hass.call_service(
                "persistent_notification/create",
                title="AI Solar v2 policy exception",
                message=str(e)[:400],
                notification_id="ai_solar_v2_exception",
            )
        except Exception:
            pass
        return _finish_hold(hass, intent, ctx, trigger, ok=False)

    if isinstance(getattr(intent, "meta", None), dict) and intent.meta.get("safe_hold"):
        # Audit C1: Flux safe hold -- no writer.apply, armed windows and helpers stay;
        # the watchdog keeps the 18 % idle caps (sticky Flux family).
        _log(hass, f"v2 Flux safe hold: {intent.meta.get('strategy_reason')}", "WARNING")
        try:
            hass.call_service(
                "persistent_notification/create",
                title="AI Solar: Flux safe hold",
                message=f"{intent.meta.get('strategy_reason')}"[:400] + ". Windows unchanged, caps held at 18 %.",
                notification_id="ai_solar_flux_safe_hold",
            )
        except Exception:
            pass
        hass._flux_safe_hold_shown = True
        return _finish_hold(hass, intent, ctx, trigger, ok=False)
    if getattr(hass, "_flux_safe_hold_shown", False):
        hass._flux_safe_hold_shown = False
        try:
            hass.call_service("persistent_notification/dismiss", notification_id="ai_solar_flux_safe_hold")
        except Exception:
            pass

    composed = intent
    try:
        rails = rails_m.apply(intent, facts)
        intent = rails.intent
        ok = bool(rails.ok) and bool(getattr(intent, "ok", True))
        refuse = bool(rails.refuse_actuate)
    except Exception as e:
        _log(hass, f"v2 rails exception: {e}", "WARNING")
        intent = policy_m.hold_intent(f"rails exception: {e}", facts=facts, ok=False)
        ok = False
        refuse = True
        rails = None
        try:
            on_flux = _imp("writer_io").tariff_family(hass) in ("flux", "cosy")
        except Exception:  # noqa: BLE001
            on_flux = False
        if on_flux:  # audit C1e: Flux safe hold, windows / helpers untouched
            return _finish_hold(hass, intent, ctx, trigger, ok=False)

    skip_archive = False
    if not refuse and fingerprint_skip(hass, trigger, intent.fingerprint, intent.mode):
        try:
            snap = writer_m.helpers_snapshot(hass)
            st = writer_m.load_state()
            flush = writer_m.must_flush_writer(st, snap, now=datetime.now(TZ))
        except Exception:
            flush = False
        if flush:
            _log(hass, "v2 fingerprint skip overridden — pending or stale live")
        else:
            # C16: still apply so leftover helper clocks cannot survive a HOLD extra.
            skip_archive = True
            _log(hass, f"v2 fingerprint skip archive only fp={intent.fingerprint} trigger={trigger}")

    plan = present_m.plan_from_intent(intent, facts)
    plan["meta"]["facts_fingerprint"] = facts.fingerprint
    plan["meta"]["architecture"] = "v2"
    present_m.stamp_walk_load(plan, facts)
    present_m.decorate_plain(plan, ctx)
    rec_txt = present_m.maybe_performance(hass, plan, ctx, trigger)

    writes = bool(hass.args.get("actuator_writes_enabled", False))
    # Audit C1a: the strategy is known before the writer runs (flux_active reads it).
    hass._v2_last_intent = intent
    if refuse:
        # C1 / F-01: do not actuate the composed overlapping charge.
        # Apply the rails-mutated Intent (charge dropped) so pending
        # promote / stale-live idle still run.
        _log(hass, "v2 F-01 refuse_actuate — apply mutated Intent only")
        preserve_notes: list[str] = []
        try:
            preserve_notes = writer_m.preserve_pending_on_refuse(hass, composed)
        except Exception as e:
            preserve_notes = [f"pending preserve failed: {e}"]
        writer_result = writer_m.apply(
            hass,
            intent,
            ok=False,
            trigger=trigger,
            writes_enabled=writes,
        )
        if preserve_notes:
            writer_result.setdefault("notes", []).extend(preserve_notes)
        _schedule_writer_timers(hass, writer_result.get("timers") or {})
        ensure_watchdog(hass)
        ensure_sync_tick(hass)
    else:
        writer_result = writer_m.apply(
            hass,
            intent,
            ok=ok,
            trigger=trigger,
            writes_enabled=writes,
        )
        _schedule_writer_timers(hass, writer_result.get("timers") or {})
        ensure_watchdog(hass)
        ensure_sync_tick(hass)

    hass._v2_last_intent = intent
    try:
        _strat = _imp("tariff_watch").intended_strategy(getattr(intent, "meta", None))
        if _strat:
            hass._v2_last_strategy = _strat
    except ImportError:
        pass
    if writer_result.get("ok") is False or writer_result.get("errors"):
        _log(hass, f"v2 writer_ok=False errors={writer_result.get('errors')}", "WARNING")

    try:
        hass._publish_sensors(ctx, plan, ok)
    except Exception as e:
        _log(hass, f"v2 publish_sensors failed: {e}", "WARNING")
    present_m.publish_architecture(
        hass,
        architecture="v2",
        plan=plan,
        ok=ok,
        writer_result=writer_result,
    )
    if rec_txt:
        try:
            hass._notify_plan(plan, ok, rec_txt)
        except Exception:
            pass

    if not skip_archive:
        try:
            present_m.archive_slim(ctx, intent, plan, ok, facts=facts)
        except Exception as e:
            _log(hass, f"v2 archive failed: {e}", "WARNING")

    hass._v2_last_fingerprint = intent.fingerprint
    hass._last_actuator = {
        "status": f"v2|{writer_result.get('sell_state')}|{writer_result.get('charge_state')}",
        "wrote": bool(writer_result.get("applied")),
        "dry_run": not writes,
        "architecture": "v2",
        "proposal": {
            "export": {"arm": writer_result.get("sell_state") in ("armed", "live")},
            "charge": {
                "arm": writer_result.get("charge_state") == "live",
                "reserved_today": writer_result.get("charge_state") == "reserved",
                "pending": writer_result.get("charge_state") == "reserved",
            },
        },
    }

    export_count = (ctx.get("rates") or {}).get("export_stats_remaining", {}).get("count") or 0
    if export_count == 0:
        schedule_v2_retry(hass)
    else:
        reset_v2_retry(hass)

    _log(
        hass,
        f"v2 plan strategy={(getattr(intent, 'meta', None) or {}).get('strategy', 'agile')} "
        f"mode={intent.mode} ok={ok} sell={writer_result.get('sell_state')} "
        f"charge={writer_result.get('charge_state')} fp={intent.fingerprint}",
    )
    return {
        "ok": ok,
        "architecture": "v2",
        "mode": intent.mode,
        "fingerprint": intent.fingerprint,
        "writer": writer_result,
        "refuse_actuate": refuse,
    }


def _finish_hold(hass, intent, ctx, trigger, ok: bool) -> dict[str, Any]:
    """Context-build exception: publish hold, leave WriterState / helpers alone."""
    present_m = _imp("present")
    writer_m = _imp("writer")
    plan = present_m.plan_from_intent(intent, type("F", (), {"ctx": ctx, "fingerprint": ""})())
    present_m.decorate_plain(plan, ctx or {})
    timers = restore_writer_timers(hass)
    ensure_watchdog(hass)
    st = writer_m.load_state()
    wr = {
        "state": st.to_dict() if hasattr(st, "to_dict") else {},
        "timers": timers,
        "applied": [],
        "notes": ["exception hold — WriterState unchanged"],
        "ok": False,
        "wrote_mailbox": False,
        "sell_state": getattr(st, "sell_state", "idle"),
        "charge_state": getattr(st, "charge_state", "idle"),
        "expected_payload": writer_m.expected_mailbox_payload(
            charge_live=getattr(st, "charge_state", "") == "live",
            target=getattr(st, "charge_target", None), hass=hass,
        ),
    }
    present_m.publish_architecture(hass, architecture="v2", plan=plan, ok=ok, writer_result=wr)
    return {"ok": ok, "architecture": "v2", "mode": "hold"}


