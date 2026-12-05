"""Pure maths for the Agile vs Flux 30-day comparison (no AppDaemon, no I/O).

Prices the SAME metered half-hour profile (smart-meter import and export kWh)
on two tariff pairs:

    agile = Agile import  + Agile Outgoing export
    flux  = Flux import   + Flux export
    cosy  = Cosy import   + Agile Outgoing export   (12 Nov 2026; only when the
            books carry ``cosy_import``; Cosy has no export product of its own)

Units: kWh, pence per kWh and pence per day in, pounds out (rounded only when
published). Every slot key is the UTC start of a half-hour as an aware
datetime, so the 23/25-hour clock-change days need no special casing.
"""
from __future__ import annotations

import bisect
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
UTC = timezone.utc
HH = timedelta(minutes=30)


# ------------------------------------------------------------- time ----
def parse_ts(value) -> datetime | None:
    """ISO string (Z or offset) or aware datetime -> aware UTC datetime."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(UTC)


def day_slots(day: date, tz=TZ) -> list[datetime]:
    """UTC starts of every half-hour in a local calendar day (46, 48 or 50)."""
    start = datetime.combine(day, time(0), tzinfo=tz).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz).astimezone(UTC)
    out, t = [], start
    while t < end:
        out.append(t)
        t += HH
    return out


def local_day(t: datetime, tz=TZ) -> date:
    return t.astimezone(tz).date()


# ----------------------------------------------------- meter profile ----
def charges_to_slots(charges) -> dict[datetime, float]:
    """Octopus integration ``charges`` attribute -> {utc_start: kWh}.

    Only true half-hours are kept; anything malformed is skipped.
    """
    out: dict[datetime, float] = {}
    for row in charges or []:
        if not isinstance(row, dict):
            continue
        start = parse_ts(row.get("start"))
        end = parse_ts(row.get("end"))
        kwh = row.get("consumption")
        if start is None or kwh is None:
            continue
        if end is not None and end - start != HH:
            continue
        try:
            out[start] = float(kwh)
        except (TypeError, ValueError):
            continue
    return out


def merge_history(states) -> dict[datetime, float]:
    """Merge the ``charges`` of a list of HA state dicts, later states win."""
    out: dict[datetime, float] = {}
    rows = [s for s in states or [] if isinstance(s, dict)]
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    rows.sort(key=lambda s: parse_ts(s.get("last_updated") or s.get("last_changed")) or epoch)
    for s in rows:
        attrs = s.get("attributes") or {}
        out.update(charges_to_slots(attrs.get("charges")))
    return out


def complete_days(slots: dict, tz=TZ) -> set[date]:
    """Local days for which every half-hour is present."""
    by_day: dict[date, int] = {}
    for t in slots:
        d = local_day(t, tz)
        by_day[d] = by_day.get(d, 0) + 1
    return {d for d, n in by_day.items() if n >= len(day_slots(d, tz))
            and all(s in slots for s in day_slots(d, tz))}


def choose_window(imp: dict, exp: dict, days: int = 30, tz=TZ) -> tuple[date, date] | None:
    """Last ``days`` local days ending on the newest day complete for BOTH meters."""
    both = complete_days(imp, tz) & complete_days(exp, tz)
    if not both:
        return None
    end = max(both)
    return end - timedelta(days=days - 1), end


def window_slots(start: date, end: date, tz=TZ) -> list[datetime]:
    out: list[datetime] = []
    d = start
    while d <= end:
        out.extend(day_slots(d, tz))
        d += timedelta(days=1)
    return out


# ------------------------------------------------------------- rates ----
class RateBook:
    """Octopus ``results`` rows -> value (p, inc VAT) at any instant.

    Rows can span many half-hours (Flux bands) or have ``valid_to`` None
    (open-ended standing charges). Overlaps resolve to the latest
    ``valid_from``. Direct-debit rows win over non-direct-debit ones.
    """

    def __init__(self, rows):
        clean = []
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            pm = r.get("payment_method")
            if pm not in (None, "DIRECT_DEBIT"):
                continue
            f = parse_ts(r.get("valid_from")) or datetime(1970, 1, 1, tzinfo=UTC)
            to = parse_ts(r.get("valid_to"))
            v = r.get("value_inc_vat")
            if v is None:
                continue
            clean.append((f, to, float(v), r.get("value_exc_vat")))
        clean.sort(key=lambda x: x[0])
        self.rows = clean
        self._starts = [x[0] for x in clean]

    def row_at(self, t: datetime):
        """Row with the latest valid_from <= t that still covers t."""
        i = bisect.bisect_right(self._starts, t) - 1
        for j in range(i, max(-1, i - 64), -1):
            f, to, v, ex = self.rows[j]
            if to is None or t < to:
                return self.rows[j]
        return None

    def at(self, t: datetime) -> float | None:
        row = self.row_at(t)
        return None if row is None else row[2]

    def __bool__(self) -> bool:
        return bool(self.rows)


# ----------------------------------------------------------- pricing ----
def price_pair(slots, imp, exp, import_rates: RateBook, export_rates: RateBook,
               import_sc: RateBook, export_sc: RateBook | None, days: list[date],
               tz=TZ) -> dict:
    """Cost of one tariff pair over ``slots`` (pence internally, £ out).

    A slot counts only when both meters and both unit rates are present, so
    the two pairs are always priced on exactly the same half-hours.
    """
    imp_kwh = exp_kwh = imp_p = exp_p = 0.0
    missing_rate = 0
    used = 0
    for t in slots:
        if t not in imp or t not in exp:
            continue
        ri, re_ = import_rates.at(t), export_rates.at(t)
        if ri is None or re_ is None:
            missing_rate += 1
            continue
        used += 1
        imp_kwh += imp[t]
        exp_kwh += exp[t]
        imp_p += imp[t] * ri
        exp_p += exp[t] * re_
    sc_p = 0.0
    sc_missing = 0
    for d in days:
        noon = datetime.combine(d, time(12), tzinfo=tz).astimezone(UTC)
        v = import_sc.at(noon)
        if v is None:
            sc_missing += 1
        else:
            sc_p += v
        if export_sc is not None:
            sc_p += export_sc.at(noon) or 0.0
    return {
        "import_kwh": imp_kwh,
        "export_kwh": exp_kwh,
        "import_gbp": imp_p / 100.0,
        "export_gbp": exp_p / 100.0,
        "standing_gbp": sc_p / 100.0,
        "net_gbp": (imp_p - exp_p + sc_p) / 100.0,
        "avg_import_p": (imp_p / imp_kwh) if imp_kwh > 0 else None,
        "avg_export_p": (exp_p / exp_kwh) if exp_kwh > 0 else None,
        "slots_priced": used,
        "slots_missing_rate": missing_rate,
        "standing_days_missing": sc_missing,
    }


# ----------------------------------------------------- price changes ----
def _band_signature(book: RateBook, d: date, tz=TZ) -> dict | None:
    """{local "HH:MM": p} for a day; clock-change days compare on wall time."""
    sig: dict[str, float] = {}
    for t in day_slots(d, tz):
        row = book.row_at(t)
        if row is None:
            return None
        # ex-VAT when given, so a VAT-only change is reported once, as VAT
        v = float(row[3]) if row[3] is not None else row[2]
        sig.setdefault(t.astimezone(tz).strftime("%H:%M"), (v, row[2]))
    return sig


def _sig_differs(a: dict, b: dict) -> bool:
    return any(abs(a[k][0] - b[k][0]) > 1e-6 for k in a.keys() & b.keys())


def detect_changes(label: str, unit: RateBook | None, sc: RateBook | None,
                   days: list[date], *, fixed_bands: bool, tz=TZ) -> list[dict]:
    """Price changes inside the window.

    * standing charge value changes (any product)
    * the daily band pattern changes (fixed-band products such as Flux)
    * the VAT ratio inc/exc changes (any product): catches a VAT change on
      Agile, where unit rates move every half-hour anyway
    """
    out: list[dict] = []
    prev_sc = prev_sig = prev_vat = None
    for d in days:
        noon = datetime.combine(d, time(12), tzinfo=tz).astimezone(UTC)
        if sc:
            v = sc.at(noon)
            if prev_sc is not None and v is not None and abs(v - prev_sc) > 1e-6:
                out.append({"product": label, "what": "standing charge", "from_date": d.isoformat(),
                            "old_p": round(prev_sc, 4), "new_p": round(v, 4)})
            prev_sc = v if v is not None else prev_sc
        if unit:
            if fixed_bands:
                sig = _band_signature(unit, d, tz)
                if sig is not None:
                    if prev_sig is not None and _sig_differs(sig, prev_sig):
                        old = sorted({x[1] for x in prev_sig.values()})   # reported inc VAT
                        new = sorted({x[1] for x in sig.values()})
                        out.append({"product": label, "what": "unit rates", "from_date": d.isoformat(),
                                    "old_p": [round(x, 4) for x in old], "new_p": [round(x, 4) for x in new]})
                    prev_sig = sig
            row = unit.row_at(noon)
            if row is not None and row[3]:
                ratio = round(row[2] / float(row[3]), 3)
                if prev_vat is not None and ratio != prev_vat:
                    out.append({"product": label, "what": "VAT on unit rates", "from_date": d.isoformat(),
                                "old_p": f"{(prev_vat - 1) * 100:g}%", "new_p": f"{(ratio - 1) * 100:g}%"})
                prev_vat = ratio
    return out


def merge_changes(changes: list[dict]) -> list[dict]:
    """Fold a change that lands mid-day (two consecutive days) into one entry."""
    out: list[dict] = []
    for c in sorted(changes, key=lambda c: (c["product"], c["what"], c["from_date"])):
        if out and out[-1]["product"] == c["product"] and out[-1]["what"] == c["what"] and \
                (date.fromisoformat(c["from_date"]) - date.fromisoformat(out[-1]["to_date"])).days <= 1:
            out[-1]["new_p"] = c["new_p"]
            out[-1]["to_date"] = c["from_date"]
            continue
        out.append({**c, "to_date": c["from_date"]})
    for c in out:
        if c["to_date"] != c["from_date"]:
            c["from_date"] = c["to_date"]   # the day the new price is in force all day
        del c["to_date"]
    return sorted(out, key=lambda c: (c["from_date"], c["product"]))


# ------------------------------------------------------------ result ----
def _r(x, n=2):
    return None if x is None else round(x, n)


def compare(imp: dict, exp: dict, books: dict, *, days: int = 30,
            min_completeness_pct: float = 80.0, strategy_switch: date | None = None,
            now: datetime | None = None, tz=TZ) -> dict:
    """Everything the app publishes.

    ``books`` keys: agile_import, agile_export, flux_import, flux_export (unit
    RateBooks), agile_import_sc, flux_import_sc, agile_export_sc, flux_export_sc.
    """
    now = now or datetime.now(UTC)
    win = choose_window(imp, exp, days, tz)
    if win is None:
        return {"status": "no_data", "ok": False,
                "note": "No complete day of smart-meter import and export data yet."}
    start, end = win
    day_list = [start + timedelta(days=i) for i in range(days)]
    slots = window_slots(start, end, tz)
    expected = len(slots)
    have_imp = sum(1 for t in slots if t in imp)
    have_exp = sum(1 for t in slots if t in exp)

    # Fair comparison: price only the half-hours that BOTH columns can price
    # (both meters present and all four unit rates known). A gap in the meter
    # data (e.g. a day Octopus never delivered) just shrinks the sample for
    # both columns; it never skews one against the other.
    rate_keys = ("agile_import", "agile_export", "flux_import", "flux_export")
    has_cosy = bool(books.get("cosy_import"))
    if has_cosy:
        rate_keys += ("cosy_import",)
    shared = [t for t in slots if t in imp and t in exp
              and all(books[k].at(t) is not None for k in rate_keys)]
    shared_set = set(shared)
    # standing charges and the monthly scaling follow the days with data
    data_days = [d for d in day_list if any(t in shared_set for t in day_slots(d, tz))]
    missing_days = [d.isoformat() for d in day_list if d not in set(data_days)]

    agile = price_pair(shared, imp, exp, books["agile_import"], books["agile_export"],
                       books["agile_import_sc"], books.get("agile_export_sc"), data_days, tz)
    flux = price_pair(shared, imp, exp, books["flux_import"], books["flux_export"],
                      books["flux_import_sc"], books.get("flux_export_sc"), data_days, tz)
    # the owner's actual mix since 20 Oct: Flux import with Agile Outgoing export
    mix = price_pair(shared, imp, exp, books["flux_import"], books["agile_export"],
                     books["flux_import_sc"], books.get("agile_export_sc"), data_days, tz)

    cosy = None
    if has_cosy:
        # Cosy import with the same Agile Outgoing export as the Agile column.
        cosy = price_pair(shared, imp, exp, books["cosy_import"], books["agile_export"],
                          books["cosy_import_sc"], books.get("agile_export_sc"), data_days, tz)

    priced = len(shared)
    completeness = 100.0 * priced / expected if expected else 0.0
    sc_gap = agile["standing_days_missing"] + flux["standing_days_missing"]

    changes = []
    changes += detect_changes("Agile import", books["agile_import"], books["agile_import_sc"],
                              day_list, fixed_bands=False, tz=tz)
    changes += detect_changes("Agile Outgoing", books["agile_export"], books.get("agile_export_sc"),
                              day_list, fixed_bands=False, tz=tz)
    changes += detect_changes("Flux import", books["flux_import"], books["flux_import_sc"],
                              day_list, fixed_bands=True, tz=tz)
    changes += detect_changes("Flux export", books["flux_export"], books.get("flux_export_sc"),
                              day_list, fixed_bands=True, tz=tz)

    if has_cosy:
        changes += detect_changes("Cosy import", books["cosy_import"], books["cosy_import_sc"],
                                  day_list, fixed_bands=True, tz=tz)

    changes = merge_changes(changes)
    age_days = (now.astimezone(tz).date() - end).days
    ok = completeness >= min_completeness_pct and sc_gap == 0 and bool(data_days)
    if not ok:
        status = "incomplete"
    elif age_days > 4:
        status = "stale"
    else:
        status = "ok"

    diff = agile["net_gbp"] - flux["net_gbp"]   # >0: Flux cheaper
    if not ok:
        cheaper = None
    elif abs(diff) < 0.005:
        cheaper = "tie"
    else:
        cheaper = "flux" if diff > 0 else "agile"
    dearer_net = max(agile["net_gbp"], flux["net_gbp"])

    split = None
    a_days = [d for d in data_days if strategy_switch and d < strategy_switch]
    b_days = [d for d in data_days if strategy_switch and d >= strategy_switch]
    if strategy_switch is not None and start < strategy_switch <= end and a_days and b_days:
        split = {}
        for name, dl in (("agile_strategy", a_days), ("flux_strategy", b_days)):
            s_slots = window_slots(dl[0], dl[-1], tz)
            pa = price_pair(s_slots, imp, exp, books["agile_import"], books["agile_export"],
                            books["agile_import_sc"], books.get("agile_export_sc"), dl, tz)
            pf = price_pair(s_slots, imp, exp, books["flux_import"], books["flux_export"],
                            books["flux_import_sc"], books.get("flux_export_sc"), dl, tz)
            split[name] = {"from": dl[0].isoformat(), "to": dl[-1].isoformat(), "days": len(dl),
                           "agile_net_gbp": _r(pa["net_gbp"]), "flux_net_gbp": _r(pf["net_gbp"])}
            if has_cosy:
                pc = price_pair(s_slots, imp, exp, books["cosy_import"], books["agile_export"],
                                books["cosy_import_sc"], books.get("agile_export_sc"), dl, tz)
                split[name]["cosy_net_gbp"] = _r(pc["net_gbp"])

    def pub(p):
        return {"import_kwh": _r(p["import_kwh"], 1), "export_kwh": _r(p["export_kwh"], 1),
                "import_gbp": _r(p["import_gbp"]), "export_gbp": _r(p["export_gbp"]),
                "standing_gbp": _r(p["standing_gbp"]), "net_gbp": _r(p["net_gbp"]),
                "avg_import_p": _r(p["avg_import_p"]), "avg_export_p": _r(p["avg_export_p"])}

    out = {
        "ok": ok,
        "status": status,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "days": days,
        "data_age_days": age_days,
        "expected_slots": expected,
        "import_slots": have_imp,
        "export_slots": have_exp,
        "priced_slots": priced,
        "completeness_pct": round(completeness, 1),
        "partial": bool(ok and priced < expected),
        "days_with_data": len(data_days),
        "missing_days": missing_days,
        "agile": pub(agile),
        "flux": pub(flux),
        "flux_import_agile_outgoing": pub(mix),
        "cheaper": cheaper,
        "difference_gbp": _r(abs(diff)) if ok else None,
        "difference_pct": _r(100.0 * abs(diff) / dearer_net, 1) if ok and dearer_net > 0 else None,
        "per_month_gbp": _r(abs(diff) * 30.4375 / len(data_days)) if ok else None,
        "price_changes": changes,
        "price_changed": bool(changes),
        "by_strategy": split,
    }
    if cosy is not None:
        cdiff = agile["net_gbp"] - cosy["net_gbp"]   # >0: Cosy cheaper
        c_dearer = max(agile["net_gbp"], cosy["net_gbp"])
        out["cosy"] = pub(cosy)
        out["cosy_cheaper"] = (None if not ok else "tie" if abs(cdiff) < 0.005
                               else "cosy" if cdiff > 0 else "agile")
        out["cosy_difference_gbp"] = _r(abs(cdiff)) if ok else None
        out["cosy_difference_pct"] = _r(100.0 * abs(cdiff) / c_dearer, 1) if ok and c_dearer > 0 else None
        out["cosy_per_month_gbp"] = _r(abs(cdiff) * 30.4375 / len(data_days)) if ok else None
    return out
