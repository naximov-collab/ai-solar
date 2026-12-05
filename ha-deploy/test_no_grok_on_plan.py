"""Plan path must not call the Grok API (tips removed)."""
from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLANNER = (HERE / "live_planner.py").read_text(encoding="utf-8")


def test_planner_does_not_import_call_grok_tips():
    assert "call_grok_tips" not in PLANNER


def test_planner_does_not_fetch_or_gate_grok_tips():
    assert "_fetch_grok_tips" not in PLANNER
    assert "_should_request_grok_tips" not in PLANNER
    assert "GROK_TIPS_TRIGGERS" not in PLANNER


def test_plan_body_is_only_v2():
    m = re.search(
        r"def _run_plan_body\(self.*?\n(.*?)\n    def ",
        PLANNER,
        re.S,
    )
    assert m, "_run_plan_body missing"
    body = m.group(1)
    assert "run_v2_plan" in body
    assert "is_v2" not in body
    assert "_decide_plan" not in PLANNER
    assert "_policy_plan" not in PLANNER
    assert "grok_client" not in PLANNER
    assert "run_actuator" not in PLANNER
    assert "call_grok" not in body
