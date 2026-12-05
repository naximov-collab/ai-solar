"""Tariff-change replan: a state check, not only an event.

Every 5-min tick (and on a change of the import current_rate ``tariff``
attribute) compare the strategy tariff.select_strategy() would pick now
with the strategy the last completed plan used. When they differ, and
the new pick is definite, ask for one replan (trigger ``tariff_change``).

Definite: the pick did not come from the unknown-tariff fallback, so an
integration reload, a brief "unavailable", or import codes that disagree
for one refresh never count. An apps.yaml override (tariff_mode agile|flux)
is always definite, so it never differs from a plan made under it.

Debounce: the same new pick on two consecutive reads, or first seen at
least STABLE_S ago. Rate limit: at most one request per MIN_GAP_S. The
request goes through the planner's normal extra-plan path, so every
existing guard (planner off, Send off, busy/single-flight, 16:05 defer,
live-window skip) still applies. If a request is skipped or dropped, the
last plan's strategy still differs and the next tick after MIN_GAP_S asks
again: the check heals itself.

Pure: no HA calls. v2.py feeds reads in and acts on the result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

STABLE_S = 120
MIN_GAP_S = 30 * 60
TRIGGER = "tariff_change"


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


@dataclass
class WatchState:
    candidate: str | None = None
    first_seen: datetime | None = None
    seen: int = 0
    last_fire: datetime | None = None
    history: list[str] = field(default_factory=list)


def definite_pick(info: dict[str, Any] | None) -> tuple[str | None, str, dict[str, Any]]:
    """(strategy or None, reason, detection). None when the pick is a fallback."""
    tariff_m = _imp("tariff")
    name, reason, det = tariff_m.select_strategy(info or {})
    if str(reason).startswith("fallback") or name not in getattr(tariff_m, "DEFINITE", (tariff_m.AGILE, tariff_m.FLUX)):
        return None, reason, det
    return name, reason, det


def intended_strategy(meta: dict[str, Any] | None) -> str | None:
    """Strategy a completed plan was made for (a Flux plan that fell back on an
    exception still counts as Flux, so a broken Flux path is not replanned
    every 30 minutes). None when the plan never reached the switch."""
    meta = meta or {}
    name = meta.get("strategy")
    if not name:
        return None
    if str(meta.get("strategy_reason") or "").startswith("fallback:flux_exception"):
        return "flux"
    if str(meta.get("strategy_reason") or "").startswith("cosy_safe_hold:"):
        return "cosy"
    return str(name)


def observe(state: WatchState, now: datetime, pick: str | None,
            last_plan: str | None) -> bool:
    """Feed one read. True = request one tariff_change replan now."""
    if pick is None or last_plan is None or pick == last_plan:
        state.candidate, state.first_seen, state.seen = None, None, 0
        return False
    if pick != state.candidate:
        state.candidate, state.first_seen, state.seen = pick, now, 1
    else:
        state.seen += 1
    stable = state.seen >= 2 or (
        state.first_seen is not None and (now - state.first_seen).total_seconds() >= STABLE_S
    )
    if not stable:
        return False
    if state.last_fire is not None and (now - state.last_fire).total_seconds() < MIN_GAP_S:
        return False
    state.last_fire = now
    state.candidate, state.first_seen, state.seen = None, None, 0
    state.history = (state.history + [now.isoformat()])[-10:]
    return True
