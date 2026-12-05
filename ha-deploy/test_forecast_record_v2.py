"""Audit fix 3 (13 Nov 2026): v2 plans record forecasts again, and the archive
backfill reads v2 archives (facts_summary.load) for missing recent days."""
import json
from datetime import date
from pathlib import Path

import live_forecast_accuracy as fa
import test_v2_dispatcher as td  # reuses its loader for live_v2

v2 = td.v2


def _v2_archive(path: Path, saved_at: str, today_kwh: float, tom_kwh: float) -> None:
    path.write_text(json.dumps({
        "saved_at": saved_at, "architecture": "v2",
        "facts_summary": {"load": {"full_day_today_kwh": today_kwh, "tomorrow_kwh": tom_kwh,
                                   "accuracy_raw_full_day_today_kwh": today_kwh - 3,
                                   "accuracy_raw_tomorrow_kwh": tom_kwh - 3},
                          "pv": {"tomorrow_kwh": None}},
    }), encoding="utf-8")


def test_v2_archive_load_is_read():
    d, fc = fa.forecasts_from_archive({
        "saved_at": "2026-11-12T20:05:00+00:00",
        "facts_summary": {"load": {"full_day_today_kwh": 40.0, "tomorrow_kwh": 45.0,
                                   "accuracy_raw_tomorrow_kwh": 41.0}}})
    assert d == date(2026, 11, 12)
    assert fc["load_today"] == 40.0 and fc["load_tomorrow"] == 45.0
    assert fc["load_tomorrow_raw"] == 41.0 and fc["load_today_raw"] == 40.0
    assert fc["pv_tomorrow_raw"] is None


def test_missing_days_and_archive_dates():
    ledger = {"days": {"2026-11-12": {"load_forecast_kwh": 30.0}, "2026-11-11": {"load_actual_kwh": 33.0}}}
    gap = fa.missing_load_forecast_days(ledger, today=date(2026, 11, 13), lookback=3)
    assert gap == ["2026-11-11", "2026-11-10"]
    assert fa.archive_dates_for(gap) == {"2026-11-11", "2026-11-10", "2026-11-09"}


def test_backfill_fills_gap_from_v2_archives_only_for_wanted_dates(tmp_path):
    _v2_archive(tmp_path / "plan_2026-11-10_200500_v2.json", "2026-11-10T20:05:00+00:00", 30.0, 38.0)
    _v2_archive(tmp_path / "plan_2026-11-11_090000_v2.json", "2026-11-11T09:00:00+00:00", 36.0, 41.0)
    _v2_archive(tmp_path / "plan_2026-11-01_090000_v2.json", "2026-11-01T09:00:00+00:00", 99.0, 99.0)
    ledger = {"days": {"2026-11-11": {"load_actual_kwh": 33.5}}}
    n = fa.bootstrap_from_archives(ledger, history_dir=tmp_path, only_dates={"2026-11-10", "2026-11-11"})
    rec = ledger["days"]["2026-11-11"]
    assert n >= 1
    assert rec["load_forecast_kwh"] == 38.0                 # prior-evening forecast wins
    assert rec["load_forecast_source"] == "prior_evening"
    assert rec["load_forecast_raw_kwh"] == 35.0
    assert "2026-11-02" not in ledger["days"]               # 1 Nov archive was not read


def test_record_plan_forecasts_calls_planner_and_never_raises():
    seen = []

    class Hass:
        def _record_forecast_accuracy(self, ctx):
            seen.append(ctx)

        def log(self, *a, **k):
            pass

    assert v2.record_plan_forecasts(Hass(), {"x": 1}) is True and seen == [{"x": 1}]

    class Boom(Hass):
        def _record_forecast_accuracy(self, ctx):
            raise OSError("disk")

    assert v2.record_plan_forecasts(Boom(), {}) is False
    assert v2.record_plan_forecasts(object(), {}) is False


def test_run_v2_plan_records_after_build_context():
    src = Path(__file__).resolve().parent.joinpath("live_v2.py").read_text(encoding="utf-8")
    body = src.split("def run_v2_plan", 1)[1]
    assert body.index("hass.build_context()") < body.index("record_plan_forecasts(hass, ctx)") < body.index("_decide(hass")


def test_pv_scale_ignores_load_only_days():
    days = {}
    for i in range(1, 15):  # 14 recent load-only days (no PV forecast)
        d = date(2026, 11, 13).toordinal() - i
        days[date.fromordinal(d).isoformat()] = {"load_forecast_kwh": 30.0, "load_actual_kwh": 33.0,
                                                 "load_accuracy_pct": 90.0}
    for i in range(20, 28):  # 8 older days with PV forecast + actual (ratio 0.6)
        d = date.fromordinal(date(2026, 11, 13).toordinal() - i).isoformat()
        days[d] = {"pv_forecast_raw_kwh": 10.0, "pv_actual_kwh": 6.0, "pv_accuracy_pct": 60.0}
    roll = fa.compute_rolling({"days": days}, today=date(2026, 11, 13))
    assert roll["pv_ratio_n"] == 8 and roll["pv_scale"] == 0.6
