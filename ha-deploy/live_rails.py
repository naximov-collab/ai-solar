"""v2 Rails — clamp/reject invariants only.

Never re-score money. Never rebuild a second plan. If applying a rail
would change the Intent, refuse to actuate (F-01).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

try:
    from ai_solar.efficiency import ETA_CHARGE, ETA_DISCHARGE
except ImportError:  # pragma: no cover - test load
    try:
        from efficiency import ETA_CHARGE, ETA_DISCHARGE
    except ImportError:
        from live_efficiency import ETA_CHARGE, ETA_DISCHARGE

try:
    from ai_solar.limits import (
        CHARGE_CEILING_PCT, FILL_CEILING_PCT, charge_ceiling_pct,
    )
except ImportError:  # pragma: no cover - test load
    try:
        from limits import (
            CHARGE_CEILING_PCT, FILL_CEILING_PCT, charge_ceiling_pct,
        )
    except ImportError:
        from live_limits import (
            CHARGE_CEILING_PCT, FILL_CEILING_PCT, charge_ceiling_pct,
        )

TZ = ZoneInfo("Europe/London")
DRAIN_FLOOR_PCT = 20.0
# Same ceilings policy sizes to (limits.py).
CHARGE_CEILING = CHARGE_CEILING_PCT
FILL_CEILING = FILL_CEILING_PCT
PEAK_START_M = 16 * 60
PEAK_END_M = 20 * 60
# Flux kinds (22 Oct): the owner moved inverter slot 5 to 16:00-19:00 and slot 6 to
# start at 19:00, so a Flux charge/hold may start at 19:00. Agile keeps 20:00.
FLUX_PEAK_END_M = 19 * 60
FORBIDDEN_SHORT = {
    "s1", "s2", "s3", "s4", "s5", "s6",
    "s1p", "s2p", "s3p", "s4p", "s5p", "s6p",
    "pav", "em", "pml", "msp", "zep",
    "ge1", "ge2", "ge3", "ge4", "ge5", "ge6",
    "ss",
}

try:
    from ai_solar.policy import Intent, Window, hold_intent, intent_fingerprint
except ImportError:  # pragma: no cover
    try:
        from policy import Intent, Window, hold_intent, intent_fingerprint
    except ImportError:
        from live_policy import Intent, Window, hold_intent, intent_fingerprint


def _mins(hhmm: str | None) -> int | None:
    if not hhmm:
        return None
    s = str(hhmm).strip()
    if s in ("24:00", "24:00:00"):
        return 24 * 60
    parts = s.replace(".", ":").split(":")
    try:
        return int(parts[0]) * 60 + int(parts[1] if len(parts) > 1 else 0)
    except (ValueError, IndexError):
        return None


def _hh_aligned(hhmm: str | None) -> bool:
    m = _mins(hhmm)
    if m is None:
        return False
    return m % 30 == 0


def _past_wrap_still_live(
    on: date, today: date, start: str | None, end: str | None, now: datetime
) -> bool:
    """I16: only yesterday's wrap morning piece is still live after midnight."""
    s_m, e_m = _mins(start), _mins(end)
    if s_m is None or e_m is None or s_m <= e_m:
        return False
    if on + timedelta(days=1) != today:
        return False
    return (now.hour * 60 + now.minute) < e_m


def _i16_restamp_still_live(
    on: date, today: date, start: str | None, end: str | None, now: datetime
) -> bool:
    """I16 00:00–end dated yesterday is still this morning (end ≤ noon)."""
    s_m, e_m = _mins(start), _mins(end)
    if s_m is None or e_m is None or s_m > e_m:
        return False
    if s_m != 0 or e_m > 12 * 60:
        return False
    if on + timedelta(days=1) != today:
        return False
    return (now.hour * 60 + now.minute) < e_m


def _yesterday_session_still_live(
    on: date, today: date, start: str | None, end: str | None, now: datetime
) -> bool:
    return _past_wrap_still_live(on, today, start, end, now) or _i16_restamp_still_live(
        on, today, start, end, now
    )


def last_sunday(year: int, month: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    if month == 12:
        d = date(year, 12, 31)
    else:
        from calendar import monthrange
        d = date(year, month, monthrange(year, month)[1])
    while d.weekday() != 6:
        d -= timedelta(days=1)
    return d


def uk_dst_transition_night(d: date) -> bool:
    """True on the UK spring-forward / fall-back night (last Sunday Mar/Oct)."""
    return d in (last_sunday(d.year, 3), last_sunday(d.year, 10))


def dst_fold_day(
    start: str, end: str, on: date, today: date | None = None
) -> date | None:
    """Calendar day of the piece that overlaps local 01:00–02:00 on a fold night.

    A midnight wrap is two pieces. 23:30–05:00 dated Saturday 24 Oct 2026
    puts 01:00–02:00 on Sunday 25 Oct, the repeated hour. Testing only the
    start date misses that piece. The same clocks dated Sunday 25 Oct run
    Sunday night into Monday and do not contain it.
    """
    fold_s, fold_e = 60, 120
    for day, s, e in _dated_span_pairs(start, end, on, today):
        if not uk_dst_transition_night(day):
            continue
        if s < fold_e and e > fold_s:
            return day
    return None


def window_touches_dst_fold(
    start: str, end: str, on: date, today: date | None = None
) -> bool:
    return dst_fold_day(start, end, on, today) is not None


def _linear_overlap(s1: int, e1: int, s2: int, e2: int) -> bool:
    return s1 < e2 and s2 < e1


def _span_pairs(start: str, end: str) -> list[tuple[int, int]]:
    s = _mins(start)
    e = _mins(end)
    if s is None or e is None:
        return []
    if s < e:
        return [(s, e)]
    if s == e:
        return []
    return [(s, 24 * 60), (0, e)]


def _as_date(val: Any) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _dated_span_pairs(
    start: str | None, end: str | None, on: date, today: date | None = None
) -> list[tuple[date, int, int]]:
    """Clock pieces with the calendar day each piece actually occupies.

    I16 restamp (non-wrap 00:00–end ≤ noon) dated yesterday occupies
    *today* — the morning it still runs after the date flip. Leftover
    00:00–16:00 yesterday stays on yesterday (end after noon).
    """
    wrap = (
        _mins(start) is not None
        and _mins(end) is not None
        and _mins(start) > _mins(end)
    )
    out: list[tuple[date, int, int]] = []
    for s, e in _span_pairs(start or "", end or ""):
        day = on + timedelta(days=1) if wrap and s == 0 else on
        if (
            not wrap
            and s == 0
            and e <= 12 * 60
            and today is not None
            and on + timedelta(days=1) == today
        ):
            day = today
        out.append((day, s, e))
    return out


def _window_hours(start: str | None, end: str | None) -> float | None:
    s = _mins(start)
    e = _mins(end)
    if s is None or e is None:
        return None
    if e > s:
        return (e - s) / 60.0
    if e == s:
        return None
    return (24 * 60 - s + e) / 60.0


def _charge_overlaps_peak(start: str | None, end: str | None, end_m: int = PEAK_END_M) -> bool:
    """Peak 16:00–20:00 (Flux kinds 16:00–19:00), including the evening piece
    of a midnight wrap."""
    s = _mins(start)
    e = _mins(end)
    if s is None or e is None:
        return False
    if s < e:
        return s < end_m and e > PEAK_START_M
    evening_hits = s < end_m
    morning_hits = e > PEAK_START_M
    return evening_hits or morning_hits


def _windows_overlap(sell: Any, charge: Any, today: str | date | None = None) -> bool:
    """Same local clock overlap, including midnight-wrap pieces (C10).

    Wrap morning is the *next* calendar day. Tonight 17:30–00:30 does
    not overlap tomorrow night 23:30–06:00 — those morning pieces are
    different dates. I16 00:00–end dated yesterday occupies today, so
    it C10s a today-dated I16 / wrap morning. Date-less pending
    inherits the other window's date so C10 still catches same-clock wraps.
    """
    if sell is None or charge is None:
        return False
    a = _span_pairs(sell.start, sell.end)
    b = _span_pairs(charge.start, charge.end)
    if not a or not b:
        return False
    sell_day = str(getattr(sell, "date", "") or "")[:10]
    ch_day = str(getattr(charge, "date", "") or "")[:10]
    # Date-less pending (WriterState null date) must not miss C10 against
    # a dated wrap. Unknown date inherits the other window — same-day
    # clock overlap, including wrap pieces.
    if not sell_day:
        sell_day = ch_day
    if not ch_day:
        ch_day = sell_day
    if not sell_day and not ch_day:
        return any(_linear_overlap(s1, e1, s2, e2) for s1, e1 in a for s2, e2 in b)
    try:
        sd = date.fromisoformat(sell_day)
        cd = date.fromisoformat(ch_day)
    except ValueError:
        return any(_linear_overlap(s1, e1, s2, e2) for s1, e1 in a for s2, e2 in b)
    today_d = _as_date(today)
    sell_pieces = _dated_span_pairs(sell.start, sell.end, sd, today_d)
    ch_pieces = _dated_span_pairs(charge.start, charge.end, cd, today_d)
    return any(
        d1 == d2 and _linear_overlap(s1, e1, s2, e2)
        for d1, s1, e1 in sell_pieces
        for d2, s2, e2 in ch_pieces
    )


def _intent_key(intent: Intent) -> tuple:
    sell = intent.sell
    chg = intent.charge
    pend = getattr(intent, "pending_charge", None)
    return (
        intent.mode,
        None if not sell else (sell.start, sell.end, sell.date, round(float(sell.kwh or 0), 2)),
        None
        if not chg
        else (
            chg.start,
            chg.end,
            chg.date,
            round(float(chg.kwh or 0), 2),
            None if chg.soc_end is None else round(float(chg.soc_end), 1),
            chg.kind,
        ),
        None
        if not pend
        else (
            pend.start,
            pend.end,
            pend.date,
            round(float(pend.kwh or 0), 2),
            None if pend.soc_end is None else round(float(pend.soc_end), 1),
            pend.kind,
        ),
        None
        if not getattr(intent, "pending_later", None)
        else (
            intent.pending_later.start,
            intent.pending_later.end,
            intent.pending_later.date,
            round(float(intent.pending_later.kwh or 0), 2),
        ),
        round(float(intent.keep_soc or 0), 1),
    )


@dataclass
class RailsResult:
    intent: Intent
    ok: bool
    changed: bool
    notes: list[str]
    refuse_actuate: bool


def _slot_in_charge_window(m: int, start_m: int, end_m: int) -> bool:
    if start_m <= end_m:
        return start_m <= m < end_m
    return m >= start_m or m < end_m


def apply(intent: Intent, facts: Any) -> RailsResult:
    """Validate invariants. Any material change → refuse actuate (F-01)."""
    notes: list[str] = []
    original = intent
    work = Intent(
        mode=intent.mode,
        sell=None
        if not intent.sell
        else Window(**{**intent.sell.to_dict()}),
        charge=None
        if not intent.charge
        else Window(**{**intent.charge.to_dict()}),
        pending_charge=None
        if not getattr(intent, "pending_charge", None)
        else Window(**{**intent.pending_charge.to_dict()}),
        pending_later=None
        if not getattr(intent, "pending_later", None)
        else Window(**{**intent.pending_later.to_dict()}),
        keep_soc=intent.keep_soc,
        reasons=list(intent.reasons),
        fingerprint=intent.fingerprint,
        ok=intent.ok,
        plan=dict(intent.plan or {}),
        meta=dict(intent.meta or {}),
    )

    if work.mode not in ("hold", "export", "charge", "export_and_charge"):
        notes.append("schema: unknown mode")
        work.mode = "hold"

    if work.keep_soc is None or float(work.keep_soc) < DRAIN_FLOOR_PCT:
        notes.append(f"keep_soc floored at {DRAIN_FLOOR_PCT}")
        work.keep_soc = DRAIN_FLOOR_PCT

    # ≤1 sell + ≤1 charge already structural on Intent
    if work.sell:
        if not _hh_aligned(work.sell.start) or not _hh_aligned(work.sell.end):
            notes.append("sell not on HH grid")
            work.sell = None
            if work.mode == "export_and_charge":
                work.mode = "charge" if work.charge else "hold"
            elif work.mode == "export":
                work.mode = "hold"
        else:
            try:
                on = date.fromisoformat(str(work.sell.date)[:10])
            except ValueError:
                on = date.fromisoformat(facts.today)
            if on < date.fromisoformat(facts.today):
                # I16: yesterday-dated wrap can still be live after midnight.
                wrap_live = False
                try:
                    now = datetime.fromisoformat(str(getattr(facts, "now_iso", "") or ""))
                    wrap_live = _yesterday_session_still_live(
                        on, date.fromisoformat(facts.today),
                        work.sell.start, work.sell.end, now,
                    )
                except (TypeError, ValueError):
                    wrap_live = False
                if not wrap_live:
                    notes.append("sell date in the past")
                    work.sell = None
            if work.sell and window_touches_dst_fold(
                work.sell.start, work.sell.end, on, _as_date(facts.today)
            ):
                notes.append("sell touches DST fold — rejected")
                work.sell = None

    if work.charge:
        if not _hh_aligned(work.charge.start) or not _hh_aligned(work.charge.end):
            notes.append("charge not on HH grid")
            work.charge = None
        else:
            _flux_kind = str(work.charge.kind or "").startswith("flux_")
            if (
                _charge_overlaps_peak(work.charge.start, work.charge.end,
                                      FLUX_PEAK_END_M if _flux_kind else PEAK_END_M)
                and str(work.charge.kind or "") != "bms_slice"
            ):
                notes.append("charge overlaps 16:00–19:00 (no grid charge in the peak)" if _flux_kind
                             else "charge overlaps 16:00–20:00 (Agile peak, no grid charge)")
                work.charge = None
            if work.charge:
                try:
                    on = date.fromisoformat(str(work.charge.date)[:10])
                except ValueError:
                    on = date.fromisoformat(facts.today)
                if on < date.fromisoformat(facts.today):
                    wrap_live = False
                    try:
                        now = datetime.fromisoformat(str(getattr(facts, "now_iso", "") or ""))
                        wrap_live = _yesterday_session_still_live(
                            on, date.fromisoformat(facts.today),
                            work.charge.start, work.charge.end, now,
                        )
                    except (TypeError, ValueError):
                        wrap_live = False
                    if not wrap_live:
                        notes.append("charge date in the past")
                        work.charge = None
                if work.charge and window_touches_dst_fold(
                    work.charge.start, work.charge.end, on, _as_date(facts.today)
                ):
                    notes.append("charge touches DST fold — rejected")
                    work.charge = None

    if work.charge:
        ceiling = charge_ceiling_pct(work.charge.kind)
        if work.charge.soc_end is not None and float(work.charge.soc_end) > ceiling + 1e-9:
            notes.append(f"charge soc_end {work.charge.soc_end} > ceiling {ceiling}")
            work.charge.soc_end = float(ceiling)
        p = float(getattr(facts, "p_charge_kw", 8.0) or 8.0)
        hours = _window_hours(work.charge.start, work.charge.end)
        if hours is not None:
            max_kwh = p * hours * ETA_CHARGE
            if float(work.charge.kwh or 0) > max_kwh + 0.15:
                notes.append(f"charge kWh {work.charge.kwh} > P×h×η {max_kwh:.2f}")
                work.charge.kwh = round(max_kwh, 3)

    if work.sell:
        p = float(getattr(facts, "p_export_kw", 8.0) or 8.0)
        hours = _window_hours(work.sell.start, work.sell.end)
        if hours is not None:
            max_kwh = p * hours * ETA_DISCHARGE
            if float(work.sell.kwh or 0) > max_kwh + 0.15:
                notes.append(f"sell kWh {work.sell.kwh} > P×h×η {max_kwh:.2f}")
                work.sell.kwh = round(max_kwh, 3)

    gates = getattr(facts, "gates", None) or {}
    if work.sell and work.charge and _windows_overlap(
        work.sell, work.charge, today=getattr(facts, "today", None)
    ):
        notes.append("sell and charge windows overlap — drop charge")
        work.charge = None

    if work.sell and gates.get("export_enabled") is False:
        notes.append("export gate off")
        work.sell = None
    if work.charge and gates.get("charge_enabled") is False:
        notes.append("charge gate off")
        work.charge = None

    if not work.sell and not work.charge:
        work.mode = "hold"
    elif work.sell and work.charge:
        work.mode = "export_and_charge"
    elif work.sell:
        work.mode = "export"
    else:
        work.mode = "charge"

    work.fingerprint = intent_fingerprint(work)
    changed = _intent_key(original) != _intent_key(work)
    if changed:
        notes.append("F-01 refuse actuate — rails changed Intent")
        work.ok = False
        work.reasons = list(original.reasons) + notes
        work.plan = dict(original.plan or {})
        work.plan.setdefault("meta", {})["rails_changed"] = True
        work.plan["meta"]["rails_notes"] = notes
        return RailsResult(
            intent=work,
            ok=False,
            changed=True,
            notes=notes,
            refuse_actuate=True,
        )
    work.ok = True
    work.reasons = list(original.reasons) + notes
    return RailsResult(
        intent=work,
        ok=True,
        changed=False,
        notes=notes,
        refuse_actuate=False,
    )
