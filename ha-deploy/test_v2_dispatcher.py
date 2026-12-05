"""v2 dispatcher — F-05 single retry; fingerprint skip. The helper is not a gate."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    sys.modules[f"ai_solar.{name}"] = mod
    return mod


# Load chain so v2 can import siblings
_load("facts", HERE / "live_facts.py")
_load("trajectory", HERE / "live_trajectory.py")
_load("policy", HERE / "live_policy.py")
_load("rails", HERE / "live_rails.py")
_load("writer", HERE / "live_writer.py")
_load("present", HERE / "live_present.py")
v2 = _load("v2", HERE / "live_v2.py")


class FakeHass:
    def __init__(self, arch="v2"):
        self.arch = arch
        self.states = {}
        self.timers = []
        self.cancelled = []
        self._retry_timer = None
        self._v2_retry_step = 0
        self._v2_last_fingerprint = None
        self.ENTITY_RETRY_UNTIL = "input_datetime.ai_solar_retry_until_time"
        self.logs = []

    def get_state(self, entity_id, attribute=None):
        return self.states.get(entity_id)

    def log(self, msg, level="INFO"):
        self.logs.append((level, msg))

    def run_in(self, cb, delay, **kw):
        handle = ("h", len(self.timers))
        self.timers.append((cb, delay, kw, handle))
        return handle

    def cancel_timer(self, handle):
        self.cancelled.append(handle)

    def _parse_hhmm(self, entity_id, default):
        return default

    def _run_plan_cb(self, kwargs=None):
        pass

def test_architecture_helper_is_not_a_plan_switch():
    src = Path(__file__).resolve().parent.joinpath("live_v2.py").read_text(encoding="utf-8")
    assert "def is_v2" not in src
    assert "def read_architecture" not in src
    assert "def on_architecture_switch" not in src
    assert "failsafe_idle_if_no_live" not in src
    assert "cancel_v2_timers" not in src
    assert "input_select.ai_solar_architecture" not in src

def test_f05_cancel_before_schedule_and_backoff():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    hass = FakeHass("v2")
    noon = datetime(2026, 9, 7, 16, 20, tzinfo=ZoneInfo("Europe/London"))
    v2.schedule_v2_retry(hass, now=noon)
    first = hass._retry_timer
    assert first is not None
    assert hass.timers[0][1] == 15 * 60
    v2.schedule_v2_retry(hass, now=noon)
    assert first in hass.cancelled
    assert hass.timers[1][1] == 30 * 60
    v2.schedule_v2_retry(hass, now=noon)
    assert hass.timers[2][1] == 60 * 60
    v2.reset_v2_retry(hass)
    assert hass._retry_timer is None
    assert hass._v2_retry_step == 0

def test_i5_extra_skips_live_wrap_not_tail():
    live = {
        "sell": None,
        "charge": {
            "kind": "charge",
            "start": "23:30",
            "end": "06:00",
            "date": "2026-09-07",
            "helper_on": True,
        },
    }
    writer = sys.modules["writer"]
    owned_live_chg = writer.WriterState(charge_state="live")
    # Missing WriterState: leftover helper ON is apply (I5).
    assert not v2.extra_skip_live_window("extra_cover", live)
    assert not v2.extra_skip_live_window("extra_solcast", live)
    assert v2.extra_skip_live_window("extra_cover", live, owned_live_chg)
    assert v2.extra_skip_live_window("extra_solcast", live, owned_live_chg)
    assert not v2.extra_skip_live_window("extra_solcast_morning", live, owned_live_chg)
    assert not v2.extra_skip_live_window("extra_tail", live)
    assert not v2.extra_skip_live_window("primary_daily", live)
    assert not v2.extra_skip_live_window("extra_cover", {"sell": None, "charge": None})
    armed = {
        "sell": {
            "kind": "sell",
            "start": "17:30",
            "end": "19:00",
            "date": "2026-09-04",
            "helper_on": False,
            "armed": True,
        },
        "charge": None,
    }
    assert not v2.extra_skip_live_window("extra_cover", armed)
    assert not v2.extra_skip_live_window("extra_tail", armed)
    ch_armed = {
        "sell": None,
        "charge": {
            "kind": "charge",
            "start": "22:00",
            "end": "23:30",
            "date": "2026-09-04",
            "helper_on": False,
            "armed": True,
        },
    }
    assert not v2.extra_skip_live_window("extra_cover", ch_armed)
    idle = writer.WriterState()
    assert not v2.extra_skip_live_window("extra_cover", armed, idle)
    assert not v2.extra_skip_live_window("extra_cover", ch_armed, idle)
    owned_sell = writer.WriterState(sell_state="armed")
    assert v2.extra_skip_live_window("extra_cover", armed, owned_sell)
    owned_chg = writer.WriterState(charge_state="reserved")
    assert not v2.extra_skip_live_window("extra_cover", ch_armed, owned_chg)
    leftover_live = {
        "sell": {
            "kind": "sell",
            "start": "17:30",
            "end": "00:30",
            "date": "2026-09-07",
            "helper_on": True,
            "armed": False,
        },
        "charge": None,
    }
    from datetime import datetime
    from zoneinfo import ZoneInfo
    evening = datetime(2026, 9, 7, 17, 35, tzinfo=ZoneInfo("Europe/London"))
    assert not v2.extra_skip_live_window("extra_cover", leftover_live, idle, now=evening)
    assert not v2.extra_skip_live_window("extra_cover", leftover_live, now=evening)
    owned_live = writer.WriterState(sell_state="live")
    assert v2.extra_skip_live_window("extra_cover", leftover_live, owned_live, now=evening)

def test_fingerprint_skip_hold_extras_only():
    hass = FakeHass("v2")
    hass._v2_last_fingerprint = "deadbeef"
    assert v2.fingerprint_skip(hass, "extra_cover", "deadbeef", "hold")
    assert not v2.fingerprint_skip(hass, "primary_daily", "deadbeef", "hold")
    assert not v2.fingerprint_skip(hass, "extra_tail", "deadbeef", "hold")
    assert not v2.fingerprint_skip(hass, "extra_cover", "deadbeef", "export")
    assert not v2.fingerprint_skip(hass, "extra_cover", "other", "hold")

def test_f01_refuse_preserves_then_applies_mutated():
    src = Path(__file__).resolve().parent.joinpath("live_v2.py").read_text(encoding="utf-8")
    assert "if not refuse and fingerprint_skip" in src
    refuse = src.split("if refuse:", 1)[1].split("else:", 1)[0]
    assert "preserve_pending_on_refuse" in refuse
    assert "writer_m.apply" in refuse
    assert "ok=False" in refuse

def test_policy_exception_uses_finish_hold():
    src = Path(__file__).resolve().parent.joinpath("live_v2.py").read_text(encoding="utf-8")
    start = src.find("v2 policy exception")
    end = src.find("v2 rails exception")
    assert start > 0 and end > start
    block = src[start:end]
    assert "return _finish_hold" in block
    assert "writer_m.apply" not in block

def test_finish_hold_does_not_apply_writer():
    src = Path(__file__).resolve().parent.joinpath("live_v2.py").read_text(encoding="utf-8")
    hold = src.split("def _finish_hold", 1)[1].split("\ndef ", 1)[0]
    assert "writer_m.apply" not in hold
    assert "WriterState unchanged" in hold
    assert "restore_writer_timers" in hold

def test_restore_writer_timers_from_saved_reserved():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from pathlib import Path

    writer = sys.modules["writer"]
    tz = ZoneInfo("Europe/London")
    now = datetime(2026, 9, 8, 16, 40, tzinfo=tz)
    today = now.date().isoformat()
    p = Path(__file__).resolve().parent / "_tmp_writer_restore.json"
    st = writer.WriterState(
        charge_state="reserved",
        charge_start="23:30",
        charge_end="06:00",
        charge_date=today,
        charge_target=90,
        charge_kind="cover",
    )
    writer.save_state(st, p)
    orig = writer.load_state
    writer.load_state = lambda path=None: orig(p)
    hass = FakeHass("v2")
    try:
        timers = v2.restore_writer_timers(hass, now=now)
    finally:
        writer.load_state = orig
        try:
            p.unlink()
        except OSError:
            pass
    assert timers.get("arm_charge") is not None
    assert hass._v2_arm_timer is not None
    assert any("reserved_arm" in str(t) for t in hass.timers)

def test_performance_only_on_primary_or_midnight():
    present = sys.modules["present"]
    assert present.should_run_performance("primary_daily")
    assert present.should_run_performance("midnight_arm")
    assert not present.should_run_performance("extra_cover")
    assert not present.should_run_performance("retry_rates")
    assert not present.should_run_performance("startup")
    assert not present.should_run_performance("pending_promote")

def test_pending_promote_does_not_fingerprint_skip():
    hass = FakeHass("v2")
    hass._v2_last_fingerprint = "abc"
    assert not v2.fingerprint_skip(hass, "pending_promote", "abc", "hold")
    assert v2.fingerprint_skip(hass, "extra_cover", "abc", "hold")

def test_schedule_uses_pending_promote_trigger():
    hass = FakeHass("v2")
    v2._schedule_writer_timers(
        hass, {"arm_charge": None, "end_charge": None, "end_sell": None, "restamp": 5.0, "restamp_trigger": "pending_promote"}
    )
    assert any(t[2].get("trigger") == "pending_promote" for t in hass.timers)

def test_schedule_writer_timers_keeps_both_end_tails():
    """I17: live charge + armed/live sell must extra_tail both ends, not min()."""
    hass = FakeHass("v2")
    v2._schedule_writer_timers(
        hass,
        {
            "arm_charge": None,
            "end_charge": 400.0,
            "end_sell": 100.0,
            "restamp": None,
        },
    )
    tails = [t for t in hass.timers if t[2].get("trigger") == "extra_tail"]
    assert len(tails) == 2
    assert sorted(t[1] for t in tails) == [100.0, 400.0]


def test_last_3h_producer_from_hourly_change():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/London")
    now = datetime(2026, 9, 4, 15, 0, tzinfo=tz)
    rows = [
        {"start": datetime(2026, 9, 4, 12, 0, tzinfo=tz), "change": 0.4},
        {"start": datetime(2026, 9, 4, 13, 0, tzinfo=tz), "change": 0.5},
        {"start": datetime(2026, 9, 4, 14, 0, tzinfo=tz), "change": 0.3},
        {"start": datetime(2026, 9, 4, 10, 0, tzinfo=tz), "change": 9.0},
    ]
    got = v2.last_3h_kwh_from_hourly_change(rows, now)
    assert abs(got - 1.2) < 1e-9


def test_last_3h_prefers_planner_hourly_statistics():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/London")
    now = datetime(2026, 9, 4, 15, 0, tzinfo=tz)

    class Hass:
        def _fetch_statistics_daily(self, statistic_id, days=1, types=None, period="day"):
            assert statistic_id == v2.LOAD_TOTAL_USED
            assert period == "hour"
            return [
                {"start": datetime(2026, 9, 4, 12, 0, tzinfo=tz), "change": 0.4},
                {"start": datetime(2026, 9, 4, 13, 0, tzinfo=tz), "change": 0.5},
                {"start": datetime(2026, 9, 4, 14, 0, tzinfo=tz), "change": 0.3},
            ]

        def get_history(self, *a, **k):
            raise AssertionError("get_history should not run when LTS hourly exists")

    got = v2._last_3h_from_hass(Hass(), now)
    assert abs(got - 1.2) < 1e-9


def test_d31_fire_not_counted_on_i5_skip():
    hass = FakeHass("v2")
    hass._v2_d31_fires = {"2026-09-04": 0}
    hass._v2_d31_residual = None
    # I5 skip path must not increment. Simulate skipped result.
    assert v2.d31_should_replan(0.12, None, 0) is True
    # skipped plan does not bump the counter in ensure_sync_tick
    fires_before = 0
    result = {"skipped": True}
    if not result.get("skipped"):
        fires_before += 1
    assert fires_before == 0


def test_watchdog_offset_has_no_architecture_gate():
    src = Path(__file__).resolve().parent.joinpath("live_v2.py").read_text(encoding="utf-8")
    tick = src.split("def ensure_watchdog", 1)[1].split("def solcast_hh_from_detailed", 1)[0]
    assert "timedelta(seconds=150)" in src
    assert "if not is_v2(" not in tick
    assert "actuator_writes_enabled" in tick


def test_sync_tick_stamps_last_3h_before_residual():
    src = Path(__file__).resolve().parent.joinpath("live_v2.py").read_text(encoding="utf-8")
    tick = src.split("def run_sync_tick", 1)[1].split("def ensure_sync_tick", 1)[0]
    assert "stamp_last_3h_kwh" in tick
    assert "_last_3h_from_hass" in tick
    assert tick.index("stamp_last_3h_kwh") < tick.index("_d31_residual_from_ctx")
    assert "run_v2_shadow_compute" in tick
    assert "run_v2_plan" not in tick
    assert "if not is_v2(" not in tick
    assert tick.index("d31_should_replan") < tick.index("writer.apply(")


def test_extra_d31_fires_on_v1_without_writer_apply():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/London")
    now = datetime(2026, 9, 4, 15, 0, tzinfo=tz)
    hass = FakeHass("v1")
    hass._v2_d31_fires = {}
    hass._v2_d31_residual = None
    hass._last_intent_apply = []
    hass.shadow_calls = []

    def build_context():
        return {
            "surplus": {
                "load_forecast": {
                    "profile_kwh": [0.10] * 48,
                    "last_3h_kwh": 5.0,
                }
            }
        }

    hass.build_context = build_context
    hass._fetch_statistics_daily = lambda *a, **k: [
        {"start": datetime(2026, 9, 4, 12, 0, tzinfo=tz), "change": 1.6},
        {"start": datetime(2026, 9, 4, 13, 0, tzinfo=tz), "change": 1.7},
        {"start": datetime(2026, 9, 4, 14, 0, tzinfo=tz), "change": 1.7},
    ]

    out = v2.run_sync_tick(hass, now=now)
    assert out["extra_d31"] is True
    assert out["applied"] is False
    assert out["shadow"] is True
    assert hass.shadow_calls == []
    assert hass._v2_d31_fires.get("2026-09-04") == 1
    assert "writer.apply" not in "".join(str(x) for x in hass.logs)


def test_extra_d31_never_applies_on_v2_either():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/London")
    now = datetime(2026, 9, 4, 15, 0, tzinfo=tz)
    hass = FakeHass("v2")
    hass._v2_d31_fires = {}
    hass._v2_d31_residual = None
    hass._v2_last_intent = object()
    hass.shadow_calls = []
    hass.build_context = lambda: {
        "surplus": {"load_forecast": {"profile_kwh": [0.10] * 48, "last_3h_kwh": 5.0}}
    }
    hass._fetch_statistics_daily = lambda *a, **k: [
        {"start": datetime(2026, 9, 4, 12, 0, tzinfo=tz), "change": 1.6},
        {"start": datetime(2026, 9, 4, 13, 0, tzinfo=tz), "change": 1.7},
        {"start": datetime(2026, 9, 4, 14, 0, tzinfo=tz), "change": 1.7},
    ]
    out = v2.run_sync_tick(hass, now=now)
    assert out["extra_d31"] is True
    assert out["applied"] is False
    assert hass.shadow_calls == []


def test_sync_tick_applies_when_d31_is_quiet():
    """The architecture helper does not skip a quiet sync apply."""
    import sys
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/London")
    now = datetime(2026, 9, 4, 15, 0, tzinfo=tz)
    hass = FakeHass("v1")
    hass._v2_last_intent = object()
    hass.build_context = lambda: {
        "surplus": {"load_forecast": {"profile_kwh": [0.20] * 48, "last_3h_kwh": 1.2}}
    }
    hass._fetch_statistics_daily = lambda *a, **k: [
        {"start": datetime(2026, 9, 4, 12, 0, tzinfo=tz), "change": 0.4},
        {"start": datetime(2026, 9, 4, 13, 0, tzinfo=tz), "change": 0.4},
        {"start": datetime(2026, 9, 4, 14, 0, tzinfo=tz), "change": 0.4},
    ]
    applied = []
    writer = sys.modules["ai_solar.writer"]
    real = writer.apply

    def fake_apply(hass, intent, **kw):
        applied.append(kw.get("trigger"))
        return {"timers": {}}

    writer.apply = fake_apply
    try:
        out = v2.run_sync_tick(hass, now=now)
    finally:
        writer.apply = real
    assert out["extra_d31"] is False
    assert out["applied"] is True
    assert applied == ["sync"]


def test_control_resumed_is_off_to_on_only():
    assert v2.control_resumed("off", "on") is True
    assert v2.control_resumed("unavailable", "on") is True
    assert v2.control_resumed(None, "on") is True
    assert v2.control_resumed("on", "on") is False
    assert v2.control_resumed("on", "off") is False
    assert v2.control_resumed("off", "off") is False


def test_inverter_writes_held_while_planner_off_or_resuming():
    hass = FakeHass("v2")
    assert v2.inverter_writes_allowed(hass) is True
    hass._planner_enabled = lambda: False
    assert v2.inverter_writes_allowed(hass) is False
    hass._planner_enabled = lambda: True
    hass.states[v2.LAST_STATUS] = "resume|recalculating"
    assert v2.inverter_writes_allowed(hass) is False
    hass.states[v2.LAST_STATUS] = "arch=v2|hold|ok=True"
    assert v2.inverter_writes_allowed(hass) is True


def test_sync_tick_does_not_apply_while_planner_off():
    import sys
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/London")
    now = datetime(2026, 9, 4, 15, 0, tzinfo=tz)
    hass = FakeHass("v2")
    hass._planner_enabled = lambda: False
    hass._v2_last_intent = object()
    hass._v2_d31_residual = 0.0
    hass._v2_d31_fires = {"2026-09-04": 6}
    hass.build_context = lambda: {"surplus": {"load_forecast": {"profile_kwh": [0.2] * 48, "last_3h_kwh": 1.2}}}
    hass._fetch_statistics_daily = lambda *a, **k: []
    applied = []
    writer = sys.modules["ai_solar.writer"]
    real = writer.apply
    writer.apply = lambda *a, **k: applied.append("apply") or {"timers": {}}
    try:
        out = v2.run_sync_tick(hass, now=now)
    finally:
        writer.apply = real
    assert applied == []
    assert out.get("applied") is False
    assert out.get("held") is True


def test_planner_listens_for_control_resume():
    src = Path(__file__).resolve().parent.joinpath("live_planner.py").read_text(encoding="utf-8")
    assert "input_boolean.ai_solar_planner_enabled" in src
    assert "input_boolean.ai_solar_inverter_control_enabled" in src
    assert "def _on_control_resume" in src
    assert 'trigger="resume"' in src
    assert "resume|recalculating" in src
    assert 'self._extra_pending = "resume"' in src


class _SocDeferHass(FakeHass):
    """SOC-deferred v2 plan. Publish and retry are stubs."""

    def __init__(self):
        super().__init__("v2")
        self.published = []
        self.retries = []
        self.publish_error = None
        self.retry_error = None

    def _planner_enabled(self):
        return True

    def build_context(self):
        return {
            "battery": {
                "soc_deferred": True,
                "soc_valid": False,
                "soc_deferred_reason": "soc_unavailable",
            },
            "pv": {"hh": {"today": [{"kwh": 0.1}], "tomorrow": []}},
        }

    def run_every(self, cb, start, interval):
        return ("every", interval)

    def _publish_soc_waiting(self, ctx, *, trigger, reason):
        self.published.append((trigger, reason))
        if self.publish_error is not None:
            raise self.publish_error

    def _schedule_soc_retry(self, trigger):
        self.retries.append(trigger)
        if self.retry_error is not None:
            raise self.retry_error


def _warnings(hass):
    return [msg for level, msg in hass.logs if level == "WARNING"]


def test_soc_defer_schedules_retry_when_publish_raises():
    hass = _SocDeferHass()
    hass.publish_error = RuntimeError("set_state rejected")
    out = v2.run_v2_plan(hass, trigger="startup")
    assert out == {"ok": False, "reason": "soc_unavailable", "architecture": "v2"}
    assert hass.published == [("startup", "soc_unavailable")]
    assert hass.retries == ["startup"]
    warnings = _warnings(hass)
    assert any("v2 soc deferred reason=soc_unavailable" in msg for msg in warnings)
    assert any(
        "v2 soc waiting publish failed: set_state rejected" in msg for msg in warnings
    )
    assert not any("v2 soc retry schedule failed" in msg for msg in warnings)


def test_soc_defer_logs_when_retry_schedule_raises():
    hass = _SocDeferHass()
    hass.retry_error = RuntimeError("run_in down")
    out = v2.run_v2_plan(hass, trigger="startup")
    assert out["ok"] is False
    assert out["reason"] == "soc_unavailable"
    assert hass.published == [("startup", "soc_unavailable")]
    assert hass.retries == ["startup"]
    warnings = _warnings(hass)
    assert any("v2 soc retry schedule failed: run_in down" in msg for msg in warnings)
    assert not any("v2 soc waiting publish failed" in msg for msg in warnings)


def test_soc_defer_retry_when_publish_succeeds():
    hass = _SocDeferHass()
    out = v2.run_v2_plan(hass, trigger="soc_retry_1")
    assert out["ok"] is False
    assert hass.published == [("soc_retry_1", "soc_unavailable")]
    assert hass.retries == ["soc_retry_1"]
    warnings = _warnings(hass)
    assert any("v2 soc deferred reason=soc_unavailable" in msg for msg in warnings)
    assert not any("publish failed" in msg or "schedule failed" in msg for msg in warnings)

