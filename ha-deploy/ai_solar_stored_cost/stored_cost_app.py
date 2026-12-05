"""AppDaemon app: average cost (p/kWh) of the energy stored in the battery.

Publishes ``sensor.ai_solar_battery_stored_cost``. The maths lives in
``stored_cost_core`` (pure, tested). This file only reads HA, keeps time, and
persists state to JSON next to the module (same pattern as energy_ledger.py).

Sampling: every ``tick_s`` (10 s) the power sensors are integrated with the
trapezoid rule into the open Agile half-hour. A step that crosses :00/:30 is
split in time so each part gets its own price. At each half-hour close the
lifetime kWh counters are read and their deltas set the magnitude
(``commit_slot``), the 10 s ticks give the order and the grid/PV split.
Every close then reconciles stored kWh with SOC x usable capacity.
"""
from __future__ import annotations

import copy
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import appdaemon.plugins.hass.hassapi as hass
except ImportError:  # local tests without AppDaemon
    hass = None

try:
    from . import stored_cost_core as core
except ImportError:  # flat layout / tests
    import stored_cost_core as core

TZ = ZoneInfo("Europe/London")
SENSOR = "sensor.ai_solar_battery_stored_cost"
STATE_FILE = "stored_cost_state.json"
SN = "sensor.solarsynkv3_0000000000_"

DEFAULTS = {
    # lifetime counters (kWh) - same ids planner.py / energy_ledger.py use
    "batt_in_total": SN + "battery_etotal_charge",
    "batt_out_total": SN + "battery_etotal_discharge",
    "grid_in_total": SN + "grid_etotal_from",
    "load_total": SN + "load_total_used",
    "pv_total": SN + "pv_etotal",
    # instantaneous power (W)
    "batt_power": SN + "battery_power",          # confirmed id; sign convention assumed
    "grid_power": SN + "grid_or_meter_power",    # house meter; positive watts are import
    "load_power": SN + "load_or_eps_power",      # planner.py ENTITY_LOAD
    "pv_power": SN + "pv_power",                 # ASSUMED id - check in HA
    # state of charge
    "soc": SN + "battery_soc",
    "soc_kwh": "sensor.battery_soc_kwh",          # planner.py ENTITY_ENERGY
    # Agile import
    "rate_now": "sensor.octopus_energy_electricity_00x0000000_1000000000001_current_rate",
    "rates_today": "event.octopus_energy_electricity_00x0000000_1000000000001_current_day_rates",
    "rates_prev": "event.octopus_energy_electricity_00x0000000_1000000000001_previous_day_rates",  # ASSUMED
    # behaviour
    "batt_power_positive": "discharge",   # Sunsynk convention; set "charge" if flipped
    "grid_power_positive": "import",
    "capacity_kwh": 32.0,                  # apps.yaml battery_capacity_kwh_default
    "eta_charge": core.DEFAULT_ETA_CHARGE,
    "eta_inverter": 0.97,
    "pv_cost_p": 0.0,
    "seed_price_p": core.DEFAULT_SEED_P,   # Owner: first start priced at 20 p/kWh
    "tick_s": 10,
    "publish_s": 60,
    "reconcile_tolerance_kwh": 0.4,        # ~1 % SOC on 32 kWh
    "reconcile_gain": 0.5,                 # move half way each slot; snap if far off
    "reconcile_snap_kwh": 3.0,
    "max_charge_kw": 8.0,                  # plausibility cap for counter jumps
    "min_counter_kwh": 0.5,                # counters step 0.1 kWh: trust them over >= 5 steps
}


# One-off cost corrections (pence, added to the pool once; ids kept in the state
# file so a restart never applies one twice). Scaled by the caller to the share
# of the mis-priced energy still in the pool.
COST_ADJUSTMENTS: tuple = (
    # 12 Nov 2026: Cosy went live at 00:00 but HA still published Flux rates until ~13:00,
    # so the 02:00-05:00 charge was pooled at Flux cheap 16.34p. SOC 20->66 % 02:00-04:00
    # (14.72 kWh DC = 16.00 kWh AC at eta 0.92) is Cosy standard 29.1035p (+12.7647p/kWh),
    # 66->87 % 04:00-05:00 (6.72 kWh DC = 7.30 kWh AC) Cosy cheap 14.2724p (-2.0664p/kWh):
    # +204.2 - 15.1 = +189.1p at 05:00. The pool then ran 27.8 -> 13.4 kWh before the 13:00
    # top-up (avg-cost discharges), so 13.4/27.8 = 0.482 of it is still stored: +91.1p.
    ("cosy_20261112_overnight_reprice", 91.1),
)


def apply_adjustments(pool, applied_ids: list, adjustments=COST_ADJUSTMENTS) -> list:
    """Add each not-yet-applied adjustment to the pool's cost. Returns the new ids."""
    done = []
    for adj in adjustments:
        aid, cost_p = adj[0], float(adj[1])
        if aid in applied_ids:
            continue
        if pool.s.stored_kwh > 0.05:
            pool.s.total_cost_p += cost_p
            pool.s.grid_cost_p += cost_p
        done.append(aid)
    return done


def _num(v):
    try:
        if v is None or v in ("unknown", "unavailable", "", "None"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


class StoredCost(hass.Hass if hass else object):

    # ---------------------------------------------------------- setup ----
    def initialize(self) -> None:
        self.cfg = {**DEFAULTS, **{k: v for k, v in (self.args or {}).items() if k in DEFAULTS}}
        self.path = Path(self.args.get("state_path") or Path(__file__).resolve().parent / STATE_FILE)
        self.pool = core.StoredCostPool(eta_charge=float(self.cfg["eta_charge"]),
                                        pv_cost_p=float(self.cfg["pv_cost_p"]),
                                        seed_price_p=float(self.cfg["seed_price_p"]))
        self.slot: core.SlotAccumulator | None = None
        self.prev_sample = None          # (datetime, {name: kW})
        self.snapshot = None             # counters at last commit
        self.last_commit = None
        self.events: list[dict] = []     # last few commits, for the attributes
        self.gap_kwh = 0.0
        self.applied = {"in": 0.0, "out": 0.0}   # tick kWh applied since the counter snapshot
        self._ready = False
        loaded = self._load()
        if not loaded:
            self.adjusted = [a[0] for a in COST_ADJUSTMENTS]   # a fresh pool needs no correction
            if not self._seed():
                self.log("stored cost: SOC unavailable, seeding retried in 60 s", level="WARNING")
                self.run_in(self._retry_seed, 60)
                return
        self.adjusted = list(getattr(self, "adjusted", []) or [])
        new = apply_adjustments(self.pool, self.adjusted)
        if new:
            self.adjusted += new
            self._save()
            self.log(f"stored cost: applied cost correction(s) {new}: {self._summary()}")
        self._start()

    def _retry_seed(self, kwargs) -> None:
        if self._seed():
            self._start()
        else:
            self.run_in(self._retry_seed, 60)

    def _start(self) -> None:
        now = self._now()
        self._catch_up_gap(now)
        self.slot = core.SlotAccumulator(start=core.half_hour_floor(now).isoformat())
        self.run_every(self._tick, "now", int(self.cfg["tick_s"]))
        self.run_every(self._publish, "now+5", int(self.cfg["publish_s"]))
        self._ready = True
        self.log(f"stored cost ready: {self._summary()}")

    def _now(self) -> datetime:
        return self.datetime().astimezone(TZ)

    # ---------------------------------------------------------- reads ----
    def _state(self, key):
        return _num(self.get_state(self.cfg[key]))

    def _counters(self) -> dict:
        return {k: self._state(k) for k in ("batt_in_total", "batt_out_total", "grid_in_total",
                                            "load_total", "pv_total")}

    def _fresh_snapshot(self) -> dict:
        return {**self._counters(), "_t": self._now().isoformat()}

    def _target_kwh(self):
        kwh = self._state("soc_kwh")
        if kwh is not None and kwh > 0:
            return kwh
        soc = self._state("soc")
        if soc is None:
            return None
        return soc / 100.0 * float(self.cfg["capacity_kwh"])

    def _powers_kw(self):
        b, g = self._state("batt_power"), self._state("grid_power")
        l, p = self._state("load_power"), self._state("pv_power")
        if b is None:
            return None
        if self.cfg["batt_power_positive"] == "charge":
            b = -b
        if g is not None and self.cfg["grid_power_positive"] != "import":
            g = -g
        kw = lambda w: None if w is None else w / 1000.0
        return {"batt_dis": kw(b), "grid": kw(g), "load": kw(l), "pv": kw(p)}

    def _rates(self) -> list:
        out = []
        exists = getattr(self, "entity_exists", None)
        for key in ("rates_prev", "rates_today"):
            eid = self.cfg.get(key) or ""
            if not eid or (callable(exists) and not exists(eid)):
                continue
            st = self.get_state(eid, attribute="all") or {}
            attrs = st.get("attributes") if isinstance(st, dict) else None
            out.extend((attrs or {}).get("rates") or [])
        return out

    def _price_for(self, slot_start: datetime):
        p = core.price_at(slot_start, self._rates())
        if p is not None:
            return p
        if self.slot is not None and self.slot.price_p is not None:
            return self.slot.price_p
        now = self._state("rate_now")
        return None if now is None else now * 100.0

    # ----------------------------------------------------------- tick ----
    def _tick(self, kwargs) -> None:
        now = self._now()
        powers = self._powers_kw()
        if self.slot.price_p is None:
            r = self._state("rate_now")
            if r is not None and core.half_hour_floor(now).isoformat() == self.slot.start:
                self.slot.price_p = r * 100.0
        prev, self.prev_sample = self.prev_sample, (now, powers)
        if prev is not None and powers is not None and prev[1] is not None:
            self._integrate(prev[0], prev[1], now, powers)
        if core.half_hour_floor(now).isoformat() != self.slot.start:
            self._close_slot(now)

    def _integrate(self, t0, p0, t1, p1) -> None:
        dt = (t1 - t0).total_seconds()
        if dt <= 0 or dt > float(self.cfg["tick_s"]) * 1.5:
            return  # gap: the counters cover it at slot close
        for a, b in core.split_at_half_hours(t0, t1):
            frac = (b - a).total_seconds() / dt
            e = {}
            for k in p0:
                v = core.trapezoid_kwh(p0[k], p1[k], dt, max_gap_s=dt)
                e[k] = None if v is None else v * frac
            bd = e["batt_dis"] or 0.0
            # trapezoid of a signed power: a sign flip inside a step nets out; fine at 10 s
            tick = core.Tick(batt_in=max(0.0, -bd), batt_out=max(0.0, bd))
            if tick.batt_in > 0 and e["grid"] is not None and e["load"] is not None:
                tick.grid_dc_in = core.grid_share_of_charge(
                    tick.batt_in, max(0.0, e["grid"]), e["load"], e["pv"] or 0.0,
                    self.pool.eta_charge, float(self.cfg["eta_inverter"]))
            target = self.slot if core.half_hour_floor(a).isoformat() == self.slot.start else None
            if target is None:   # part belongs to the next slot; close first
                self._close_slot(a)
                target = self.slot
            target.add(tick)

    # ---------------------------------------------------------- close ----
    def _close_slot(self, now: datetime) -> None:
        slot = self.slot
        start = datetime.fromisoformat(slot.start)
        price = self._price_for(start)
        counters = self._counters()
        since = self._since_snapshot()
        d = self._deltas(counters, since)
        # Counters move in 0.1 kWh steps. Use them only once they have moved
        # min_counter_kwh since the snapshot; until then apply the ticks as
        # integrated and remember how much, so nothing is lost or counted twice.
        use = {}
        for ch, key in (("in", "batt_in_total"), ("out", "batt_out_total")):
            raw = d[ch]
            if raw is None:
                use[ch] = None
            elif raw >= float(self.cfg["min_counter_kwh"]):
                use[ch] = max(0.0, raw - self.applied[ch])
            else:
                use[ch] = None
        info = {"slot": slot.start, "mode": "skipped", "price_p": price}
        if price is not None:
            gd = d["grid_dc"]
            if gd is not None and use["in"] is not None and d["in"]:
                gd = gd * use["in"] / d["in"]
            info = core.commit_slot(self.pool, slot, price, use["in"], use["out"], gd)
        else:
            self.log(f"stored cost: no Agile price for {slot.start}; slot energy left to reconcile",
                     level="WARNING")
        self._advance_snapshot(counters, d, use, slot)
        self._reconcile(info)
        self.last_commit = now.isoformat()
        self.events = (self.events + [info])[-6:]
        self.slot = core.SlotAccumulator(start=core.half_hour_floor(now).isoformat())
        self._save()
        self._publish({})

    def _since_snapshot(self) -> float:
        t = (self.snapshot or {}).get("_t") or self.last_commit
        if not t:
            return 1800.0
        return max(10.0, (self._now() - datetime.fromisoformat(t)).total_seconds())

    def _advance_snapshot(self, counters: dict, d: dict, use: dict, slot) -> None:
        snap = dict(self.snapshot or {})
        for ch, key, integ in (("in", "batt_in_total", slot.int_in), ("out", "batt_out_total", slot.int_out)):
            reading = counters.get(key)
            if use[ch] is not None or (reading is not None and d[ch] is None):
                # counter used, or counter reset/implausible: restart the window here
                snap[key] = reading
                self.applied[ch] = 0.0
                if ch == "in":
                    for k in ("grid_in_total", "load_total", "pv_total"):
                        snap[k] = counters.get(k)
                    snap["_t"] = self._now().isoformat()
            else:
                self.applied[ch] += integ
        if not self.snapshot:
            snap["_t"] = self._now().isoformat()
        self.snapshot = snap

    def _deltas(self, counters: dict, seconds: float) -> dict:
        snap = {k: v for k, v in (self.snapshot or {}).items() if not k.startswith("_")}
        cap = float(self.cfg["max_charge_kw"]) * seconds / 3600.0 + 0.2
        dl = {k: core.counter_delta(counters.get(k), snap.get(k), cap * 3) for k in counters}
        din, dout = dl["batt_in_total"], dl["batt_out_total"]
        # counters reach the cloud in 0.1 kWh steps and can be mid-update; keep in/out caps
        if din is not None and din > cap:
            din = None
        if dout is not None and dout > cap:
            dout = None
        grid_dc = None
        if din is not None and None not in (dl["grid_in_total"], dl["load_total"]):
            grid_dc = core.grid_share_of_charge(din, dl["grid_in_total"], dl["load_total"],
                                                dl["pv_total"] or 0.0, self.pool.eta_charge,
                                                float(self.cfg["eta_inverter"]))
        return {"in": din, "out": dout, "grid_dc": grid_dc}

    def _catch_up_gap(self, now: datetime) -> None:
        """After a restart, apply what the counters moved while AppDaemon was down."""
        if not self.snapshot or not self.last_commit:
            self.snapshot = self._fresh_snapshot()
            return
        t0 = datetime.fromisoformat(self.last_commit).astimezone(TZ)
        secs = max(1.0, (now - t0).total_seconds())
        counters = self._counters()
        d = self._deltas(counters, max(secs, self._since_snapshot()))
        for ch in ("in", "out"):
            if d[ch] is not None:
                d[ch] = max(0.0, d[ch] - self.applied[ch])
        price = core.time_weighted_price(t0, now, self._rates())
        if price is None:
            r = self._state("rate_now")
            price = None if r is None else r * 100.0
        slot = core.SlotAccumulator(start=t0.isoformat())
        if price is not None:
            info = core.commit_slot(self.pool, slot, price, d["in"], d["out"], d["grid_dc"])
            info["mode"] = "restart-gap"
            self.gap_kwh += (d["in"] or 0.0) + (d["out"] or 0.0)
            self.events = (self.events + [info])[-6:]
        self.snapshot = self._fresh_snapshot()
        self.applied = {"in": 0.0, "out": 0.0}
        self._reconcile({}, force_snap=True)
        self.last_commit = now.isoformat()
        self._save()

    def _reconcile(self, info: dict, force_snap: bool = False) -> None:
        target = self._target_kwh()
        if target is None:
            return
        err = abs(target - self.pool.s.stored_kwh)
        snap = force_snap or err >= float(self.cfg["reconcile_snap_kwh"])
        change = self.pool.reconcile(target, float(self.cfg["reconcile_tolerance_kwh"]),
                                     1.0 if snap else float(self.cfg["reconcile_gain"]))
        if change:
            info["reconcile_kwh"] = round(change, 3)

    # --------------------------------------------------------- seeding ----
    def _seed(self) -> bool:
        target = self._target_kwh()
        if target is None:
            return False
        self.pool.seed(target, when=self._now().isoformat())
        self.snapshot = self._fresh_snapshot()
        self.last_commit = self._now().isoformat()
        self._save()
        self.log(f"stored cost seeded: {target:.2f} kWh at {self.pool.seed_price_p:.1f} p/kWh")
        return True

    # ---------------------------------------------------- persistence ----
    def _save(self) -> None:
        data = {"version": 1, "pool": self.pool.to_dict(), "snapshot": self.snapshot,
                "last_commit": self.last_commit, "events": self.events, "gap_kwh": self.gap_kwh,
                "applied": self.applied, "adjustments": list(getattr(self, "adjusted", []) or [])}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.path)   # atomic: a crash never leaves half a file

    def _load(self) -> bool:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as e:
            self.log(f"stored cost: state file unreadable ({e}); reseeding", level="WARNING")
            return False
        self.pool = core.StoredCostPool.from_dict(
            data.get("pool") or {}, eta_charge=float(self.cfg["eta_charge"]),
            pv_cost_p=float(self.cfg["pv_cost_p"]), seed_price_p=float(self.cfg["seed_price_p"]))
        self.snapshot = data.get("snapshot")
        self.last_commit = data.get("last_commit")
        self.events = data.get("events") or []
        self.gap_kwh = float(data.get("gap_kwh") or 0.0)
        self.applied = {"in": 0.0, "out": 0.0, **(data.get("applied") or {})}
        self.adjusted = list(data.get("adjustments") or [])
        return True

    # -------------------------------------------------------- publish ----
    def _live_pool(self) -> core.StoredCostPool:
        """Committed pool plus the open half-hour (unscaled ticks)."""
        live = core.StoredCostPool(copy.deepcopy(self.pool.s), eta_charge=self.pool.eta_charge,
                                   pv_cost_p=self.pool.pv_cost_p, seed_price_p=self.pool.seed_price_p)
        if self.slot and self.slot.ticks:
            price = self.slot.price_p
            if price is None:
                r = self._state("rate_now")
                price = 0.0 if r is None else r * 100.0
            core.commit_slot(live, self.slot, price, None, None)
        return live

    def _summary(self) -> str:
        avg = self.pool.avg_p
        return f"{self.pool.s.stored_kwh:.2f} kWh, {'n/a' if avg is None else f'{avg:.2f}'} p/kWh"

    def _publish(self, kwargs) -> None:
        if self.slot is None:
            return
        live = self._live_pool()
        st, avg = live.s, live.avg_p
        self.set_state(SENSOR, state="unknown" if avg is None else round(avg, 2), attributes={
            "friendly_name": "AI Solar — Battery stored energy cost",
            "unit_of_measurement": "p/kWh",
            "state_class": "measurement",
            "icon": "mdi:battery-heart-variant",
            "stored_kwh": round(st.stored_kwh, 3),
            "total_cost_p": round(st.total_cost_p, 2),
            "grid_kwh_in": round(st.grid_kwh_in, 3),
            "pv_kwh_in": round(st.pv_kwh_in, 3),
            "grid_ac_kwh_bought": round(st.grid_ac_kwh_bought, 3),
            "grid_cost_p": round(st.grid_cost_p, 2),
            "out_kwh": round(st.out_kwh, 3),
            "untracked_out_kwh": round(st.untracked_out_kwh, 3),
            "reconcile_adjust_kwh": round(st.reconcile_adjust_kwh, 3),
            "restart_gap_kwh": round(self.gap_kwh, 3),
            "target_kwh": self._target_kwh(),
            "committed_avg_p": None if self.pool.avg_p is None else round(self.pool.avg_p, 2),
            "open_slot": self.slot.start if self.slot else None,
            "open_slot_ticks": len(self.slot.ticks) if self.slot else 0,
            "eta_charge": self.pool.eta_charge,
            "seeded": st.seeded,
            "seed_price_p": st.seed_price_p,
            "seeded_at": st.seeded_at,
            "last_commit": self.last_commit,
            "recent_slots": self.events,
        })
