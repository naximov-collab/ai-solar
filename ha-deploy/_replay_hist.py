"""One-shot historical replay. Not imported by pytest collection if prefixed? 
Keep as helper; pytest ignores files starting with _ sometimes — still importable.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path

from test_v2_replay import (
    LIVE_HISTORY,
    _replay_mods,
    day_types_from_record,
    load_json_glob,
    replay_archive,
)


def main() -> None:
    facts_m, policy, rails, present = _replay_mods()
    plans = [
        r
        for r in load_json_glob(LIVE_HISTORY, "plan_*.json")
        if "_v2" not in str(r.get("_path") or "")
    ]
    want = []
    for rec in plans:
        name = str(rec.get("_path") or "")
        plan = rec.get("plan") or {}
        mode = str(plan.get("mode") or "hold")
        sur = rec.get("surplus") or {}
        agile = sur.get("agile_buy") or {}
        hole = sur.get("horizon_hole_charge") or {}
        is_primary = "_1605" in name
        is_d18 = mode == "export_and_charge" or bool(sur.get("prefer_negative_arbitrage"))
        is_bms = bool(agile.get("bms_emergency") or hole.get("bms_emergency"))
        avg = (plan.get("charge") or {}).get("avg_rate_gbp")
        is_fill = bool(agile.get("fill_bridge")) or (
            mode == "charge" and avg is not None and float(avg) <= 0
        )
        if is_d18 or is_primary or is_bms or is_fill:
            want.append(rec)
    by = Counter()
    fails = []
    types = Counter()
    days = defaultdict(lambda: {"n": 0, "hits": 0})
    for rec in want:
        out = replay_archive(
            rec, facts_m=facts_m, policy=policy, rails=rails, present=present
        )
        hit = bool(out["verdict"].get("parity_hit"))
        key = "%s->%s|%s" % (out["v1_mode"], out["v2_mode"], out["verdict"].get("class"))
        by[key] += 1
        day = str(out.get("saved_at") or "")[:10]
        days[day]["n"] += 1
        if hit:
            days[day]["hits"] += 1
        types.update(day_types_from_record(rec))
        if not hit:
            fails.append(out)
    hits = sum(d["hits"] for d in days.values())
    n = sum(d["n"] for d in days.values())
    print("selected", len(want), "of", len(plans))
    print("parity", hits, "/", n, "=", round(100.0 * hits / n, 1) if n else None)
    print("transitions", dict(by))
    print("types", dict(types))
    print("days", len(days), sorted(days))
    print("fails", len(fails))
    for out in fails[:20]:
        print(
            out.get("_path"),
            out["v1_mode"],
            "->",
            out["v2_mode"],
            out["verdict"],
            out.get("v2_sell"),
            out.get("v2_charge"),
            "refuse",
            out.get("refuse"),
        )


if __name__ == "__main__":
    main()
