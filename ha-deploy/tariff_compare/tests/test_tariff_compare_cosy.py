"""Agile vs Cosy column (12 Nov 2026): Cosy import + the same Agile Outgoing export."""
import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parent))
from datetime import date, datetime, timedelta, timezone

import pytest

from test_tariff_compare import _books, _profile, app, core, flat

UTC = timezone.utc
TZ = core.TZ


def cosy_book(cheap, std, peak):
    out = []
    d = date(2026, 9, 1)
    while d <= date(2026, 11, 30):
        for t in core.day_slots(d):
            h = t.astimezone(TZ).hour
            v = cheap if (4 <= h < 7 or 13 <= h < 16 or h >= 22) else peak if 16 <= h < 19 else std
            out.append({"valid_from": t.isoformat(), "valid_to": (t + core.HH).isoformat(),
                        "value_inc_vat": v, "value_exc_vat": v})
        d += timedelta(days=1)
    return core.RateBook(out)


def test_cosy_flat_profile_by_hand():
    """0.5 kWh import / 0.1 kWh export every half-hour, 30 days.
    Cosy per day: 16 cheap slots*0.5*14 + 6 peak*0.5*43 + 26 std*0.5*29 = 112+129+377 = 618p
    30 days: £185.40; export at Agile Outgoing 144*15p = £21.60; SC 30*52.21p = £15.663
    net = 185.40 - 21.60 + 15.663 = £179.463. Agile net £138.30 -> Agile cheaper by £41.16."""
    imp, exp = _profile(date(2026, 9, 20), 30)
    books = _books(cosy_import=cosy_book(14.0, 29.0, 43.0), cosy_import_sc=flat(52.21))
    res = core.compare(imp, exp, books, now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert res["cosy"]["import_gbp"] == pytest.approx(185.40)
    assert res["cosy"]["export_gbp"] == pytest.approx(21.60)          # same as Agile column
    assert res["cosy"]["export_gbp"] == res["agile"]["export_gbp"]
    assert res["cosy"]["net_gbp"] == pytest.approx(179.46)
    assert res["cosy_cheaper"] == "agile"
    assert res["cosy_difference_gbp"] == pytest.approx(41.16)
    st = app.build_states(res, datetime(2026, 10, 21, 5, tzinfo=UTC))
    assert st[app.S_COSY][0] == pytest.approx(179.46)
    assert st[app.S_VS_COSY][0] == "Agile"
    assert st[app.S_VS_COSY][1]["cosy_net_gbp"] == pytest.approx(179.46)
    # Flux columns unchanged by the Cosy column.
    assert st[app.S_FLUX][0] == pytest.approx(191.82)
    assert st[app.S_MAIN][0] == "Agile"


def test_no_cosy_book_no_cosy_keys():
    imp, exp = _profile(date(2026, 9, 20), 30)
    res = core.compare(imp, exp, _books(), now=datetime(2026, 10, 21, 12, tzinfo=UTC))
    assert "cosy" not in res
    st = app.build_states(res, datetime(2026, 10, 21, 5, tzinfo=UTC))
    assert app.S_COSY not in st and app.S_VS_COSY not in st
