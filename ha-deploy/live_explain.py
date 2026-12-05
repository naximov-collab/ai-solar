"""Strategy-aware explanation for the two AI Solar cards.

One source for what the cards say, built from the same decision the planner
made (plan["meta"]["strategy"] plus the flux_* blocks flux_policy stamps).

  * Agile: build() returns None. plain_english.py and card_feed.py keep their
    Agile wording and paths exactly as before (summer).
  * Flux: build() returns a plain dict that present.decorate_plain stamps on
    plan["meta"]["explain"]. It is archived with the plan, so card_feed.py
    (a separate app that does not import the planner) reads the same thing.

Display only. Nothing here is read by a decision, the rails or the writer.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
VERSION = 2


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


try:
    _eff = _imp("efficiency")
    ETA_CHARGE = float(_eff.ETA_CHARGE)
    ETA_DISCHARGE = float(_eff.ETA_DISCHARGE)
except Exception:  # pragma: no cover - efficiency.py always ships with the planner
    ETA_CHARGE, ETA_DISCHARGE = 0.92, 0.90

# Published region J Flux import (inc VAT, Oct 2026). Used only when the plan
# carries no published rate for a band (same figures as flux_policy).
DEFAULT_IMPORT_GBP = {"cheap": 0.163388, "day": 0.270612, "peak": 0.377835}
CHEAP = ("02:00", "05:00")
PEAK = ("16:00", "19:00")
NO_CHARGE_END = "19:00"  # slot 5 is 16:00-19:00 since 22 Oct (owner)

KIND_CHEAP = "flux_cheap"
KIND_BACKUP = "flux_backup"
KIND_FLOOR = "flux_floor"


def strategy(plan: dict[str, Any] | None) -> str:
    meta = (plan or {}).get("meta") or {}
    s = str(meta.get("strategy") or "").lower()
    if s == "flux" or (not s and str(meta.get("source") or "") == "flux_policy"):
        return "flux"
    return "agile"


def _f(v: Any) -> float | None:
    try:
        if v in (None, "", "unknown", "unavailable"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _p(gbp: float | None) -> str:
    return "—" if gbp is None else f"{gbp * 100:.1f}p"


def _gbp(v: float | None) -> str:
    return "—" if v is None else f"£{v:.2f}"


def _k(v: float | None) -> str:
    return "—" if v is None else f"{v:.1f}"


def _pct(e_kwh: float | None, cap: float) -> str:
    if e_kwh is None or not cap:
        return "—"
    return f"{100.0 * e_kwh / cap:.0f}%"


def _pct_target(e_kwh: float | None, cap: float) -> str:
    """A charge target as the inverter gets it: rounded up, as flux_policy._pct_up."""
    if e_kwh is None or not cap:
        return "—"
    return f"{math.ceil(100.0 * e_kwh / cap - 1e-9):.0f}%"


def _dt(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=TZ)
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=TZ)).astimezone(TZ)


def _hhmm(v: Any) -> str | None:
    d = _dt(v)
    if d is not None:
        return d.strftime("%H:%M")
    s = str(v or "")
    return s[:5] if len(s) >= 5 and s[2] == ":" else None


def _date_of(v: Any, fallback: date | None = None) -> str | None:
    d = _dt(v)
    if d is not None:
        return d.date().isoformat()
    return fallback.isoformat() if fallback else None


def day_word(on: str | None, now: datetime) -> str:
    """'Today ', 'Tomorrow ', 'Fri ' or '' for a YYYY-MM-DD relative to now."""
    if not on:
        return ""
    local = now.astimezone(TZ).date()
    try:
        d = date.fromisoformat(str(on)[:10])
    except ValueError:
        return ""
    if d == local:
        return "Today "
    if d == local + timedelta(days=1):
        return "Tomorrow "
    return d.strftime("%a ")


def bands(meta: dict[str, Any]) -> dict[str, Any]:
    """Band prices (£/kWh) the decision used, published first, defaults last."""
    today = meta.get("flux_rates_today") or {}
    tom = meta.get("flux_rates_tomorrow") or {}
    cheap_m = meta.get("flux_cheap") or {}
    bk = meta.get("flux_backup") or {}
    out = {}
    out["cheap"] = _f(today.get("cheap")) or _f(tom.get("cheap")) or _f(cheap_m.get("avg_import")) \
        or DEFAULT_IMPORT_GBP["cheap"]
    out["peak"] = _f(today.get("peak")) or _f(bk.get("peak_import")) or _f(tom.get("peak")) \
        or DEFAULT_IMPORT_GBP["peak"]
    out["day"] = _f(today.get("day")) or _f(bk.get("avg_import")) or _f(tom.get("day")) \
        or DEFAULT_IMPORT_GBP["day"]
    return out


def _cap(meta: dict[str, Any], ctx: dict[str, Any] | None) -> float:
    lim = meta.get("flux_limits") or {}
    for v in (lim.get("capacity_kwh"), (meta.get("flux_floor") or {}).get("soc_path", {}).get("cap_kwh"),
              ((ctx or {}).get("battery") or {}).get("capacity_kwh")):
        f = _f(v)
        if f:
            return f
    return 32.0


def _windows(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Every window of the Flux decision, in time order, whether or not the
    writer holds it yet (the writer queues one window at a time)."""
    meta = plan.get("meta") or {}
    out: list[dict[str, Any]] = []
    fl = meta.get("flux_floor") or {}
    bk = meta.get("flux_backup") or {}
    ch = meta.get("flux_cheap") or {}
    day = fl.get("day") if isinstance(fl.get("day"), dict) else None
    if day and day.get("start"):
        end = bk.get("start") if bk.get("needed") and bk.get("start") else day.get("end")
        if not (bk.get("needed") and _dt(day.get("start")) and _dt(bk.get("start"))
                and _dt(day.get("start")) >= _dt(bk.get("start"))):
            out.append({"kind": KIND_FLOOR, "part": "day", "start": day.get("start"), "end": end,
                        "soc_end": _f(day.get("soc_end"))})
    if bk.get("needed") and bk.get("start"):
        out.append({"kind": KIND_BACKUP, "start": bk.get("start"), "end": bk.get("end"),
                    "kwh": _f(bk.get("kwh")), "target_kwh": _f(bk.get("target_kwh")),
                    "e_start_kwh": _f(bk.get("e_start_kwh"))})
    ev = fl.get("evening") if isinstance(fl.get("evening"), dict) else None
    if ev and ev.get("start"):
        out.append({"kind": KIND_FLOOR, "part": "evening", "start": ev.get("start"), "end": ev.get("end"),
                    "soc_end": _f(ev.get("soc_end")), "import_kwh": _f(ev.get("import_kwh"))})
    # Same test flux_policy.decide uses to create the cheap window.
    lim = meta.get("flux_limits") or {}
    cap = _f(lim.get("capacity_kwh")) or 32.0
    floor_kwh = cap * (_f(lim.get("floor_pct")) or 20.0) / 100.0
    cheap_on = (_f(ch.get("kwh")) or 0.0) >= 0.1 and (_f(ch.get("target_kwh")) or 0.0) > floor_kwh + 1e-3
    if ch.get("start") and cheap_on:
        out.append({"kind": KIND_CHEAP, "start": ch.get("start"), "end": ch.get("end"),
                    "kwh": _f(ch.get("kwh")), "e_start_kwh": _f(ch.get("e_start_kwh")),
                    "e_end_kwh": _f(ch.get("e_at_05_kwh")), "sized_by": ch.get("sized_by"),
                    "max_batt_kwh": _f(ch.get("max_batt_kwh"))})
    out.sort(key=lambda w: _dt(w.get("start")) or datetime.max.replace(tzinfo=TZ))
    return out


def _export_name(family: str) -> str:
    f = str(family or "").lower()
    return {"agile": "Agile Outgoing", "flux": "Flux export"}.get(f, f.title() or "unknown")


def _gate_off(plan: dict[str, Any]) -> bool:
    why = str(plan.get("why") or "")
    return "grid charging is switched off" in why


def _label(plan: dict[str, Any], wins: list[dict[str, Any]], now: datetime, floor_pct: float) -> str:
    """Card 2 heading (sensor.ai_solar_plan_mode): what the battery does now/next."""
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    if exp.get("enabled"):
        return "Sell at the peak price"
    w = next((x for x in wins if (_dt(x.get("end")) or now) > now), None)
    if w is None:
        return "Battery runs the house"
    st = _dt(w.get("start"))
    on = st is not None and st <= now
    if w["kind"] == KIND_BACKUP:
        return "Topping up for the 4pm peak" if on else "Top up before the 4pm peak"
    if w["kind"] == KIND_FLOOR:
        hold = _f(w.get("soc_end")) or floor_pct + 1
        if on:
            return f"Holding at {hold:.0f}%, house on the grid"
        return f"Battery runs the house, then holds at {hold:.0f}%"
    if w["kind"] == KIND_CHEAP:
        return "Charging at the cheap rate" if on else "Battery runs the house until the 02:00 charge"
    return "Battery runs the house"


def build(plan: dict[str, Any] | None, ctx: dict[str, Any] | None = None,
          now: datetime | None = None) -> dict[str, Any] | None:
    """Flux explanation for the cards, or None on Agile (Agile keeps its own text)."""
    if not isinstance(plan, dict) or strategy(plan) != "flux":
        return None
    meta = plan.get("meta") or {}
    ctx = ctx or {}
    if now is None:
        now = _dt((ctx.get("meta") or {}).get("generated_at")) or datetime.now(TZ)
    now = now.astimezone(TZ)
    cap = _cap(meta, ctx)
    lim = meta.get("flux_limits") or {}
    floor_pct = _f(lim.get("floor_pct")) or 20.0
    peak_floor = _f(lim.get("peak_floor_pct")) or 18.0
    ceil_pct = _f(lim.get("ceiling_pct")) or 100.0
    b = bands(meta)
    bk = meta.get("flux_backup") or {}
    fl = meta.get("flux_floor") or {}
    sp = fl.get("soc_path") if isinstance(fl.get("soc_path"), dict) else {}
    carry = meta.get("flux_load_carry") or {}
    sell = meta.get("flux_sell") or {}
    tariff = meta.get("tariff") or meta.get("tariff_detect") or {}
    gate_off = _gate_off(plan)
    wins = [] if gate_off else _windows(plan)
    batt = ctx.get("battery") or {}
    e_now = _f(batt.get("energy_kwh"))
    if e_now is None and _f(batt.get("soc_pct")) is not None:
        e_now = cap * float(batt.get("soc_pct")) / 100.0

    events: list[dict[str, Any]] = []
    first_start = _dt(wins[0]["start"]) if wins else None
    # Battery level when the first window opens (or at 16:00 with no window first).
    if first_start is not None and first_start > now:
        w0 = wins[0]
        if w0["kind"] == KIND_BACKUP:
            e_at = w0.get("e_start_kwh")
        elif w0["kind"] == KIND_FLOOR:
            e_at = cap * (floor_pct / 100.0)
        else:
            e_at = _f(sp.get("02:00")) if w0["kind"] == KIND_CHEAP else None
        txt = "Battery runs the house"
        if e_at is not None:
            txt += f", down to about {_pct(e_at, cap)} by {_hhmm(w0['start'])}"
        events.append({"id": "drain", "start": now.isoformat(), "end": w0["start"],
                       "when_kind": "now_until", "text": txt + ".", "kind": "drain"})
    seen_peak = False
    peak_start = datetime.combine(now.date(), datetime.min.time(), tzinfo=TZ).replace(hour=16)
    peak_end_20 = peak_start.replace(hour=19)  # peak and slot 5 end at 19:00

    def peak_event() -> dict[str, Any] | None:
        if now >= peak_end_20:
            return None
        e16 = _f(sp.get("16:00"))
        e19 = _f(sp.get("19:00"))
        e19 = None if e19 is None else max(e19, cap * peak_floor / 100.0)
        bits = (f"Peak {_p(b['peak'])} 16:00–19:00: never charges. Battery runs the house "
                f"(stops at {peak_floor:.0f}%, then grid)")
        if e16 is not None and e19 is not None and now < peak_start:
            bits += f", about {_pct(e16, cap)} → {_pct(e19, cap)} by 19:00"
        elif e19 is not None:
            bits += f", down to about {_pct(e19, cap)} by 19:00"
        short = "Peak · battery runs the house" + (f" → {_pct(e19, cap)}" if e19 is not None else "")
        return {"id": "peak", "start": max(now, peak_start).isoformat(), "end": peak_end_20.isoformat(),
                "text": bits + ".", "kind": "peak", "short": short}

    for w in wins:
        st, en = _dt(w["start"]), _dt(w["end"])
        if en is not None and en <= now:
            continue
        if not seen_peak and st is not None and st >= peak_start and now < peak_end_20:
            pe = peak_event()
            if pe:
                events.append(pe)
            seen_peak = True
        if w["kind"] == KIND_BACKUP:
            kwh = w.get("kwh") or 0.0
            grid = kwh / ETA_CHARGE
            end_e = w.get("target_kwh")
            need = _f(bk.get("peak_short_ac_kwh")) or 0.0
            why = []
            if need >= 0.05:
                why.append(f"{_k(need)} kWh of peak import 16:00–19:00")
            text = (f"Top up at the standard rate {_p(b['day'])}: +{_k(kwh)} kWh into the battery "
                    f"({_k(grid)} kWh from the grid, about {_gbp(grid * b['day'])}) → about "
                    f"{_pct_target(end_e, cap)} at {_hhmm(w['end'])}")
            if why:
                text += ". Without it: " + " and ".join(why)
            events.append({"id": "backup", "start": w["start"], "end": w["end"], "text": text + ".",
                           "short": (f"Charge +{_k(kwh)} kWh → {_pct_target(end_e, cap)} · "
                                     f"{_gbp(grid * b['day'])}"),
                           "kind": KIND_BACKUP, "kwh": round(kwh, 3), "grid_kwh": round(grid, 3),
                           "cost_gbp": round(grid * b["day"], 2), "soc_end_pct": None if end_e is None
                           else float(math.ceil(100.0 * end_e / cap - 1e-9)), "rate_gbp": b["day"]})
        elif w["kind"] == KIND_FLOOR:
            hold = w.get("soc_end") or floor_pct + 1
            imp = w.get("import_kwh")
            text = (f"Floor hold at {hold:.0f}%: the battery runs the house down to {hold:.0f}%, then stops "
                    f"discharging and the house runs from the grid at {_p(b['day'])}")
            if imp:
                text += f" (about {_k(imp)} kWh, {_gbp(imp * b['day'])})"
            text += f". It only charges if the battery is already below {hold:.0f}%."
            events.append({"id": f"floor_{w.get('part')}", "start": w["start"], "end": w["end"],
                           "text": text, "short": f"Hold {hold:.0f}% · house on the grid",
                           "kind": KIND_FLOOR, "soc_end_pct": hold,
                           "import_kwh": imp, "rate_gbp": b["day"]})
        elif w["kind"] == KIND_CHEAP:
            kwh = w.get("kwh") or 0.0
            grid = kwh / ETA_CHARGE
            e_end = w.get("e_end_kwh")
            text = (f"Cheap rate {_p(b['cheap'])}: charge +{_k(kwh)} kWh into the battery "
                    f"({_k(grid)} kWh from the grid, about {_gbp(grid * b['cheap'])}) → about {_pct(e_end, cap)}")
            sized = str(w.get("sized_by") or "")
            if sized == "window_power":
                span = "the time left" if st is not None and st <= now else "three hours"
                text += (f". Aim is {ceil_pct:.0f}%; {span} at the charge limit {'adds' if span == 'the time left' else 'add'} at most "
                         f"{_k(w.get('max_batt_kwh'))} kWh")
            elif sized == "pv_offset":
                text += ". Stops short of full because the sun is expected to fill the rest by 16:00"
            events.append({"id": "cheap", "start": w["start"], "end": w["end"], "text": text + ".",
                           "short": f"Charge → {_pct(e_end, cap)} · {_gbp(grid * b['cheap'])}",
                           "kind": KIND_CHEAP, "kwh": round(kwh, 3), "grid_kwh": round(grid, 3),
                           "cost_gbp": round(grid * b["cheap"], 2), "rate_gbp": b["cheap"],
                           "soc_end_pct": None if e_end is None else round(100.0 * e_end / cap, 1),
                           "aim_pct": ceil_pct})
    if not seen_peak:
        pe = peak_event()
        if pe:
            # Peak sits after the last window that starts before 16:00.
            idx = len(events)
            for i, ev in enumerate(events):
                st = _dt(ev.get("start"))
                if st is not None and st >= peak_start and ev["id"] != "drain":
                    idx = i
                    break
            events.insert(idx, pe)
    if gate_off:
        events.append({"id": "gate_off", "start": now.isoformat(), "end": None, "kind": "gate",
                       "text": "Grid charging is switched off, so no charge or hold is planned."})

    # Rules: the Flux rule set, marked by what the plan is doing now.
    kinds = {w["kind"] for w in wins}
    first_kind = wins[0]["kind"] if wins else None
    exp_family = str(sell.get("export_family") or tariff.get("export_family") or "")
    carry_hh = _f(carry.get("carry_hh")) or 0.0

    def state(rid: str, planned: bool) -> str:
        if rid == first_kind:
            return "active"
        return "planned" if planned else "off"

    rules = [
        {"id": KIND_CHEAP, "state": state(KIND_CHEAP, KIND_CHEAP in kinds),
         "text": (f"02:00–05:00 at the cheap rate ({_p(b['cheap'])}): charge so the battery is as full as "
                  f"it can be by 16:00, up to {ceil_pct:.0f}%. Less only when the sun will fill it.")},
        {"id": KIND_BACKUP, "state": state(KIND_BACKUP, KIND_BACKUP in kinds),
         "text": (f"Daytime top-up at the standard rate ({_p(b['day'])}) only when the battery would not "
                  f"cover the 16:00–19:00 peak ({_p(b['peak'])}) down to {peak_floor:.0f}%: in the peak the battery "
                  f"stops at {peak_floor:.0f}% and the grid covers the rest at the peak rate. "
                  f"Always ends by 16:00. Through the battery a standard kWh costs "
                  f"{_p(b['day'] / (ETA_CHARGE * ETA_DISCHARGE))}.")},
        {"id": KIND_FLOOR, "state": state(KIND_FLOOR, KIND_FLOOR in kinds),
         "text": (f"Never below {floor_pct:.0f}%: if the battery would reach it before the next 02:00 charge, "
                  f"hold it at {floor_pct + 1:.0f}% and let the house run from the grid (from 19:00 at the earliest "
                  f"in the evening). A hold never charges: already below, it holds where it is "
                  f"(not below {peak_floor:.0f}%).")},
        {"id": "sell", "state": "active" if (plan.get("export") or {}).get("enabled") else "off",
         "text": ("Sell 16:00–19:00 only on a Flux export tariff and only what is left after keeping "
                  "enough for the house until 02:00." + ("" if exp_family == "flux" else
                                                         f" Off: export is {_export_name(exp_family)}, not Flux."))},
        {"id": "carry", "state": "active" if carry_hh > 0 else "off",
         "text": ("When the house runs above the forecast for two hours or more, that extra is carried "
                  "until 19:00" + (f": now +{2 * carry_hh:.1f} kW." if carry_hh > 0 else "."))},
        {"id": "always", "state": "always",
         "text": (f"Always: never charge 16:00–19:00; then the battery stops at {peak_floor:.0f}%. "
                  f"Never plan below {floor_pct:.0f}% outside the peak. "
                  f"Never charge above {ceil_pct:.0f}%.")},
    ]

    wl = meta.get("flux_walk_load") or meta.get("walk_load") or {}
    lf = ((ctx.get("surplus") or {}).get("load_forecast")) or {}
    load = {
        "plan_left_today_kwh": _f(wl.get("left_today_kwh")),
        "plan_tomorrow_kwh": _f(wl.get("tomorrow_kwh")),
        "plan_source": wl.get("source") or "walk_load",
        "used_today_kwh": _f(lf.get("today_used_kwh")),
        "avg_left_today_kwh": _f(lf.get("remaining_today_kwh")),
        "avg_tomorrow_kwh": _f(lf.get("tomorrow_kwh")),
        "carry_kw": round(2 * carry_hh, 2) if carry_hh > 0 else 0.0,
    }

    # SOC path for card 2: now → first window start → 16:00 → 19:00.
    path = []
    if e_now is not None:
        path.append(("now", e_now))
    bkw = next((w for w in wins if w["kind"] == KIND_BACKUP), None)
    if bkw and _dt(bkw["start"]) and _dt(bkw["start"]) > now:
        path.append((_hhmm(bkw["start"]), bkw.get("e_start_kwh")))
        path.append((_hhmm(bkw["end"]), bkw.get("target_kwh")))
    elif wins and wins[0]["kind"] == KIND_CHEAP and _dt(wins[0]["start"]) and _dt(wins[0]["start"]) <= now:
        path.append((_hhmm(wins[0]["end"]), wins[0].get("e_end_kwh")))
    elif _f(sp.get("16:00")) is not None:
        path.append(("16:00", _f(sp.get("16:00"))))
    if _f(sp.get("19:00")) is not None:
        path.append(("19:00", max(_f(sp.get("19:00")), cap * peak_floor / 100.0)))
    tgt_lab = _hhmm(bkw["end"]) if bkw and _dt(bkw["start"]) and _dt(bkw["start"]) > now else None
    soc_path_text = " → ".join(
        f"~{_pct_target(e, cap) if lab == tgt_lab else _pct(e, cap)}" + (" now" if lab == "now" else f" at {lab}")
        for lab, e in path if e is not None
    )

    tariff_text = "Flux import · export " + (_export_name(exp_family) if exp_family else "unknown")
    bands_text = (f"Prices: 02:00–05:00 cheap {_p(b['cheap'])} · 16:00–19:00 peak {_p(b['peak'])} · "
                  f"other times {_p(b['day'])}")
    sums: list[str] = []
    topup_text = ""
    if e_now is not None:
        sums.append(f"Room up to {ceil_pct:.0f}%: {_k(max(0.0, cap * ceil_pct / 100.0 - e_now))} kWh.")
    if bkw:
        need16 = _f(bk.get("need_16_kwh"))
        if need16 is not None:
            topup_text = (
                f"Top-up size: the battery needs {_k(need16)} kWh at 16:00 to last 16:00–19:00 above "
                f"{_f(lim.get('peak_floor_pct')) or floor_pct:.0f}% (+0.5 kWh margin); about {_k(bkw.get('e_start_kwh'))} kWh is expected at "
                f"{_hhmm(bkw['start'])}, so +{_k(bkw.get('kwh'))} kWh."
            )
            sums.append(topup_text)
    return {
        "version": VERSION,
        "strategy": "flux",
        "decision_label": _label(plan, wins, now, floor_pct),
        "tariff_text": tariff_text,
        "bands": {"cheap_gbp": b["cheap"], "peak_gbp": b["peak"], "day_gbp": b["day"],
                  "cheap": list(CHEAP), "peak": list(PEAK), "no_charge_until": NO_CHARGE_END},
        "bands_text": bands_text,
        "floor_pct": floor_pct,
        "ceiling_pct": ceil_pct,
        "capacity_kwh": cap,
        "events": events,
        "rules": rules,
        "rules_title": "Rules (Flux)",
        "load": load,
        "soc_path_text": soc_path_text,
        "sums_text": " ".join(sums),
        "topup_text": topup_text,
        "brief": _brief(plan, ctx, events, load, wins, now, cap, b, floor_pct),
        "built_at": now.isoformat(),
    }


def _sun(ctx: dict[str, Any]) -> tuple[float | None, float | None]:
    pv = ctx.get("pv") or {}
    def pick(a: str, b2: str) -> float | None:
        v = _f(pv.get(a))
        return v if v is not None else _f(pv.get(b2))
    return (pick("solcast_remaining_today_kwh_dampened", "solcast_remaining_today_kwh"),
            pick("solcast_tomorrow_kwh_dampened", "solcast_tomorrow_kwh"))


def _n(v: float | None) -> str:
    return "—" if v is None else f"{v:.0f}"


def _brief(plan: dict[str, Any], ctx: dict[str, Any], events: list[dict[str, Any]], load: dict[str, Any],
           wins: list[dict[str, Any]], now: datetime, cap: float, b: dict[str, Any],
           floor_pct: float) -> dict[str, Any]:
    """Card 2: the one decision and why, in two or three short lines."""
    sun_today, sun_tom = _sun(ctx)
    house_today, house_tom = load.get("plan_left_today_kwh"), load.get("plan_tomorrow_kwh")
    use = (f"Rest of today: house {_n(house_today)} kWh, sun {_n(sun_today)} kWh · "
           f"Tomorrow: house {_n(house_tom)} kWh, sun {_n(sun_tom)} kWh")
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    live = [e for e in events if (_dt(e.get("end")) or now) > now]
    pick = lambda kind: next((e for e in live if e.get("kind") == kind), None)  # noqa: E731
    if _gate_off(plan):
        return {"title": "No charging (switched off)",
                "lines": ["Grid charging is switched off, so nothing is bought.", use]}
    if exp.get("enabled"):
        return {"title": "Sell at the peak price",
                "lines": [f"{exp.get('start')}–{exp.get('end')} · sell about {_k(_f(exp.get('kwh')))} kWh",
                          "The battery has more than the house needs before the 02:00 charge.", use]}
    bk, ch = pick(KIND_BACKUP), pick(KIND_CHEAP)
    if bk is not None:
        st = _dt(bk.get("start"))
        on = st is not None and st <= now
        what = (f"{_dt(bk['start']).strftime('%H:%M')}–{_dt(bk['end']).strftime('%H:%M')} · "
                f"buy {_k(bk.get('grid_kwh'))} kWh at {_p(b['day'])} · {_gbp(bk.get('cost_gbp'))} → "
                f"{bk.get('soc_end_pct') or 0:.0f}%")
        low = "Low sun" if (sun_today or 0) < (house_today or 0) else "Sun"
        why = (f"{low} ({_n(sun_today)} kWh) vs {_n(house_today)} kWh use: this tops up so the "
               f"16:00–19:00 peak runs on the battery, not on {_p(b['peak'])} grid power.")
        return {"title": "Topping up for the peak" if on else "Top up before the peak", "lines": [what, why, use]}
    if ch is not None:
        st = _dt(ch.get("start"))
        on = st is not None and st <= now
        what = (f"{'Tonight ' if not on and st and st.date() > now.date() else ''}"
                f"{st.strftime('%H:%M') if st else '02:00'}–{_dt(ch['end']).strftime('%H:%M') if _dt(ch.get('end')) else '05:00'} · "
                f"buy {_k(ch.get('grid_kwh'))} kWh at {_p(b['cheap'])} · {_gbp(ch.get('cost_gbp'))} → "
                f"{_pct(cap * (ch.get('soc_end_pct') or 0) / 100.0, cap)}")
        why = (f"The cheapest rate of the day fills the battery for tomorrow "
               f"(sun {_n(sun_tom)} kWh vs {_n(house_tom)} kWh use).")
        return {"title": "Charging at the cheap rate" if on else "Charge tonight at the cheap rate",
                "lines": [what, why, use]}
    fl = pick(KIND_FLOOR)
    if fl is not None:
        hold = fl.get("soc_end_pct") or floor_pct + 1
        return {"title": f"Hold the battery at {hold:.0f}%",
                "lines": [f"Until {_dt(fl['end']).strftime('%H:%M') if _dt(fl.get('end')) else '02:00'} the house runs "
                          f"from the grid at {_p(b['day'])}.", use]}
    return {"title": "Battery runs the house",
            "lines": ["No charge needed: the battery and sun cover the house until the next cheap charge.", use]}


def format_when(ev: dict[str, Any], now: datetime) -> str:
    """Card wording for an event's time, relative to now."""
    now = now.astimezone(TZ)
    st, en = _dt(ev.get("start")), _dt(ev.get("end"))
    if ev.get("when_kind") == "now_until" and en is not None:
        return f"Now–{en.strftime('%H:%M')}"
    if st is None:
        return "Now"
    lead = "Now" if st <= now else None
    if lead and en is not None:
        return f"Now–{en.strftime('%H:%M')}"
    word = day_word(st.date().isoformat(), now)
    if en is None:
        return f"{word}{st.strftime('%H:%M')}"
    return f"{word}{st.strftime('%H:%M')}–{en.strftime('%H:%M')}"


def summary_lines(ex: dict[str, Any], plan: dict[str, Any], now: datetime) -> list[str]:
    """Decision block for card 2 (sensor.ai_solar_plan_summary), Flux only."""
    lines: list[str] = []
    evs = [e for e in ex.get("events") or [] if e.get("kind") not in ("drain", "peak")]
    head = evs[0] if evs else None
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    if exp.get("enabled"):
        lines.append(f"Sell {exp.get('start')}–{exp.get('end')} at the peak export price · "
                     f"~{_k(_f(exp.get('kwh')))} kWh · keep {_f(exp.get('keep_soc_pct')) or 0:.0f}% for the house")
    if head is not None:
        lines.append(f"{format_when(head, now)} · {head['text']}")
    elif not exp.get("enabled"):
        lines.append("No grid charge or hold needed: the battery and sun cover the house until the next 02:00 charge.")
    if ex.get("soc_path_text"):
        lines.append(f"Battery {ex['soc_path_text']}")
    rest = evs[1:]
    if rest:
        lines.append("")
        lines.append("Then")
        for ev in rest:
            lines.append(f"  {format_when(ev, now)} · {ev['text']}")
    sell_rule = next((r for r in ex.get("rules") or [] if r.get("id") == "sell"), None)
    if sell_rule and sell_rule.get("state") == "off" and "Off:" in str(sell_rule.get("text")):
        lines.append("  No peak export: " + str(sell_rule["text"]).split("Off: ", 1)[1])
    carry = (ex.get("load") or {}).get("carry_kw") or 0.0
    if carry > 0:
        lines.append("")
        lines.append(f"The house is using more than forecast, so +{carry:.1f} kW is carried until 19:00.")
    lines.append(ex.get("bands_text") or "")
    return lines


def house_lines(ex: dict[str, Any], kwh_short) -> list[str]:
    """House block for card 2 on Flux: the figures the plan used first."""
    ld = ex.get("load") or {}
    out = ["House (what the plan uses)"]
    bits = []
    if ld.get("used_today_kwh") is not None:
        bits.append(f"used ~{kwh_short(ld['used_today_kwh'])} kWh")
    if ld.get("plan_left_today_kwh") is not None:
        bits.append(f"left today ~{kwh_short(ld['plan_left_today_kwh'])} kWh")
    if ld.get("plan_tomorrow_kwh") is not None:
        bits.append(f"tomorrow ~{kwh_short(ld['plan_tomorrow_kwh'])} kWh")
    if bits:
        out.append("  " + " · ".join(bits))
    avg = []
    if ld.get("avg_left_today_kwh") is not None:
        avg.append(f"left today ~{kwh_short(ld['avg_left_today_kwh'])} kWh")
    if ld.get("avg_tomorrow_kwh") is not None:
        avg.append(f"tomorrow ~{kwh_short(ld['avg_tomorrow_kwh'])} kWh")
    if avg:
        out.append("  Long-run average: " + " · ".join(avg))
    return out
