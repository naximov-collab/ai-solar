"""AppDaemon app. Read-only sensor. Never writes the inverter."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

try:
    import hassapi as hass
except ImportError:  # desktop pytest has no AppDaemon
    hass = None

try:
    from .backtest_runner import (
        HIST_FALLBACK,
        STATS_FALLBACK,
        engine_replay_command,
        evaluate,
        find_engine_script,
        load_scenario,
        parse_replay_text,
        resolve_existing,
    )
except ImportError:
    from backtest_runner import (
        HIST_FALLBACK,
        STATS_FALLBACK,
        engine_replay_command,
        evaluate,
        find_engine_script,
        load_scenario,
        parse_replay_text,
        resolve_existing,
    )


def sensor_payload(result: dict) -> dict:
    state = "pass" if result.get("pass") else "fail"
    return {
        "state": state,
        "attributes": {
            "name": result.get("name"),
            "hours_under_20": result.get("hours_under_20"),
            "bms_trips": result.get("bms_trips"),
            "house_gbp_delta": result.get("house_gbp_delta"),
            "failures": result.get("failures") or [],
            "writes_inverter": False,
            "architecture_control": False,
        },
    }


def _safe_attrs(**extra) -> dict:
    attrs = {"writes_inverter": False, "architecture_control": False}
    attrs.update(extra)
    return attrs


def score_replay(scenario: dict, replay_text: str = "", python: str | None = None) -> dict:
    """Score pasted replay text, or run the on-host replay_v2 engine."""
    if replay_text:
        result = evaluate(parse_replay_text(replay_text), scenario)
        result["returncode"] = 0
        return result
    script = find_engine_script()
    if not script:
        return {
            "name": scenario.get("name"),
            "pass": False,
            "failures": ["engine_missing"],
            "hours_under_20": None,
            "bms_trips": None,
            "house_gbp_delta": None,
            "writes_inverter": False,
            "state": "engine_missing",
        }
    hist = resolve_existing(str(scenario.get("hist") or ""), HIST_FALLBACK)
    stats = resolve_existing(str(scenario.get("stats") or ""), STATS_FALLBACK)
    cmd = engine_replay_command(scenario, python or sys.executable, script, hist, stats)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    result = evaluate(parse_replay_text((proc.stdout or "") + "\n" + (proc.stderr or "")), scenario)
    result["returncode"] = proc.returncode
    result["command"] = cmd
    if proc.returncode != 0:
        result["pass"] = False
        result["failures"] = list(result["failures"]) + ["replay_exit"]
        result["stderr_tail"] = (proc.stderr or "")[-300:]
    return result


if hass is not None:

    class BacktestApp(hass.Hass):
        def initialize(self):
            self.set_state(
                "sensor.ai_solar_backtest",
                state="starting",
                attributes=_safe_attrs(),
            )
            self.listen_event(self._run, "ai_solar_run_backtest")
            self._scenario = str(Path(__file__).resolve().parent / "scenarios" / "sample_day.json")
            self.run_in(self._startup, 1)

        def _startup(self, kwargs):
            del kwargs
            self._score_file(self._scenario, "")

        def _run(self, event_name, data, kwargs):
            del event_name, kwargs
            data = data or {}
            path = data.get("scenario") or self._scenario
            self._score_file(path, data.get("replay_text") or "")

        def _score_file(self, path, replay_text):
            if not path or not Path(path).exists():
                self.set_state(
                    "sensor.ai_solar_backtest",
                    state="scenario_missing",
                    attributes=_safe_attrs(scenario=str(path)),
                )
                return
            scenario = load_scenario(path)
            if not replay_text and find_engine_script() is None:
                self.set_state(
                    "sensor.ai_solar_backtest",
                    state="engine_missing",
                    attributes=_safe_attrs(name=scenario.get("name")),
                )
                return
            if not replay_text:
                self.set_state(
                    "sensor.ai_solar_backtest",
                    state="running",
                    attributes=_safe_attrs(name=scenario.get("name")),
                )
            result = score_replay(scenario, replay_text)
            payload = sensor_payload(result)
            if result.get("state"):
                payload["state"] = result["state"]
            payload["attributes"]["returncode"] = result.get("returncode")
            if result.get("stderr_tail"):
                payload["attributes"]["stderr_tail"] = result["stderr_tail"]
            self.set_state("sensor.ai_solar_backtest", **payload)
