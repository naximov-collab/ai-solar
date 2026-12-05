"""Rev 45 schedule gates: Agile both-sides catch-up, no stack with 16:05."""
from __future__ import annotations

import re
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
TZ = ZoneInfo("Europe/London")


def _load_gates():
    src = (HERE / "live_planner.py").read_text(encoding="utf-8")
    m = re.search(
        r"# --- schedule gates ---(.*?)# --- end schedule gates ---", src, re.S
    )
    assert m, "schedule gates block missing from live_planner.py"
    ns = {
        "datetime": datetime,
        "time": time,
        "AGILE_MIN_SLOTS": 12,
        "EXTRA_DEBOUNCE_S": 600,
    }
    exec(compile(m.group(1), "schedule_gates", "exec"), ns)
    return ns


g = _load_gates()


def _slots(n: int):
    return [{"start": "x", "end": "y"}] * n


def test_both_sides_required():
    has_i, has_e, both = g["tomorrow_sides_present"](_slots(48), [])
    assert has_i is True and has_e is False and both is False
    has_i, has_e, both = g["tomorrow_sides_present"](_slots(48), _slots(48))
    assert both is True
    has_i, has_e, both = g["tomorrow_sides_present"](_slots(2), _slots(48))
    assert both is False


def test_skip_before_primary_even_if_both_in():
    reason = g["agile_extra_skip_reason"](
        both_complete=True,
        last_plan_complete=False,
        secs_until_primary=20 * 60,
    )
    assert reason == "before_primary"


def test_skip_one_side_after_primary():
    reason = g["agile_extra_skip_reason"](
        both_complete=False,
        last_plan_complete=False,
        secs_until_primary=-60,
    )
    assert reason == "waiting_for_both_sides"


def test_skip_if_last_plan_already_had_both():
    reason = g["agile_extra_skip_reason"](
        both_complete=True,
        last_plan_complete=True,
        secs_until_primary=-60,
    )
    assert reason == "already_complete"


def test_run_catchup_when_second_side_arrives():
    reason = g["agile_extra_skip_reason"](
        both_complete=True,
        last_plan_complete=False,
        secs_until_primary=-15 * 60,
    )
    assert reason is None


def test_defer_extras_in_ten_min_primary_window():
    assert g["extra_defer_to_primary"](120) is True
    assert g["extra_defer_to_primary"](600) is True
    assert g["extra_defer_to_primary"](601) is False
    assert g["extra_defer_to_primary"](-10) is False
    assert g["extra_defer_to_primary"](0) is False


def test_seconds_until_primary_sign():
    now = datetime(2026, 8, 16, 15, 50, tzinfo=TZ)
    secs = g["seconds_until_todays_primary"](now, time(16, 5))
    assert 14 * 60 < secs < 16 * 60
    later = datetime(2026, 8, 16, 16, 20, tzinfo=TZ)
    assert g["seconds_until_todays_primary"](later, time(16, 5)) < 0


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
