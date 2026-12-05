"""Octopus Costs forecast-history table: dates, markdown, shortage vs arb."""

from datetime import date, timedelta

import live_forecast_accuracy as fa


def test_ordinal_dates():
    assert fa.format_day_label("2026-08-08", long=True) == "8th of August"
    assert fa.format_day_label("2026-08-01", long=True) == "1st of August"
    assert fa.format_day_label("2026-08-02", long=True) == "2nd of August"
    assert fa.format_day_label("2026-08-03", long=True) == "3rd of August"
    assert fa.format_day_label("2026-08-11", long=True) == "11th of August"
    assert fa.format_day_label("2026-08-16", long=False) == "16th Aug"


def test_arbitrage_import_is_not_shortage():
    sh, em, bb = fa.energy_flags(
        {
            "bought_kwh": 21.7,
            "plan_charge_kwh": 0.0,
            "sold_kwh": 18.9,
            "batt_charge_kwh": 30.7,
        }
    )
    assert bb == 21.7
    assert not sh
    assert not em


def test_battery_charge_absorbs_import():
    sh, em, bb = fa.energy_flags(
        {"bought_kwh": 6.0, "plan_charge_kwh": 0.0, "batt_charge_kwh": 15.0}
    )
    assert bb == 6.0
    assert not sh


def test_genuine_hole_is_shortage():
    sh, em, bb = fa.energy_flags(
        {"bought_kwh": 6.7, "plan_charge_kwh": 0.0, "batt_charge_kwh": 0.4}
    )
    assert bb == 6.7
    assert sh and em


def test_history_is_markdown_not_html():
    today = date(2026, 8, 17)
    rec = {
        "date": "2026-08-16",
        "load_forecast_kwh": 11.09,
        "load_actual_kwh": 11.2,
        "load_accuracy_pct": 99.0,
        "pv_forecast_dampened_kwh": 11.61,
        "pv_actual_kwh": 11.1,
        "pv_accuracy_pct": 95.6,
        "sold_kwh": 4.0,
        "bought_kwh": 11.7,
        "batt_charge_kwh": 15.2,
        "batt_discharge_kwh": 8.1,
        "plan_mode": "export",
        "plan_export_kwh": 4.7,
        "plan_charge_kwh": 4.0,
    }
    row = fa.history_row(rec)
    assert row["date_label"] == "16th of August"
    assert row["shortage"] is False
    assert row["buyback_kwh"] == 7.7
    html = fa.format_history_html([row])
    assert "<style>" not in html
    assert "style=" not in html
    assert "<ha-alert" not in html
    assert "16th of August" in html
    assert "🟢" in html
    assert "Load and PV" in html
    assert "Load remaining 16:05" in html
    line = fa.format_accuracy_line(
        {"days": {rec["date"]: rec}},
        today=today,
    )
    assert "16th of August (yesterday)" in line
    assert "\n" in line


def test_accuracy_line_one_row_per_day():
    today = date(2026, 8, 17)
    led = {"days": {}}
    for i, (ld, pv) in enumerate(((99.0, 95.6), (91.2, 65.8))):
        d = (today - timedelta(days=1 + i)).isoformat()
        led["days"][d] = {
            "date": d,
            "load_accuracy_pct": ld,
            "pv_accuracy_pct": pv,
            "pv_actual_kwh": 11.1,
            "pv_forecast_dampened_kwh": 11.6,
            "pv_forecast_raw_kwh": 19.3,
        }
    line = fa.format_accuracy_line(led, today=today)
    rows = [r for r in line.splitlines() if r and not r.startswith("Accuracy")]
    assert len(rows) == 2
    assert rows[0].startswith("16th of August")


def test_remaining_and_clear_sky_scoring():
    today = date(2026, 8, 17)
    rec = {
        "date": "2026-08-16",
        "load_forecast_kwh": 12.0,
        "load_actual_kwh": 12.0,
        "load_fc_1605_remaining_kwh": 4.0,
        "load_used_1605_kwh": 8.0,
        "pv_forecast_dampened_kwh": 10.0,
        "pv_actual_kwh": 10.0,
        "pv_p50_kwh": 12.0,
        "pv_p10_kwh": 10.0,
        "pv_p90_kwh": 13.0,
    }
    led = {"days": {"2026-08-16": rec}}
    n = fa.settle_actuals(
        led,
        load_by_day={"2026-08-16": 12.0},
        pv_by_day={"2026-08-16": 10.0},
        today=today,
    )
    assert n >= 1
    row = led["days"]["2026-08-16"]
    assert row["load_remaining_actual_kwh"] == 4.0
    assert row["load_remaining_accuracy_pct"] == 100.0
    assert row["pv_clear_sky"] is True
    assert row["pv_clear_accuracy_pct"] == 100.0
    html = fa.format_history_html([fa.history_row(row)])
    assert "Load remaining 16:05" in html
    assert "☀" in html
    line = fa.format_accuracy_line(led, today=today)
    assert "load remaining 100%" in line
    assert "PV clear-sky 100%" in line


def test_remaining_skipped_without_used():
    rec = {
        "date": "2026-08-16",
        "load_forecast_kwh": 12.0,
        "load_actual_kwh": 12.0,
        "load_fc_1605_remaining_kwh": 4.0,
    }
    fa._settle_remaining_load(rec)
    assert rec.get("load_remaining_accuracy_pct") is None


if __name__ == "__main__":
    test_ordinal_dates()
    test_arbitrage_import_is_not_shortage()
    test_battery_charge_absorbs_import()
    test_genuine_hole_is_shortage()
    test_history_is_markdown_not_html()
    test_accuracy_line_one_row_per_day()
    test_remaining_and_clear_sky_scoring()
    test_remaining_skipped_without_used()
    print("ok")
