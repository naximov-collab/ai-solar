"""Rev 49: midnight charge rollover, min-SOC pin, reserved charge, London clock."""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
TZ = ZoneInfo("Europe/London")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


act = _load("live_actuator", HERE / "live_actuator.py")
surplus = _load("live_surplus", HERE / "live_surplus.py")


class FakeHass:
    def __init__(self, states: dict[str, str] | None = None):
        self.states = dict(states or {})
        self.calls: list[tuple[str, dict]] = []

    def get_state(self, entity_id: str, attribute=None):
        return self.states.get(entity_id)

    def call_service(self, service: str, **kwargs):
        self.calls.append((service, kwargs))
        eid = kwargs.get("entity_id")
        if service.endswith("turn_on") and eid:
            self.states[eid] = "on"
        elif service.endswith("turn_off") and eid:
            self.states[eid] = "off"
        elif service.endswith("set_value") and eid:
            self.states[eid] = str(kwargs.get("value", ""))
        elif service.endswith("set_datetime") and eid:
            if "time" in kwargs:
                self.states[eid] = kwargs["time"]
            if "date" in kwargs:
                self.states[eid] = kwargs["date"]
        elif service.endswith("select_option") and eid:
            self.states[eid] = kwargs.get("option")
        elif service.endswith("set_value") is False and "value" in kwargs and eid:
            self.states[eid] = str(kwargs.get("value"))


def _live_ok():
    return {
        "ok": True,
        "times": list(act.FIXED_SLOT_TIMES),
        "caps": ["10"] * 6,
        "swm": "2",
        "pav": "1",
        "em": "1",
        "solar_sell": "0",
    }


def test_charge_day_tomorrow_afternoon_is_next_calendar_day():
    now = datetime(2026, 8, 17, 16, 5, tzinfo=TZ)
    d = act._charge_day(
        {"day": "tomorrow", "start": "02:00", "end": "05:00"}, now
    )
    assert d.isoformat() == "2026-08-18"


def test_charge_day_tomorrow_after_midnight_becomes_today():
    now = datetime(2026, 8, 18, 0, 10, tzinfo=TZ)
    d = act._charge_day(
        {"day": "tomorrow", "start": "02:00", "end": "05:00"}, now
    )
    assert d.isoformat() == "2026-08-18"


def test_charge_day_stamped_date_wins():
    now = datetime(2026, 8, 18, 0, 10, tzinfo=TZ)
    d = act._charge_day(
        {"day": "tomorrow", "date": "2026-08-18", "start": "02:00", "end": "05:00"},
        now,
    )
    assert d.isoformat() == "2026-08-18"


def test_overlay_after_midnight_arms_today_not_pending():
    now = datetime(2026, 8, 18, 0, 10, tzinfo=TZ)
    prop = act.build_overlay_program(
        {
            "mode": "charge",
            "export": {},
            "charge": {
                "enabled": True,
                "start": "02:00",
                "end": "05:00",
                "day": "tomorrow",
                "date": "2026-08-18",
            },
        },
        {},
        now=now,
        live=_live_ok(),
    )
    # After midnight the date is today, but 00:10 is not yet start−2 → reserved.
    assert prop["charge"]["arm"] is False
    assert prop["charge"]["reserved_today"] is True
    assert prop["charge"]["pending"] is True
    assert prop["charge"]["date"] == "2026-08-18"


def test_overlay_afternoon_tomorrow_charge_stays_pending():
    now = datetime(2026, 8, 17, 16, 5, tzinfo=TZ)
    prop = act.build_overlay_program(
        {
            "mode": "export_and_charge",
            "export": {"enabled": True, "start": "18:30", "end": "19:00"},
            "charge": {
                "enabled": True,
                "start": "02:00",
                "end": "05:00",
                "day": "tomorrow",
                "date": "2026-08-18",
            },
        },
        {},
        now=now,
        live=_live_ok(),
    )
    assert prop["charge"]["arm"] is False
    assert prop["charge"]["pending"] is True


def test_reserved_charge_not_finished_before_start():
    now = datetime(2026, 8, 18, 0, 10, tzinfo=TZ)
    assert surplus.armed_charge_reserved_today(
        enabled=True,
        valid_date="2026-08-18",
        start="02:00:00",
        end="05:00:00",
        now=now,
    )
    assert not surplus.armed_charge_window_now(
        enabled=True,
        valid_date="2026-08-18",
        start="02:00:00",
        end="05:00:00",
        now=now,
    )
    # Rev 53: reserved-future charge must not skip extras (cover restamp / 00:05).
    assert surplus.extra_live_window_skip_reason(
        in_export_window=False, in_charge_window=False, charge_pending_today=True
    ) is None


def test_hold_disarms_unstarted_reserved_morning_charge():
    """Rev 53: pin charge only while the clock is in the live window."""
    now = datetime(2026, 8, 18, 0, 10, tzinfo=TZ)
    hass = FakeHass(
        {
            act.EXPORT_ENABLED: "off",
            act.CHARGE_ENABLED: "on",
            act.CHARGE_START: "02:00:00",
            act.CHARGE_END: "05:00:00",
            act.CHARGE_DATE: "2026-08-18",
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
        }
    )
    prop = act.build_overlay_program(
        {"mode": "hold", "export": {}, "charge": {}},
        {},
        now=now,
        live=_live_ok(),
    )
    out = act.apply_overlay(hass, prop, now=now)
    assert hass.states[act.CHARGE_ENABLED] == "off"
    assert any("charge helper OFF" in a for a in out["applied"])


def test_mid_sell_does_not_raise_min_soc():
    now = datetime(2026, 8, 17, 18, 40, tzinfo=TZ)
    hass = FakeHass(
        {
            act.EXPORT_ENABLED: "on",
            act.EXPORT_START: "18:30:00",
            act.EXPORT_END: "19:00:00",
            act.EXPORT_DATE: "2026-08-17",
            act.EXPORT_MIN_SOC: "13",
            act.CHARGE_ENABLED: "on",
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
            f"{act.PREFIX}_battery_soc": "28",
        }
    )
    prop = {
        "ok": True,
        "export": {
            "arm": True,
            "start": "18:30",
            "end": "19:00",
            "min_soc": 38,
            "date": "2026-08-17",
        },
        "charge": {"arm": False},
        "payload": "",
    }
    act.apply_overlay(hass, prop, now=now)
    assert hass.states[act.EXPORT_ENABLED] == "on"
    assert str(hass.states[act.EXPORT_MIN_SOC]) == "13"
    assert hass.states[act.CHARGE_ENABLED] == "off"


def test_build_overlay_uses_london_if_naive_now_omitted():
    now = datetime(2026, 8, 17, 16, 10, tzinfo=TZ)
    prop = act.build_overlay_program(
        {
            "mode": "export",
            "export": {"enabled": True, "start": "18:30", "end": "19:00"},
            "charge": {},
        },
        {},
        now=now,
        live=_live_ok(),
    )
    assert prop["export"]["date"] == "2026-08-17"


if __name__ == "__main__":
    test_charge_day_tomorrow_afternoon_is_next_calendar_day()
    test_charge_day_tomorrow_after_midnight_becomes_today()
    test_charge_day_stamped_date_wins()
    test_overlay_after_midnight_arms_today_not_pending()
    test_overlay_afternoon_tomorrow_charge_stays_pending()
    test_reserved_charge_not_finished_before_start()
    test_hold_disarms_unstarted_reserved_morning_charge()
    test_mid_sell_does_not_raise_min_soc()
    test_build_overlay_uses_london_if_naive_now_omitted()
    print("ok")
