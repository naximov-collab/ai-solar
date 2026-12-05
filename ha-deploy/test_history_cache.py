"""Recorder/LTS history cache helpers — TTL, keys, invalidate semantics."""
from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_cache():
    src = (HERE / "live_planner.py").read_text(encoding="utf-8")
    m = re.search(
        r"# --- recorder / LTS history cache ---(.*?)# --- end recorder / LTS history cache ---",
        src,
        re.S,
    )
    assert m, "history cache block missing from live_planner.py"
    ns: dict = {}
    exec(compile(m.group(1), "history_cache", "exec"), ns)
    return ns


g = _load_cache()


def test_ttl_constant_in_band():
    ttl = int(g["HISTORY_CACHE_TTL_S"])
    assert 15 * 60 <= ttl <= 60 * 60


def test_entity_keys_distinct_by_entity_and_days():
    k1 = g["_hist_cache_key_entity"]("sensor.a", 28)
    k2 = g["_hist_cache_key_entity"]("sensor.b", 28)
    k3 = g["_hist_cache_key_entity"]("sensor.a", 40)
    assert k1 != k2 and k1 != k3 and k2 != k3


def test_lts_keys_ignore_type_order():
    k1 = g["_hist_cache_key_lts"]("sensor.x", 400, ["change", "state"])
    k2 = g["_hist_cache_key_lts"]("sensor.x", 400, ["state", "change"])
    k3 = g["_hist_cache_key_lts"]("sensor.x", 400, ["change"])
    assert k1 == k2
    assert k1 != k3


def test_hit_miss_expiry_and_copy():
    cache: dict = {}
    key = g["_hist_cache_key_entity"]("sensor.load", 28)
    rows = [{"state": "1"}]
    g["_hist_cache_store"](cache, key, rows, now_mono=100.0)
    rows.append({"state": "mutated"})  # must not affect store
    hit = g["_hist_cache_lookup"](cache, key, now_mono=100.0 + 60.0)
    assert hit == [{"state": "1"}]
    hit.append({"state": "caller"})
    hit2 = g["_hist_cache_lookup"](cache, key, now_mono=100.0 + 60.0)
    assert hit2 == [{"state": "1"}]
    ttl = float(g["HISTORY_CACHE_TTL_S"])
    assert g["_hist_cache_lookup"](cache, key, now_mono=100.0 + ttl + 1.0) is None
    assert key not in cache


def test_empty_stored_treated_as_miss():
    cache: dict = {}
    key = g["_hist_cache_key_entity"]("sensor.z", 14)
    g["_hist_cache_store"](cache, key, [], now_mono=10.0)
    assert key not in cache  # store refuses empty
    # Inject empty to exercise lookup guard
    cache[key] = (10.0, [])
    assert g["_hist_cache_lookup"](cache, key, now_mono=11.0) is None
    assert key not in cache


def test_corrupt_and_negative_age_dropped():
    cache = {("hist", "x", 1): "bad"}
    assert g["_hist_cache_lookup"](cache, ("hist", "x", 1), 1.0) is None
    key = g["_hist_cache_key_entity"]("sensor.y", 7)
    g["_hist_cache_store"](cache, key, [{"a": 1}], now_mono=50.0)
    assert g["_hist_cache_lookup"](cache, key, now_mono=40.0) is None


def test_planner_skips_caching_empty():
    src = (HERE / "live_planner.py").read_text(encoding="utf-8")
    # v1 store still refuses empty; v2 has a 5-min negative cache (F-24).
    assert "if not rows:" in src
    assert "_hist_cache_store(cache, key, rows, now_mono)" in src
    assert "_hist_cache_store_v2" in src


def test_v2_empty_negative_cache_five_minutes():
    cache = {}
    key = g["_hist_cache_key_entity"]("sensor.z", 14)
    g["_hist_cache_store_v2"](cache, key, [], now_mono=10.0)
    assert g["_hist_cache_lookup_v2"](cache, key, now_mono=10.0 + 60.0) == []
    assert g["_hist_cache_lookup_v2"](cache, key, now_mono=10.0 + 5 * 60 + 1.0) is None


def test_planner_wires_invalidate_triggers():
    src = (HERE / "live_planner.py").read_text(encoding="utf-8")
    assert "self._history_cache" in src
    assert "_invalidate_history_cache" in src
    assert 'str(trigger) in ("primary_daily", "midnight_arm")' in src
    assert "_hist_cache_lookup" in src
    assert "HISTORY_CACHE_TTL_S" in src
