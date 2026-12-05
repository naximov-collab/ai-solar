from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import stored_cost_core as core
from stored_cost_core import StoredCostPool, SlotAccumulator, Tick

TZ = ZoneInfo("Europe/London")


def pool(**kw):
    kw.setdefault("eta_charge", 1.0)
    return StoredCostPool(**kw)


# ---------------------------------------------------------------- seeding
def test_seed_default_20p():
    p = pool()
    p.seed(0.5 * 32.0, when="2026-10-17T09:00:00+01:00")
    assert p.s.stored_kwh == 16.0
    assert p.s.total_cost_p == pytest.approx(320.0)
    assert p.avg_p == pytest.approx(20.0)
    assert p.s.seeded and p.s.seed_price_p == 20.0


def test_seed_price_configurable_and_then_blends():
    p = pool(seed_price_p=12.5)
    p.seed(10.0)
    assert p.avg_p == pytest.approx(12.5)
    p.charge(10.0, 0.0, 30.0)          # 10 kWh free PV
    assert p.avg_p == pytest.approx(6.25)


def test_seed_negative_soc_clamps_to_zero():
    p = pool()
    p.seed(-1.0)
    assert p.s.stored_kwh == 0.0 and p.avg_p is None


# ---------------------------------------------------------------- charge
def test_pv_charge_costs_nothing():
    p = pool()
    p.charge(5.0, 0.0, 35.0)
    assert p.s.total_cost_p == 0.0 and p.avg_p == 0.0
    assert p.s.pv_kwh_in == 5.0 and p.s.grid_kwh_in == 0.0


def test_grid_charge_with_efficiency():
    p = StoredCostPool(eta_charge=0.95)
    p.charge(9.5, 9.5, 10.0)           # 9.5 kWh into cells needs 10 kWh AC
    assert p.s.grid_ac_kwh_bought == pytest.approx(10.0)
    assert p.s.total_cost_p == pytest.approx(100.0)
    assert p.avg_p == pytest.approx(10.0 / 0.95)


def test_negative_price_makes_pool_negative():
    p = pool()
    p.charge(4.0, 4.0, -5.0)
    assert p.s.total_cost_p == pytest.approx(-20.0)
    assert p.avg_p == pytest.approx(-5.0)
    p.charge(4.0, 0.0, 99.0)           # PV dilutes toward 0, stays negative
    assert p.avg_p == pytest.approx(-2.5)


def test_mixed_pv_grid_single_interval():
    p = pool()
    p.charge(3.0, 1.0, 24.0)           # 1 kWh grid at 24p, 2 kWh PV
    assert p.s.total_cost_p == pytest.approx(24.0)
    assert p.avg_p == pytest.approx(8.0)
    assert p.s.grid_kwh_in == 1.0 and p.s.pv_kwh_in == 2.0


def test_grid_share_clipped_to_charge():
    p = pool()
    p.charge(1.0, 5.0, 10.0)
    assert p.s.grid_kwh_in == 1.0 and p.s.total_cost_p == pytest.approx(10.0)


# ---------------------------------------------------------------- discharge
def test_discharge_keeps_average():
    p = pool()
    p.charge(10.0, 10.0, 15.0)
    p.charge(10.0, 0.0, 15.0)
    removed = p.discharge(5.0)
    assert removed == pytest.approx(5 * 7.5)
    assert p.avg_p == pytest.approx(7.5)
    assert p.s.stored_kwh == pytest.approx(15.0)


def test_discharge_beyond_pool_empties_and_flags():
    p = pool()
    p.charge(2.0, 2.0, 10.0)
    p.discharge(3.0)
    assert p.s.stored_kwh == 0.0 and p.s.total_cost_p == 0.0
    assert p.s.untracked_out_kwh == pytest.approx(1.0)
    assert p.avg_p is None


def test_weighted_average_sequence():
    p = pool()
    p.charge(10, 10, 7.0)      # 70p
    p.discharge(4)             # -28p -> 6 kWh, 42p
    p.charge(6, 6, 20.0)       # +120p -> 12 kWh, 162p
    assert p.avg_p == pytest.approx(13.5)


# ---------------------------------------------------------------- reconcile
def test_reconcile_scales_cost_not_average():
    p = pool()
    p.charge(10.0, 10.0, 12.0)
    ch = p.reconcile(9.0)
    assert ch == pytest.approx(-1.0)
    assert p.avg_p == pytest.approx(12.0)
    assert p.s.total_cost_p == pytest.approx(108.0)


def test_reconcile_negative_cost_stays_negative_average():
    p = pool()
    p.charge(4.0, 4.0, -10.0)
    p.reconcile(6.0)
    assert p.avg_p == pytest.approx(-10.0)


def test_reconcile_within_tolerance_does_nothing():
    p = pool()
    p.charge(10, 10, 10)
    assert p.reconcile(10.3, tolerance_kwh=0.4) == 0.0


def test_reconcile_partial_gain():
    p = pool()
    p.charge(10, 10, 10)
    p.reconcile(12.0, tolerance_kwh=0.4, gain=0.5)
    assert p.s.stored_kwh == pytest.approx(11.0) and p.avg_p == pytest.approx(10.0)


def test_reconcile_from_empty_uses_seed_price():
    p = pool(seed_price_p=20.0)
    p.reconcile(5.0)
    assert p.avg_p == pytest.approx(20.0)


def test_round_trip_dict():
    p = pool()
    p.seed(8.0)
    p.charge(2.0, 1.0, -3.0)
    q = StoredCostPool.from_dict(p.to_dict(), eta_charge=1.0)
    assert q.avg_p == pytest.approx(p.avg_p) and q.s == p.s


# ---------------------------------------------------------------- attribution
def test_grid_share_force_charge_no_pv():
    # 5 kWh import, 1 kWh house, 3.8 kWh into battery at eta 0.95
    g = core.grid_share_of_charge(3.8, 5.0, 1.0, 0.0, eta_charge=0.95, eta_inverter=1.0)
    assert g == pytest.approx(3.8)


def test_grid_share_pv_surplus_only():
    g = core.grid_share_of_charge(2.0, 0.0, 1.0, 3.0, eta_inverter=1.0)
    assert g == 0.0


def test_grid_share_pv_plus_grid():
    # pv 2 kWh covers 1 kWh house + 1 kWh battery; grid 2 kWh tops up battery
    g = core.grid_share_of_charge(3.0, 2.0, 1.0, 2.0, eta_charge=1.0, eta_inverter=1.0)
    assert g == pytest.approx(2.0)


def test_grid_share_import_for_house_only():
    # importing 1 kWh for a 3 kWh house while PV 2 kWh charges nothing
    assert core.grid_share_of_charge(0.0, 1.0, 3.0, 2.0) == 0.0
    # PV 2.5 serves the house first; import 1.0 covers the 0.5 shortfall, 0.5 AC is left for the battery
    assert core.grid_share_of_charge(0.5, 1.0, 3.0, 2.5, eta_inverter=1.0) == pytest.approx(0.5 * core.DEFAULT_ETA_CHARGE)
    # import exactly covering the shortfall -> battery charge is PV
    assert core.grid_share_of_charge(0.5, 0.5, 3.0, 2.5, eta_inverter=1.0) == 0.0


# ---------------------------------------------------------------- counters
def test_counter_delta_normal_and_noise():
    assert core.counter_delta(2155.9, 2155.6, 5) == pytest.approx(0.3)
    assert core.counter_delta(2155.58, 2155.6, 5) == 0.0


def test_counter_reset_and_missing():
    assert core.counter_delta(0.4, 2155.6, 5) == pytest.approx(0.4)     # reset to 0 then 0.4
    assert core.counter_delta(900.0, 2155.6, 5) is None                 # drop, implausible
    assert core.counter_delta(None, 2155.6, 5) is None
    assert core.counter_delta(2300.0, 2155.6, 5) is None                # impossible jump


def test_trapezoid():
    assert core.trapezoid_kwh(3.6, 3.6, 10) == pytest.approx(0.01)
    assert core.trapezoid_kwh(3.6, 3.6, 30) is None
    assert core.trapezoid_kwh(None, 1, 10) is None


# ---------------------------------------------------------------- half-hours
def test_split_at_half_hours():
    t0 = datetime(2026, 10, 17, 9, 29, 55, tzinfo=TZ)
    parts = core.split_at_half_hours(t0, t0 + timedelta(seconds=10))
    assert len(parts) == 2
    assert parts[0][1].minute == 30 and parts[0][1].second == 0
    assert (parts[1][1] - parts[1][0]).total_seconds() == 5


def test_price_at_and_gap_mean():
    rates = [
        {"start": "2026-10-17T09:00:00+01:00", "end": "2026-10-17T09:30:00+01:00", "value_inc_vat": 0.10},
        {"start": "2026-10-17T09:30:00+01:00", "end": "2026-10-17T10:00:00+01:00", "value_inc_vat": -0.02},
    ]
    t = datetime(2026, 10, 17, 9, 45, tzinfo=TZ)
    assert core.price_at(t, rates) == pytest.approx(-2.0)
    m = core.time_weighted_price(datetime(2026, 10, 17, 9, 15, tzinfo=TZ),
                                 datetime(2026, 10, 17, 10, 0, tzinfo=TZ), rates)
    assert m == pytest.approx((10 * 15 + -2 * 30) / 45)


# ---------------------------------------------------------------- slot commit
def test_commit_scales_ticks_to_counters_and_keeps_order():
    p = pool()
    p.seed(10.0)                                   # 200p
    s = SlotAccumulator(start="x")
    for _ in range(10):
        s.add(Tick(batt_in=0.1, grid_dc_in=0.1))   # 1.0 kWh integrated, all grid
    info = core.commit_slot(p, s, 5.0, counter_in=1.2, counter_out=None)
    assert info["k_in"] == pytest.approx(1.2)
    assert p.s.stored_kwh == pytest.approx(11.2)
    assert p.s.total_cost_p == pytest.approx(200 + 1.2 * 5.0)


def test_commit_counter_only_after_gap():
    p = pool()
    s = SlotAccumulator(start="gap")
    info = core.commit_slot(p, s, -4.0, counter_in=2.0, counter_out=0.5, counter_grid_dc=2.0)
    assert info["mode"] == "counters"
    assert p.s.stored_kwh == pytest.approx(1.5)
    assert p.avg_p == pytest.approx(-4.0)


def test_commit_ticks_only_when_counters_missing():
    p = pool()
    s = SlotAccumulator(start="x")
    s.add(Tick(batt_in=0.5, grid_dc_in=0.0))
    s.add(Tick(batt_out=0.2))
    info = core.commit_slot(p, s, 30.0, None, None)
    assert info["mode"] == "ticks"
    assert p.s.stored_kwh == pytest.approx(0.3) and p.avg_p == 0.0


def test_commit_counter_sees_energy_ticks_missed():
    p = pool()
    p.seed(5.0)
    s = SlotAccumulator(start="x")
    s.add(Tick(batt_out=0.5))                      # only discharge integrated
    core.commit_slot(p, s, 10.0, counter_in=0.1, counter_out=0.5, counter_grid_dc=0.0)
    assert p.s.stored_kwh == pytest.approx(4.6)


def test_breakeven_sell_price():
    assert core.breakeven_sell_p(19.0, 0.95) == pytest.approx(20.0)
    assert core.breakeven_sell_p(9.5, 0.95, wear_p=2.0) == pytest.approx(11.5 / 0.95)
    assert core.breakeven_sell_p(-4.75, 0.95) == pytest.approx(-5.0)
    assert core.breakeven_sell_p(None) is None
