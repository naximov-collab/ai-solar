"""Charge-cap failsafe: never push unplanned high SoC to all slots except 16:00–20:00."""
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


def _live_ok(**over):
    d = {
        "ok": True,
        "times": list(act.FIXED_SLOT_TIMES),
        "caps": ["10"] * 6,
        "swm": "2",
        "pav": "1",
        "em": "1",
        "solar_sell": "0",
    }
    d.update(over)
    return d


BAD_90 = "v2#c1:90;c2:90;c3:90;c4:90;c5:10;c6:90"
IDLE = "v2#c1:10;c2:10;c3:10;c4:10;c5:10;c6:10"


def test_blocks_90_percent_outside_window():
    reason = act.high_cap_payload_blocked(
        BAD_90, in_charge_window=False, planned_target=24
    )
    assert reason
    assert "outside live charge window" in reason


def test_allows_sized_target_inside_window():
    ok = "v2#c1:24;c2:24;c3:24;c4:24;c5:10;c6:24"
    assert (
        act.high_cap_payload_blocked(ok, in_charge_window=True, planned_target=24)
        is None
    )


def test_blocks_90_when_plan_target_is_24():
    reason = act.high_cap_payload_blocked(
        BAD_90, in_charge_window=True, planned_target=24
    )
    assert reason
    assert "above planned target" in reason


def test_c5_must_stay_10():
    reason = act.high_cap_payload_blocked(
        "v2#c1:24;c2:24;c3:24;c4:24;c5:90;c6:24",
        in_charge_window=True,
        planned_target=24,
    )
    assert reason
    assert "c5" in reason


def test_idle_payload_always_allowed():
    assert act.high_cap_payload_blocked(IDLE, in_charge_window=False) is None
    assert act.payload_is_safe(IDLE) is True


def test_overnight_reserved_charge_does_not_arm_helper():
    """Incident shape: 00:15 plan reserved 13:30–14:00 — must not raise caps."""
    prop = act.build_overlay_program(
        {
            "mode": "charge",
            "charge": {
                "enabled": True,
                "start": "13:30",
                "end": "14:00",
                "date": "2026-08-19",
                "soc_end_pct": 24,
            },
            "export": {},
        },
        {"constraints": {"charge_soc_ceiling": 90}},
        now=datetime(2026, 8, 19, 0, 15, tzinfo=TZ),
        live=_live_ok(),
    )
    assert prop["charge"]["arm"] is False
    assert prop["charge"]["reserved_today"] is True
    assert prop["charge"]["target"] == 24
    assert prop["charge"]["payload_when_off"] == IDLE
    assert prop["charge"]["payload_when_on"] == IDLE


def test_apply_overnight_reserved_keeps_helper_off_and_writes_idle():
    hass = FakeHass(
        {
            act.CHARGE_ENABLED: "off",
            act.AI_CHARGE_GATE: "on",
            act.AI_EXPORT_GATE: "on",
            act.CHARGE_AUTOMATION: "on",
            act.EXPORT_AUTOMATION: "on",
            f"{act.PREFIX}_cap1": "90",
            f"{act.PREFIX}_cap2": "90",
            f"{act.PREFIX}_cap3": "90",
            f"{act.PREFIX}_cap4": "90",
            f"{act.PREFIX}_cap5": "10",
            f"{act.PREFIX}_cap6": "90",
        }
    )
    prop = act.build_overlay_program(
        {
            "mode": "charge",
            "charge": {
                "enabled": True,
                "start": "13:30",
                "end": "14:00",
                "date": "2026-08-19",
                "soc_end_pct": 24,
            },
            "export": {},
        },
        {},
        now=datetime(2026, 8, 19, 0, 15, tzinfo=TZ),
        live=_live_ok(caps=["90", "90", "90", "90", "10", "90"]),
    )
    out = act.apply_overlay(hass, prop, now=datetime(2026, 8, 19, 0, 15, tzinfo=TZ))
    assert out["charge_armed"] is False
    assert hass.states.get(act.CHARGE_ENABLED) != "on"
    settings = [
        kw.get("value")
        for svc, kw in hass.calls
        if svc == "input_text/set_value"
    ]
    assert IDLE in settings
    assert BAD_90 not in settings
    assert any("FAILSAFE" in a for a in out["applied"])


def test_hold_after_helper_off_reverts_90_to_10():
    """06:35 HOLD turned Force Grid off; failsafe must write 10%, not 90%."""
    hass = FakeHass(
        {
            act.CHARGE_ENABLED: "on",
            act.CHARGE_START: "13:30:00",
            act.CHARGE_END: "14:00:00",
            act.CHARGE_DATE: "2026-08-19",
            act.AI_CHARGE_GATE: "on",
            act.AI_EXPORT_GATE: "on",
            act.CHARGE_AUTOMATION: "on",
            act.EXPORT_AUTOMATION: "on",
            f"{act.PREFIX}_cap1": "90",
            f"{act.PREFIX}_sysworkmode": "2",
        }
    )
    prop = act.build_overlay_program(
        {"mode": "hold", "export": {}, "charge": {}},
        {},
        now=datetime(2026, 8, 19, 6, 35, tzinfo=TZ),
        live=_live_ok(caps=["90", "90", "90", "90", "10", "90"]),
    )
    out = act.apply_overlay(hass, prop, now=datetime(2026, 8, 19, 6, 35, tzinfo=TZ))
    assert hass.states[act.CHARGE_ENABLED] == "off"
    settings = [
        kw.get("value")
        for svc, kw in hass.calls
        if svc == "input_text/set_value"
    ]
    assert IDLE in settings
    assert BAD_90 not in settings
    assert any("FAILSAFE" in a for a in out["applied"])


def test_in_window_charge_still_arms():
    prop = act.build_overlay_program(
        {
            "mode": "charge",
            "charge": {
                "enabled": True,
                "start": "22:30",
                "end": "23:00",
                "date": "2026-08-18",
                "soc_end_pct": 24,
            },
            "export": {},
        },
        {},
        now=datetime(2026, 8, 18, 22, 31, tzinfo=TZ),
        live=_live_ok(),
    )
    assert prop["charge"]["arm"] is True
    assert prop["charge"]["target"] == 24
    assert "c1:24" in prop["charge"]["payload_when_on"]


if __name__ == "__main__":
    tests = [v for k, v in globals().items() if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"OK  {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    if failed:
        raise SystemExit(failed)
    print(f"{len(tests)} passed")
