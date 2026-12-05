"""Battery SOC ceilings: one source for policy and rails.

A grid charge that is not a fill stops at CHARGE_CEILING_PCT. Only the
fill kinds (fill_bridge / d18_refill, the ≤0-price fills) may go to
FILL_CEILING_PCT. Rails enforce this; policy sizes to it.

Flux (owner, 20 Oct 2026): the 02:00-05:00 cheap charge ("flux_cheap") may
fill to 100% so the battery is as near full as possible at the 16:00 peak.
That kind alone goes to FLUX_CEILING_PCT; Agile kinds keep 90/93.
MAX_CEILING_PCT is the hard top any writer clamp may use.
"""

import math

CHARGE_CEILING_PCT = 90
FILL_CEILING_PCT = 93
FILL_KINDS = frozenset({"fill_bridge", "d18_refill"})
FLUX_CEILING_PCT = 100
FLUX_FULL_KINDS = frozenset({"flux_cheap"})
MAX_CEILING_PCT = 100
# Flux peak floor (owner, 23 Oct 2026): 16:00-19:00 the battery may run down
# to this and then hold (slot 5 cap); below it the grid supplies the house.
# Keeps a buffer above the BMS low-battery recharge (13% low / 35% restart).
# The writer never sets the slot 5 cap above the current SOC (floor'd) and
# never below 10. Agile keeps slot 5 at 10.
FLUX_PEAK_FLOOR_PCT = 18
# Flux hold / idle floor (owner, 24 Oct 2026 22:00): outside the peak every
# idle slot cap and every floor hold sits at 18 %, well above the inverter's
# 13 % low-battery trigger (13 -> 35 % grid recharge). The planner walks to it.
FLUX_FLOOR_PCT = 18
# Flux evening hold (owner, 2 Nov 2026): 19:00 -> 02:00 the battery may keep supplying the
# house down to this and then hold there until the 02:00 charge (slot 6/1 cap). At or
# below it the hold stays at max(FLUX_FLOOR_PCT, floor SOC) as before.
FLUX_EVENING_HOLD_PCT = 20


def charge_ceiling_pct(kind) -> int:
    """SOC ceiling for a charge window of this kind."""
    k = str(kind or "")
    if k in FLUX_FULL_KINDS:
        return FLUX_CEILING_PCT
    return FILL_CEILING_PCT if k in FILL_KINDS else CHARGE_CEILING_PCT


def writer_clamp_pct(kind) -> int:
    """Top target the writer may send for this kind: 93 as before, 100 for Flux cheap."""
    return max(FILL_CEILING_PCT, min(MAX_CEILING_PCT, charge_ceiling_pct(kind)))


def room_to_ceiling_kwh(start_kwh: float, cap_kwh: float, kind) -> float:
    """Battery kWh from start_kwh up to the kind's ceiling, floored to 1 Wh."""
    top = float(cap_kwh) * charge_ceiling_pct(kind) / 100.0
    return max(0.0, math.floor((top - float(start_kwh)) * 1000.0 + 1e-6) / 1000.0)


def soc_end_pct(start_kwh: float, kwh: float, cap_kwh: float, kind) -> float:
    """SOC after adding kwh, never above the kind's ceiling (rounding included)."""
    ceil = float(charge_ceiling_pct(kind))
    pct = 100.0 * (float(start_kwh) + max(0.0, float(kwh))) / float(cap_kwh)
    return min(ceil, round(pct, 1))
