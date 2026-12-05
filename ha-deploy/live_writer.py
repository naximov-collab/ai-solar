"""v2 Writer — three rails + last_payload. Leftover clocks overwrite. Never write sellTime*/pav/energyMode."""
from __future__ import annotations
import importlib.util
import json
import sys
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo
TZ = ZoneInfo("Europe/London")
DRAIN_FLOOR_PCT = 20
IDLE_CAP_PCT = 10
CHARGE_ARM_LEAD_MIN = 2
IDLE_CAPS_PAYLOAD = "v2#c1:10;c2:10;c3:10;c4:10;c5:10;c6:10"
SETTINGS_ENTITY = "input_text.solarsynkv3_0000000000_settings"
SERIAL = "0000000000"
PREFIX = f"sensor.solarsynkv3_{SERIAL}"
EXPORT_ENABLED = "input_boolean.export_schedule_enabled"
EXPORT_START = "input_datetime.export_start_time"
EXPORT_END = "input_datetime.export_end_time"
EXPORT_DATE = "input_datetime.export_schedule_valid_date"
EXPORT_MIN_SOC = "input_number.export_schedule_min_soc"
CHARGE_ENABLED = "input_boolean.force_battery_charge"
CHARGE_START = "input_datetime.force_grid_charge_start"
CHARGE_END = "input_datetime.force_grid_charge_end"
CHARGE_DATE = "input_datetime.force_grid_charge_valid_date"
CHARGE_TARGET = "input_number.force_grid_charge_target_soc"
CHARGE_STOP = "input_select.force_grid_charge_stop_mode"
BATTERY_SOC = f"{PREFIX}_battery_soc"
AI_EXPORT_GATE = "input_boolean.ai_solar_export_enabled"
AI_CHARGE_GATE = "input_boolean.ai_solar_charge_enabled"
AI_COMMANDS = "input_boolean.ai_solar_inverter_control_enabled"
STATE_PATH_DEFAULT = "/config/ai_solar/v2_writer_state.json"
# Target clamp per charge kind (limits.py is the single source): 93 as before,
# 100 for the Flux cheap charge. Falls back to 93 if limits cannot be imported.
try:
    from ai_solar.limits import MAX_CEILING_PCT, writer_clamp_pct
except ImportError:
    try:
        from limits import MAX_CEILING_PCT, writer_clamp_pct
    except ImportError:
        try:
            from live_limits import MAX_CEILING_PCT, writer_clamp_pct
        except ImportError:
            MAX_CEILING_PCT = 93
            def writer_clamp_pct(kind) -> int:  # noqa: E306
                return 93
WATCHDOG_S = 5 * 60
_io_cands = (Path(__file__).with_name("live_writer_io.py"), Path(__file__).with_name("writer_io.py"))
_io_path = next((p for p in _io_cands if p.is_file()), None)
if _io_path is None:
    raise ImportError("writer_io.py / live_writer_io.py missing beside writer.py")
_spec = importlib.util.spec_from_file_location("live_writer_io", _io_path)
_io = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["live_writer_io"] = _io
_spec.loader.exec_module(_io)
atomic_write_json = _io.atomic_write_json
_hhmm, _mins, _clock_in = _io._hhmm, _io._mins, _io._clock_in
in_window, live_cap_values = _io.in_window, _io.live_cap_values
_wraps_midnight = _io._wraps_midnight
_clock_prewindow = _io._clock_prewindow
_wrap_morning_piece = _io._wrap_morning_piece
_is_yesterday = _io._is_yesterday
_restamp_still_live = _io._restamp_still_live
_yesterday_wrap_still_live = _io._yesterday_wrap_still_live
split_midnight_crossing = _io.split_midnight_crossing
helper_window_today = _io.helper_window_today
_span_pairs = _io._span_pairs
_sell_overlaps_charge = _io._sell_overlaps_charge
_same_or_tighten = _io._same_or_tighten
@dataclass
class WriterState:
    sell_state: str = "idle"
    charge_state: str = "idle"
    sell_start: str | None = None
    sell_end: str | None = None
    sell_date: str | None = None
    sell_keep: int | None = None
    charge_start: str | None = None
    charge_end: str | None = None
    charge_date: str | None = None
    charge_target: int | None = None
    charge_kind: str | None = None
    charge_seen_full: bool = False
    pending_charge_start: str | None = None
    pending_charge_end: str | None = None
    pending_charge_date: str | None = None
    pending_charge_target: int | None = None
    pending_charge_kind: str | None = None
    pending_sell_start: str | None = None
    pending_sell_end: str | None = None
    pending_sell_date: str | None = None
    pending_sell_keep: int | None = None
    intent_fp: str | None = None
    last_apply_iso: str | None = None
    last_payload: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "WriterState":
        raw, names = raw or {}, {f.name for f in fields(cls)}
        kw = {k: raw[k] for k in names if k in raw}
        if "last_payload" in kw:
            lp = kw["last_payload"]
            kw["last_payload"] = dict(lp) if isinstance(lp, dict) else {}
        if "notes" in kw:
            n = kw["notes"]
            kw["notes"] = list(n) if isinstance(n, list) else []
        return cls(**kw)
def load_state(path: str | Path = STATE_PATH_DEFAULT) -> WriterState:
    p = Path(path)
    if not p.is_file():
        return WriterState()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return WriterState.from_dict(raw)
    except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError):
        st = WriterState()
        st.notes.append("state load failed — blank")
        return st
    return WriterState()
def save_state(state: WriterState, path: str | Path = STATE_PATH_DEFAULT) -> None:
    atomic_write_json(path, state.to_dict())
def _st(hass: Any, entity_id: str) -> str:
    if hass is None:
        return ""
    try:
        return str(hass.get_state(entity_id) or "")
    except Exception:
        return ""
def _bool_on(hass: Any, entity_id: str) -> bool:
    return _st(hass, entity_id) == "on"
def _gate_on(hass: Any, entity_id: str, *, missing_ok: bool = False) -> bool:
    if hass is None:
        return True
    st = _st(hass, entity_id)
    if not st:
        return missing_ok
    if st.lower() in ("unknown", "unavailable", "none"):
        return False
    return st == "on"
def _blank_owned(state: WriterState) -> None:
    """Drop owned charge and sell so a later pin cannot re-arm the inverter."""
    _clear_pending_charge(state)
    state.pending_sell_start = state.pending_sell_end = state.pending_sell_date = state.pending_sell_keep = None
    state.sell_state = state.charge_state = "idle"
    state.sell_start = state.sell_end = state.sell_date = state.sell_keep = None
    state.charge_start = state.charge_end = state.charge_date = state.charge_target = state.charge_kind = None
    state.charge_seen_full = False
def _remember_payload(state: WriterState | None, eid: str, val: str, now: datetime) -> None:
    if state is None or not eid:
        return
    if not isinstance(state.last_payload, dict):
        state.last_payload = {}
    state.last_payload[eid] = {"value": val, "ts": now.isoformat()}
def _ha_already(hass: Any, domain_service: str, kwargs: dict[str, Any]) -> bool:
    eid = kwargs.get("entity_id")
    if not eid or hass is None:
        return False
    cur = hass.get_state(eid)
    if domain_service.endswith("turn_on"):
        return str(cur or "").lower() in ("on", "true", "1")
    if domain_service.endswith("turn_off"):
        return str(cur or "").lower() in ("off", "false", "0")
    if domain_service.endswith("set_value"):
        try:
            return float(cur) == float(kwargs.get("value"))
        except (TypeError, ValueError):
            return str(cur) == str(kwargs.get("value"))
    if domain_service.endswith("set_datetime"):
        want = kwargs.get("time") or kwargs.get("date")
        return str(cur or "")[: len(str(want or ""))] == str(want or "")
    if domain_service.endswith("select_option"):
        return str(cur) == str(kwargs.get("option"))
    return False
class _DedupHass:
    """F-11: skip an identical helper write when HA already matches."""
    def __init__(self, hass: Any, state: WriterState, now: datetime):
        self._h = hass
        self._s = state
        self._n = now
    def get_state(self, entity_id: str, attribute: Any = None) -> Any:
        return self._h.get_state(entity_id, attribute)
    def call_service(self, domain_service: str, **kwargs) -> None:
        eid = str(kwargs.get("entity_id") or "")
        val = json.dumps({k: kwargs[k] for k in sorted(kwargs) if k != "entity_id"}, default=str)
        if _ha_already(self._h, domain_service, kwargs):
            _remember_payload(self._s, eid, val, self._n)
            return
        self._h.call_service(domain_service, **kwargs)
        _remember_payload(self._s, eid, val, self._n)
    def run_in(self, cb, delay, **kw):
        return self._h.run_in(cb, delay, **kw)
    def cancel_timer(self, handle) -> None:
        self._h.cancel_timer(handle)
def _call(hass: Any, domain_service: str, **kwargs) -> None:
    if hass is not None:
        _io.guard_mailbox(hass, domain_service, kwargs, SETTINGS_ENTITY).call_service(domain_service, **kwargs)  # audit fix 1
def _set_time(hass: Any, entity_id: str, hhmm: str) -> None:
    _call(hass, "input_datetime/set_datetime", entity_id=entity_id, time=f"{hhmm}:00")
def _set_date(hass: Any, entity_id: str, day: str) -> None:
    _call(hass, "input_datetime/set_datetime", entity_id=entity_id, date=day)
def _set_number(hass: Any, entity_id: str, value: int) -> None:
    _call(hass, "input_number/set_value", entity_id=entity_id, value=int(value))
def _set_select(hass: Any, entity_id: str, option: str) -> None:
    _call(hass, "input_select/select_option", entity_id=entity_id, option=option)
def _turn(hass: Any, entity_id: str, on: bool) -> None:
    _call(hass, "input_boolean/turn_on" if on else "input_boolean/turn_off", entity_id=entity_id)
def _keep_wrap_start_date(on_date: Any, start: Any, end: Any, today: str) -> str:
    d = str(on_date or "")[:10]
    if _wraps_midnight(start, end) and d and d < today:
        return d
    return d or today
def _as_window(start: Any, end: Any, on_date: Any, *, soc_end: Any = None, keep_soc: Any = None, kind: str = ""):
    class _W:
        pass
    w = _W()
    w.start, w.end = start, end
    w.date = str(on_date)[:10] if on_date else None
    w.soc_end, w.keep_soc, w.kind, w.kwh = soc_end, keep_soc, kind, 0.0
    return w
def _window_live_now(win: Any, today: str, now: datetime, *, lead_min: int = 0) -> bool:
    if win is None:
        return False
    start, end = getattr(win, "start", None), getattr(win, "end", None)
    on = str(getattr(win, "date", None) or today)[:10]
    now_m = now.hour * 60 + now.minute
    if _restamp_still_live(on, start, end, today, now_m) or _yesterday_wrap_still_live(on, start, end, today, now_m):
        return True
    if on != today:
        return False
    if _wraps_midnight(start, end) and _wrap_morning_piece(start, end, now_m):
        return False
    return in_window(start, end, now, lead_min=lead_min)
def _window_already_over(win: Any, today: str, now: datetime, *, lead_min: int = 0) -> bool:
    if win is None:
        return True
    if _window_live_now(win, today, now, lead_min=lead_min):
        return False
    on = str(getattr(win, "date", None) or today)[:10]
    start, end = getattr(win, "start", None), getattr(win, "end", None)
    now_m = now.hour * 60 + now.minute
    if on > today or _restamp_still_live(on, start, end, today, now_m) or _yesterday_wrap_still_live(on, start, end, today, now_m):
        return False
    if on < today:
        return True
    if _wraps_midnight(start, end):
        return _wrap_morning_piece(start, end, now_m)
    end_m = _mins(end)
    return end_m is not None and now_m >= end_m
def _helper_live(on: bool, date_s: Any, start: Any, end: Any, today: str, now_m: int) -> tuple[bool, bool]:
    yday = _yesterday_wrap_still_live(date_s, start, end, today, now_m)
    restamp = _restamp_still_live(date_s, start, end, today, now_m)
    live = on and _clock_in(now_m, start, end) and (date_s == today or yday or restamp)
    if _wraps_midnight(start, end) and _wrap_morning_piece(start, end, now_m) and not (yday or restamp):
        live = False
    return live, yday
def helpers_snapshot(hass: Any, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(TZ)
    today, now_m = now.date().isoformat(), now.hour * 60 + now.minute
    exp_on, exp_date = _bool_on(hass, EXPORT_ENABLED), str(_st(hass, EXPORT_DATE) or "")[:10]
    exp_start, exp_end = _hhmm(_st(hass, EXPORT_START)), _hhmm(_st(hass, EXPORT_END))
    exp_live, yday_sell = _helper_live(exp_on, exp_date, exp_start, exp_end, today, now_m)
    ch_on, ch_date = _bool_on(hass, CHARGE_ENABLED), str(_st(hass, CHARGE_DATE) or "")[:10]
    ch_start, ch_end = _hhmm(_st(hass, CHARGE_START)), _hhmm(_st(hass, CHARGE_END))
    ch_live, yday_chg = _helper_live(ch_on, ch_date, ch_start, ch_end, today, now_m)
    still_ahead = _wraps_midnight(ch_start, ch_end) or ((_mins(ch_end) or 0) > now_m)
    reserved = (not ch_on) and ch_date == today and bool(ch_start and ch_end) and still_ahead
    ch_armed = ch_on and not ch_live and bool(ch_start and ch_end) and (ch_date == today or yday_chg) and _clock_prewindow(ch_start, now_m, _io.arm_lead(now, CHARGE_ARM_LEAD_MIN))
    sell_ahead = _wraps_midnight(exp_start, exp_end) or ((_mins(exp_end) or 0) > now_m)
    sell_armed = exp_on and not exp_live and bool(exp_start and exp_end) and sell_ahead and (exp_date == today or yday_sell)
    try:
        keep = int(float(_st(hass, EXPORT_MIN_SOC) or DRAIN_FLOOR_PCT))
    except (TypeError, ValueError):
        keep = DRAIN_FLOOR_PCT
    try:
        target = int(float(_st(hass, CHARGE_TARGET) or IDLE_CAP_PCT))
    except (TypeError, ValueError):
        target = IDLE_CAP_PCT
    try:
        battery_soc = float(_st(hass, BATTERY_SOC))
    except (TypeError, ValueError):
        battery_soc = None
    return {
        "sell_live": exp_live, "sell_armed": sell_armed, "charge_live": ch_live,
        "charge_reserved": reserved, "charge_armed": ch_armed, "export_on": exp_on, "charge_on": ch_on,
        "export_start": exp_start, "export_end": exp_end, "export_date": exp_date,
        "export_keep": max(DRAIN_FLOOR_PCT, keep), "charge_start": ch_start, "charge_end": ch_end,
        "charge_date": ch_date, "charge_target": target, "battery_soc": battery_soc,
        "caps": live_cap_values(hass),
    }
def adopt_from_helpers(hass: Any, now: datetime | None = None) -> WriterState:
    now = now or datetime.now(TZ)
    snap, st = helpers_snapshot(hass, now), WriterState()
    if snap.get("sell_live"):
        st.sell_state, st.sell_start, st.sell_end = "live", snap["export_start"], snap["export_end"]
        st.sell_date, st.sell_keep = snap["export_date"], snap["export_keep"]
    elif snap["sell_armed"] and not _wraps_midnight(snap.get("export_start"), snap.get("export_end")):
        st.sell_state, st.sell_start, st.sell_end = "armed", snap["export_start"], snap["export_end"]
        st.sell_date, st.sell_keep = snap["export_date"], snap["export_keep"]
    if snap.get("charge_live"):
        st.charge_state, st.charge_start, st.charge_end = "live", snap["charge_start"], snap["charge_end"]
        st.charge_date, st.charge_target = snap["charge_date"], snap["charge_target"]
    elif (snap["charge_reserved"] or snap["charge_armed"]) and not _wraps_midnight(snap.get("charge_start"), snap.get("charge_end")):
        st.charge_state, st.charge_start, st.charge_end = "reserved", snap["charge_start"], snap["charge_end"]
        st.charge_date, st.charge_target = snap["charge_date"], snap["charge_target"]
    st.notes.append("adopted from helpers")
    return st
def _clear_pending_charge(state: WriterState) -> None:
    state.pending_charge_start = state.pending_charge_end = None
    state.pending_charge_date = state.pending_charge_target = None
    state.pending_charge_kind = None
def _pending_charge_window(state: WriterState):
    if not state.pending_charge_start or not state.pending_charge_end or state.pending_charge_kind is None:
        return None
    return _as_window(
        state.pending_charge_start, state.pending_charge_end, state.pending_charge_date,
        soc_end=state.pending_charge_target, kind=state.pending_charge_kind or "",
    )
def _stash_pending_sell(state: WriterState, sell: Any, keep: int | None = None) -> None:
    state.pending_sell_start = getattr(sell, "start", None)
    state.pending_sell_end = getattr(sell, "end", None)
    state.pending_sell_date = str(getattr(sell, "date", None) or "")[:10] or None
    k = keep if keep is not None else getattr(sell, "keep_soc", None)
    try:
        state.pending_sell_keep = int(round(float(k))) if k is not None else None
    except (TypeError, ValueError):
        state.pending_sell_keep = None
def _stash_pending_charge(state: WriterState, chg: Any, today: str, now: datetime) -> None:
    _ = now
    if chg is None or not getattr(chg, "start", None) or not getattr(chg, "end", None):
        return
    if getattr(chg, "kind", None) is None:
        return
    state.pending_charge_start, state.pending_charge_end = chg.start, chg.end
    raw_d = getattr(chg, "date", None)
    state.pending_charge_date = str(raw_d)[:10] if raw_d else str(today)[:10]
    try:
        soc = getattr(chg, "soc_end", None)
        state.pending_charge_target = int(round(float(soc))) if soc is not None else None
    except (TypeError, ValueError):
        state.pending_charge_target = None
    state.pending_charge_kind = getattr(chg, "kind", None)
def _keep_on_hold_extra(intent, state: WriterState, trigger: str, *, kind: str, now: datetime | None = None, today: str | None = None) -> bool:
    """C3: hold extras keep owned reserved/armed unless positively removed."""
    if kind == "charge":
        if state.charge_state not in ("reserved", "live"):
            return False
        remove, win = "charge_removed", _as_window(state.charge_start, state.charge_end, state.charge_date, kind=state.charge_kind or "")
        lead = CHARGE_ARM_LEAD_MIN
    else:
        if state.sell_state not in ("armed", "live"):
            return False
        remove, win = "sell_removed", _as_window(state.sell_start, state.sell_end, state.sell_date, kind="sell")
        lead = 0
    reasons = " ".join(getattr(intent, "reasons", None) or []).lower()
    if "exception" in reasons or getattr(intent, "ok", True) is False:
        return True
    t = str(trigger or "")
    if t in ("primary_daily", "button_state", "run_now") and remove in reasons:
        return False
    if kind == "charge" and t in ("startup", "architecture_switch") and "exception" not in reasons:
        return False
    # Tariff change: release a reserved (not started) charge; never a live one.
    if kind == "charge" and t == "tariff_change" and state.charge_state == "reserved":
        return False
    if now is None or today is None:
        return True
    return not _window_already_over(win, today, now, lead_min=lead)
def keep_reserved_on_hold_extra(intent, state: WriterState, trigger: str, *, now: datetime | None = None, today: str | None = None, snap: dict | None = None) -> bool:
    _ = snap
    return _keep_on_hold_extra(intent, state, trigger, kind="charge", now=now, today=today)
def keep_armed_sell_on_hold_extra(intent, state: WriterState, trigger: str, *, now: datetime | None = None, today: str | None = None, snap: dict | None = None) -> bool:
    _ = snap
    return _keep_on_hold_extra(intent, state, trigger, kind="sell", now=now, today=today)
def desired_charge_state(intent, now: datetime, today: str) -> str:
    chg = getattr(intent, "charge", None)
    if not chg or not chg.start or not chg.end:
        return "idle"
    on = str(chg.date or today)[:10]
    if on > today:
        return "reserved"
    if _window_live_now(chg, today, now, lead_min=CHARGE_ARM_LEAD_MIN):
        return "live"
    if on < today:
        return "idle"
    end_m = _mins(chg.end)
    if end_m is not None and end_m <= now.hour * 60 + now.minute and not _wraps_midnight(chg.start, chg.end):
        return "idle"
    return "reserved"
def desired_sell_state(intent, now: datetime, today: str) -> str:
    sell = getattr(intent, "sell", None)
    if not sell or not sell.start or not sell.end:
        return "idle"
    on = str(sell.date or today)[:10]
    now_m = now.hour * 60 + now.minute
    if _window_live_now(sell, today, now):
        return "live"
    if on != today:
        return "idle"
    if _wraps_midnight(sell.start, sell.end) and _wrap_morning_piece(sell.start, sell.end, now_m):
        return "idle"
    end_m = _mins(sell.end)
    if end_m is not None and end_m <= now_m and not _wraps_midnight(sell.start, sell.end):
        return "idle"
    return "armed"
def _resolve_charge_target(intent, state: WriterState, snap: dict, charge_st: str) -> int:
    target = IDLE_CAP_PCT
    chg = getattr(intent, "charge", None)
    if chg is not None and getattr(chg, "soc_end", None) is not None:
        target = max(IDLE_CAP_PCT, min(writer_clamp_pct(getattr(chg, "kind", "")), int(round(float(chg.soc_end)))))
    if charge_st in ("reserved", "live") and target <= IDLE_CAP_PCT:
        try:
            prior_i = int(snap.get("charge_target") if snap.get("charge_target") is not None else getattr(state, "charge_target", None) or 0)
        except (TypeError, ValueError):
            prior_i = 0
        if prior_i > IDLE_CAP_PCT:
            return prior_i
    return target
def expected_mailbox_payload(*, charge_live: bool = False, target: int | None = None, hass: Any = None) -> str:
    """Caps the inverter should hold. Idle: writer_io idle caps (Flux 18 + peak c5,
    Agile 10). Live charge: target on c1-4/c6, c5 = the peak cap max(10, min(18, floor SOC)) (Flux) or 10 (Agile).
    Without hass (no tariff known) the Agile values, as before (audit C5)."""
    if charge_live and target is not None:
        t = max(IDLE_CAP_PCT, min(MAX_CEILING_PCT, int(target)))
        c5 = _io.peak_cap_for_write(hass) if hass is not None else IDLE_CAP_PCT
        return _io.caps_payload([t, t, t, t, c5, t])  # c5 None (Flux, SOC unknown): left out
    return _io.idle_caps_payload(hass) if hass is not None else IDLE_CAPS_PAYLOAD
def _should_pin_live(state: WriterState, snap: dict, today: str, now: datetime, *, kind: str) -> bool:
    """Pin owned live only. Leftover helper clocks are not a pin."""
    lead = CHARGE_ARM_LEAD_MIN if kind == "charge" else 0
    if kind == "sell":
        helper_on = bool(snap.get("export_on") or snap.get("sell_live"))
        owned = state.sell_state in ("armed", "live")
        owned_win = _as_window(state.sell_start, state.sell_end, state.sell_date)
    else:
        helper_on = bool(snap.get("charge_on") or snap.get("charge_live"))
        owned = state.charge_state in ("reserved", "live")
        owned_win = _as_window(state.charge_start, state.charge_end, state.charge_date)
    return bool(helper_on and owned and _window_live_now(owned_win, today, now, lead_min=lead))
def _intent_owns(win: Any, start: Any, end: Any) -> bool:
    return bool(win and str(getattr(win, "start", "") or "")[:5] == str(start or "")[:5] and str(getattr(win, "end", "") or "")[:5] == str(end or "")[:5])
def _c16_overwrite_unowned_leftover(intent: Any, state: WriterState, snap: dict, today: str, now: datetime, trigger: str, notes: list[str]) -> None:
    """Overwrite leftover clocks unless owned-live or this Intent owns them."""
    _ = trigger, snap
    sell, chg = getattr(intent, "sell", None), getattr(intent, "charge", None)
    chg_live = _window_live_now(_as_window(state.charge_start, state.charge_end, state.charge_date), today, now, lead_min=CHARGE_ARM_LEAD_MIN)
    if state.charge_state in ("reserved", "live") and not (chg_live or _intent_owns(chg, state.charge_start, state.charge_end)):
        state.charge_state = "idle"
        state.charge_start = state.charge_end = state.charge_date = None
        state.charge_target = state.charge_kind = None
        notes.append("c16 overwrite leftover clocks charge")
    sell_live = _window_live_now(_as_window(state.sell_start, state.sell_end, state.sell_date), today, now)
    if state.sell_state in ("armed", "live", "reserved") and not (sell_live or _intent_owns(sell, state.sell_start, state.sell_end)):
        state.sell_state = "idle"
        state.sell_start = state.sell_end = state.sell_date = None
        state.sell_keep = None
        notes.append("c16 overwrite leftover clocks sell")
def _soc_reached(soc: Any, target: Any) -> bool:
    try:
        t = int(round(float(target)))
        s = float(soc)
    except (TypeError, ValueError):
        return False
    return t > IDLE_CAP_PCT and s + 1e-6 >= t
def _close_satisfied_charge(intent, state: WriterState, snap: dict, today: str, now: datetime, notes: list[str]) -> None:
    """A floor slice ends when its SOC target is reached, not at the clock end.
    A hold must not keep that met window. A reserved window that has not started stays.
    A live slice still below its target stays. A strictly higher new target stays."""
    soc = snap.get("battery_soc")
    owned = _as_window(state.charge_start, state.charge_end, state.charge_date, kind=state.charge_kind or "")
    live = state.charge_state in ("reserved", "live") and _window_live_now(owned, today, now, lead_min=CHARGE_ARM_LEAD_MIN)
    asked = getattr(intent, "charge", None)
    mode = str(getattr(intent, "mode", "") or "").lower()
    if mode == "hold" and asked is not None and not _intent_owns(asked, state.charge_start, state.charge_end):
        intent.charge = None
        asked = None
        notes.append("hold did not open a charge the plan hides")
    if live and _soc_reached(soc, state.charge_target) and not _io.holds_at_target(state.charge_kind):
        same_live = asked is not None and _window_live_now(asked, today, now, lead_min=CHARGE_ARM_LEAD_MIN)
        higher = False
        if same_live and getattr(asked, "soc_end", None) is not None:
            try:
                higher = float(asked.soc_end) > float(state.charge_target) + 0.5
            except (TypeError, ValueError):
                higher = False
        paid = False
        if same_live:
            try:
                paid = float(getattr(asked, "avg_import", None)) <= 0.0
            except (TypeError, ValueError):
                paid = False
        if paid and not _window_already_over(asked, today, now):
            notes.append("negative window stays open at the cap")
            higher = True
        if not higher:
            state.charge_state = "idle"
            state.charge_start = state.charge_end = state.charge_date = None
            state.charge_target = state.charge_kind = None
            if same_live:
                intent.charge = None
            notes.append("charge closed — target SOC reached")
    pend = _pending_charge_window(state)
    if pend and _window_live_now(pend, today, now, lead_min=CHARGE_ARM_LEAD_MIN) and _soc_reached(soc, state.pending_charge_target) and not _io.holds_at_target(state.pending_charge_kind):
        _clear_pending_charge(state)
        notes.append("pending charge closed — target SOC reached")
def _restore_hold_windows(intent, state: WriterState, trigger: str, today: str, now: datetime, snap: dict, notes: list[str]) -> None:
    if keep_armed_sell_on_hold_extra(intent, state, trigger, now=now, today=today, snap=snap) and getattr(intent, "sell", None) is None:
        notes.append("F-04 kept armed sell through hold extra")
        intent.sell = _as_window(state.sell_start, state.sell_end, state.sell_date, keep_soc=state.sell_keep, kind="sell")
    if keep_reserved_on_hold_extra(intent, state, trigger, now=now, today=today, snap=snap) and getattr(intent, "charge", None) is None:
        notes.append("F-04 kept reserved charge through hold extra")
        try:
            fill_tgt = int(round(float(state.charge_target or 0)))
        except (TypeError, ValueError):
            fill_tgt = 0
        intent.charge = _as_window(
            state.charge_start, state.charge_end, state.charge_date, soc_end=state.charge_target,
            kind=state.charge_kind or ("fill_bridge" if fill_tgt >= 100 else "hole"),
        )
FULL_PLAN_TRIGGERS = frozenset({"startup", "primary_daily", "architecture_switch", "tariff_change", "button_state", "run_now"})
def _affirmed_windows(intent) -> list:
    return [w for w in (getattr(intent, k, None) for k in ("charge", "pending_charge", "pending_later")) if w is not None]
def _intent_carries_pending(intent, state: WriterState, today: str, affirmed: list | None = None) -> bool:  # plan names the stash
    key = (str(state.pending_charge_start or "")[:5], str(state.pending_charge_end or "")[:5], str(state.pending_charge_date or today)[:10])
    return any((str(w.start or "")[:5], str(w.end or "")[:5], str(getattr(w, "date", None) or today)[:10]) == key for w in list(affirmed or []) + _affirmed_windows(intent) if getattr(w, "start", None))
def _intent_untrusted(intent) -> bool:  # exception/refused proves nothing
    return "exception" in " ".join(getattr(intent, "reasons", None) or []).lower() or getattr(intent, "ok", True) is False
def _drop_unaffirmed_pending(intent, state: WriterState, trigger: str, today: str, notes: list[str]) -> None:
    """A full plan is authoritative: a stash its Intent does not carry is stale."""
    if str(trigger or "") in FULL_PLAN_TRIGGERS and not _intent_untrusted(intent) and state.pending_charge_start and not _intent_carries_pending(intent, state, today):
        notes.append(f"pending charge {state.pending_charge_start}-{state.pending_charge_end} dropped — not in {trigger} plan")
        _clear_pending_charge(state)
def _promote_pending_charge(intent, state: WriterState, snap: dict, today: str, now: datetime, notes: list[str], trigger: str, affirmed: list | None = None) -> None:
    _ = snap, trigger
    if _should_pin_live(state, snap, today, now, kind="charge"):
        return
    pending = _pending_charge_window(state)
    if not pending:
        return
    if _window_already_over(pending, today, now, lead_min=CHARGE_ARM_LEAD_MIN):
        notes.append("pending charge dropped — window over")
        _clear_pending_charge(state)
        return
    sell = getattr(intent, "sell", None)
    if sell and _sell_overlaps_charge(sell, pending, today) and not _window_already_over(sell, today, now):
        notes.append("pending charge held — overlaps sell")
        return
    if getattr(intent, "charge", None) is None or desired_charge_state(intent, now, today) == "idle":
        # Only a window this plan names may become the active charge (not an old stash).
        if not (_intent_carries_pending(intent, state, today, affirmed) or _intent_untrusted(intent)):
            return notes.append("pending charge not promoted — plan does not reaffirm it")
        intent.charge = pending
        _clear_pending_charge(state)
        notes.append("I8 pending charge promoted")
def _defer_overlap(intent, state: WriterState, today: str, now: datetime, notes: list[str]) -> None:
    sell, chg = getattr(intent, "sell", None), getattr(intent, "charge", None)
    if not sell or not chg or not _sell_overlaps_charge(sell, chg, today) or _window_already_over(sell, today, now):
        return
    if desired_sell_state(intent, now, today) in ("armed", "live") or state.sell_state in ("armed", "live"):
        _stash_pending_charge(state, chg, today, now)
        intent.charge = None
        notes.append("C10 charge deferred — overlaps sell")
def seconds_until(now: datetime, hhmm: str, *, offset_min: int = 0, wrap_next_day: bool = False) -> float | None:
    m = _mins(hhmm)
    if m is None:
        return None
    return _io.seconds_until_wall(now, max(0, m + int(offset_min)), wrap_next_day=wrap_next_day)
def _window_end_delay(start: Any, end: Any, on_date: Any, today: str, now: datetime, *, wrap: bool, in_progress: bool, session_live: bool = False) -> float | None:
    if not end:
        return None
    d = seconds_until(now, end, wrap_next_day=wrap) if in_window(start, end, now) or in_progress else None
    if in_window(start, end, now):
        return max(5.0, d + 15.0) if d is not None else 5.0
    if wrap and (str(on_date or today)[:10] < today or session_live):
        return 5.0
    return max(5.0, d + 15.0) if in_progress and d is not None and d > 0 else (5.0 if in_progress else None)
def derive_timers(state: WriterState, now: datetime) -> dict[str, float | None]:
    out: dict[str, float | None] = {"arm_charge": None, "end_charge": None, "end_sell": None, "restamp": None, "restamp_trigger": None}
    today, now_m = now.date().isoformat(), now.hour * 60 + now.minute
    wrap_chg, wrap_sell = _wraps_midnight(state.charge_start, state.charge_end), _wraps_midnight(state.sell_start, state.sell_end)
    if state.charge_state == "reserved" and state.charge_start and str(state.charge_date or today) == today and not (wrap_chg and _wrap_morning_piece(state.charge_start, state.charge_end, now_m)):
        d = seconds_until(now, state.charge_start, offset_min=-CHARGE_ARM_LEAD_MIN)
        if d is not None and d > 0:
            out["arm_charge"] = max(5.0, d)
        elif d is not None and in_window(state.charge_start, state.charge_end, now, lead_min=CHARGE_ARM_LEAD_MIN):
            out["arm_charge"] = 5.0
    if state.charge_state == "live" and state.charge_end:
        out["end_charge"] = _window_end_delay(state.charge_start, state.charge_end, state.charge_date, today, now, wrap=wrap_chg, in_progress=True, session_live=True)
    if state.sell_state in ("live", "armed") and state.sell_end:
        out["end_sell"] = _window_end_delay(state.sell_start, state.sell_end, state.sell_date, today, now, wrap=wrap_sell, in_progress=True, session_live=state.sell_state == "live")
    need_restamp = bool(state.charge_date and str(state.charge_date) > today)
    for d in (state.pending_charge_date, state.pending_sell_date):
        if d and str(d) > today:
            need_restamp = True
    if (state.sell_state in ("armed", "live") and wrap_sell) or (state.charge_state in ("reserved", "live") and wrap_chg):
        need_restamp = True
    if need_restamp:
        tz = now.tzinfo or TZ
        candidate = datetime(now.year, now.month, now.day, 0, 0, 30, tzinfo=tz)
        if now >= candidate:
            candidate += timedelta(days=1)
        out["restamp"] = max(5.0, (candidate - now).total_seconds())
        out["restamp_trigger"] = "midnight_arm"
    if state.pending_charge_start and str(state.pending_charge_date or today)[:10] == today:
        d = seconds_until(now, state.pending_charge_start, offset_min=-CHARGE_ARM_LEAD_MIN)
        if d is not None and d > 0 and not out.get("end_sell"):
            prev = out.get("restamp")
            if prev is None or d < float(prev):
                out["restamp"], out["restamp_trigger"] = max(5.0, d), "pending_promote"
    return out
def project_from_intent(intent, now: datetime, today: str) -> dict[str, Any]:
    now = now.replace(tzinfo=TZ) if now.tzinfo is None else now.astimezone(TZ)
    sell = getattr(intent, "sell", None)
    if not getattr(intent, "charge", None) and getattr(intent, "pending_charge", None):
        pend = intent.pending_charge
        if pend and not (sell and _sell_overlaps_charge(sell, pend, today)):
            intent.charge, intent.pending_charge, intent.pending_later = pend, getattr(intent, "pending_later", None), None
    if sell and getattr(intent, "charge", None) and _sell_overlaps_charge(sell, intent.charge, today) and not _window_already_over(sell, today, now):
        intent.pending_charge, intent.charge = intent.charge, None
    sell_st, charge_st = desired_sell_state(intent, now, today), desired_charge_state(intent, now, today)
    keep = DRAIN_FLOOR_PCT
    if getattr(intent, "keep_soc", None) is not None:
        keep = max(keep, int(round(float(intent.keep_soc))))
    if intent.sell and intent.sell.keep_soc is not None:
        keep = max(keep, int(round(float(intent.sell.keep_soc))))
    target = None
    if intent.charge and intent.charge.soc_end is not None:
        target = max(IDLE_CAP_PCT, min(writer_clamp_pct(getattr(intent.charge, "kind", "")), int(round(float(intent.charge.soc_end)))))
    st = WriterState(
        sell_state=sell_st, charge_state=charge_st,
        sell_start=intent.sell.start if intent.sell else None, sell_end=intent.sell.end if intent.sell else None,
        sell_date=str(intent.sell.date or today)[:10] if intent.sell else None, sell_keep=keep if intent.sell else None,
        charge_start=intent.charge.start if intent.charge else None, charge_end=intent.charge.end if intent.charge else None,
        charge_date=str(intent.charge.date or today)[:10] if intent.charge else None, charge_target=target,
        charge_kind=getattr(intent.charge, "kind", None) if intent.charge else None, intent_fp=getattr(intent, "fingerprint", None),
    )
    for pend in (getattr(intent, "pending_charge", None), getattr(intent, "pending_later", None)):
        if pend and getattr(pend, "start", None) and getattr(pend, "end", None):
            _stash_pending_charge(st, pend, today, now)
    return {
        "state": st.to_dict(), "timers": derive_timers(st, now), "applied": [],
        "notes": ["shadow projection — no writer.apply"], "ok": True, "wrote_mailbox": False,
        "sell_state": sell_st, "charge_state": charge_st,
        "expected_payload": expected_mailbox_payload(charge_live=charge_st == "live", target=target),
    }
def write_idle_caps(hass: Any, *, reason: str) -> str | None:
    if hass is None:
        return None
    try:
        _call(hass, "input_text/set_value", entity_id=SETTINGS_ENTITY, value=_io.idle_caps_payload(hass))
        return f"idle caps {_io.idle_cap_pct(hass)} ({reason})"
    except Exception as e:
        return f"idle caps failed: {e}"
def _expire_stale_today_date(hass: Any, entity_id: str, current_date: Any, today: str, now: datetime, applied: list[str], notes: list[str], label: str, *, start: Any = None, end: Any = None) -> None:
    _ = notes, start, end, now
    if str(current_date or "")[:10] != today:
        return
    try:
        yday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    except ValueError:
        return
    _set_date(hass, entity_id, yday)
    applied.append(f"{label} date expired")
def preserve_pending_on_refuse(hass: Any, composed, *, now: datetime | None = None, state_path: str | Path = STATE_PATH_DEFAULT) -> list[str]:
    now = now or datetime.now(TZ)
    now = now.replace(tzinfo=TZ) if now.tzinfo is None else now.astimezone(TZ)
    today, notes = now.date().isoformat(), []
    state = load_state(state_path)
    chg = getattr(composed, "charge", None)
    if chg and getattr(chg, "start", None) and getattr(chg, "end", None):
        on = str(getattr(chg, "date", None) or today)[:10]
        if on > today or (on == today and not _window_already_over(chg, today, now, lead_min=CHARGE_ARM_LEAD_MIN)):
            _stash_pending_charge(state, chg, today, now)
            notes.append("F-01 preserved pending charge")
    extra = getattr(composed, "pending_charge", None) or getattr(composed, "pending_later", None)
    if extra and getattr(extra, "start", None) and getattr(extra, "end", None):
        _stash_pending_charge(state, extra, today, now)
        notes.append("F-01 preserved Intent.pending_charge")
    sell = getattr(composed, "sell", None)
    if sell and getattr(sell, "start", None) and state.sell_state in ("armed", "live"):
        _stash_pending_sell(state, sell, getattr(sell, "keep_soc", None) or getattr(composed, "keep_soc", None))
        notes.append("F-01 preserved pending sell")
    if notes:
        try:
            save_state(state, state_path)
        except OSError as e:
            notes.append(f"pending preserve save failed: {e}")
    return notes
def must_flush_writer(state: WriterState, snap: dict, now: datetime | None = None) -> bool:
    _ = now
    leftover = (bool(snap.get("export_on")) and state.sell_state == "idle") or (
        bool(snap.get("charge_on") or snap.get("charge_reserved")) and state.charge_state == "idle"
    )
    return leftover or bool(state.pending_charge_start or state.pending_sell_start)
def _idle_caps_if_high(hass: Any, snap: dict, reason: str, applied: list[str]) -> None:
    caps = snap.get("caps")
    if caps is None:
        caps = _io.cap_readings(hass)
    if _io.caps_off_idle(hass, caps, snap.get("battery_soc")):
        msg = write_idle_caps(hass, reason=reason)
        if msg:
            applied.append(msg)
def _idle_helper(hass, enabled, date_e, snap_date, today, now, applied, notes, label, start, end, snap=None, reason=None):
    if _bool_on(hass, enabled):
        _turn(hass, enabled, False)
        applied.append(f"{label} helper OFF")
    _expire_stale_today_date(hass, date_e, snap_date, today, now, applied, notes, label, start=start, end=end)
    if snap is not None and reason:
        _idle_caps_if_high(hass, snap, reason, applied)
def _stamp_today(hass, start_e, end_e, date_e, start, end, today) -> None:
    _set_date(hass, date_e, today)
    _set_time(hass, end_e, end)
    _set_time(hass, start_e, start)
def _rearm_negative_if_fallen(hass, state, snap, charge, target, notes, applied, *, dry_run: bool) -> None:
    if dry_run or charge is None or target is None or not _bool_on(hass, CHARGE_ENABLED):
        return
    try:
        if float(getattr(charge, "avg_import", None)) > 0.0:
            return
        soc, tgt = float(snap.get("battery_soc")), float(target)
    except (TypeError, ValueError):
        return
    if soc + 0.2 >= tgt:
        state.charge_seen_full = True
        return
    if state.charge_seen_full and soc <= tgt - 2.0:
        _turn(hass, CHARGE_ENABLED, False)
        _turn(hass, CHARGE_ENABLED, True)
        state.charge_seen_full = False
        notes.append("re-armed negative charge after SOC fell")
        applied.append("charge re-armed")
def apply(
    hass: Any, intent, *, now: datetime | None = None, state: WriterState | None = None,
    state_path: str | Path = STATE_PATH_DEFAULT, ok: bool = True, trigger: str = "manual",
    writes_enabled: bool = True, dry_run: bool = False,
) -> dict[str, Any]:
    now = now or datetime.now(TZ)
    now = now.replace(tzinfo=TZ) if now.tzinfo is None else now.astimezone(TZ)
    today = now.date().isoformat()
    snap = helpers_snapshot(hass, now) if hass is not None else {
        "sell_live": False, "sell_armed": False, "charge_live": False, "charge_reserved": False,
        "charge_armed": False, "caps": [IDLE_CAP_PCT] * 6, "export_start": None, "charge_start": None,
        "export_keep": DRAIN_FLOOR_PCT, "charge_target": IDLE_CAP_PCT, "export_on": False, "charge_on": False,
        "export_end": None, "export_date": None, "charge_end": None, "charge_date": None,
        "battery_soc": None,
    }
    state = state or (load_state(state_path) if not dry_run else WriterState())
    notes: list[str] = []
    applied: list[str] = []
    _io.warn_window_changes(hass, intent, notes)
    errors: list[str] = []
    if not _gate_on(hass, AI_COMMANDS, missing_ok=True):
        notes.append("send-commands off — helpers left alone")
        return {
            "state": state.to_dict(), "timers": derive_timers(state, now), "applied": [], "notes": notes,
            "ok": True, "errors": [], "writer_ok": True, "wrote_mailbox": False,
            "sell_state": state.sell_state, "charge_state": state.charge_state,
            "expected_payload": expected_mailbox_payload(charge_live=False, target=state.charge_target, hass=hass),
            "snapshot": snap, "commands_off": True,
        }
    _close_satisfied_charge(intent, state, snap, today, now, notes)
    pin_s = _should_pin_live(state, snap, today, now, kind="sell")
    pin_c = _should_pin_live(state, snap, today, now, kind="charge")
    if pin_s:
        state.sell_state, state.sell_start, state.sell_end = "live", snap.get("export_start") or state.sell_start, snap.get("export_end") or state.sell_end
        state.sell_date = _keep_wrap_start_date(snap.get("export_date") or state.sell_date, state.sell_start, state.sell_end, today)
        notes.append("pinned live sell")
    if pin_c:
        state.charge_state, state.charge_start, state.charge_end = "live", snap.get("charge_start") or state.charge_start, snap.get("charge_end") or state.charge_end
        state.charge_date = _keep_wrap_start_date(snap.get("charge_date") or state.charge_date, state.charge_start, state.charge_end, today)
        notes.append("pinned live charge")
    affirmed = _affirmed_windows(intent)
    _ = ok and _drop_unaffirmed_pending(intent, state, trigger, today, notes)
    extra = getattr(intent, "pending_charge", None) or getattr(intent, "pending_later", None)
    if extra and getattr(extra, "start", None) and getattr(extra, "end", None):
        _stash_pending_charge(state, extra, today, now)
        notes.append("I8 pending from Intent")
    _restore_hold_windows(intent, state, trigger, today, now, snap, notes)
    _c16_overwrite_unowned_leftover(intent, state, snap, today, now, trigger, notes)
    if not ok:
        notes.append("rails refused — apply mutated windows")
    pin_s = _should_pin_live(state, snap, today, now, kind="sell")
    pin_c = _should_pin_live(state, snap, today, now, kind="charge")
    if pin_s and getattr(intent, "sell", None):
        live_s = snap.get("export_start") or state.sell_start
        live_e = snap.get("export_end") or state.sell_end
        live_d = state.sell_date or snap.get("export_date")
        same = _same_or_tighten(
            intent.sell.start, intent.sell.end, getattr(intent.sell, "date", None),
            live_s, live_e, live_d, today, now,
        )
        if same:
            if live_s:
                intent.sell.start = live_s
            if same != "tighten" and live_e:
                intent.sell.end = live_e
            if state.sell_keep is not None and intent.sell.keep_soc is not None:
                intent.sell.keep_soc = max(float(state.sell_keep), float(intent.sell.keep_soc))
        else:
            _stash_pending_sell(state, intent.sell, getattr(intent.sell, "keep_soc", None))
            notes.append("I8 later sell parked beside live sell")
            intent.sell = _as_window(live_s, live_e, live_d, keep_soc=state.sell_keep, kind="sell")
    elif pin_s:
        intent.sell = _as_window(state.sell_start, state.sell_end, state.sell_date, keep_soc=state.sell_keep, kind="sell")
    if pin_c:
        live_chg = _as_window(
            snap.get("charge_start") or state.charge_start, snap.get("charge_end") or state.charge_end,
            state.charge_date or snap.get("charge_date"), soc_end=state.charge_target or snap.get("charge_target"),
            kind=state.charge_kind or "",
        )
        composed = getattr(intent, "charge", None)
        if composed and str(getattr(composed, "start", "") or "")[:5] != str(live_chg.start or "")[:5]:
            _stash_pending_charge(state, composed, today, now)
            notes.append("I8 later fill parked beside live charge")
        intent.charge = live_chg
        _io.pinned_charge_target(intent.charge, composed, state.charge_target, state.charge_kind, notes, afternoon_recheck=bool((getattr(intent, "meta", None) or {}).get("cosy_recheck_live")))
    _defer_overlap(intent, state, today, now, notes)
    _promote_pending_charge(intent, state, snap, today, now, notes, trigger, affirmed)
    _defer_overlap(intent, state, today, now, notes)
    sell_st, charge_st = desired_sell_state(intent, now, today), desired_charge_state(intent, now, today)
    if pin_s:
        sell_st = "live"
    if pin_c:
        charge_st = "live"
    if sell_st == "live" and charge_st == "live":
        stashed = False
        if getattr(intent, "charge", None):
            _stash_pending_charge(state, intent.charge, today, now)
            stashed = True
            intent.charge = None
            notes.append("C10 charge deferred — both must not go live")
        charge_st = "reserved" if stashed or state.pending_charge_start else "idle"
        state.charge_start = state.charge_end = state.charge_date = None
        state.charge_target = state.charge_kind = None
        if not dry_run and writes_enabled and hass is not None:
            try:
                _idle_helper(
                    hass, CHARGE_ENABLED, CHARGE_DATE, snap.get("charge_date"),
                    today, now, applied, notes, "charge", snap.get("charge_start"),
                    snap.get("charge_end"), snap, "both-live-demote",
                )
            except Exception as e:
                errors.append(f"charge off failed: {e}")
                notes.append(errors[-1])
    keep = DRAIN_FLOOR_PCT
    if getattr(intent, "keep_soc", None) is not None:
        keep = max(DRAIN_FLOOR_PCT, int(round(float(intent.keep_soc))))
    if intent.sell and intent.sell.keep_soc is not None:
        keep = max(keep, int(round(float(intent.sell.keep_soc))))
    _ck = getattr(intent.charge, "kind", None) if intent.charge else None
    _cs = getattr(intent.charge, "start", None) if intent.charge else None
    _prior = state.charge_target if (pin_c and str(state.charge_kind or "") == str(_ck or "") and str(state.charge_start or "")[:5] == str(_cs or "")[:5]) else None
    target = _io.flux_floor_hold_target(_ck, _resolve_charge_target(intent, state, snap, charge_st), snap.get("battery_soc"), start=_cs, prior=_prior)
    export_gate, charge_gate = _gate_on(hass, AI_EXPORT_GATE), _gate_on(hass, AI_CHARGE_GATE)
    want_export_on = sell_st in ("live", "armed") and export_gate and writes_enabled
    want_charge_on = charge_st == "live" and charge_gate and writes_enabled
    if dry_run or hass is None:
        applied.append("dry_run")
    elif not writes_enabled:
        notes.append("writes_disabled — helpers unchanged")
    else:
        hass = _DedupHass(hass, state, now)
        if intent.sell and sell_st in ("armed", "live"):
            try:
                min_soc = max(keep, int(snap.get("export_keep") or keep)) if sell_st == "live" else keep
                hw = helper_window_today(intent.sell.start, intent.sell.end, str(intent.sell.date or today)[:10], today, now=now, live=(sell_st == "live"))
                if hw:
                    sell_s, sell_e = hw
                    _stamp_today(hass, EXPORT_START, EXPORT_END, EXPORT_DATE, sell_s, sell_e, today)
                    if _restamp_still_live(intent.sell.date, intent.sell.start, intent.sell.end, today, now.hour * 60 + now.minute):
                        intent.sell.date = today
                else:
                    sell_s, sell_e = intent.sell.start, intent.sell.end
                    notes.append("no today sell piece — clocks unchanged")
                _set_number(hass, EXPORT_MIN_SOC, min_soc)
                _turn(hass, EXPORT_ENABLED, bool(want_export_on))
                applied.append(f"sell {sell_s}-{sell_e} keep={min_soc} on={want_export_on}")
            except Exception as e:
                errors.append(f"sell helpers failed: {e}")
                notes.append(errors[-1])
        elif sell_st == "idle":
            try:
                _idle_helper(hass, EXPORT_ENABLED, EXPORT_DATE, snap.get("export_date"), today, now, applied, notes, "sell", snap.get("export_start"), snap.get("export_end"))
            except Exception as e:
                errors.append(f"sell off failed: {e}")
                notes.append(errors[-1])
        if intent.charge and charge_st in ("reserved", "live"):
            on_date = str(intent.charge.date or today)[:10]
            if on_date > today:
                want_charge_on, charge_st = False, "reserved"
                notes.append("tomorrow charge held in WriterState — no helper stamp")
                try:
                    _idle_helper(hass, CHARGE_ENABLED, CHARGE_DATE, snap.get("charge_date"), today, now, applied, notes, "charge", snap.get("charge_start"), snap.get("charge_end"), snap, "tomorrow-reserved")
                except Exception as e:
                    errors.append(f"charge off failed: {e}")
                    notes.append(errors[-1])
            else:
                try:
                    hw = helper_window_today(intent.charge.start, intent.charge.end, on_date, today, now=now, live=(charge_st == "live"))
                    if hw:
                        ch_s, ch_e = hw
                        _stamp_today(hass, CHARGE_START, CHARGE_END, CHARGE_DATE, ch_s, ch_e, today)
                        if _restamp_still_live(on_date, intent.charge.start, intent.charge.end, today, now.hour * 60 + now.minute):
                            intent.charge.date = today
                    else:
                        ch_s, ch_e = intent.charge.start, intent.charge.end
                        notes.append("no today charge piece — clocks unchanged")
                    if target > IDLE_CAP_PCT:
                        _set_number(hass, CHARGE_TARGET, target)
                    elif charge_st == "live":
                        notes.append("skip idle target on live charge")
                    _set_select(hass, CHARGE_STOP, _io.stop_mode_for(getattr(intent.charge, "kind", "")))
                    _turn(hass, CHARGE_ENABLED, bool(want_charge_on))
                    applied.append(f"charge {charge_st} {ch_s}-{ch_e} target={target} on={want_charge_on}")
                except Exception as e:
                    errors.append(f"charge helpers failed: {e}")
                    notes.append(errors[-1])
                if not want_charge_on:
                    _idle_caps_if_high(hass, snap, "reserved/idle", applied)
        elif charge_st == "idle":
            try:
                _idle_helper(hass, CHARGE_ENABLED, CHARGE_DATE, snap.get("charge_date"), today, now, applied, notes, "charge", snap.get("charge_start"), snap.get("charge_end"), snap, "idle")
            except Exception as e:
                errors.append(f"charge off failed: {e}")
                notes.append(errors[-1])
    if not errors:
        state.sell_state, state.charge_state = sell_st, charge_st
        if sell_st == "idle":
            state.sell_start = state.sell_end = state.sell_date = state.sell_keep = None
        elif intent.sell:
            state.sell_start, state.sell_end = intent.sell.start, intent.sell.end
            state.sell_date, state.sell_keep = str(intent.sell.date or today)[:10], keep
        if charge_st == "idle":
            state.charge_start = state.charge_end = state.charge_date = None
            state.charge_target = state.charge_kind = None
            state.charge_seen_full = False
        elif intent.charge:
            state.charge_start, state.charge_end = intent.charge.start, intent.charge.end
            state.charge_date = str(intent.charge.date or today)[:10]
            state.charge_target, state.charge_kind = target, getattr(intent.charge, "kind", None)
            _rearm_negative_if_fallen(hass, state, snap, intent.charge, target, notes, applied, dry_run=dry_run)
        state.intent_fp, state.last_apply_iso, state.notes = getattr(intent, "fingerprint", None), now.isoformat(), notes + applied
        if not dry_run:
            try:
                save_state(state, state_path)
            except OSError as e:
                errors.append(f"state save failed: {e}")
                notes.append(errors[-1])
    expected = expected_mailbox_payload(charge_live=state.charge_state == "live", target=state.charge_target, hass=hass)
    if hass is not None and not dry_run:
        _io.publish_floor(hass)
    write_ok = not errors
    return {
        "state": state.to_dict(), "timers": derive_timers(state, now), "applied": applied, "notes": notes,
        "ok": write_ok, "errors": errors, "writer_ok": write_ok,
        "wrote_mailbox": any("idle caps" in a for a in applied),
        "sell_state": state.sell_state, "charge_state": state.charge_state,
        "expected_payload": expected, "snapshot": snap,
    }
def watchdog_tick(hass: Any, state: WriterState, now: datetime | None = None, *, writes_enabled: bool = True, plan_soc_end: Any = None, state_path: str | Path = STATE_PATH_DEFAULT) -> dict[str, Any]:
    if hass is None or not writes_enabled:
        return {"applied": [], "skipped": True, "charge_live": False, "caps": []}
    _io.publish_floor(hass)  # floor helper for the HA charge automation (no inverter write)
    if not _gate_on(hass, AI_COMMANDS, missing_ok=True):
        return {"applied": ["commands_off"], "skipped": True, "charge_live": False, "caps": [], "commands_off": True}
    now = now or datetime.now(TZ)
    today, snap, applied = now.date().isoformat(), helpers_snapshot(hass, now), []
    owned_live = state.charge_state == "live" and _window_live_now(
        _as_window(state.charge_start, state.charge_end, state.charge_date), today, now, lead_min=CHARGE_ARM_LEAD_MIN,
    )
    charge_live = bool(snap.get("charge_on")) and owned_live
    caps, early = _io.caps_for_watchdog(hass, snap.get("caps"), applied, charge_live)
    if early is not None:
        return early
    caps = _io.idle_sync(hass, caps, applied, snap.get("battery_soc"), charge_live, write_idle_caps, _call, SETTINGS_ENTITY)  # idle 10 / Flux 18, c5 peak floor
    limit = plan_soc_end if plan_soc_end is not None else state.charge_target
    if _io.is_evening_hold(state.charge_kind, state.charge_start) and state.charge_target is not None:
        limit = state.charge_target  # the writer's live-SOC hold, not the plan's predicted 19:00 SOC
    if charge_live and limit is not None and any(float(caps[i]) > float(limit) + 0.5 for i in (0, 1, 2, 3, 5) if i < len(caps)):
        try:
            _call(hass, "input_text/set_value", entity_id=SETTINGS_ENTITY, value=expected_mailbox_payload(charge_live=True, target=int(limit), hass=hass))
            applied.append("watchdog cap clamp")
        except Exception as e:
            applied.append(f"watchdog clamp failed: {e}")
    return {"applied": applied, "charge_live": charge_live, "caps": caps}
