"""D25 sized split-sell — sell overflow tonight, hold the rest. No HA."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


surplus = _load("live_surplus", HERE / "live_surplus.py")


def slot(start: str, rate: float, end: str | None = None) -> dict:
    if end is None:
        h, m = [int(x) for x in start.split(":")]
        mins = h * 60 + m + 30
        end = f"{mins // 60:02d}:{mins % 60:02d}"
    return {"gbp_per_kwh": rate, "start": start, "end": end}


def peak_slots(rate: float = 0.224) -> list[dict]:
    return [
        slot("16:00", rate),
        slot("16:30", rate),
        slot("17:00", rate),
        slot("17:30", rate),
        slot("18:00", rate),
        slot("18:30", rate),
    ]


def thin_evening() -> list[dict]:
    return [slot("20:00", 0.15), slot("20:30", 0.16), slot("21:00", 0.14)]


def test_hold_when_spare_fits_pipe():
    split = surplus.evaluate_split_sell(
        d19_candidate=True,
        spare_kwh=3.2,
        spill_tomorrow_kwh=0.0,
        p_export_kw=3.6,
        export_remaining=peak_slots(),
        today_peak_avg_gbp=0.224,
        min_sell_b_gbp=0.08,
    )
    assert split["prefer_split_sell"] is False, split
    assert split["sell_tonight_kwh"] == 0, split
    assert split["peak_pipe_kwh"] == 10.8
    assert split["undeliverable_kwh"] == 0


def test_spill_sizes_tonight_slice():
    split = surplus.evaluate_split_sell(
        d19_candidate=True,
        spare_kwh=8.0,
        spill_tomorrow_kwh=2.0,
        p_export_kw=3.6,
        export_remaining=peak_slots(),
        today_peak_avg_gbp=0.224,
        min_sell_b_gbp=0.08,
    )
    assert split["prefer_split_sell"] is True, split
    assert abs(split["sell_tonight_kwh"] - 2.0) < 1e-6, split
    assert split["must_sell_kwh"] == 2.0


def test_undeliverable_tail_when_spare_exceeds_pipe():
    split = surplus.evaluate_split_sell(
        d19_candidate=True,
        spare_kwh=15.0,
        spill_tomorrow_kwh=0.0,
        p_export_kw=3.6,
        export_remaining=peak_slots(),
        today_peak_avg_gbp=0.224,
        min_sell_b_gbp=0.08,
    )
    assert split["prefer_split_sell"] is True, split
    assert abs(split["peak_pipe_kwh"] - 10.8) < 1e-6
    assert abs(split["undeliverable_kwh"] - 4.2) < 1e-6, split
    assert abs(split["sell_tonight_kwh"] - 4.2) < 1e-6, split


def test_thin_leftover_slots_unused():
    split = surplus.evaluate_split_sell(
        d19_candidate=True,
        spare_kwh=8.0,
        spill_tomorrow_kwh=2.0,
        p_export_kw=3.6,
        export_remaining=thin_evening(),
        today_peak_avg_gbp=0.224,
        min_sell_b_gbp=0.08,
    )
    assert split["prefer_split_sell"] is False, split
    assert split["sell_tonight_kwh"] == 0, split
    assert split["good_slots_n"] == 0
    assert "no_good_remaining_slots" in split["reason"]


def test_d18_wins():
    split = surplus.evaluate_split_sell(
        d19_candidate=True,
        prefer_negative_arbitrage=True,
        spare_kwh=15.0,
        spill_tomorrow_kwh=2.0,
        p_export_kw=3.6,
        export_remaining=peak_slots(),
        today_peak_avg_gbp=0.224,
    )
    assert split["prefer_split_sell"] is False
    assert "d18_wins" in split["reason"]


def test_not_d19_candidate():
    split = surplus.evaluate_split_sell(
        d19_candidate=False,
        spare_kwh=15.0,
        spill_tomorrow_kwh=2.0,
        p_export_kw=3.6,
        export_remaining=peak_slots(),
        today_peak_avg_gbp=0.224,
    )
    assert split["prefer_split_sell"] is False


def test_p_unknown_fail_closed():
    split = surplus.evaluate_split_sell(
        d19_candidate=True,
        spare_kwh=15.0,
        spill_tomorrow_kwh=2.0,
        p_export_kw=None,
        export_remaining=peak_slots(),
        today_peak_avg_gbp=0.224,
    )
    assert split["prefer_split_sell"] is False
    assert split["peak_pipe_kwh"] is None
    assert "export_power_unknown" in split["reason"]


def test_tiny_must_sell_ignored():
    split = surplus.evaluate_split_sell(
        d19_candidate=True,
        spare_kwh=8.0,
        spill_tomorrow_kwh=0.3,
        p_export_kw=3.6,
        export_remaining=peak_slots(),
        today_peak_avg_gbp=0.224,
    )
    assert split["prefer_split_sell"] is False
    assert split["sell_tonight_kwh"] == 0


def test_spill_force_no_longer_kills_d19():
    today = peak_slots(0.18)
    tom = peak_slots(0.24)
    fwd = surplus.evaluate_forward_export(
        export_past_slots=today,
        export_today_all_slots=today,
        export_tomorrow_slots=tom,
        horizon_ok=True,
        spill_tomorrow_kwh=2.0,
        headroom_tight=True,
        spill_risk=True,
        spare_kwh=10.8,
        p_export_kw=3.6,
        export_remaining=today,
        min_sell_b_gbp=0.08,
    )
    assert fwd["d19_candidate"] is True
    assert fwd["prefer_hold_for_better_export"] is True
    assert fwd["spill_force_sell"] is True
    assert fwd["reason"] == "hold_for_tomorrow_export"


def test_apply_composes_split_over_hold():
    sur = {
        "pv_balance": {
            "horizon_ok": True,
            "sellable_surplus_kwh": 15.0,
            "soc_spare_kwh": 15.0,
            "spill_tomorrow_kwh": 0.0,
            "headroom_tight": False,
            "spill_risk": False,
        },
        "any_surplus_clears": True,
        "prefer_export_surplus": True,
        "prefer_negative_arbitrage": False,
        "tranches": {"min_export_rate_surplus": 0.08},
    }
    today = peak_slots(0.22)
    tom = peak_slots(0.26)
    surplus.apply_d19_d25_to_surplus(
        sur,
        export_past=today,
        export_today_all=today,
        export_tomorrow=tom,
        export_remaining=today,
        p_export_kw=3.6,
    )
    assert sur["prefer_split_sell"] is True
    assert sur["prefer_hold_for_better_export"] is False
    assert sur["prefer_export_surplus"] is True
    assert sur["recommended_mode_hint"] == "split_sell_tonight"
    assert abs(sur["sell_tonight_kwh"] - 4.2) < 1e-6


def test_apply_hold_when_no_overflow():
    sur = {
        "pv_balance": {
            "horizon_ok": True,
            "sellable_surplus_kwh": 3.2,
            "soc_spare_kwh": 3.2,
            "spill_tomorrow_kwh": 0.0,
            "headroom_tight": False,
            "spill_risk": False,
        },
        "any_surplus_clears": True,
        "prefer_export_surplus": True,
        "prefer_negative_arbitrage": False,
        "tranches": {"min_export_rate_surplus": 0.08},
    }
    today = peak_slots(0.22)
    tom = peak_slots(0.26)
    surplus.apply_d19_d25_to_surplus(
        sur,
        export_past=today,
        export_today_all=today,
        export_tomorrow=tom,
        export_remaining=today,
        p_export_kw=3.6,
    )
    assert sur["prefer_split_sell"] is False
    assert sur["prefer_hold_for_better_export"] is True
    assert sur["prefer_export_surplus"] is False
    assert sur["recommended_mode_hint"] == "hold_for_tomorrow_export"
    assert sur["sell_tonight_kwh"] == 0


def test_apply_hold_when_only_thin_slots():
    sur = {
        "pv_balance": {
            "horizon_ok": True,
            "sellable_surplus_kwh": 8.0,
            "soc_spare_kwh": 8.0,
            "spill_tomorrow_kwh": 2.0,
            "headroom_tight": True,
            "spill_risk": True,
        },
        "any_surplus_clears": True,
        "prefer_export_surplus": True,
        "prefer_negative_arbitrage": False,
        "tranches": {"min_export_rate_surplus": 0.08},
    }
    today = peak_slots(0.22)
    tom = peak_slots(0.26)
    surplus.apply_d19_d25_to_surplus(
        sur,
        export_past=today,
        export_today_all=today,
        export_tomorrow=tom,
        export_remaining=thin_evening(),
        p_export_kw=3.6,
    )
    assert sur["prefer_split_sell"] is False
    assert sur["prefer_hold_for_better_export"] is True
    assert sur["recommended_mode_hint"] == "hold_for_tomorrow_export"


def test_why_mentions_hold_the_rest():
    split = {
        "sell_tonight_kwh": 2.0,
        "spill_tomorrow_kwh": 2.0,
        "undeliverable_kwh": 0.0,
        "good_floor_gbp": 0.224,
        "peak_pipe_kwh": 10.8,
    }
    fwd = {"export_max_tomorrow_gbp": 0.264, "export_avg_past_gbp": 0.224}
    why = surplus.format_split_why(split, fwd)
    assert "Sell ~2.0 kWh tonight" in why
    assert "hold the rest" in why
    assert "26.4p" in why
    assert "22.4p" in why


if __name__ == "__main__":
    test_hold_when_spare_fits_pipe()
    test_spill_sizes_tonight_slice()
    test_undeliverable_tail_when_spare_exceeds_pipe()
    test_thin_leftover_slots_unused()
    test_d18_wins()
    test_not_d19_candidate()
    test_p_unknown_fail_closed()
    test_tiny_must_sell_ignored()
    test_spill_force_no_longer_kills_d19()
    test_apply_composes_split_over_hold()
    test_apply_hold_when_no_overflow()
    test_apply_hold_when_only_thin_slots()
    test_why_mentions_hold_the_rest()
    print("D25 split-sell tests OK")
