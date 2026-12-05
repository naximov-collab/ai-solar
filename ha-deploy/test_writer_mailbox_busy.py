"""Audit fix 1 (13 Nov 2026): the AppDaemon writer never overwrites an unread mailbox payload."""
import pytest

import live_writer as w


class FakeHass:
    def __init__(self, mailbox=""):
        self.states = {w.SETTINGS_ENTITY: mailbox}
        self.calls = []

    def get_state(self, entity_id, attribute=None):
        return self.states.get(entity_id)

    def call_service(self, domain_service, **kwargs):
        self.calls.append((domain_service, kwargs))
        if domain_service == "input_text/set_value":
            self.states[kwargs["entity_id"]] = kwargs["value"]


@pytest.mark.parametrize("value", ["", None, "unknown", "unavailable", "  "])
def test_empty_or_unknown_mailbox_is_free(value):
    h = FakeHass(value)
    w._call(h, "input_text/set_value", entity_id=w.SETTINGS_ENTITY, value="v2#c5:18")
    assert h.calls and h.states[w.SETTINGS_ENTITY] == "v2#c5:18"


def test_unread_payload_blocks_mailbox_write():
    h = FakeHass("v2#swm:0")
    with pytest.raises(w._io.MailboxBusy):
        w._call(h, "input_text/set_value", entity_id=w.SETTINGS_ENTITY, value="v2#c5:18")
    assert h.calls == [] and h.states[w.SETTINGS_ENTITY] == "v2#swm:0"


def test_busy_mailbox_does_not_block_other_helpers():
    h = FakeHass("v2#swm:0")
    w._call(h, "input_boolean/turn_on", entity_id="input_boolean.force_battery_charge")
    w._call(h, "input_text/set_value", entity_id="input_text.ai_solar_last_status", value="x")
    assert len(h.calls) == 2


def test_write_idle_caps_reports_busy_instead_of_claiming_success():
    h = FakeHass("v2#solarSell:1")
    msg = w.write_idle_caps(h, reason="watchdog")
    assert msg.startswith("idle caps failed") and "mailbox busy" in msg
    assert h.calls == []
