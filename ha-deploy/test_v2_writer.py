"""P8-10 writer — overwrite / wrap-pair / monotone / last_payload only."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TZ = ZoneInfo("Europe/London")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    sys.modules[f"ai_solar.{name}"] = mod
    return mod


policy = _load("policy", HERE / "live_policy.py")
writer = _load("writer", HERE / "live_writer.py")


class FakeHass:
    def __init__(self, states=None):
        self.states = dict(states or {})
        self.calls = []
        self.timers = []

    def get_state(self, entity_id, attribute=None):
        rec = self.states.get(entity_id)
        if rec is None:
            return None
        if isinstance(rec, dict):
            return rec.get(attribute) if attribute else rec.get("state")
        return rec

    def call_service(self, domain_service, **kwargs):
        self.calls.append((domain_service, kwargs))
        eid = kwargs.get("entity_id")
        if domain_service.endswith("turn_on"):
            self.states[eid] = "on"
        elif domain_service.endswith("turn_off"):
            self.states[eid] = "off"
        elif domain_service.endswith("set_value"):
            self.states[eid] = kwargs.get("value")
        elif domain_service.endswith("set_datetime"):
            self.states[eid] = kwargs.get("time") or kwargs.get("date")
        elif domain_service.endswith("select_option"):
            self.states[eid] = kwargs.get("option")

    def run_in(self, cb, delay, **kw):
        self.timers.append((cb, delay, kw))
        return ("timer", len(self.timers))

    def cancel_timer(self, handle):
        pass


def _caps10():
    return {f"sensor.solarsynkv3_0000000000_cap{i}": "10" for i in range(1, 7)}


def _reserved_intent():
    return policy.Intent(
        mode="charge",
        charge=policy.Window(
            "11:30", "15:30", "2026-09-04", kwh=18.0, soc_end=100,
            kind="fill_bridge", avg_import=-0.01,
        ),
        keep_soc=20,
        reasons=["today fill"],
        fingerprint="abc",
        plan={"mode": "charge"},
    )


def test_project_from_intent_reserved_tomorrow():
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window(
            "09:00", "12:00", "2026-09-05", kwh=8.0, soc_end=100, kind="fill_bridge",
        ),
        keep_soc=20,
        fingerprint="proj",
        plan={"mode": "charge"},
    )
    now = datetime(2026, 9, 4, 16, 10, tzinfo=TZ)
    wr = writer.project_from_intent(intent, now, "2026-09-04")
    assert wr["charge_state"] == "reserved"
    assert wr["sell_state"] == "idle"
    assert wr["wrote_mailbox"] is False
    assert wr["applied"] == []
    assert "c5:10" in wr["expected_payload"]
    payload = str(wr["expected_payload"] or "")
    for banned in ("sellTime", "pav", "energyMode", "Pac", "solarSell"):
        assert banned not in payload
    assert wr["timers"]["restamp"] is not None


def test_c3_hold_extra_keeps_owned_reserved():
    now = datetime(2026, 9, 4, 10, 0, tzinfo=TZ)
    state = writer.WriterState(
        charge_state="reserved",
        charge_start="11:30",
        charge_end="15:30",
        charge_date="2026-09-04",
        charge_target=100,
        charge_kind="fill_bridge",
    )
    hold = policy.hold_intent("export count 0 — hold extra")
    assert writer.keep_reserved_on_hold_extra(hold, state, "extra_cover")
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_boolean.export_schedule_enabled": "off",
        **_caps10(),
    })
    res = writer.apply(
        hass, hold, now=now, state=state, trigger="extra_cover",
        writes_enabled=True, state_path=HERE / "_tmp_writer_c3.json",
    )
    assert res["charge_state"] == "reserved"
    assert res["timers"]["arm_charge"] is not None


def test_mailbox_only_idle_watchdog():
    now = datetime(2026, 9, 4, 11, 29, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_boolean.export_schedule_enabled": "off",
        **_caps10(),
    })
    res = writer.apply(
        hass, _reserved_intent(), now=now, writes_enabled=True,
        state_path=HERE / "_tmp_writer_watchdog.json",
    )
    assert res["charge_state"] == "live"
    assert res["wrote_mailbox"] is False
    mailbox = [c for c in hass.calls if c[1].get("entity_id") == writer.SETTINGS_ENTITY]
    assert mailbox == []


def test_watchdog_reverts_caps_when_state_live_but_snap_idle():
    now = datetime(2026, 9, 8, 6, 10, tzinfo=TZ)
    st = writer.WriterState(charge_state="live", charge_start="23:30", charge_end="06:00")
    hass = FakeHass({
        "input_boolean.force_battery_charge": "off",
        "input_datetime.force_grid_charge_start": "00:00:00",
        "input_datetime.force_grid_charge_end": "06:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-08",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "90" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "10",
    })
    res = writer.watchdog_tick(hass, st, now=now)
    assert res["charge_live"] is False
    assert any("idle caps" in a for a in res["applied"])


def test_tomorrow_charge_does_not_stamp_helpers():
    now = datetime(2026, 9, 7, 17, 10, tzinfo=TZ)
    intent = policy.Intent(
        mode="export_and_charge",
        sell=policy.Window("17:30", "19:00", "2026-09-07", kwh=4.0, keep_soc=23, kind="d18"),
        charge=policy.Window(
            "09:00", "12:00", "2026-09-08", kwh=8.0, soc_end=100, kind="d18_refill"
        ),
        keep_soc=23,
        reasons=["d18"],
        plan={"mode": "export_and_charge"},
    )
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "off",
        "input_boolean.force_battery_charge": "off",
        **_caps10(),
    })
    res = writer.apply(
        hass, intent, now=now, writes_enabled=True,
        state_path=HERE / "_tmp_writer_tomorrow.json",
    )
    assert res["charge_state"] == "reserved"
    charge_times = [
        c for c in hass.calls
        if c[1].get("entity_id") in (
            writer.CHARGE_START, writer.CHARGE_END, writer.CHARGE_DATE, writer.CHARGE_TARGET
        )
    ]
    assert charge_times == [], charge_times
    ons = [c for c in hass.calls if c[0].endswith("turn_on") and "force_battery_charge" in str(c[1])]
    assert ons == []
    assert any("WriterState" in n for n in res["notes"])
    assert res["expected_payload"] == writer.IDLE_CAPS_PAYLOAD
    assert res["timers"]["restamp"] is not None


def test_midnight_crossing_splits_today_only():
    parts = writer.split_midnight_crossing("23:30", "00:30", "2026-09-07")
    assert parts == [
        ("2026-09-07", "23:30", "23:59"),
        ("2026-09-08", "00:00", "00:30"),
    ]
    today = writer.helper_window_today("23:30", "00:30", "2026-09-07", "2026-09-07")
    assert today == ("23:30", "00:30")
    morning = writer.helper_window_today("23:30", "00:30", "2026-09-07", "2026-09-08")
    assert morning == ("00:00", "00:30")
    evening = datetime(2026, 9, 8, 23, 40, tzinfo=TZ)
    assert writer.helper_window_today(
        "23:30", "06:00", "2026-09-08", "2026-09-08", now=evening
    ) == ("23:30", "06:00")


def test_live_sell_does_not_hide_live_charge_snapshot():
    now = datetime(2026, 9, 8, 0, 10, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.export_schedule_enabled": "on",
        "input_datetime.export_start_time": "17:30:00",
        "input_datetime.export_end_time": "00:30:00",
        "input_datetime.export_schedule_valid_date": "2026-09-07",
        "input_number.export_schedule_min_soc": "23",
        "input_boolean.force_battery_charge": "on",
        "input_datetime.force_grid_charge_start": "23:30:00",
        "input_datetime.force_grid_charge_end": "06:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-07",
        "input_number.force_grid_charge_target_soc": "90",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "90" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "10",
    })
    snap = writer.helpers_snapshot(hass, now)
    assert snap["sell_live"] is True
    assert snap["charge_live"] is True


def test_wrap_pair_sell_armed_charge_pending():
    now = datetime(2026, 9, 7, 16, 10, tzinfo=TZ)
    hold = policy.hold_intent("export count 0 — hold extra")
    state = writer.WriterState(
        sell_state="armed",
        sell_start="17:30",
        sell_end="00:30",
        sell_date="2026-09-07",
        sell_keep=23,
        charge_state="reserved",
        charge_start="23:30",
        charge_end="06:00",
        charge_date="2026-09-07",
        charge_target=90,
        charge_kind="cover",
    )
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_boolean.export_schedule_enabled": "off",
        "input_datetime.export_start_time": "17:30:00",
        "input_datetime.export_end_time": "00:30:00",
        "input_datetime.export_schedule_valid_date": "2026-09-07",
        "input_number.export_schedule_min_soc": "23",
        "input_datetime.force_grid_charge_start": "23:30:00",
        "input_datetime.force_grid_charge_end": "06:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-07",
        "input_number.force_grid_charge_target_soc": "90",
        **_caps10(),
    })
    res = writer.apply(
        hass, hold, now=now, state=state, trigger="extra_cover",
        writes_enabled=True, state_path=HERE / "_tmp_writer_wrap_pair.json",
    )
    assert res["sell_state"] == "armed"
    assert res["charge_state"] == "idle"
    assert res["state"]["pending_charge_start"] == "23:30"
    assert hass.states["input_boolean.force_battery_charge"] == "off"
    assert hass.states["input_boolean.export_schedule_enabled"] == "on"


def test_wrap_pair_not_both_live():
    now = datetime(2026, 9, 7, 23, 40, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_datetime.export_start_time": "17:30:00",
        "input_datetime.export_end_time": "00:30:00",
        "input_datetime.export_schedule_valid_date": "2026-09-07",
        "input_number.export_schedule_min_soc": "23",
        "input_datetime.force_grid_charge_start": "23:30:00",
        "input_datetime.force_grid_charge_end": "06:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-07",
        "input_number.force_grid_charge_target_soc": "90",
        **_caps10(),
    })
    intent = policy.Intent(
        mode="export_and_charge",
        sell=policy.Window("17:30", "00:30", "2026-09-07", keep_soc=23, kind="sell"),
        charge=policy.Window("23:30", "06:00", "2026-09-07", kwh=8.0, soc_end=90, kind="cover"),
        keep_soc=23, fingerprint="pair", plan={"mode": "export_and_charge"},
    )
    res = writer.apply(
        hass, intent, now=now,
        state=writer.WriterState(
            sell_state="live", sell_start="17:30", sell_end="00:30",
            sell_date="2026-09-07", sell_keep=23,
        ),
        trigger="extra_cover", writes_enabled=True,
        state_path=HERE / "_tmp_writer_c16_pair.json",
    )
    assert not (res["sell_state"] == "live" and res["charge_state"] == "live")
    export_on = hass.states["input_boolean.export_schedule_enabled"] == "on"
    charge_on = hass.states["input_boolean.force_battery_charge"] == "on"
    assert not (export_on and charge_on)


def test_c16_apply_overwrites_unowned_leftover_wrap_clocks():
    now = datetime(2026, 9, 8, 11, 0, tzinfo=TZ)
    path = HERE / "_tmp_writer_c16_overwrite.json"
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "on",
        "input_datetime.export_start_time": "17:30:00",
        "input_datetime.export_end_time": "00:30:00",
        "input_datetime.export_schedule_valid_date": "2026-09-08",
        "input_number.export_schedule_min_soc": "23",
        "input_boolean.force_battery_charge": "off",
        **_caps10(),
    })
    res = writer.apply(
        hass, policy.hold_intent("export count 0 — extra_cover"), now=now,
        trigger="extra_cover", writes_enabled=True, state_path=path,
    )
    assert res["sell_state"] == "idle"
    assert hass.states["input_boolean.export_schedule_enabled"] == "off"
    assert hass.states["input_datetime.export_schedule_valid_date"] == "2026-09-07"


def test_monotone_pins_owned_live_charge():
    now = datetime(2026, 9, 4, 12, 0, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_boolean.export_schedule_enabled": "off",
        "input_datetime.force_grid_charge_start": "11:30:00",
        "input_datetime.force_grid_charge_end": "15:30:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-04",
        "input_number.force_grid_charge_target_soc": "100",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "90" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "10",
    })
    later = policy.Intent(
        mode="charge",
        charge=policy.Window("16:00", "19:00", "2026-09-04", kwh=8.0, soc_end=80, kind="fill_bridge"),
        keep_soc=20, fingerprint="later", plan={"mode": "charge"},
    )
    res = writer.apply(
        hass, later, now=now,
        state=writer.WriterState(
            charge_state="live", charge_start="11:30", charge_end="15:30",
            charge_date="2026-09-04", charge_target=100, charge_kind="fill_bridge",
        ),
        trigger="extra_cover", writes_enabled=True,
        state_path=HERE / "_tmp_writer_c16_pin.json",
    )
    assert res["charge_state"] == "live"
    assert hass.states["input_datetime.force_grid_charge_start"] == "11:30:00"
    assert hass.states["input_boolean.force_battery_charge"] == "on"


def test_monotone_stale_live_does_not_graft_new_fill():
    path = HERE / "_tmp_writer_stale_graft.json"
    if path.exists():
        path.unlink()
    now = datetime(2026, 9, 8, 12, 10, tzinfo=TZ)
    state = writer.WriterState(
        charge_state="live",
        charge_start="23:30",
        charge_end="06:00",
        charge_date="2026-09-07",
        charge_target=90,
        charge_kind="cover",
    )
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("22:00", "23:30", "2026-09-08", kwh=8.0, soc_end=100, kind="fill_bridge"),
        keep_soc=20,
        plan={"mode": "charge"},
    )
    hass = FakeHass({
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_datetime.force_grid_charge_start": "00:00:00",
        "input_datetime.force_grid_charge_end": "06:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-07",
        "input_number.force_grid_charge_target_soc": "90",
        "input_boolean.export_schedule_enabled": "off",
        **_caps10(),
    })
    res = writer.apply(
        hass, intent, now=now, state=state, writes_enabled=True, state_path=path,
    )
    assert res["charge_state"] == "reserved"
    assert hass.states["input_boolean.force_battery_charge"] == "off"
    assert hass.states["input_datetime.force_grid_charge_start"] == "22:00:00"
    assert res["state"]["charge_start"] == "22:00"


def test_same_or_tighten_keeps_live_start():
    now = datetime(2026, 9, 4, 17, 40, tzinfo=TZ)
    assert writer._same_or_tighten(
        "17:30", "19:00", "2026-09-04",
        "17:30", "19:00", "2026-09-04",
        "2026-09-04", now,
    )
    assert writer._same_or_tighten(
        "17:45", "19:00", "2026-09-04",
        "17:30", "19:00", "2026-09-04",
        "2026-09-04", now,
    )


def test_last_payload_skips_identical_helper_write():
    now = datetime(2026, 9, 4, 16, 5, tzinfo=TZ)
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("17:00", "19:00", "2026-09-04", kwh=8.0, keep_soc=23, kind="d18"),
        keep_soc=23,
        reasons=["d18"],
        fingerprint="sell1",
        plan={"mode": "export"},
    )
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "off",
        "input_boolean.force_battery_charge": "off",
        **_caps10(),
    })
    path = HERE / "_tmp_writer_last_payload.json"
    st = writer.WriterState()
    writer.apply(hass, intent, now=now, state=st, writes_enabled=True, state_path=path)
    n1 = len(hass.calls)
    assert n1 > 0
    assert st.last_payload
    hass.calls.clear()
    writer.apply(hass, intent, now=now, state=st, writes_enabled=True, state_path=path)
    assert len(hass.calls) == 0
    hass.states[writer.EXPORT_ENABLED] = "off"
    hass.calls.clear()
    writer.apply(hass, intent, now=now, state=st, writes_enabled=True, state_path=path)
    ons = [c for c in hass.calls if c[0].endswith("turn_on") and writer.EXPORT_ENABLED in str(c[1])]
    assert ons, "drifted helper must be rewritten"


def test_live_sell_parks_later_window():
    now = datetime(2026, 9, 4, 17, 40, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_datetime.export_start_time": "17:00:00",
        "input_datetime.export_end_time": "19:00:00",
        "input_datetime.export_schedule_valid_date": "2026-09-04",
        "input_number.export_schedule_min_soc": "23",
        **_caps10(),
    })
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("19:30", "21:00", "2026-09-04", kwh=4.0, keep_soc=23, kind="sell"),
        keep_soc=23, fingerprint="later-sell", plan={"mode": "export"},
    )
    res = writer.apply(
        hass, intent, now=now,
        state=writer.WriterState(
            sell_state="live", sell_start="17:00", sell_end="19:00",
            sell_date="2026-09-04", sell_keep=23,
        ),
        writes_enabled=True, state_path=HERE / "_tmp_writer_w1_park.json",
    )
    assert res["sell_state"] == "live"
    assert hass.states["input_datetime.export_start_time"] == "17:00:00"
    assert hass.states["input_datetime.export_end_time"] == "19:00:00"
    assert hass.states["input_boolean.export_schedule_enabled"] == "on"
    assert any("parked" in n for n in res["notes"])
    assert res["state"]["pending_sell_start"] == "19:30"


def test_live_sell_overlap_keeps_start_tighten_end():
    now = datetime(2026, 9, 4, 17, 40, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_datetime.export_start_time": "17:30:00",
        "input_datetime.export_end_time": "19:00:00",
        "input_datetime.export_schedule_valid_date": "2026-09-04",
        "input_number.export_schedule_min_soc": "23",
        **_caps10(),
    })
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("17:00", "19:30", "2026-09-04", kwh=8.0, keep_soc=23, kind="sell"),
        keep_soc=23, fingerprint="overlap-sell", plan={"mode": "export"},
    )
    res = writer.apply(
        hass, intent, now=now,
        state=writer.WriterState(
            sell_state="live", sell_start="17:30", sell_end="19:00",
            sell_date="2026-09-04", sell_keep=23,
        ),
        writes_enabled=True, state_path=HERE / "_tmp_writer_w1_tighten.json",
    )
    assert res["sell_state"] == "live"
    assert hass.states["input_datetime.export_start_time"] == "17:30:00"
    assert hass.states["input_datetime.export_end_time"] == "19:00:00"


def test_both_live_demotion_turns_charge_helper_off():
    now = datetime(2026, 9, 7, 23, 40, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_datetime.export_start_time": "17:30:00",
        "input_datetime.export_end_time": "00:30:00",
        "input_datetime.export_schedule_valid_date": "2026-09-07",
        "input_number.export_schedule_min_soc": "23",
        "input_datetime.force_grid_charge_start": "23:30:00",
        "input_datetime.force_grid_charge_end": "06:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-07",
        "input_number.force_grid_charge_target_soc": "90",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "90" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "10",
    })
    intent = policy.Intent(
        mode="export_and_charge",
        sell=policy.Window("17:30", "00:30", "2026-09-07", keep_soc=23, kind="sell"),
        charge=policy.Window("23:30", "06:00", "2026-09-07", kwh=8.0, soc_end=90, kind="cover"),
        keep_soc=23, fingerprint="both-live", plan={"mode": "export_and_charge"},
    )
    res = writer.apply(
        hass, intent, now=now,
        state=writer.WriterState(
            sell_state="live", sell_start="17:30", sell_end="00:30",
            sell_date="2026-09-07", sell_keep=23,
            charge_state="live", charge_start="23:30", charge_end="06:00",
            charge_date="2026-09-07", charge_target=90, charge_kind="cover",
        ),
        writes_enabled=True, state_path=HERE / "_tmp_writer_w2_demote.json",
    )
    offs = [
        c for c in hass.calls
        if c[0].endswith("turn_off") and writer.CHARGE_ENABLED in str(c[1])
    ]
    assert offs, hass.calls
    assert hass.states[writer.CHARGE_ENABLED] == "off"
    assert res["sell_state"] == "live"
    assert res["charge_state"] != "live"
    assert res["state"]["pending_charge_start"] == "23:30"
    assert res["state"]["charge_start"] is None


def test_hold_closes_live_window_once_target_met():
    now = datetime(2026, 10, 4, 4, 43, tzinfo=TZ)
    state = writer.WriterState(
        charge_state="live", charge_start="04:00", charge_end="07:30",
        charge_date="2026-10-04", charge_target=44, charge_kind="bms_slice",
    )
    hold = policy.hold_intent("Planned sun covers us until the next cheap slot")
    hass = FakeHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_inverter_control_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_datetime.force_grid_charge_start": "04:00:00",
        "input_datetime.force_grid_charge_end": "07:30:00",
        "input_datetime.force_grid_charge_valid_date": "2026-10-04",
        "input_number.force_grid_charge_target_soc": "44",
        "sensor.solarsynkv3_0000000000_battery_soc": "44",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "44" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "10",
    })
    res = writer.apply(
        hass, hold, now=now, state=state, trigger="extra_cover",
        writes_enabled=True, state_path=HERE / "_tmp_writer_target_met.json",
    )
    assert res["charge_state"] == "idle"
    assert hass.states["input_boolean.force_battery_charge"] == "off"
    assert "target SOC reached" in " ".join(res["notes"])


def test_hold_keeps_live_slice_while_below_target():
    now = datetime(2026, 10, 4, 3, 40, tzinfo=TZ)
    state = writer.WriterState(
        charge_state="live", charge_start="03:30", charge_end="04:30",
        charge_date="2026-10-04", charge_target=44, charge_kind="bms_slice",
    )
    hold = policy.hold_intent("mid-slice")
    hass = FakeHass({
        "input_boolean.ai_solar_inverter_control_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_datetime.force_grid_charge_start": "03:30:00",
        "input_datetime.force_grid_charge_end": "04:30:00",
        "input_datetime.force_grid_charge_valid_date": "2026-10-04",
        "input_number.force_grid_charge_target_soc": "44",
        "sensor.solarsynkv3_0000000000_battery_soc": "30",
        **_caps10(),
    })
    res = writer.apply(
        hass, hold, now=now, state=state, trigger="extra_cover",
        writes_enabled=True, state_path=HERE / "_tmp_writer_below.json",
    )
    assert res["charge_state"] == "live"
    assert hass.states["input_boolean.force_battery_charge"] == "on"


def test_met_soc_does_not_drop_a_future_reserved_fill():
    now = datetime(2026, 10, 4, 10, 0, tzinfo=TZ)
    state = writer.WriterState(
        charge_state="reserved", charge_start="14:30", charge_end="15:30",
        charge_date="2026-10-04", charge_target=100, charge_kind="fill_bridge",
    )
    hold = policy.hold_intent("sun covers now")
    hass = FakeHass({
        "input_boolean.ai_solar_inverter_control_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_datetime.force_grid_charge_start": "14:30:00",
        "input_datetime.force_grid_charge_end": "15:30:00",
        "input_datetime.force_grid_charge_valid_date": "2026-10-04",
        "input_number.force_grid_charge_target_soc": "100",
        "sensor.solarsynkv3_0000000000_battery_soc": "100",
        **_caps10(),
    })
    res = writer.apply(
        hass, hold, now=now, state=state, trigger="extra_cover",
        writes_enabled=True, state_path=HERE / "_tmp_writer_future.json",
    )
    assert res["charge_state"] == "reserved"
    assert res["state"]["charge_start"] == "14:30"


def test_met_live_window_closes_when_later_fill_is_higher():
    now = datetime(2026, 10, 4, 6, 44, tzinfo=TZ)
    state = writer.WriterState(
        charge_state="live", charge_start="04:00", charge_end="07:30",
        charge_date="2026-10-04", charge_target=44, charge_kind="bms_slice",
    )
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("12:30", "13:00", "2026-10-04", kwh=0.3, soc_end=45, kind="cover"),
        keep_soc=20, fingerprint="later", plan={"mode": "charge"},
    )
    hass = FakeHass({
        "input_boolean.ai_solar_inverter_control_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_datetime.force_grid_charge_start": "04:00:00",
        "input_datetime.force_grid_charge_end": "07:30:00",
        "input_datetime.force_grid_charge_valid_date": "2026-10-04",
        "input_number.force_grid_charge_target_soc": "44",
        "sensor.solarsynkv3_0000000000_battery_soc": "44",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "44" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "10",
    })
    res = writer.apply(
        hass, intent, now=now, state=state, trigger="extra_cover",
        writes_enabled=True, state_path=HERE / "_tmp_writer_later.json",
    )
    assert res["charge_state"] == "reserved"
    assert res["state"]["charge_start"] == "12:30"
    assert hass.states["input_boolean.force_battery_charge"] == "off"


def test_hold_does_not_extend_a_met_slice():
    now = datetime(2026, 10, 4, 4, 30, tzinfo=TZ)
    state = writer.WriterState(
        charge_state="live", charge_start="03:30", charge_end="04:30",
        charge_date="2026-10-04", charge_target=40, charge_kind="bms_slice",
    )
    hold = policy.hold_intent("Planned sun covers us")
    hold.charge = policy.Window("04:00", "07:30", "2026-10-04", kwh=1.0, soc_end=44, kind="bms_slice")
    hass = FakeHass({
        "input_boolean.ai_solar_inverter_control_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_datetime.force_grid_charge_start": "03:30:00",
        "input_datetime.force_grid_charge_end": "04:30:00",
        "input_datetime.force_grid_charge_valid_date": "2026-10-04",
        "input_number.force_grid_charge_target_soc": "40",
        "sensor.solarsynkv3_0000000000_battery_soc": "40",
        **_caps10(),
    })
    res = writer.apply(
        hass, hold, now=now, state=state, trigger="extra_tail",
        writes_enabled=True, state_path=HERE / "_tmp_writer_extend.json",
    )
    assert res["charge_state"] == "idle"
    assert hass.states["input_boolean.force_battery_charge"] == "off"
    assert "07:30" not in str(hass.states.get("input_datetime.force_grid_charge_end"))


def test_writer_has_no_c16_protect_or_i16_session_helper():
    path = HERE / "live_writer.py"
    src = path.read_text(encoding="utf-8")
    assert "_c16_protect_session" not in src
    assert "def i16_morning_session" not in src
    assert "def _c16_overwrite_unowned_leftover" in src
    assert "_same_or_tighten" in src
    assert "last_payload" in src
    assert len(src.splitlines()) <= 990


def test_w3_apply_ok_false_on_write_error():
    now = datetime(2026, 9, 4, 17, 40, tzinfo=TZ)

    class BoomHass(FakeHass):
        def call_service(self, domain_service, **kwargs):
            if domain_service.endswith("set_datetime"):
                raise OSError("helper down")
            return super().call_service(domain_service, **kwargs)

    hass = BoomHass({
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.export_schedule_enabled": "off",
        **_caps10(),
    })
    intent = policy.Intent(
        mode="export",
        sell=policy.Window("17:30", "19:00", "2026-09-04", kwh=4.0, keep_soc=23, kind="sell"),
        keep_soc=23, fingerprint="w3", plan={"mode": "export"},
    )
    path = HERE / "_tmp_writer_w3.json"
    writer.save_state(writer.WriterState(), path)
    res = writer.apply(hass, intent, now=now, writes_enabled=True, state_path=path)
    assert res["ok"] is False
    assert res["errors"]
    assert res["sell_state"] == "idle"
    saved = writer.load_state(path)
    assert saved.sell_state == "idle"
    assert saved.sell_start is None


def test_stamp_writes_date_then_end_then_start_then_enable(tmp_path):
    now = datetime(2026, 9, 4, 11, 29, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_datetime.force_grid_charge_start": "00:00:00",
        "input_datetime.force_grid_charge_end": "00:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-03",
        "input_number.force_grid_charge_target_soc": "10",
        "input_select.force_grid_charge_stop_mode": "SOC",
        **_caps10(),
    })
    res = writer.apply(
        hass, _reserved_intent(), now=now, writes_enabled=True,
        state_path=tmp_path / "stamp_ok.json",
    )
    assert res["ok"] is True
    assert res["charge_state"] == "live"
    ids = [c[1].get("entity_id") for c in hass.calls]
    assert ids == [
        writer.CHARGE_DATE,
        writer.CHARGE_END,
        writer.CHARGE_START,
        writer.CHARGE_TARGET,
        writer.CHARGE_STOP,
        writer.CHARGE_ENABLED,
    ]
    assert hass.calls[0][1]["date"] == "2026-09-04"
    assert hass.calls[1][1]["time"] == "15:30:00"
    assert hass.calls[2][1]["time"] == "11:30:00"
    assert hass.calls[-1][0].endswith("turn_on")


def test_start_failure_keeps_old_start_and_does_not_persist(tmp_path):
    now = datetime(2026, 9, 4, 11, 29, tzinfo=TZ)
    path = tmp_path / "stamp_fail.json"
    writer.save_state(writer.WriterState(), path)

    class StartBoom(FakeHass):
        def call_service(self, domain_service, **kwargs):
            if (
                domain_service.endswith("set_datetime")
                and kwargs.get("entity_id") == writer.CHARGE_START
            ):
                raise OSError("start down")
            return super().call_service(domain_service, **kwargs)

    hass = StartBoom({
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.force_battery_charge": "off",
        "input_datetime.force_grid_charge_start": "08:00:00",
        "input_datetime.force_grid_charge_end": "00:00:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-03",
        "input_number.force_grid_charge_target_soc": "10",
        "input_select.force_grid_charge_stop_mode": "SOC",
        **_caps10(),
    })
    res = writer.apply(
        hass, _reserved_intent(), now=now, writes_enabled=True, state_path=path,
    )
    assert res["ok"] is False
    assert any("charge helpers failed" in e for e in res["errors"])
    assert hass.states[writer.CHARGE_DATE] == "2026-09-04"
    assert hass.states[writer.CHARGE_END] == "15:30:00"
    assert hass.states[writer.CHARGE_START] == "08:00:00"
    assert hass.states[writer.CHARGE_ENABLED] == "off"
    assert not any(c[1].get("entity_id") == writer.CHARGE_ENABLED for c in hass.calls)
    assert res["charge_state"] == "idle"
    assert res["state"]["charge_start"] is None
    saved = writer.load_state(path)
    assert saved.charge_state == "idle"
    assert saved.charge_start is None


def test_commands_off_does_not_arm_charge():
    now = datetime(2026, 9, 26, 22, 0, tzinfo=TZ)
    hass = FakeHass({
        "input_boolean.ai_solar_inverter_control_enabled": "off",
        "input_boolean.ai_solar_export_enabled": "on",
        "input_boolean.ai_solar_charge_enabled": "on",
        "input_boolean.force_battery_charge": "on",
        "input_boolean.export_schedule_enabled": "on",
        "input_datetime.force_grid_charge_start": "21:30:00",
        "input_datetime.force_grid_charge_end": "23:30:00",
        "input_datetime.force_grid_charge_valid_date": "2026-09-26",
        "input_number.force_grid_charge_target_soc": "84",
        "sensor.solarsynkv3_0000000000_cap1": "84",
        "sensor.solarsynkv3_0000000000_cap2": "84",
        "sensor.solarsynkv3_0000000000_cap3": "84",
        "sensor.solarsynkv3_0000000000_cap4": "84",
        "sensor.solarsynkv3_0000000000_cap5": "10",
        "sensor.solarsynkv3_0000000000_cap6": "84",
    })
    intent = policy.Intent(
        mode="charge",
        charge=policy.Window("21:30", "23:30", "2026-09-26", kwh=14.0, soc_end=84, kind="bms_slice"),
        pending_charge=policy.Window("10:00", "15:30", "2026-09-27", kwh=14.0, soc_end=100, kind="fill_bridge"),
        keep_soc=20,
        fingerprint="kill",
        plan={"mode": "charge"},
    )
    state = writer.WriterState(
        charge_state="live", charge_start="21:30", charge_end="23:30",
        charge_date="2026-09-26", charge_target=84, charge_kind="bms_slice",
        pending_charge_start="10:00", pending_charge_end="15:30",
        pending_charge_date="2026-09-27", pending_charge_target=100, pending_charge_kind="fill_bridge",
    )
    res = writer.apply(
        hass, intent, now=now, state=state, writes_enabled=True,
        state_path=HERE / "_tmp_writer_commands_off.json",
    )
    assert hass.states["input_boolean.force_battery_charge"] == "on"
    assert hass.states["input_boolean.export_schedule_enabled"] == "on"
    assert res["charge_state"] == "live"
    assert res["state"]["pending_charge_start"] == "10:00"
    assert intent.charge is not None
    assert res.get("commands_off") is True
    assert any("send-commands off" in n for n in res["notes"])
    assert not hass.calls


def test_watchdog_commands_off_does_not_clamp_up():
    hass = FakeHass({
        "input_boolean.ai_solar_inverter_control_enabled": "off",
        "input_boolean.force_battery_charge": "on",
        "sensor.solarsynkv3_0000000000_cap1": "90",
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "10" for i in range(2, 7)},
    })
    st = writer.WriterState(charge_state="live", charge_start="21:30", charge_end="23:30", charge_date="2026-09-26", charge_target=100)
    now = datetime(2026, 9, 26, 22, 10, tzinfo=TZ)
    ran = writer.watchdog_tick(
        hass, st, now=now, writes_enabled=True, plan_soc_end=100,
        state_path=HERE / "_tmp_writer_watchdog_off.json",
    )
    assert ran.get("commands_off") is True
    assert ran.get("skipped") is True
    assert hass.states["input_boolean.force_battery_charge"] == "on"
    assert st.charge_state == "live"
    assert st.charge_start == "21:30"
    assert not hass.calls


def test_w4_gate_unknown_is_off():
    hass = FakeHass({"input_boolean.ai_solar_export_enabled": "unknown"})
    assert writer._gate_on(hass, "input_boolean.ai_solar_export_enabled") is False
    hass.states["input_boolean.ai_solar_export_enabled"] = "unavailable"
    assert writer._gate_on(hass, "input_boolean.ai_solar_export_enabled") is False
    hass.states["input_boolean.ai_solar_export_enabled"] = None
    assert writer._gate_on(hass, "input_boolean.ai_solar_export_enabled") is False


def test_w5_load_state_blank_note_on_bad_json(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    st = writer.load_state(p)
    assert "state load failed — blank" in st.notes


def test_unreadable_caps_are_not_treated_as_idle():
    blank = {
        f"sensor.solarsynkv3_0000000000_cap{i}": "unavailable" for i in range(1, 7)
    }
    hass = FakeHass(blank)
    assert writer.live_cap_values(hass) is None
    logged: list[str] = []

    def _log(msg, level="INFO"):
        logged.append(f"{level}:{msg}")

    hass.log = _log
    now = datetime(2026, 10, 13, 12, 0, tzinfo=TZ)
    res = writer.watchdog_tick(hass, writer.WriterState(), now=now)
    assert res.get("caps_unreadable") is True
    assert res["caps"] is None
    assert any("unreadable" in a for a in res["applied"])
    assert not any("idle caps" in a for a in res["applied"])
    assert hass.calls == []
    assert any("WARNING" in line and "unreadable" in line for line in logged)
    unknown = FakeHass({
        f"sensor.solarsynkv3_0000000000_cap{i}": "unknown" for i in range(1, 7)
    })
    assert writer.live_cap_values(unknown) is None


def test_one_dead_cap_sensor_still_reverts_a_readable_high_cap():
    now = datetime(2026, 10, 13, 12, 0, tzinfo=TZ)
    hass = FakeHass({
        **{f"sensor.solarsynkv3_0000000000_cap{i}": "90" for i in (1, 2, 3, 4, 6)},
        "sensor.solarsynkv3_0000000000_cap5": "unavailable",
        "input_boolean.force_battery_charge": "off",
    })
    assert writer.live_cap_values(hass) is None
    res = writer.watchdog_tick(hass, writer.WriterState(), now=now)
    assert any("idle caps" in a for a in res["applied"])
    assert not res.get("caps_unreadable")


def test_w6_watchdog_respects_writes_and_polices_c5():
    hass = FakeHass({
        **_caps10(),
        "sensor.solarsynkv3_0000000000_cap5": "40",
        "input_boolean.force_battery_charge": "off",
    })
    st = writer.WriterState()
    now = datetime(2026, 9, 4, 12, 0, tzinfo=TZ)
    skipped = writer.watchdog_tick(hass, st, now=now, writes_enabled=False)
    assert skipped.get("skipped") is True
    ran = writer.watchdog_tick(hass, st, now=now, writes_enabled=True)
    assert any("c5" in a or "idle caps" in a for a in ran.get("applied") or [])


def test_w9_io_module_registered():
    import sys
    assert "live_writer_io" in sys.modules
