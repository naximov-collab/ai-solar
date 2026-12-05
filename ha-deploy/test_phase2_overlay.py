"""Rev 46 Phase 2 overlay — never rewrite SunSynk times."""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent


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


def test_hold_emits_no_times_no_pav():
    prop = act.build_overlay_program(
        {"mode": "hold", "export": {}, "charge": {}},
        {},
        live=_live_ok(),
    )
    blob = str(prop.get("payload")) + str(prop.get("settings"))
    assert "s1" not in blob
    assert "pav" not in blob
    assert "sellTime" not in blob
    assert prop["export"]["arm"] is False
    assert prop["ok"] is True


def test_export_programs_helpers_not_slot_times():
    prop = act.build_overlay_program(
        {
            "mode": "export",
            "export": {"enabled": True, "start": "16:30", "end": "19:00"},
            "charge": {},
            "meta": {"arbitrage_mode": True},
        },
        {"battery": {"arbitrage_mode": True, "arbitrage_keep_soc_pct": 13}},
        now=datetime(2026, 8, 17, 16, 10),
        live=_live_ok(),
    )
    assert prop["export"]["arm"] is True
    assert prop["export"]["min_soc"] == 20
    assert prop["export"]["payload_when_on"] == "v2#swm:0"
    assert prop["export"]["payload_when_off"] == "v2#swm:2"
    assert act.payload_is_safe(prop["export"]["payload_when_on"])
    assert "s1:" not in (prop.get("payload") or "")


def test_wrong_live_slots_refuses():
    prop = act.build_overlay_program(
        {"mode": "export", "export": {"enabled": True, "start": "16:30", "end": "19:00"}, "charge": {}},
        {},
        live=_live_ok(ok=False, times=["00:30", "05:00", "10:00", "14:00", "16:00", "20:00"], reason="mismatch"),
    )
    assert prop["ok"] is False
    assert prop["export"]["arm"] is False


def test_timer_off_refuses_rather_than_rewriting_pav():
    prop = act.build_overlay_program(
        {"mode": "hold", "export": {}, "charge": {}},
        {},
        live=_live_ok(pav="0"),
    )
    assert prop["ok"] is False
    assert any("Use Timer" in n for n in prop["notes"])


def test_payload_safety_rejects_times_and_pav():
    assert act.payload_is_safe("v2#swm:2") is True
    assert act.payload_is_safe("v2#c1:10;c2:10;c3:10;c4:10;c5:10;c6:10") is True
    assert act.payload_is_safe("v2#swm:2;pav:0") is False
    assert act.payload_is_safe("v2#s1:00:00;s2:05:00") is False
    assert act.payload_is_safe("v2#em:0") is False
    assert act.format_v2_system({"peakAndVallery": "0", "sysWorkMode": "2"}) in ("", "v2#swm:2")
    # peakAndVallery is not in ALLOWED_DIRECT so it is dropped
    assert "pav" not in act.format_v2_system({"peakAndVallery": "0", "sysWorkMode": "2"})


def test_helper_max_is_100():
    assert act.SETTINGS_MAX == 100
    long_caps = {f"cap{i}": "100" for i in range(1, 7)}
    p = act.format_v2_system(long_caps)
    assert p == "" or len(p) <= 100


def test_apply_hold_turns_helpers_off_and_silences_octopus():
    hass = FakeHass(
        {
            act.EXPORT_ENABLED: "on",
            act.CHARGE_ENABLED: "off",
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
            act.COMPETING_WRITERS[1]: "on",
            f"{act.PREFIX}_sysworkmode": "2",
        }
    )
    prop = act.build_overlay_program(
        {"mode": "hold", "export": {}, "charge": {}},
        {},
        live=_live_ok(),
    )
    out = act.apply_overlay(hass, prop)
    assert hass.states[act.EXPORT_ENABLED] == "off"
    assert hass.states[act.COMPETING_WRITERS[1]] == "off"
    assert out["export_armed"] is False
    services = [c[0] for c in hass.calls]
    assert "input_text/set_value" not in services  # already swm=2, no direct write


def test_apply_export_sets_window_before_enable():
    hass = FakeHass(
        {
            act.EXPORT_ENABLED: "off",
            act.CHARGE_ENABLED: "off",
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
        }
    )
    prop = act.build_overlay_program(
        {
            "mode": "export",
            "export": {"enabled": True, "start": "16:30", "end": "19:00"},
            "charge": {},
        },
        {"battery": {"hard_min_soc_pct": 10, "post_export_target_soc_pct": 33}},
        now=datetime(2026, 8, 17, 16, 10),
        live=_live_ok(),
    )
    out = act.apply_overlay(hass, prop)
    assert out["export_armed"] is True
    assert hass.states[act.EXPORT_ENABLED] == "on"
    assert hass.states[act.EXPORT_START] == "16:30:00"
    assert hass.states[act.EXPORT_END] == "19:00:00"
    # no time-slot write
    for svc, kw in hass.calls:
        val = str(kw.get("value") or "")
        assert "s1:" not in val
        assert "pav" not in val


def test_apply_respects_export_gate_off():
    hass = FakeHass(
        {
            act.EXPORT_ENABLED: "off",
            act.AI_EXPORT_GATE: "off",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "on",
            act.CHARGE_AUTOMATION: "on",
        }
    )
    prop = act.build_overlay_program(
        {"mode": "export", "export": {"enabled": True, "start": "16:30", "end": "19:00"}, "charge": {}},
        {},
        now=datetime(2026, 8, 17, 16, 10),
        live=_live_ok(),
    )
    out = act.apply_overlay(hass, prop)
    assert out["export_armed"] is False
    assert hass.states.get(act.EXPORT_ENABLED) != "on"


def test_apply_refuses_if_export_automation_off():
    hass = FakeHass(
        {
            act.AI_EXPORT_GATE: "on",
            act.AI_CHARGE_GATE: "on",
            act.EXPORT_AUTOMATION: "off",
            act.CHARGE_AUTOMATION: "on",
            act.EXPORT_ENABLED: "off",
        }
    )
    prop = act.build_overlay_program(
        {"mode": "export", "export": {"enabled": True, "start": "16:30", "end": "19:00"}, "charge": {}},
        {},
        now=datetime(2026, 8, 17, 16, 10),
        live=_live_ok(),
    )
    out = act.apply_overlay(hass, prop)
    assert out["export_armed"] is False
    assert any("export automation is OFF" in e for e in out["errors"])


def test_grok_maps_still_ignored():
    assert act.build_proposal_from_grok_meta({"meta": {"phase2_settings_proposal": {"payload": "v2#swm:0"}}}) is None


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
