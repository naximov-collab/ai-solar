"""Desktop and Home Assistant backtest runner.

Calls the existing replay_v2 closed loop. Does not reimplement v1 or v2
policy and does not write inverter settings.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

FORBIDDEN_TOKENS = ("sellTime", "pav", "energyMode", "Pac", "solarSell")


def load_scenario(path: str | Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("scenario must be a JSON object")
    for key in ("name", "since", "until", "checks"):
        if key not in data:
            raise ValueError(f"scenario missing {key}")
    checks = data["checks"]
    for key in ("max_hours_under_20", "max_bms_trips", "max_house_gbp_delta"):
        if key not in checks:
            raise ValueError(f"checks missing {key}")
    return data


ENGINE_SCRIPTS = (
    "/config/ai_solar/backtest_engine/tools/replay_v2.py",
    "/config/ai_solar/backtest_engine/replay_v2.py",
)
HIST_FALLBACK = "/config/ai_solar/history"
STATS_FALLBACK = "/config/ai_solar/backtest_engine/ha_stats.json"


def _forbid(cmd: list[str]) -> list[str]:
    blob = " ".join(cmd)
    for token in FORBIDDEN_TOKENS:
        if token in blob:
            raise RuntimeError(f"replay command must not carry {token}")
    return cmd


def replay_command(scenario: dict, python: str) -> list[str]:
    cmd = [
        python,
        "-m",
        "ha-deploy.tools.replay_v2",
        "--chooser",
        "--wear",
        "0.03",
        "--terminal",
        "marginal",
        "--since",
        str(scenario["since"]),
        "--until",
        str(scenario["until"]),
    ]
    hist = scenario.get("hist") or ""
    stats = scenario.get("stats") or ""
    if hist:
        cmd.extend(["--hist", str(hist)])
    if stats:
        cmd.extend(["--stats", str(stats)])
    return _forbid(cmd)


def resolve_existing(preferred: str, fallback: str) -> str:
    if preferred and Path(preferred).exists():
        return str(preferred)
    return fallback


def find_engine_script(candidates: tuple[str, ...] = ENGINE_SCRIPTS) -> str | None:
    for item in candidates:
        if Path(item).exists():
            return str(item)
    return None


def engine_replay_command(scenario: dict, python: str, script: str, hist: str, stats: str) -> list[str]:
    return _forbid(
        [
            python,
            script,
            "--chooser",
            "--wear",
            "0.03",
            "--terminal",
            "marginal",
            "--since",
            str(scenario["since"]),
            "--until",
            str(scenario["until"]),
            "--hist",
            hist,
            "--stats",
            stats,
        ]
    )


def parse_replay_text(text: str) -> dict:
    days = []
    trips = 0
    hours = 0
    delta = None
    for line in text.splitlines():
        if line.startswith("2026-"):
            parts = line.split("|")
            if len(parts) < 4:
                continue
            day = line.split()[0]
            safety = [int(x) for x in parts[3].split()]
            day_trips = safety[0] if safety else 0
            day_hours = safety[1] if len(safety) > 1 else 0
            trips += day_trips
            hours += day_hours
            days.append({"date": day, "trips": day_trips, "hours_under_20": day_hours, "line": line.strip()})
        if "loop=closed" in line and "marginal" in line:
            match = re.search(r"([+-]\d+\.\d+)\s*\|", line)
            if match:
                delta = float(match.group(1))
    return {"days": days, "trips": trips, "hours_under_20": hours, "house_gbp_delta": delta}


def evaluate(parsed: dict, scenario: dict) -> dict:
    checks = scenario["checks"]
    delta = parsed.get("house_gbp_delta")
    failures = []
    if parsed["hours_under_20"] > int(checks["max_hours_under_20"]):
        failures.append("hours_under_20")
    if parsed["trips"] > int(checks["max_bms_trips"]):
        failures.append("bms_trips")
    if delta is None or delta > float(checks["max_house_gbp_delta"]):
        failures.append("house_gbp_delta")
    return {
        "name": scenario["name"],
        "pass": not failures,
        "failures": failures,
        "hours_under_20": parsed["hours_under_20"],
        "bms_trips": parsed["trips"],
        "house_gbp_delta": delta,
        "writes_inverter": False,
    }
