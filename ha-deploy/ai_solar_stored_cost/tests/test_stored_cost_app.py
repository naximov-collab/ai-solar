"""Drive the AppDaemon wrapper with a fake HA (no AppDaemon needed)."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import stored_cost_app as app_mod

TZ = ZoneInfo("Europe/London")
SN = "sensor.solarsynkv3_0000000000_"


class FakeApp(app_mod.StoredCost):
    def __init__(self, states, now, path, args=None):
        self.states = states
        self.now = now
        self.args = {"state_path": str(path), **(args or {})}
        self.published = {}
        self.logs = []

    def get_state(self, entity, attribute=None):
        v = self.states.get(entity)
        if attribute == "all":
            return v if isinstance(v, dict) else None
        return v

    def set_state(self, entity, state=None, attributes=None):
        self.published[entity] = (state, attributes)

    def datetime(self):
        return self.now

    def log(self, msg, level="INFO"):
        self.logs.append(msg)

    def run_every(self, *a, **k):
        pass

    def run_in(self, *a, **k):
        pass


def rates_for(day, gbp):
    rows = []
    t = datetime(day.year, day.month, day.day, tzinfo=TZ)
    for i in range(48):
        rows.append({"start": (t + timedelta(minutes=30 * i)).isoformat(),
                     "end": (t + timedelta(minutes=30 * (i + 1))).isoformat(),
                     "value_inc_vat": gbp})
    return {"state": "x", "attributes": {"rates": rows}}


def base_states(now, gbp=0.10):
    return {
        SN + "battery_etotal_charge": "2000.0",
        SN + "battery_etotal_discharge": "1900.0",
        SN + "grid_etotal_from": "5000.0",
        SN + "load_total_used": "8000.0",
        SN + "pv_etotal": "3000.0",
        SN + "battery_power": "0",
        SN + "grid_or_meter_power": "0",
        SN + "load_or_eps_power": "500",
        SN + "pv_power": "0",
        SN + "battery_soc": "50",
        "sensor.battery_soc_kwh": "16.0",
        "sensor.octopus_energy_electricity_00x0000000_1000000000001_current_rate": str(gbp),
        "event.octopus_energy_electricity_00x0000000_1000000000001_current_day_rates": rates_for(now, gbp),
    }


def test_first_start_seeds_at_20p(tmp_path):
    now = datetime(2026, 10, 17, 9, 5, tzinfo=TZ)
    a = FakeApp(base_states(now), now, tmp_path / "s.json")
    a.initialize()
    assert a.pool.s.stored_kwh == pytest.approx(16.0)
    assert a.pool.avg_p == pytest.approx(20.0)
    saved = json.loads((tmp_path / "s.json").read_text())
    assert saved["pool"]["seeded"] and saved["pool"]["total_cost_p"] == pytest.approx(320.0)


def test_seed_price_from_config_and_soc_fallback(tmp_path):
    now = datetime(2026, 10, 17, 9, 5, tzinfo=TZ)
    st = base_states(now)
    st["sensor.battery_soc_kwh"] = "unavailable"
    a = FakeApp(st, now, tmp_path / "s.json", {"seed_price_p": 15.0, "capacity_kwh": 30.0})
    a.initialize()
    assert a.pool.s.stored_kwh == pytest.approx(15.0)
    assert a.pool.avg_p == pytest.approx(15.0)


def test_restart_does_not_reseed(tmp_path):
    now = datetime(2026, 10, 17, 9, 5, tzinfo=TZ)
    a = FakeApp(base_states(now), now, tmp_path / "s.json")
    a.initialize()
    a.pool.charge(4.0, 4.0, -10.0)
    a._save()
    st = base_states(now)
    st["sensor.battery_soc_kwh"] = "20.0"          # SOC agrees with the pool
    b = FakeApp(st, now + timedelta(seconds=30), tmp_path / "s.json")
    b.initialize()
    assert not any("seeded" in m for m in b.logs)
    assert b.pool.s.total_cost_p == pytest.approx(320.0 - 40.0 / app_mod.core.DEFAULT_ETA_CHARGE)


def test_restart_gap_counters_priced_and_soc_snap(tmp_path):
    now = datetime(2026, 10, 17, 2, 0, tzinfo=TZ)
    st = base_states(now, gbp=0.08)
    a = FakeApp(st, now, tmp_path / "s.json", {"eta_charge": 1.0})
    a.initialize()                                   # 16 kWh @ 20p = 320p
    st2 = base_states(now, gbp=0.08)
    st2[SN + "battery_etotal_charge"] = "2004.0"     # 4 kWh charged while AppDaemon was down
    st2[SN + "grid_etotal_from"] = "5004.5"
    st2[SN + "load_total_used"] = "8000.5"
    st2["sensor.battery_soc_kwh"] = "20.0"
    b = FakeApp(st2, now + timedelta(hours=1), tmp_path / "s.json", {"eta_charge": 1.0})
    b.initialize()
    assert b.events[-1]["mode"] == "restart-gap"
    assert b.pool.s.stored_kwh == pytest.approx(20.0)
    assert b.pool.s.total_cost_p == pytest.approx(320.0 + 4.0 * 8.0)


def test_ticks_then_half_hour_close_with_counters(tmp_path):
    now = datetime(2026, 10, 17, 9, 0, 0, tzinfo=TZ)
    st = base_states(now, gbp=-0.05)
    a = FakeApp(st, now, tmp_path / "s.json", {"eta_charge": 1.0})
    a.initialize()
    # force-charge 3.6 kW from grid (battery_power negative = charging), 0.5 kW house
    st[SN + "battery_power"] = "-3600"
    st[SN + "grid_or_meter_power"] = "4100"
    for i in range(1, 181):          # 30 min of 10 s ticks
        a.now = now + timedelta(seconds=10 * i)
        if i == 180:                 # counters at the close: 1.8 kWh in
            st[SN + "battery_etotal_charge"] = "2001.8"
            st[SN + "grid_etotal_from"] = "5002.05"
            st[SN + "load_total_used"] = "8000.25"
            st["sensor.battery_soc_kwh"] = "17.8"
        a._tick({})
    assert a.events[-1]["mode"] == "counters+ticks"
    assert a.pool.s.stored_kwh == pytest.approx(17.8, abs=0.02)
    assert a.pool.s.grid_kwh_in == pytest.approx(1.8, abs=0.02)
    assert a.pool.s.total_cost_p == pytest.approx(320.0 + 1.8 * -5.0, abs=0.2)
    state, attrs = a.published[app_mod.SENSOR]
    assert attrs["grid_kwh_in"] == pytest.approx(1.8, abs=0.02)
    assert attrs["pv_kwh_in"] == pytest.approx(0.0, abs=0.01)


def test_step_crossing_half_hour_is_split_and_priced_per_slot(tmp_path):
    now = datetime(2026, 10, 17, 9, 29, 45, tzinfo=TZ)
    st = base_states(now)
    ev = rates_for(now, 0.10)
    for r in ev["attributes"]["rates"]:
        if r["start"].startswith("2026-10-17T09:30"):
            r["value_inc_vat"] = -0.20               # next slot is negative
    st["event.octopus_energy_electricity_00x0000000_1000000000001_current_day_rates"] = ev
    st[SN + "battery_power"] = "-3600"               # 3.6 kW grid charge
    st[SN + "grid_or_meter_power"] = "4100"
    a = FakeApp(st, now, tmp_path / "s.json", {"eta_charge": 1.0})
    a.initialize()
    cost0 = a.pool.s.total_cost_p
    a._tick({})                                      # sample at 09:29:45
    a.now = now + timedelta(seconds=10); a._tick({}) # 09:29:55
    a.now = now + timedelta(seconds=20); a._tick({}) # 09:30:05 -> 5 s each side
    # closed slot 09:00 got 15 s of 3.6 kW at 10p (counters unchanged -> ticks only)
    assert a.events[-1]["slot"].startswith("2026-10-17T09:00")
    assert a.pool.s.total_cost_p - cost0 == pytest.approx(3.6 * 15 / 3600 * 10.0, rel=1e-6)
    assert len(a.slot.ticks) == 1 and a.slot.ticks[0].batt_in == pytest.approx(3.6 * 5 / 3600)


def test_quantised_counters_carry_over_without_double_count(tmp_path):
    """Slot 1: ticks 0.3 kWh, counter still reads +0.0 -> ticks used.
    Slot 2: ticks 0.3 kWh, counter now +0.7 (true total) -> slot 2 gets 0.7-0.3=0.4."""
    now = datetime(2026, 10, 17, 9, 0, 0, tzinfo=TZ)
    st = base_states(now)
    st[SN + "battery_power"] = "-600"   # 0.6 kW from PV
    st[SN + "pv_power"] = "1100"
    a = FakeApp(st, now, tmp_path / "s.json", {"eta_charge": 1.0})
    a.initialize()
    s0 = a.pool.s.stored_kwh
    for i in range(1, 361):
        a.now = now + timedelta(seconds=10 * i)
        if i == 360:
            st[SN + "battery_etotal_charge"] = "2000.7"
            st[SN + "pv_etotal"] = "3001.4"
            st[SN + "load_total_used"] = "8000.5"
            st["sensor.battery_soc_kwh"] = str(16.0 + 0.7)
        a._tick({})
    assert a.pool.s.stored_kwh - s0 == pytest.approx(0.7, abs=1e-6)
    assert a.pool.s.pv_kwh_in == pytest.approx(0.7, abs=1e-6)
    assert a.applied["in"] == 0.0
