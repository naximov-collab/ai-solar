"""Average cost of the energy currently stored in the battery (pure Python).

No AppDaemon import here, so the maths can be tested on its own.

Units
-----
* Energy in the pool is battery-side (DC) kWh: what the battery counters
  ``battery_etotal_charge`` / ``battery_etotal_discharge`` count, and what
  SOC x usable capacity describes.
* Prices are pence per kWh of *grid* (AC) energy, exactly as Agile bills it.
  Octopus publishes GBP; the AppDaemon wrapper multiplies by 100.
* Cost is pence. It may be negative (paid to charge).

Model (weighted-average cost pool)
----------------------------------
State ``(S, C)``: stored kWh and total cost in pence.  ``avg = C / S``.

Charge of ``dB`` DC kWh into the battery, of which ``dB_g`` came from the
grid and ``dB_pv = dB - dB_g`` from PV, at Agile price ``p``::

    C += (dB_g / eta_c) * p + dB_pv * c_pv        (c_pv = 0 by default)
    S += dB

``dB_g / eta_c`` is the AC energy actually bought to put ``dB_g`` into the
cells, so a 95 % charge path makes stored grid energy cost ``p / 0.95``.

Discharge of ``dB`` DC kWh::

    C -= dB * avg ;  S -= dB          (avg is unchanged by a discharge)

Reconcile to ``S* = SOC x usable`` (counter drift, BMS recalibration)::

    C *= S* / S ;  S = S*             (avg unchanged, no cost invented)
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Optional

EPS_KWH = 0.05          # below this the pool is treated as empty; avg is undefined
DEFAULT_SEED_P = 20.0   # Owner: first-start pool is priced at 20 p/kWh
DEFAULT_ETA_CHARGE = 0.92  # measured 2026-10-19 (60 d, 10 grid-charge windows)


# ---------------------------------------------------------------- pool ----
@dataclass
class PoolState:
    stored_kwh: float = 0.0
    total_cost_p: float = 0.0
    grid_kwh_in: float = 0.0       # DC kWh that entered the battery from the grid (lifetime of pool)
    pv_kwh_in: float = 0.0         # DC kWh that entered the battery from PV
    grid_ac_kwh_bought: float = 0.0  # AC kWh bought for charging (= grid_kwh_in / eta_c)
    grid_cost_p: float = 0.0       # pence spent on those grid kWh
    out_kwh: float = 0.0           # DC kWh discharged
    untracked_out_kwh: float = 0.0  # discharge beyond what the pool held (fixed by reconcile)
    reconcile_adjust_kwh: float = 0.0  # signed sum of reconcile corrections
    seeded: bool = False
    seed_price_p: Optional[float] = None
    seeded_at: Optional[str] = None


class StoredCostPool:
    """Weighted-average cost pool. Every method is pure arithmetic on PoolState."""

    def __init__(self, state: PoolState | None = None, eta_charge: float = DEFAULT_ETA_CHARGE,
                 pv_cost_p: float = 0.0, seed_price_p: float = DEFAULT_SEED_P):
        if not 0.5 <= eta_charge <= 1.0:
            raise ValueError("eta_charge must be in [0.5, 1.0]")
        self.s = state or PoolState()
        self.eta_charge = float(eta_charge)
        self.pv_cost_p = float(pv_cost_p)
        self.seed_price_p = float(seed_price_p)

    # -- read --
    @property
    def avg_p(self) -> Optional[float]:
        """Average cost in p per stored (DC) kWh; None while the pool is ~empty."""
        if self.s.stored_kwh < EPS_KWH:
            return None
        return self.s.total_cost_p / self.s.stored_kwh

    # -- seed --
    def seed(self, stored_kwh: float, when: str | None = None, price_p: float | None = None) -> None:
        """First start: assume the energy already in the battery cost ``seed_price_p``."""
        price = self.seed_price_p if price_p is None else float(price_p)
        stored = max(0.0, float(stored_kwh))
        self.s = PoolState(stored_kwh=stored, total_cost_p=stored * price,
                           seeded=True, seed_price_p=price, seeded_at=when)

    # -- charge --
    def charge(self, dc_kwh: float, grid_dc_kwh: float, price_p: float) -> float:
        """Add ``dc_kwh`` to the battery, ``grid_dc_kwh`` of it from the grid at ``price_p``.

        Returns the pence added. ``grid_dc_kwh`` is clipped into [0, dc_kwh].
        Negative ``price_p`` is legal and lowers the pool cost.
        """
        if dc_kwh <= 0:
            return 0.0
        g = min(max(0.0, grid_dc_kwh), dc_kwh)
        pv = dc_kwh - g
        ac_bought = g / self.eta_charge
        added = ac_bought * price_p + pv * self.pv_cost_p
        st = self.s
        st.stored_kwh += dc_kwh
        st.total_cost_p += added
        st.grid_kwh_in += g
        st.pv_kwh_in += pv
        st.grid_ac_kwh_bought += ac_bought
        st.grid_cost_p += ac_bought * price_p
        return added

    # -- discharge --
    def discharge(self, dc_kwh: float) -> float:
        """Remove ``dc_kwh`` at the current average. Returns the pence removed."""
        if dc_kwh <= 0:
            return 0.0
        st = self.s
        st.out_kwh += dc_kwh
        if dc_kwh >= st.stored_kwh - 1e-12:
            removed = st.total_cost_p
            st.untracked_out_kwh += dc_kwh - st.stored_kwh
            st.stored_kwh = 0.0
            st.total_cost_p = 0.0
            return removed
        avg = st.total_cost_p / st.stored_kwh
        removed = dc_kwh * avg
        st.stored_kwh -= dc_kwh
        st.total_cost_p -= removed
        return removed

    # -- reconcile --
    def reconcile(self, target_kwh: float, tolerance_kwh: float = 0.4, gain: float = 1.0) -> float:
        """Move stored kWh toward ``target_kwh`` (SOC x usable) keeping avg constant.

        Only acts when |error| > tolerance. ``gain`` < 1 moves part of the way
        (smooths SOC's 1 % steps). If the pool is empty the new energy has no
        history, so it is priced at the seed price. Returns the kWh change.
        """
        target = max(0.0, float(target_kwh))
        st = self.s
        err = target - st.stored_kwh
        if abs(err) <= tolerance_kwh:
            return 0.0
        new = st.stored_kwh + err * max(0.0, min(1.0, gain))
        if st.stored_kwh < EPS_KWH:
            st.total_cost_p = new * self.seed_price_p
        else:
            st.total_cost_p *= new / st.stored_kwh
        change = new - st.stored_kwh
        st.stored_kwh = new
        st.reconcile_adjust_kwh += change
        return change

    def to_dict(self) -> dict:
        return asdict(self.s)

    @classmethod
    def from_dict(cls, d: dict, **kw) -> "StoredCostPool":
        known = {k: d[k] for k in PoolState.__dataclass_fields__ if k in d}
        return cls(PoolState(**known), **kw)


# ------------------------------------------------------- attribution ----
def grid_share_of_charge(batt_in_dc: float, grid_in_ac: float, load_ac: float,
                         pv_dc: float, eta_charge: float = DEFAULT_ETA_CHARGE,
                         eta_inverter: float = 0.97) -> float:
    """DC kWh of ``batt_in_dc`` that came from the grid, from an energy balance.

    Sunsynk ``energyMode = 1`` is "priority load": PV feeds the house first,
    then the battery, then export. So the grid only serves the battery with
    what it imports beyond the house's PV shortfall::

        load_from_pv   = min(load, pv * eta_inv)
        grid_to_batt   = max(0, grid_in - (load - load_from_pv))      (AC)
        batt_from_grid = min(batt_in, grid_to_batt * eta_c)           (DC)

    Works on power (kW x dt) or on counter deltas over the same interval.
    The shorter the interval, the less a charge-then-import sequence inside it
    can blur the split, which is why the wrapper uses 10 s steps for the split.
    """
    if batt_in_dc <= 0:
        return 0.0
    load_from_pv = min(max(0.0, load_ac), max(0.0, pv_dc) * eta_inverter)
    grid_to_batt_ac = max(0.0, max(0.0, grid_in_ac) - (max(0.0, load_ac) - load_from_pv))
    return min(batt_in_dc, grid_to_batt_ac * eta_charge)


# ---------------------------------------------------- counters & power ----
def counter_delta(new: Optional[float], old: Optional[float], max_kwh: float,
                  reset_tolerance: float = 0.05) -> Optional[float]:
    """Change in a lifetime kWh counter, or None if it cannot be trusted.

    * missing reading -> None
    * small negative (rounding / cloud re-read) -> 0
    * large drop -> reset. If the new value is plausible as "since reset" it is
      the delta, otherwise None.
    * jump larger than ``max_kwh`` (physically impossible for the interval) -> None
    """
    if new is None or old is None or not math.isfinite(new) or not math.isfinite(old):
        return None
    d = new - old
    if d < -reset_tolerance:
        return new if 0.0 <= new <= max_kwh else None
    d = max(0.0, d)
    return d if d <= max_kwh else None


def trapezoid_kwh(p0_kw: Optional[float], p1_kw: Optional[float], dt_s: float,
                  max_gap_s: float = 10.0) -> Optional[float]:
    """kWh from two power samples dt_s apart; None when the gap is too long."""
    if p0_kw is None or p1_kw is None or dt_s <= 0 or dt_s > max_gap_s + 1e-9:
        return None
    return (p0_kw + p1_kw) / 2.0 * dt_s / 3600.0


def half_hour_floor(t: datetime) -> datetime:
    return t.replace(minute=0 if t.minute < 30 else 30, second=0, microsecond=0)


def split_at_half_hours(t0: datetime, t1: datetime) -> list[tuple[datetime, datetime]]:
    """Split [t0, t1) at every :00 / :30 so each piece has one Agile price."""
    out = []
    a = t0
    while a < t1:
        b = min(t1, half_hour_floor(a) + timedelta(minutes=30))
        out.append((a, b))
        a = b
    return out


# ------------------------------------------------------ slot replay ----
@dataclass
class Tick:
    """Power-integrated energy for one short step (<= 10 s), all positive kWh."""
    batt_in: float = 0.0
    batt_out: float = 0.0
    grid_dc_in: float = 0.0   # DC kWh of batt_in that came from the grid


@dataclass
class SlotAccumulator:
    """One Agile half-hour: fine-grained ticks plus counter readings at its edges."""
    start: str
    price_p: Optional[float] = None
    ticks: list = field(default_factory=list)

    def add(self, tick: Tick) -> None:
        self.ticks.append(tick)

    @property
    def int_in(self) -> float:
        return sum(t.batt_in for t in self.ticks)

    @property
    def int_out(self) -> float:
        return sum(t.batt_out for t in self.ticks)

    @property
    def int_grid(self) -> float:
        return sum(t.grid_dc_in for t in self.ticks)


def commit_slot(pool: StoredCostPool, slot: SlotAccumulator, price_p: float,
                counter_in: Optional[float], counter_out: Optional[float],
                counter_grid_dc: Optional[float] = None, min_int_kwh: float = 0.02,
                ) -> dict:
    """Apply one closed half-hour to the pool.

    Counters give the magnitude, power ticks give the order and grid/PV split:

    * scale ``k_in = counter_in / int_in``, ``k_out = counter_out / int_out``;
    * replay ticks in time order: ``charge(k_in*in, k_in*grid, p)``,
      ``discharge(k_out*out)``;
    * no ticks (restart gap, power sensors down): charge with the counter
      deltas and ``counter_grid_dc`` (slot-level balance), then discharge;
    * no counters (reset, unavailable): ticks as integrated.
    """
    info = {"slot": slot.start, "price_p": price_p, "mode": None}
    ii, io = slot.int_in, slot.int_out
    have_ticks = bool(slot.ticks) and (ii + io) > 0.0

    if have_ticks:
        k_in = counter_in / ii if (counter_in is not None and ii >= min_int_kwh) else 1.0
        k_out = counter_out / io if (counter_out is not None and io >= min_int_kwh) else 1.0
        # counters quantised to 0.1 kWh: a tiny slot can read 0 or 0.1; keep sane bounds
        k_in = min(max(k_in, 0.0), 3.0)
        k_out = min(max(k_out, 0.0), 3.0)
        info["mode"] = "counters+ticks" if (counter_in is not None or counter_out is not None) else "ticks"
        # counter saw charge the ticks missed entirely (e.g. 0.1 kWh tick of a step)
        extra_in = counter_in if (counter_in is not None and ii < min_int_kwh) else 0.0
        extra_out = counter_out if (counter_out is not None and io < min_int_kwh) else 0.0
        for t in slot.ticks:
            if t.batt_in > 0:
                pool.charge(t.batt_in * k_in, t.grid_dc_in * k_in, price_p)
            if t.batt_out > 0:
                pool.discharge(t.batt_out * k_out)
        if extra_in > 0:
            pool.charge(extra_in, 0.0 if counter_grid_dc is None else min(extra_in, counter_grid_dc), price_p)
        if extra_out > 0:
            pool.discharge(extra_out)
        info.update(k_in=round(k_in, 4), k_out=round(k_out, 4))
    else:
        cin = counter_in or 0.0
        cout = counter_out or 0.0
        info["mode"] = "counters" if (counter_in is not None or counter_out is not None) else "none"
        if cin > 0:
            pool.charge(cin, counter_grid_dc or 0.0, price_p)
        if cout > 0:
            pool.discharge(cout)
    return info


def price_at(ts: datetime, rates: Iterable[dict]) -> Optional[float]:
    """Agile price (p/kWh) for ``ts`` from Octopus rate rows.

    Rows look like ``{"start": iso, "end": iso, "value_inc_vat": 0.3703}`` (GBP).
    """
    for r in rates or []:
        try:
            a = datetime.fromisoformat(str(r["start"]))
            b = datetime.fromisoformat(str(r["end"])) if r.get("end") else a + timedelta(minutes=30)
            v = float(r["value_inc_vat"])
        except (KeyError, TypeError, ValueError):
            continue
        if a <= ts < b:
            return v * 100.0
    return None


def time_weighted_price(t0: datetime, t1: datetime, rates: Iterable[dict]) -> Optional[float]:
    """Mean price over a gap; used when a restart hides when the energy moved."""
    rates = list(rates or [])
    tot = w = 0.0
    for a, b in split_at_half_hours(t0, t1):
        p = price_at(a, rates)
        if p is None:
            continue
        sec = (b - a).total_seconds()
        tot += p * sec
        w += sec
    return tot / w if w > 0 else None


# ------------------------------------------------------ planner helper ----
def breakeven_sell_p(avg_p: Optional[float], eta_discharge: float = 0.90,
                     wear_p: float = 0.0) -> Optional[float]:
    """Lowest price (p per AC kWh delivered) at which releasing stored energy
    does not lose money against what it cost: ``(avg + wear) / eta_d``.

    One stored DC kWh delivers ``eta_d`` AC kWh, so a sale at ``x`` p/kWh
    returns ``x * eta_d`` per stored kWh. Negative avg gives a negative
    breakeven: any non-negative price is profitable against cost.
    """
    if avg_p is None:
        return None
    return (avg_p + wear_p) / eta_discharge
