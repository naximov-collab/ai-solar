"""Cost maths for apps/tariff_compare (Agile vs Flux, 30 days).

Fixtures are hand-computable: every expected £ figure is worked out in the
comment beside it.
"""
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tariff_compare_core as core  # noqa: E402
import tariff_compare_app as app  # noqa: E402

UTC = timezone.utc
TZ = core.TZ


def rows(*spec):
    """(from, to, inc, exc) -> Octopus API rows."""
    return [{"valid_from": f, "valid_to": t, "value_inc_vat": v,
             "value_exc_vat": (e if e is not None else v), "payment_method": None}
            for f, t, v, e in spec]


def flat(v, frm="2020-01-01T00:00:00Z", to=None):
    return core.RateBook(rows((frm, to, v, None)))


def agile_like(day: date, fn):
    """A RateBook with one row per half-hour: value fn(i) for slot i of the day."""
    sl = core.day_slots(day)
    return core.RateBook([{"valid_from": t.isoformat(), "valid_to": (t + core.HH).isoformat(),
                           "value_inc_vat": fn(i), "value_exc_vat": fn(i)} for i, t in enumerate(sl)])


def flux_book(cheap, day_rate, peak, frm="2026-01-01T00:00:00Z"):
    """Flux-style local bands, built half-hour by half-hour over 2026."""
    out = []
    d = date(2026, 9, 1)
    while d <= date(2026, 11, 30):
        for t in core.day_slots(d):
            h = t.astimezone(TZ).hour
            v = cheap if 2 <= h < 5 else peak if 16 <= h < 19 else day_rate
            out.append({"valid_from": t.isoformat(), "valid_to": (t + core.HH).isoformat(),
                        "value_inc_vat": v, "value_exc_vat": v})
        d += timedelta(days=1)
    return core.RateBook(out)


# ------------------------------------------------------- one half-hour ----
def test_known_half_hour_fixture():
    """Two half-hours, two tariffs, every number by hand.

    Slot A 02:30 BST 21 Sep: import 2.0 kWh, export 0.0
    Slot B 17:00 BST 21 Sep: import 0.5 kWh, export 1.2
    Agile import   A 10.00p, B 35.00p    -> 2.0*10 + 0.5*35  = 37.50p
    Agile Outgoing A  5.00p, B 20.00p    -> 1.2*20           = 24.00p
    Flux import    cheap 16.34p, peak 37.78p -> 2.0*16.34 + 0.5*37.78 = 51.57p
    Flux export    cheap 4.77p,  peak 30.64p -> 1.2*30.64        = 36.768p
    No standing charge days passed in.
    """
    a = datetime(2026, 9, 21, 1, 30, tzinfo=UTC)   # 02:30 BST
    b = datetime(2026, 9, 21, 16, 0, tzinfo=UTC)   # 17:00 BST
    imp = {a: 2.0, b: 0.5}
    exp = {a: 0.0, b: 1.2}
    ai = core.RateBook(rows((a.isoformat(), (a + core.HH).isoformat(), 10.0, None),
                            (b.isoformat(), (b + core.HH).isoformat(), 35.0, None)))
    ao = core.RateBook(rows((a.isoformat(), (a + core.HH).isoformat(), 5.0, None),
                            (b.isoformat(), (b + core.HH).isoformat(), 20.0, None)))
    fi = flux_book(16.34, 27.06, 37.78)
    fe = flux_book(4.77, 11.23, 30.64)
    pa = core.price_pair([a, b], imp, exp, ai, ao, flat(0), None, [])
    pf = core.price_pair([a, b], imp, exp, fi, fe, flat(0), None, [])
    assert pa["import_gbp"] == pytest.approx(0.375)
    assert pa["export_gbp"] == pytest.approx(0.24)
    assert pa["net_gbp"] == pytest.approx(0.135)
    assert pf["import_gbp"] == pytest.approx(0.5157)
    assert pf["export_gbp"] == pytest.approx(0.36768)
    assert pf["net_gbp"] == pytest.approx(0.14802)
    assert pa["slots_priced"] == pf["slots_priced"] == 2


def test_negative_agile_price_is_a_credit():
    t = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
    p = core.price_pair([t], {t: 3.0}, {t: 0.0},
                        core.RateBook(rows((t.isoformat(), None, -2.5, None))), flat(5), flat(0), None, [])
    assert p["import_gbp"] == pytest.approx(-0.075)


def test_standing_charge_per_local_day_and_change_mid_window():
    # 50.00p until 18 Oct 23:00Z (= 19 Oct 00:00 BST), then 52.00p
    sc = core.RateBook(rows(("2026-01-01T00:00:00Z", "2026-10-18T23:00:00Z", 50.0, None),
                            ("2026-10-18T23:00:00Z", None, 52.0, None)))
    days = [date(2026, 10, 17), date(2026, 10, 18), date(2026, 10, 19), date(2026, 10, 20)]
    p = core.price_pair([], {}, {}, flat(1), flat(1), sc, flat(0), days)
    assert p["standing_gbp"] == pytest.approx((50 + 50 + 52 + 52) / 100)
    ch = core.detect_changes("Flux import", None, sc, days, fixed_bands=True)
    assert ch == [{"product": "Flux import", "what": "standing charge", "from_date": "2026-10-19",
                   "old_p": 50.0, "new_p": 52.0}]


# --------------------------------------------------------------- rates ----
def test_ratebook_band_rows_and_open_end():
    book = core.RateBook(rows(("2026-10-20T01:00:00Z", "2026-10-20T04:00:00Z", 16.34, None),
                              ("2026-10-20T04:00:00Z", "2026-10-20T15:00:00Z", 27.06, None),
                              ("2026-10-20T15:00:00Z", None, 37.78, None)))
    assert book.at(core.parse_ts("2026-10-20T03:30:00Z")) == 16.34
    assert book.at(core.parse_ts("2026-10-20T04:00:00Z")) == 27.06
    assert book.at(core.parse_ts("2026-10-25T09:00:00Z")) == 37.78
    assert book.at(core.parse_ts("2026-10-20T00:30:00Z")) is None


def test_ratebook_prefers_direct_debit_and_latest_overlap():
    r = rows(("2026-01-01T00:00:00Z", None, 50.0, None), ("2026-06-01T00:00:00Z", None, 55.0, None))
    r.append({"valid_from": "2026-07-01T00:00:00Z", "valid_to": None, "value_inc_vat": 99.0,
              "value_exc_vat": 99.0, "payment_method": "NON_DIRECT_DEBIT"})
    book = core.RateBook(r)
    assert book.at(core.parse_ts("2026-03-01T00:00:00Z")) == 50.0
    assert book.at(core.parse_ts("2026-08-01T00:00:00Z")) == 55.0


# -------------------------------------------------------------- meters ----
def test_charges_parse_and_later_state_wins():
    early = {"last_updated": "2026-10-20T03:00:00+01:00", "attributes": {"charges": [
        {"start": "2026-10-19T00:00:00+01:00", "end": "2026-10-19T00:30:00+01:00", "consumption": 1.0}]}}
    late = {"last_updated": "2026-10-21T03:00:00+01:00", "attributes": {"charges": [
        {"start": "2026-10-19T00:00:00+01:00", "end": "2026-10-19T00:30:00+01:00", "consumption": 1.5},
        {"start": "bad", "end": None, "consumption": 2},
        {"start": "2026-10-19T01:00:00+01:00", "end": "2026-10-19T02:00:00+01:00", "consumption": 9}]}}
    got = core.merge_history([late, early])
    assert got == {datetime(2026, 10, 18, 23, 0, tzinfo=UTC): 1.5}
    # AppDaemon hands back datetimes for history rows, strings for get_state
    early["last_updated"] = datetime(2026, 10, 20, 2, tzinfo=UTC)
    assert core.merge_history([late, early]) == got


def test_clock_change_day_has_50_slots():
    assert len(core.day_slots(date(2026, 10, 25))) == 50
    assert len(core.day_slots(date(2026, 3, 29))) == 46
    assert len(core.day_slots(date(2026, 10, 21))) == 48


def _profile(start: date, n_days: int, imp_kwh=0.5, exp_kwh=0.1, skip=()):
    imp, exp = {}, {}
    for i in range(n_days):
        for t in core.day_slots(start + timedelta(days=i)):
            if t in skip:
                continue
            imp[t] = imp_kwh
            exp[t] = exp_kwh
    return imp, exp


def test_window_ends_on_newest_day_complete_for_both_meters():
    imp, exp = _profile(date(2026, 9, 10), 40)          # 10 Sep .. 19 Oct
    last = core.day_slots(date(2026, 10, 19))
    del exp[last[10]]                                   # 19 Oct export incomplete
    assert core.choose_window(imp, exp, 30) == (date(2026, 9, 19), date(2026, 10, 18))


# ------------------------------------------------------------- compare ----
def _books(**over):
    b = {"agile_import": flat(20.0), "agile_export": flat(15.0),
         "flux_import": flux_book(16.0, 27.0, 38.0), "flux_export": flux_book(5.0, 11.0, 30.0),
         "agile_import_sc": flat(53.0), "flux_import_sc": flat(52.0),
         "agile_export_sc": flat(0.0), "flux_export_sc": flat(0.0)}
    b.update(over)
    return b


def test_compare_flat_profile_full_window():
    """0.5 kWh import and 0.1 kWh export every half-hour for 30 x 48 slots.

    import 720 kWh, export 144 kWh
    Agile: 720*20p = £144.00, export 144*15p = £21.60, SC 30*53p = £15.90 -> net £138.30
    Flux import per day: 6 cheap slots*0.5*16 + 6 peak*0.5*38 + 36 day*0.5*27
                       = 48 + 114 + 486 = 648p -> 30 days £194.40
    Flux export per day: 6*0.1*5 + 6*0.1*30 + 36*0.1*11 = 3 + 18 + 39.6 = 60.6p -> £18.18
    Flux SC 30*52p = £15.60 -> net 194.40 - 18.18 + 15.60 = £191.82
    Agile cheaper by £53.52 = 27.9% of £191.82
    """
    imp, exp = _profile(date(2026, 9, 20), 30)
    res = core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert res["status"] == "ok" and res["ok"]
    assert (res["window_start"], res["window_end"]) == ("2026-09-20", "2026-10-19")
    assert res["completeness_pct"] == 100.0
    assert res["agile"]["import_kwh"] == 720.0 and res["agile"]["export_kwh"] == 144.0
    assert res["agile"]["net_gbp"] == pytest.approx(138.30)
    assert res["flux"]["import_gbp"] == pytest.approx(194.40)
    assert res["flux"]["export_gbp"] == pytest.approx(18.18)
    assert res["flux"]["standing_gbp"] == pytest.approx(15.60)
    assert res["flux"]["net_gbp"] == pytest.approx(191.82)
    assert res["cheaper"] == "agile"
    assert res["difference_gbp"] == pytest.approx(53.52)
    assert res["difference_pct"] == pytest.approx(27.9)
    assert res["price_changes"] == []


def test_compare_over_clock_change_counts_50_slots():
    imp, exp = _profile(date(2026, 9, 27), 30)            # 27 Sep .. 26 Oct, includes 25 Oct
    res = core.compare(imp, exp, _books(), now=datetime(2026, 10, 28, 12, tzinfo=UTC))
    assert res["expected_slots"] == 30 * 48 + 2
    assert res["agile"]["import_kwh"] == pytest.approx((30 * 48 + 2) * 0.5)


def test_incomplete_hides_figures_but_keeps_window():
    # one half-hour missing inside the window on 1 Oct import: completeness 1439/1440
    gap = core.day_slots(date(2026, 10, 1))[5]
    imp, exp = _profile(date(2026, 9, 20), 30, skip={gap})
    res = core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert res["ok"] and res["completeness_pct"] == pytest.approx(99.9)
    # a 7-day hole (77 %) is below the 80 % floor: no winner, card says incomplete
    holes = set()
    for i in range(2, 9):
        holes |= set(core.day_slots(date(2026, 10, i)))
    imp, exp = _profile(date(2026, 9, 20), 30, skip=holes)
    res = core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert res["status"] == "incomplete" and not res["ok"]
    assert res["cheaper"] is None and res["difference_gbp"] is None
    states = app.build_states(res, datetime(2026, 10, 21, 6, tzinfo=UTC))
    assert states[app.S_AGILE][0] == "unknown"
    assert states[app.S_MAIN][0] == "Incomplete"


def test_missing_rate_counts_as_incomplete_for_both():
    imp, exp = _profile(date(2026, 9, 20), 30)
    # Agile import rates only from 30 Sep: 10 days unpriced on BOTH pairs (66.7 %)
    late = core.RateBook(rows(("2026-09-29T23:00:00Z", None, 20.0, None)))
    res = core.compare(imp, exp, _books(agile_import=late), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert res["priced_slots"] == 20 * 48
    assert res["status"] == "incomplete"


def test_missing_rate_prices_both_columns_on_the_same_half_hours():
    imp, exp = _profile(date(2026, 9, 20), 30)
    late = core.RateBook(rows(("2026-09-24T23:00:00Z", None, 20.0, None)))   # first 5 days unpriced (83 %)
    res = core.compare(imp, exp, _books(agile_import=late), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert res["ok"] and res["partial"]
    # Flux import kWh equals Agile import kWh: no column got the extra half-hours
    assert res["agile"]["import_kwh"] == res["flux"]["import_kwh"] == 25 * 48 * 0.5
    assert res["days_with_data"] == 25


def test_missing_whole_day_still_shows_figures_with_partial_note():
    """The 25 Oct case: Octopus never delivered the 25-hour clock-change day.

    27 Sep .. 26 Oct is 29*48 + 50 = 1442 half-hours; without 25 Oct (50) it is
    1392 = 96.5 %. Figures show (floor is 80 %), both columns on the same 29 days.
    """
    gap = set(core.day_slots(date(2026, 10, 25)))
    imp, exp = _profile(date(2026, 9, 27), 30, skip=gap)
    res = core.compare(imp, exp, _books(), strategy_switch=date(2026, 10, 20),
                       now=datetime(2026, 10, 28, 12, tzinfo=UTC))
    assert (res["window_start"], res["window_end"]) == ("2026-09-27", "2026-10-26")
    assert res["expected_slots"] == 1442 and res["priced_slots"] == 1392
    assert res["completeness_pct"] == 96.5
    assert res["ok"] and res["partial"] and res["status"] == "ok"
    assert res["missing_days"] == ["2026-10-25"] and res["days_with_data"] == 29
    assert res["agile"]["import_kwh"] == pytest.approx(1392 * 0.5)
    assert res["agile"]["import_kwh"] == res["flux"]["import_kwh"]
    # standing charge only for the 29 days with data: 29*53p and 29*52p
    assert res["agile"]["standing_gbp"] == pytest.approx(29 * 0.53)
    assert res["flux"]["standing_gbp"] == pytest.approx(29 * 0.52)
    assert res["cheaper"] in ("agile", "flux")
    assert res["per_month_gbp"] == pytest.approx(res["difference_gbp"] * 30.4375 / 29, abs=0.01)
    bs = res["by_strategy"]
    assert bs["agile_strategy"]["days"] + bs["flux_strategy"]["days"] == 29
    st = app.build_states(res, datetime(2026, 10, 28, 6, tzinfo=UTC))
    assert st[app.S_AGILE][0] != "unknown" and st[app.S_FLUX][0] != "unknown"
    m = st[app.S_MAIN][1]
    assert m["partial"] is True and m["missing_days_text"] == "25 Oct" and m["days_with_data"] == 29


def test_exactly_at_the_floor_is_ok_just_below_is_not():
    imp, exp = _profile(date(2026, 9, 20), 30)
    # 6 days out of 30 = 80.0 % exactly -> ok; 7 days -> 76.7 % -> incomplete
    def hole(n):
        h = set()
        for i in range(n):
            h |= set(core.day_slots(date(2026, 10, 1 + i)))
        return h
    i6, e6 = _profile(date(2026, 9, 20), 30, skip=hole(6))
    assert core.compare(i6, e6, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))["ok"]
    i7, e7 = _profile(date(2026, 9, 20), 30, skip=hole(7))
    assert not core.compare(i7, e7, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))["ok"]


# ------------------------------------------------------------- card ----
def _render_card(states_map, attrs_map):
    jinja2 = pytest.importorskip("jinja2")
    from types import SimpleNamespace

    class States:
        def __init__(self):
            self.sensor = SimpleNamespace(**{k.split(".", 1)[1]: SimpleNamespace(attributes=v)
                                             for k, v in attrs_map.items()})

        def __call__(self, e):
            return states_map[e]

    env = jinja2.Environment()
    src = (Path(__file__).resolve().parents[1] / "dashboard" / "tariff_compare_card.md.j2").read_text()
    return env.from_string(src).render(
        states=States(),
        state_attr=lambda e, a: attrs_map[e].get(a),
        as_datetime=lambda v: datetime.fromisoformat(v) if v else None)


def _card_for(res):
    st = app.build_states(res, datetime(2026, 10, 28, 6, tzinfo=UTC))
    return _render_card({k: v[0] for k, v in st.items()}, {k: v[1] for k, v in st.items()})


def test_card_partial_is_short_and_has_one_coverage_line():
    gap = set(core.day_slots(date(2026, 10, 25)))
    imp, exp = _profile(date(2026, 9, 27), 30, skip=gap)
    res = core.compare(imp, exp, _books(), strategy_switch=date(2026, 10, 20),
                       now=datetime(2026, 10, 28, 12, tzinfo=UTC))
    txt = _card_for(res)
    assert "Not enough" not in txt and "Net cost" in txt
    assert txt.count("96.5%") == 1 and "no meter data for 25 Oct" in txt
    assert "27 Sep to 26 Oct" in txt
    assert "\n\n📊" in txt                    # blank line before the coverage line
    assert len(txt) < 2000


def test_card_complete_and_incomplete():
    imp, exp = _profile(date(2026, 9, 20), 30)
    txt = _card_for(core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC)))
    assert "All half-hours in" in txt and "Based on" not in txt
    holes = set()
    for i in range(2, 9):
        holes |= set(core.day_slots(date(2026, 10, i)))
    imp, exp = _profile(date(2026, 9, 20), 30, skip=holes)
    txt = _card_for(core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC)))
    assert "Not enough meter data" in txt and "Net cost" not in txt


def test_stale_when_meter_data_old():
    imp, exp = _profile(date(2026, 9, 1), 30)             # ends 30 Sep
    res = core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert res["status"] == "stale" and res["data_age_days"] == 21


def test_flux_band_change_detected_once_and_split_by_strategy():
    imp, exp = _profile(date(2026, 9, 20), 30)
    old = flux_book(14.75, 24.58, 34.41)
    new = flux_book(16.34, 27.06, 37.78)
    cut = core.parse_ts("2026-10-18T23:00:00Z")
    fi = core.RateBook([r for r in (
        [{"valid_from": f.isoformat(), "valid_to": (to.isoformat() if to else None), "value_inc_vat": v,
          "value_exc_vat": v} for f, to, v, _ in old.rows if f < cut] +
        [{"valid_from": f.isoformat(), "valid_to": (to.isoformat() if to else None), "value_inc_vat": v,
          "value_exc_vat": v} for f, to, v, _ in new.rows if f >= cut])])
    res = core.compare(imp, exp, _books(flux_import=fi), strategy_switch=date(2026, 10, 20),
                       now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    rate_changes = [c for c in res["price_changes"] if c["what"] == "unit rates"]
    assert rate_changes == [{"product": "Flux import", "what": "unit rates", "from_date": "2026-10-19",
                             "old_p": [14.75, 24.58, 34.41], "new_p": [16.34, 27.06, 37.78]}]
    assert res["price_changed"]
    assert res["by_strategy"] is None          # window ends 19 Oct, before the 20 Oct switch


def test_split_by_strategy_sums_to_total():
    imp, exp = _profile(date(2026, 9, 23), 30)  # 23 Sep .. 22 Oct
    res = core.compare(imp, exp, _books(), strategy_switch=date(2026, 10, 20),
                       now=datetime(2026, 10, 24, 12, tzinfo=UTC))
    bs = res["by_strategy"]
    assert (bs["agile_strategy"]["days"], bs["flux_strategy"]["days"]) == (27, 3)
    assert bs["agile_strategy"]["to"] == "2026-10-19" and bs["flux_strategy"]["from"] == "2026-10-20"
    assert bs["agile_strategy"]["agile_net_gbp"] + bs["flux_strategy"]["agile_net_gbp"] == \
        pytest.approx(res["agile"]["net_gbp"], abs=0.011)
    assert bs["agile_strategy"]["flux_net_gbp"] + bs["flux_strategy"]["flux_net_gbp"] == \
        pytest.approx(res["flux"]["net_gbp"], abs=0.011)


def test_vat_change_flagged_on_agile():
    vat = core.RateBook(rows(("2026-01-01T00:00:00Z", "2026-09-30T23:00:00Z", 21.0, 20.0),
                             ("2026-09-30T23:00:00Z", None, 20.0, 20.0)))
    days = [date(2026, 9, 29) + timedelta(days=i) for i in range(4)]
    ch = core.detect_changes("Agile import", vat, None, days, fixed_bands=False)
    assert ch == [{"product": "Agile import", "what": "VAT on unit rates", "from_date": "2026-10-01",
                   "old_p": "5%", "new_p": "0%"}]
    # on a fixed-band product the same VAT cut is not also reported as a band change
    assert core.detect_changes("Flux import", vat, None, days, fixed_bands=True) == ch[:0] + [
        {**ch[0], "product": "Flux import"}]


def test_no_false_band_change_on_clock_change_day():
    fi = flux_book(16.34, 27.06, 37.78)
    days = [date(2026, 10, 23) + timedelta(days=i) for i in range(5)]  # 25 Oct inside
    assert core.detect_changes("Flux import", fi, None, days, fixed_bands=True) == []


# -------------------------------------------------------- API plumbing ----
def test_fetch_rows_follows_pages_and_resolves_agile():
    pages = {
        "first": {"results": [{"a": 1}], "next": "second"},
        "second": {"results": [{"a": 2}], "next": None},
    }
    calls = []

    def get(url):
        calls.append(url)
        return pages["first"] if "page_size" in url else pages[url]
    assert app.fetch_rows("https://x/rates/", get=get) == [{"a": 1}, {"a": 2}]
    listing = {"results": [
        {"code": "AGILE-OUTGOING-19-05-13", "direction": "EXPORT", "available_from": "2018-01-01", "available_to": None},
        {"code": "AGILE-23-12-06", "direction": "IMPORT", "available_from": "2023-12-06", "available_to": "2024-10-01"},
        {"code": "AGILE-24-10-01", "direction": "IMPORT", "available_from": "2024-10-01T00:00:00+01:00", "available_to": None},
        {"code": "FLUX-IMPORT-23-02-14", "direction": "IMPORT", "available_from": "2023-02-14", "available_to": None},
    ]}
    assert app.resolve_agile_import(get=lambda u: listing) == "AGILE-24-10-01"


def test_store_round_trip_prunes_old(tmp_path):
    now = datetime(2026, 10, 21, 6, tzinfo=UTC)
    old = datetime(2026, 7, 1, tzinfo=UTC)
    recent = datetime(2026, 10, 19, 0, 30, tzinfo=UTC)
    p = tmp_path / "s.json"
    app.save_store(p, {old: 1.0, recent: 2.0}, {recent: 0.5}, {"ok": True}, 75, now)
    st = app.load_store(p)
    assert st["import"] == {recent: 2.0} and st["export"] == {recent: 0.5} and st["result"] == {"ok": True}


def test_build_states_ok_shape():
    imp, exp = _profile(date(2026, 9, 20), 30)
    res = core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    st = app.build_states(res, datetime(2026, 10, 21, 5, tzinfo=UTC))
    assert st[app.S_AGILE][0] == pytest.approx(138.30)
    assert st[app.S_FLUX][0] == pytest.approx(191.82)
    assert st[app.S_MAIN][0] == "Agile"
    a = st[app.S_MAIN][1]
    assert a["difference_gbp"] == pytest.approx(53.52) and a["completeness_pct"] == 100.0
    assert a["updated_text"] == "21 Oct 06:00"
    assert st[app.S_AGILE][1]["unit_of_measurement"] == "GBP"


def test_price_change_short_groups_by_day():
    ch = [{"product": "Agile import", "what": "VAT on unit rates", "from_date": "2026-10-01"},
          {"product": "Flux import", "what": "VAT on unit rates", "from_date": "2026-10-01"},
          {"product": "Flux import", "what": "unit rates", "from_date": "2026-10-19"},
          {"product": "Flux import", "what": "standing charge", "from_date": "2026-10-19"}]
    assert app.price_change_short(ch) == "1 Oct VAT · 19 Oct rates, standing charge"
    assert app.price_change_short([]) == ""
