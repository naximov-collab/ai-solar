"""Deterministic plan validator — V1–V16 (incremental).

Product rule: packager context is source of truth; LLM numbers are illustrative.
Outcomes: ACCEPT / CLAMP / FORCE_HOLD / REJECT (REJECT treated as FORCE_HOLD).
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")

VALID_INTERNAL_MODES = {"hold", "export", "charge", "export_and_charge"}


def make_hold_plan(context: dict[str, Any], reason: str) -> dict[str, Any]:
    b = context.get("battery", {})
    g = context.get("derived", {}).get("export_gate", {})
    return {
        "mode": "hold",
        "summary": reason,
        "confidence": 1.0,
        "benefit_lb_gbp": 0.0,
        "actions": [
            {
                "type": "hold",
                "start": None,
                "end": None,
                "kwh": 0.0,
                "reason": reason,
            }
        ],
        "export": {
            "enabled": False,
            "start": None,
            "end": None,
            "kwh": 0.0,
        },
        "charge": {
            "enabled": False,
            "start": None,
            "end": None,
            "kwh": 0.0,
        },
        "meta": {
            "source": "deterministic_fallback",
            "spare_exportable_kwh": b.get("spare_exportable_kwh"),
            "min_export_rate_to_sell": g.get("min_export_rate_to_sell"),
            "any_slot_clears_gate": g.get("any_remaining_slot_clears_gate"),
            "validator_rules_fired": ["FORCE_HOLD"],
        },
    }


def _parse_hhmm(s: Any) -> tuple[int, int] | None:
    if s is None:
        return None
    text = str(s).strip()
    # accept HH:MM or HH:MM:SS
    parts = text.split(":")
    if len(parts) < 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def _hhmm_to_minutes(s: Any) -> int | None:
    hm = _parse_hhmm(s)
    if hm is None:
        return None
    return hm[0] * 60 + hm[1]


def _minutes_to_hhmm(mins: int) -> str:
    h, m = divmod(mins, 60)
    return f"{h:02d}:{m:02d}"


def _slot_start_minutes(slot: dict[str, Any]) -> int | None:
    """Prefer local time-of-day from ISO start, else HH:MM fields."""
    start = slot.get("start")
    if not start:
        return None
    text = str(start)
    if "T" in text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            local = dt.astimezone(TZ)
            return local.hour * 60 + local.minute
        except ValueError:
            return None
    return _hhmm_to_minutes(text)


def _slot_end_minutes(slot: dict[str, Any]) -> int | None:
    end = slot.get("end")
    if not end:
        return None
    text = str(end)
    if "T" in text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            local = dt.astimezone(TZ)
            return local.hour * 60 + local.minute
        except ValueError:
            return None
    return _hhmm_to_minutes(text)


def v1_schema_internal(plan: dict[str, Any]) -> list[str]:
    """V1: minimal internal plan schema."""
    errors: list[str] = []
    if not isinstance(plan, dict):
        return ["V1:plan_not_dict"]
    mode = plan.get("mode")
    if mode not in VALID_INTERNAL_MODES:
        errors.append(f"V1:bad_mode:{mode}")
    for key in ("export", "charge"):
        block = plan.get(key)
        if block is None:
            errors.append(f"V1:missing_{key}")
        elif not isinstance(block, dict):
            errors.append(f"V1:{key}_not_dict")
        elif "enabled" not in block:
            errors.append(f"V1:{key}_missing_enabled")
    if plan.get("actions") is not None and not isinstance(plan.get("actions"), list):
        errors.append("V1:actions_not_list")
    conf = plan.get("confidence")
    if conf is not None:
        try:
            c = float(conf)
            if not (0.0 <= c <= 1.0):
                errors.append("V1:confidence_out_of_range")
        except (TypeError, ValueError):
            errors.append("V1:confidence_not_number")
    return errors


def v14_strip_export(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V14: strip export half-hours below min_export_rate_to_sell.

    Returns (plan, errors, rules_fired).
    """
    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export = plan.get("export") or {}
    if not export.get("enabled"):
        rules.append("V14:SKIP")
        return plan, errors, rules

    gate = (context.get("derived") or {}).get("export_gate") or {}
    min_sell = gate.get("min_export_rate_to_sell")
    if min_sell is None:
        # Fall back to computing if packager gate missing
        rates_ctx = context.get("rates") or {}
        # Prefer packager gate always; if absent, fail closed for export
        errors.append("V14:missing_min_export_rate_to_sell")
        rules.append("V14")
        return _force_hold_export(plan, "V14: missing export price gate"), errors, rules

    min_sell = float(min_sell)
    remaining = (context.get("rates") or {}).get("export_remaining_today") or []
    if not remaining:
        rules.append("V14")
        errors.append("V14:no_export_rates_remaining")
        return (
            _force_hold_export(plan, "V14: no remaining export rates today"),
            errors,
            rules,
        )

    win_start = _hhmm_to_minutes(export.get("start"))
    win_end = _hhmm_to_minutes(export.get("end"))
    # If no window times, use entire remaining day eligibility check
    eligible_slots: list[dict[str, Any]] = []
    for slot in remaining:
        rate = slot.get("gbp_per_kwh")
        try:
            rate_f = float(rate)
        except (TypeError, ValueError):
            continue
        if rate_f < min_sell:
            continue
        s_m = _slot_start_minutes(slot)
        e_m = _slot_end_minutes(slot)
        if s_m is None or e_m is None:
            continue
        if win_start is not None and win_end is not None:
            # overlap with proposed window [win_start, win_end)
            if e_m <= win_start or s_m >= win_end:
                continue
        eligible_slots.append(slot)

    if not eligible_slots:
        rules.append("V14")
        errors.append("V14:no_half_hour_clears_min_sell")
        return (
            _force_hold_export(
                plan,
                f"V14: no export half-hour at or above {min_sell:.4f} £/kWh "
                f"(self-use wins)",
            ),
            errors,
            rules,
        )

    # Clamp window to eligible slots span (contiguous not required yet — V3 later)
    starts = [_slot_start_minutes(s) for s in eligible_slots]
    ends = [_slot_end_minutes(s) for s in eligible_slots]
    starts = [x for x in starts if x is not None]
    ends = [x for x in ends if x is not None]
    new_start = min(starts)
    new_end = max(ends)
    old_start = export.get("start")
    old_end = export.get("end")
    export["start"] = _minutes_to_hhmm(new_start)
    export["end"] = _minutes_to_hhmm(new_end)
    plan["export"] = export

    # Update discharge action if present
    actions = plan.get("actions") or []
    for a in actions:
        if a.get("type") == "discharge":
            a["start"] = export["start"]
            a["end"] = export["end"]
            a["reason"] = (
                f"V14-eligible export {export['start']}–{export['end']} "
                f"(min_sell={min_sell:.4f})"
            )
    plan["actions"] = actions

    if str(old_start) != str(export["start"]) or str(old_end) != str(export["end"]):
        rules.append("V14:CLAMP")
    else:
        rules.append("V14:PASS")

    # Coarse gate consistency
    if not gate.get("any_remaining_slot_clears_gate", True):
        # Should not happen if eligible_slots non-empty, but keep honest
        rules.append("V14")
        return (
            _force_hold_export(plan, "V14: packager gate says no slot clears"),
            errors + ["V14:packager_gate_false"],
            rules,
        )

    return plan, errors, rules


def _force_hold_export(plan: dict[str, Any], reason: str) -> dict[str, Any]:
    plan = deepcopy(plan)
    plan["mode"] = "hold" if not (plan.get("charge") or {}).get("enabled") else "charge"
    plan["export"] = {
        "enabled": False,
        "start": None,
        "end": None,
        "kwh": 0.0,
    }
    # Drop discharge actions
    actions = [
        a
        for a in (plan.get("actions") or [])
        if a.get("type") not in ("discharge",)
    ]
    if not any(a.get("type") == "hold" for a in actions) and plan["mode"] == "hold":
        actions.append(
            {
                "type": "hold",
                "start": None,
                "end": None,
                "kwh": 0.0,
                "reason": reason,
            }
        )
    plan["actions"] = actions
    plan["summary"] = reason
    meta = plan.get("meta") or {}
    meta["validator_hold_reason"] = reason
    plan["meta"] = meta
    return plan



def v5_clamp_export_duration(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V5: duration from spare/power only — never trust LLM kWh."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export = plan.get("export") or {}
    if not export.get("enabled"):
        rules.append("V5:SKIP")
        return plan, errors, rules

    battery = context.get("battery") or {}
    spare = float(battery.get("spare_exportable_kwh") or 0.0)
    if spare <= 0:
        rules.append("V5")
        errors.append("V5:no_spare")
        return (
            _force_hold_export(plan, "V5: no spare exportable energy above reserve"),
            errors,
            rules,
        )

    # apps default 5 kW if not in context
    p_kw = float((context.get("constraints") or {}).get("max_export_power_kw") or 5.0)
    aggression = float((context.get("constraints") or {}).get("aggression_factor") or 1.0)
    if p_kw <= 0:
        p_kw = 5.0
    max_h = (spare / p_kw) * aggression
    max_minutes = int(max_h * 60)
    # round down to whole half-hours (min 30 min if any export)
    max_minutes = max(30, (max_minutes // 30) * 30)

    start_m = _hhmm_to_minutes(export.get("start"))
    end_m = _hhmm_to_minutes(export.get("end"))
    if start_m is None or end_m is None:
        rules.append("V5:PASS")  # window shape handled by V3 later
        return plan, errors, rules

    duration = end_m - start_m
    if duration <= 0:
        rules.append("V5")
        errors.append("V5:bad_duration")
        return (
            _force_hold_export(plan, "V5: invalid export window duration"),
            errors,
            rules,
        )

    if duration > max_minutes:
        new_end = start_m + max_minutes
        # do not cross midnight in V5 (V3 owns overnight)
        if new_end > 24 * 60:
            new_end = 24 * 60
        export["end"] = _minutes_to_hhmm(new_end)
        # physical kWh cap
        export["kwh"] = round(min(float(export.get("kwh") or spare), spare), 3)
        plan["export"] = export
        for a in plan.get("actions") or []:
            if a.get("type") == "discharge":
                a["end"] = export["end"]
                a["kwh"] = export["kwh"]
                a["reason"] = (
                    f"V5: clamped to spare {spare:.2f} kWh "
                    f"(max ~{max_h:.2f} h at {p_kw} kW)"
                )
        rules.append("V5:CLAMP")
    else:
        # still cap kWh to spare
        try:
            kwh = float(export.get("kwh") or 0.0)
        except (TypeError, ValueError):
            kwh = 0.0
        if kwh > spare + 0.05:
            export["kwh"] = round(spare, 3)
            plan["export"] = export
            rules.append("V5:CLAMP_KWH")
        else:
            rules.append("V5:PASS")

    return plan, errors, rules



def v10_net_benefit(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V10: benefit_lb = revenue - opportunity_cost; ignore LLM net_benefit."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export = plan.get("export") or {}
    if not export.get("enabled"):
        plan["benefit_lb_gbp"] = 0.0
        rules.append("V10:SKIP")
        return plan, errors, rules

    battery = context.get("battery") or {}
    gate = (context.get("derived") or {}).get("export_gate") or {}
    rates = context.get("rates") or {}
    remaining = rates.get("export_remaining_today") or []
    tr = rates.get("tomorrow_refill") or {}

    spare = float(battery.get("spare_exportable_kwh") or 0.0)
    p_kw = float((context.get("constraints") or {}).get("max_export_power_kw") or 5.0)
    value_keep = float(gate.get("assumed_peak_import_gbp") or 0.40)
    # packager stores assumed peak on gate sometimes only min_sell; fall back
    if "assumed_peak_import_gbp" not in gate:
        # recover from min_sell ≈ value*w + spread if needed — use opportunity from gate
        value_keep = float(gate.get("opportunity_cost_per_kwh") or 0.0)
        if value_keep <= 0:
            value_keep = 0.40
        else:
            # opportunity_cost_per_kwh already includes weight; use as £/kWh keep value
            pass

    selfuse_w = float(
        tr.get("selfuse_weight_eff")
        or gate.get("selfuse_weight_used")
        or 0.85
    )
    # If value_keep was opportunity_cost_per_kwh (already weighted), detect via gate keys
    if gate.get("opportunity_cost_per_kwh") is not None and gate.get("assumed_peak_import_gbp") is None:
        opp_per_kwh = float(gate["opportunity_cost_per_kwh"])
    else:
        peak = float(gate.get("assumed_peak_import_gbp") or value_keep or 0.40)
        opp_per_kwh = peak * selfuse_w

    # --- V10b: surplus tranche uses tomorrow dump rate as opportunity cost ---
    sur = context.get("surplus") or {}
    pb = sur.get("pv_balance") or {}
    trn = sur.get("tranches") or {}
    tranche = (plan.get("meta") or {}).get("tranche") or ""
    surplus_mode = bool(
        tranche == "surplus_B"
        or sur.get("any_surplus_clears")
        or pb.get("surplus_mode")
    )
    if surplus_mode and trn.get("min_export_rate_surplus") is not None:
        # Opportunity of NOT selling today ≈ expected tomorrow surplus export (not peak import)
        opp_per_kwh = float(
            trn.get("assumed_tomorrow_surplus_export_gbp")
            or max(0.0, float(trn["min_export_rate_surplus"]) - 0.02)
        )
        # Optional lower min_benefit for pure surplus sells (still require non-negative + small floor)
        min_benefit_surplus = float(
            (context.get("constraints") or {}).get("min_benefit_surplus_gbp") or 0.05
        )
    else:
        min_benefit_surplus = None

    min_benefit = float((context.get("constraints") or {}).get("min_benefit_gbp") or 0.20)
    if min_benefit_surplus is not None:
        min_benefit = min_benefit_surplus

    start_m = _hhmm_to_minutes(export.get("start"))
    end_m = _hhmm_to_minutes(export.get("end"))
    if start_m is None or end_m is None or end_m <= start_m:
        rules.append("V10")
        errors.append("V10:bad_window")
        return (
            _force_hold_export(plan, "V10: cannot score benefit — invalid export window"),
            errors,
            rules,
        )

    duration_h = (end_m - start_m) / 60.0
    exportable = min(spare, duration_h * p_kw)
    if exportable <= 0:
        rules.append("V10")
        return (
            _force_hold_export(plan, "V10: no exportable energy for benefit test"),
            errors,
            rules,
        )

    # Eligible HH inside window at/above min_sell
    min_sell = float(gate.get("min_export_rate_to_sell") or 0.0)
    eligible_rates: list[float] = []
    for slot in remaining:
        try:
            rate = float(slot.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        if rate < min_sell:
            continue
        s_m = _slot_start_minutes(slot)
        e_m = _slot_end_minutes(slot)
        if s_m is None or e_m is None:
            continue
        if e_m <= start_m or s_m >= end_m:
            continue
        eligible_rates.append(rate)

    if not eligible_rates:
        rules.append("V10")
        errors.append("V10:no_eligible_hh")
        return (
            _force_hold_export(plan, "V10: no V14-eligible half-hours in window"),
            errors,
            rules,
        )

    # Allocate exportable evenly across eligible half-hours (each 0.5 h)
    n = len(eligible_rates)
    energy_each = exportable / n
    revenue_lb = sum(r * energy_each for r in eligible_rates)
    opportunity_cost = exportable * opp_per_kwh
    benefit_lb = revenue_lb - opportunity_cost

    plan["benefit_lb_gbp"] = round(benefit_lb, 4)
    meta = plan.get("meta") or {}
    meta["v10"] = {
        "exportable_kwh": round(exportable, 3),
        "revenue_lb": round(revenue_lb, 4),
        "opportunity_cost": round(opportunity_cost, 4),
        "benefit_lb": round(benefit_lb, 4),
        "min_benefit_gbp": min_benefit,
        "opp_per_kwh": round(opp_per_kwh, 4),
        "eligible_hh": n,
        "surplus_tranche": bool(surplus_mode),
        "rule": "V10b" if surplus_mode else "V10",
    }
    plan["meta"] = meta

    if benefit_lb < min_benefit:
        rules.append("V10b:FORCE_HOLD" if surplus_mode else "V10:FORCE_HOLD")
        errors.append(f"V10:benefit_lb={benefit_lb:.4f}<min={min_benefit}")
        return (
            _force_hold_export(
                plan,
                f"V10: net benefit £{benefit_lb:.2f} below minimum £{min_benefit:.2f} "
                f"(revenue £{revenue_lb:.2f} − opportunity £{opportunity_cost:.2f})",
            ),
            errors,
            rules,
        )

    rules.append("V10:PASS")
    return plan, errors, rules



def v4_end_soc(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V4: projected end-of-export SOC must stay >= effective post-sale target / ~30% floor."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export = plan.get("export") or {}
    if not export.get("enabled"):
        rules.append("V4:SKIP")
        return plan, errors, rules

    battery = context.get("battery") or {}
    capacity = float(battery.get("capacity_kwh") or 0.0)
    energy = float(battery.get("energy_kwh") or 0.0)
    soc = float(battery.get("soc_pct") or 0.0)
    if capacity <= 0 and soc > 0 and energy > 0:
        capacity = energy / (soc / 100.0)
    if capacity <= 0:
        rules.append("V4")
        errors.append("V4:no_capacity")
        return (
            _force_hold_export(plan, "V4: cannot verify end SOC — unknown battery capacity"),
            errors,
            rules,
        )

    # Prefer packager effective target kWh; floor = hard_min+overnight (~30%)
    effective_target_kwh = battery.get("effective_target_kwh")
    if effective_target_kwh is None:
        effective_target_kwh = battery.get("post_export_target_kwh")
    effective_target_kwh = float(effective_target_kwh or 0.0)

    try:
        hard_min = float(battery.get("hard_min_soc_pct") or 20.0)
    except (TypeError, ValueError):
        hard_min = 20.0
    hard_min = max(20.0, hard_min)
    overnight = float(battery.get("overnight_use_soc_pct") or 20.0)
    floor_kwh = capacity * ((hard_min + overnight) / 100.0)

    # Energy to export: prefer clamped kwh, else duration * power
    try:
        kwh = float(export.get("kwh") or 0.0)
    except (TypeError, ValueError):
        kwh = 0.0
    if kwh <= 0:
        start_m = _hhmm_to_minutes(export.get("start"))
        end_m = _hhmm_to_minutes(export.get("end"))
        p_kw = float((context.get("constraints") or {}).get("max_export_power_kw") or 5.0)
        if start_m is not None and end_m is not None and end_m > start_m:
            kwh = ((end_m - start_m) / 60.0) * p_kw
        else:
            kwh = float(battery.get("spare_exportable_kwh") or 0.0)

    spare = float(battery.get("spare_exportable_kwh") or 0.0)
    kwh = min(kwh, spare) if spare > 0 else kwh
    end_energy = energy - kwh
    end_soc = (end_energy / capacity) * 100.0 if capacity > 0 else 0.0

    meta = plan.get("meta") or {}
    meta["v4"] = {
        "export_kwh": round(kwh, 3),
        "end_energy_kwh": round(end_energy, 3),
        "end_soc_pct": round(end_soc, 2),
        "effective_target_kwh": round(effective_target_kwh, 3),
        "floor_kwh": round(floor_kwh, 3),
    }
    plan["meta"] = meta

    # Rev 44: D18 may sell to arbitrage_keep (hard floor + buffer), not overnight ~30%.
    sur = context.get("surplus") or {}
    meta = plan.get("meta") or {}
    arb_mode = bool(
        sur.get("prefer_negative_arbitrage")
        or sur.get("arbitrage_mode")
        or battery.get("arbitrage_mode")
        or meta.get("arbitrage_mode")
        or meta.get("tranche") == "arbitrage_D18"
    )
    if arb_mode:
        keep = battery.get("arbitrage_keep_kwh")
        if keep is None:
            keep = capacity * ((hard_min + float(battery.get("post_export_buffer_soc_pct") or 3.0)) / 100.0)
        min_end_kwh = float(keep)
        meta.setdefault("v4", {})
        meta["v4"]["d18_keep"] = True
        plan["meta"] = meta
    else:
        min_end_kwh = max(floor_kwh, effective_target_kwh)
    # D30: never end a sale below the 20% drain floor, including D18.
    min_end_kwh = max(min_end_kwh, capacity * 0.20)
    if end_energy + 1e-6 < min_end_kwh:
        # Try clamp kwh so end_energy == min_end_kwh
        max_export = max(0.0, energy - min_end_kwh)
        if max_export < 0.5:
            rules.append("V4:FORCE_HOLD")
            errors.append(
                f"V4:end_soc={end_soc:.1f}% would breach reserve "
                f"(need end_energy>={min_end_kwh:.2f} kWh)"
            )
            return (
                _force_hold_export(
                    plan,
                    f"V4: export would leave ~{end_soc:.0f}% SOC, below reserve "
                    f"target (~{100*min_end_kwh/capacity:.0f}%)",
                ),
                errors,
                rules,
            )
        # CLAMP export energy
        export["kwh"] = round(max_export, 3)
        # Also shorten window by V5-style max hours
        p_kw = float((context.get("constraints") or {}).get("max_export_power_kw") or 5.0)
        max_h = max_export / p_kw if p_kw > 0 else 0
        max_min = max(30, int(max_h * 60) // 30 * 30)
        start_m = _hhmm_to_minutes(export.get("start"))
        if start_m is not None:
            export["end"] = _minutes_to_hhmm(start_m + max_min)
        plan["export"] = export
        for a in plan.get("actions") or []:
            if a.get("type") == "discharge":
                a["kwh"] = export["kwh"]
                a["end"] = export.get("end")
                a["reason"] = "V4: clamped so post-sale reserve remains"
        end_energy = energy - float(export["kwh"] or 0.0)
        end_soc = (end_energy / capacity) * 100.0 if capacity > 0 else 0.0
        meta.setdefault("v4", {})
        meta["v4"]["export_kwh"] = round(float(export["kwh"] or 0.0), 3)
        meta["v4"]["end_energy_kwh"] = round(end_energy, 3)
        meta["v4"]["end_soc_pct"] = round(end_soc, 2)
        meta["v4"]["min_end_kwh"] = round(min_end_kwh, 3)
        plan["meta"] = meta
        rules.append("V4:CLAMP")
        return plan, errors, rules

    rules.append("V4:PASS")
    return plan, errors, rules



def v2_same_day(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V2: actuation_date / window date must be today Europe/London."""
    from copy import deepcopy
    from datetime import date

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    today = datetime.now(TZ).date()

    # Grok field if present
    for key in ("actuation_date", "plan_date"):
        raw = (plan.get(key) or (plan.get("meta") or {}).get(key))
        if not raw:
            continue
        try:
            d = date.fromisoformat(str(raw)[:10])
        except ValueError:
            errors.append(f"V2:bad_{key}")
            rules.append("V2")
            return (
                _force_hold_export(plan, f"V2: invalid {key}={raw}"),
                errors,
                rules,
            )
        if d != today:
            errors.append(f"V2:{key}_not_today")
            rules.append("V2:FORCE_HOLD")
            return (
                _force_hold_export(
                    plan, f"V2: {key}={d.isoformat()} is not today ({today.isoformat()})"
                ),
                errors,
                rules,
            )

    export = plan.get("export") or {}
    charge = plan.get("charge") or {}
    if not export.get("enabled") and not charge.get("enabled"):
        rules.append("V2:SKIP")
        return plan, errors, rules

    # If enabled windows exist without date fields, treat as today (OK)
    rules.append("V2:PASS")
    return plan, errors, rules


def v3_window_shape(
    plan: dict[str, Any],
    context: dict[str, Any],
    now: datetime | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V3: half-hour align, start<end, >=30min, no overnight, start not far in past.

    An in-progress window keeps its original start until the end has passed
    (Phase 2 overlay). Clamping start to the next HH mid-slot FORCE_HOLDs
    the remainder — same class as the 17 Aug 18:40 cancel.
    """
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    now = now or datetime.now(TZ)
    now_m = now.hour * 60 + now.minute

    def _keep_started(s_m: int, e_m: int) -> tuple[int, int] | None:
        if e_m <= s_m:
            e_m = s_m + 30
        if e_m <= now_m:
            return None
        return int(s_m), int(e_m)

    def fix_block(block: dict[str, Any], label: str) -> tuple[dict[str, Any], bool, str | None]:
        """Returns (block, changed, force_hold_reason)."""
        if not block.get("enabled"):
            return block, False, None
        start_m = _hhmm_to_minutes(block.get("start"))
        end_m = _hhmm_to_minutes(block.get("end"))
        if start_m is None or end_m is None:
            return block, False, f"V3: {label} missing start/end"
        changed = False
        # half-hour align
        if start_m % 30 != 0:
            start_m = ((start_m + 29) // 30) * 30
            changed = True
        if end_m % 30 != 0:
            end_m = (end_m // 30) * 30
            changed = True
        if end_m <= start_m:
            return block, changed, f"V3: {label} end must be after start (no overnight)"
        if end_m - start_m < 30:
            return block, changed, f"V3: {label} shorter than 30 minutes"
        # Not-yet-started windows: start not more than 5 minutes in the past.
        # In-progress windows keep the original start until end <= now.
        if start_m < now_m - 5:
            kept = _keep_started(start_m, end_m)
            if kept is None:
                return block, True, f"V3: {label} entirely in the past"
            start_m, end_m = kept
        if end_m > 24 * 60:
            return block, changed, f"V3: {label} crosses midnight"
        block["start"] = _minutes_to_hhmm(start_m)
        block["end"] = _minutes_to_hhmm(end_m)
        return block, changed, None

    exp = plan.get("export") or {}
    ch = plan.get("charge") or {}
    if not exp.get("enabled") and not ch.get("enabled"):
        rules.append("V3:SKIP")
        return plan, errors, rules

    if exp.get("enabled"):
        exp2, chg, reason = fix_block(exp, "export")
        if reason:
            rules.append("V3:FORCE_HOLD")
            errors.append(reason)
            return _force_hold_export(plan, reason), errors, rules
        plan["export"] = exp2
        if chg:
            rules.append("V3:CLAMP_EXPORT")
            for a in plan.get("actions") or []:
                if a.get("type") == "discharge":
                    a["start"] = exp2.get("start")
                    a["end"] = exp2.get("end")
        else:
            rules.append("V3:PASS_EXPORT")

    if ch.get("enabled") and str(ch.get("day") or "").lower() in (
        "tomorrow",
        "next",
        "next_day",
    ):
        # Rev 44: tomorrow-tagged D18 / hole charge is a clock-of-day window
        # for the next calendar day. Do not apply "already past" / same-day clamp.
        start_m = _hhmm_to_minutes(ch.get("start"))
        end_m = _hhmm_to_minutes(ch.get("end"))
        if start_m is None or end_m is None:
            rules.append("V3")
            errors.append("V3: tomorrow charge missing start/end")
            plan["charge"] = {
                "enabled": False,
                "start": None,
                "end": None,
                "kwh": 0.0,
            }
        elif end_m <= start_m:
            rules.append("V3")
            errors.append("V3: tomorrow charge end must be after start")
            plan["charge"] = {
                "enabled": False,
                "start": None,
                "end": None,
                "kwh": 0.0,
            }
        else:
            if start_m % 30 != 0:
                start_m = (start_m // 30) * 30
                ch["start"] = _minutes_to_hhmm(start_m)
            if end_m % 30 != 0:
                end_m = (end_m // 30) * 30
                ch["end"] = _minutes_to_hhmm(end_m)
            plan["charge"] = ch
            rules.append("V3:PASS_CHARGE_TOMORROW")
    elif ch.get("enabled"):
        ch2, chg, reason = fix_block(ch, "charge")
        if reason:
            rules.append("V3")
            errors.append(reason)
            # disable charge only
            plan["charge"] = {
                "enabled": False,
                "start": None,
                "end": None,
                "kwh": 0.0,
            }
            plan["actions"] = [
                a for a in (plan.get("actions") or []) if a.get("type") != "charge"
            ]
            if plan.get("mode") == "charge":
                plan["mode"] = "hold"
            elif plan.get("mode") == "export_and_charge":
                plan["mode"] = "export" if (plan.get("export") or {}).get("enabled") else "hold"
        else:
            plan["charge"] = ch2
            rules.append("V3:CLAMP_CHARGE" if chg else "V3:PASS_CHARGE")

    if not any(r.startswith("V3:") for r in rules):
        rules.append("V3:PASS")
    return plan, errors, rules



def v13_single_window(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V13: at most one export window and one charge window."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)

    actions = plan.get("actions") or []
    discharge = [a for a in actions if a.get("type") == "discharge"]
    charge_a = [a for a in actions if a.get("type") == "charge"]

    changed = False
    if len(discharge) > 1:
        # keep first
        keep = discharge[0]
        actions = [a for a in actions if a.get("type") != "discharge"]
        actions.insert(0, keep)
        plan["export"] = {
            "enabled": True,
            "start": keep.get("start"),
            "end": keep.get("end"),
            "kwh": keep.get("kwh") or 0.0,
        }
        changed = True
        errors.append("V13:stripped_extra_export_actions")
    if len(charge_a) > 1:
        keep = charge_a[0]
        actions = [a for a in actions if a.get("type") != "charge"]
        actions.append(keep)
        plan["charge"] = {
            "enabled": True,
            "start": keep.get("start"),
            "end": keep.get("end"),
            "kwh": keep.get("kwh") or 0.0,
        }
        changed = True
        errors.append("V13:stripped_extra_charge_actions")

    # Grok-style multi windows if present
    for key, en_key in (("export_windows", "export"), ("force_charge_windows", "charge")):
        wins = plan.get(key)
        if isinstance(wins, list) and len(wins) > 1:
            plan[key] = wins[:1]
            changed = True
            errors.append(f"V13:stripped_extra_{key}")

    plan["actions"] = actions
    rules.append("V13:CLAMP" if changed else "V13:PASS")
    if not (plan.get("export") or {}).get("enabled") and not (plan.get("charge") or {}).get("enabled"):
        if not changed:
            rules[-1] = "V13:SKIP"
    return plan, errors, rules


def v6_no_export_on_free_import(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V6: strip export half-hours that overlap import rate <= 0."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export = plan.get("export") or {}
    if not export.get("enabled"):
        rules.append("V6:SKIP")
        return plan, errors, rules

    # Import remaining today if packager provided; else check import_now only
    rates = context.get("rates") or {}
    import_remaining = rates.get("import_remaining_today") or rates.get(
        "import_remaining_today_optional"
    ) or []
    import_now = rates.get("import_now_gbp_per_kwh")

    start_m = _hhmm_to_minutes(export.get("start"))
    end_m = _hhmm_to_minutes(export.get("end"))
    if start_m is None or end_m is None:
        rules.append("V6:PASS")
        return plan, errors, rules

    free_ranges: list[tuple[int, int]] = []
    for slot in import_remaining:
        try:
            rate = float(slot.get("gbp_per_kwh"))
        except (TypeError, ValueError):
            continue
        if rate > 0:
            continue
        s_m = _slot_start_minutes(slot)
        e_m = _slot_end_minutes(slot)
        if s_m is None or e_m is None:
            continue
        free_ranges.append((s_m, e_m))

    # If no series, use live import_now: if currently free and window overlaps now, hold export
    if not free_ranges and import_now is not None:
        try:
            if float(import_now) <= 0:
                now = datetime.now(TZ)
                now_m = now.hour * 60 + now.minute
                if start_m <= now_m < end_m:
                    rules.append("V6:FORCE_HOLD")
                    errors.append("V6:import_now_leq_0_during_export")
                    return (
                        _force_hold_export(
                            plan,
                            "V6: import is free/negative now — do not export (charge priority)",
                        ),
                        errors,
                        rules,
                    )
        except (TypeError, ValueError):
            pass
        rules.append("V6:PASS")
        return plan, errors, rules

    if not free_ranges:
        rules.append("V6:PASS")
        return plan, errors, rules

    # If any free import HH overlaps export window, strip/hold
    overlaps = False
    for fs, fe in free_ranges:
        if fe <= start_m or fs >= end_m:
            continue
        overlaps = True
        break

    if overlaps:
        # Simple Phase-1 policy: refuse whole export window if it overlaps free import
        # (finer per-HH trim can come later with full rate series)
        rules.append("V6:FORCE_HOLD")
        errors.append("V6:export_overlaps_free_import")
        return (
            _force_hold_export(
                plan,
                "V6: export window overlaps free/negative import — charge priority",
            ),
            errors,
            rules,
        )

    rules.append("V6:PASS")
    return plan, errors, rules



def v7_weather_spare(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V7/V7b: do not sell more than packager spare (already includes weather/refill)."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export = plan.get("export") or {}
    if not export.get("enabled"):
        rules.append("V7:SKIP")
        return plan, errors, rules

    battery = context.get("battery") or {}
    spare = float(battery.get("spare_exportable_kwh") or 0.0)
    tr = (context.get("rates") or {}).get("tomorrow_refill") or {}
    pv = context.get("pv") or {}

    # Record packager weather/refill for audit
    meta = plan.get("meta") or {}
    meta["v7"] = {
        "spare_exportable_kwh": spare,
        "extra_hold_kwh": battery.get("extra_hold_kwh"),
        "solcast_tomorrow_kwh": pv.get("solcast_tomorrow_kwh"),
        "refill_strength": tr.get("refill_strength"),
        "selfuse_weight_eff": tr.get("selfuse_weight_eff"),
        "effective_target_kwh": battery.get("effective_target_kwh"),
    }
    plan["meta"] = meta

    try:
        kwh = float(export.get("kwh") or 0.0)
    except (TypeError, ValueError):
        kwh = 0.0

    if spare <= 0:
        rules.append("V7:FORCE_HOLD")
        errors.append("V7:spare_zero_after_weather_refill")
        return (
            _force_hold_export(
                plan,
                "V7: no spare after weather/next-day refill sizing — hold",
            ),
            errors,
            rules,
        )

    if kwh > spare + 0.05:
        export["kwh"] = round(spare, 3)
        plan["export"] = export
        for a in plan.get("actions") or []:
            if a.get("type") == "discharge":
                a["kwh"] = export["kwh"]
                a["reason"] = "V7/V7b: clamped to packager spare (weather/refill)"
        rules.append("V7:CLAMP")
    else:
        rules.append("V7:PASS")
    # V7b is informational via meta (packager-owned sizing)
    rules.append("V7b:PASS")
    return plan, errors, rules


def v8_conservative(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V8: if cannot full-charge today/tomorrow and weak refill → more conservative export."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export = plan.get("export") or {}
    if not export.get("enabled"):
        rules.append("V8:SKIP")
        return plan, errors, rules

    derived = context.get("derived") or {}
    tr = (context.get("rates") or {}).get("tomorrow_refill") or {}
    can_today = derived.get("can_full_charge_today_heuristic")
    can_tom = derived.get("can_full_charge_tomorrow_heuristic")
    # If packager did not set heuristics, skip
    if can_today is None and can_tom is None:
        rules.append("V8:SKIP")
        return plan, errors, rules

    refill_s = float(tr.get("refill_strength") or 0.0)
    weak_recharge = (can_today is False and can_tom is False and refill_s < 0.5)

    if not weak_recharge:
        rules.append("V8:PASS")
        return plan, errors, rules

    # Halve aggression: cut export kwh and duration by ~50%
    try:
        kwh = float(export.get("kwh") or 0.0)
    except (TypeError, ValueError):
        kwh = 0.0
    if kwh > 0:
        export["kwh"] = round(kwh * 0.5, 3)
    start_m = _hhmm_to_minutes(export.get("start"))
    end_m = _hhmm_to_minutes(export.get("end"))
    if start_m is not None and end_m is not None and end_m > start_m:
        dur = end_m - start_m
        new_dur = max(30, (dur // 2) // 30 * 30)
        export["end"] = _minutes_to_hhmm(start_m + new_dur)
    plan["export"] = export
    for a in plan.get("actions") or []:
        if a.get("type") == "discharge":
            a["kwh"] = export.get("kwh")
            a["end"] = export.get("end")
            a["reason"] = "V8: conservative — weak full-charge outlook"
    rules.append("V8:CLAMP")
    return plan, errors, rules


def v9_confidence(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V9: low confidence → flag; FORCE_HOLD only if live control would write."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    export_on = bool((plan.get("export") or {}).get("enabled"))
    charge_on = bool((plan.get("charge") or {}).get("enabled"))
    if not export_on and not charge_on:
        rules.append("V9:SKIP")
        return plan, errors, rules

    try:
        conf = float(plan.get("confidence") if plan.get("confidence") is not None else 1.0)
    except (TypeError, ValueError):
        conf = 1.0
    min_c = float((context.get("constraints") or {}).get("min_confidence") or 0.45)

    meta = plan.get("meta") or {}
    meta["v9"] = {"confidence": conf, "min_confidence": min_c}
    plan["meta"] = meta

    if conf >= min_c:
        rules.append("V9:PASS")
        return plan, errors, rules

    # Phase 1: publish with flag; Phase 2 live would force hold
    phase = (context.get("meta") or {}).get("control_phase") or "plan_only"
    # also read from constraints if set
    phase = (context.get("constraints") or {}).get("control_phase") or phase
    kill_on = (context.get("constraints") or {}).get("inverter_control_enabled")

    live = (str(phase) == "inverter_live" and kill_on is True)
    if live:
        rules.append("V9:FORCE_HOLD")
        errors.append(f"V9:confidence={conf}<{min_c}")
        return (
            _force_hold_export(
                plan,
                f"V9: confidence {conf:.2f} below minimum {min_c:.2f} — hold while live",
            ),
            errors,
            rules,
        )

    rules.append("V9:FLAG_LOW_CONFIDENCE")
    meta["low_confidence"] = True
    plan["meta"] = meta
    return plan, errors, rules



def charge_intent(plan: dict[str, Any], context: dict[str, Any]) -> str:
    """Classify charge: d18_refill | house_need | buy_to_sell (D23)."""
    sur = context.get("surplus") or {}
    meta = plan.get("meta") or {}
    pb = sur.get("pv_balance") or {}
    if (
        sur.get("prefer_negative_arbitrage")
        or sur.get("arbitrage_mode")
        or meta.get("arbitrage_mode")
        or meta.get("tranche") == "arbitrage_D18"
    ):
        return "d18_refill"
    if sur.get("prefer_charge_horizon_hole") or meta.get("horizon_hole_charge_d26"):
        return "house_need"
    if sur.get("agile_buy") or meta.get("agile_buy_d29"):
        return "house_need"
    if (
        sur.get("weather_bridge_active")
        or pb.get("weather_bridge_active")
        or pb.get("p10_horizon_ok") is False
        or meta.get("weather_bridge_d28")
    ):
        return "house_need"
    try:
        deficit = float(pb.get("horizon_deficit_kwh") or 0.0)
    except (TypeError, ValueError):
        deficit = 0.0
    if deficit > 0.05 or pb.get("horizon_ok") is False:
        return "house_need"
    lf = sur.get("load_forecast") or {}
    rem = lf.get("remaining_today_kwh")
    if rem is None:
        rem = pb.get("load_remaining_today_kwh")
    energy = (context.get("battery") or {}).get("energy_kwh")
    rem_pv = pb.get("pv_remaining_today_kwh") or 0.0
    try:
        if rem is not None and energy is not None:
            if float(energy) + float(rem_pv or 0.0) + 0.5 < float(rem):
                return "house_need"
    except (TypeError, ValueError):
        pass
    return "buy_to_sell"


def _disable_charge(plan: dict[str, Any]) -> dict[str, Any]:
    plan["charge"] = {"enabled": False, "start": None, "end": None, "kwh": 0.0}
    plan["actions"] = [a for a in (plan.get("actions") or []) if a.get("type") != "charge"]
    if plan.get("mode") == "charge":
        plan["mode"] = "hold"
    elif plan.get("mode") == "export_and_charge":
        plan["mode"] = "export" if (plan.get("export") or {}).get("enabled") else "hold"
    return plan


def v15_charge_eligibility(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V15: house-need / D18 use self-use 15p; buy-to-sell uses export−import ≥ 15p."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    charge = plan.get("charge") or {}
    if not charge.get("enabled"):
        rules.append("V15:SKIP")
        return plan, errors, rules

    rates = context.get("rates") or {}
    gate = (context.get("derived") or {}).get("export_gate") or {}
    constraints = context.get("constraints") or {}
    sur = context.get("surplus") or {}
    bts = sur.get("buy_to_sell") or {}
    intent = charge_intent(plan, context)

    value_use = float(
        constraints.get("assumed_peak_import_gbp")
        or gate.get("assumed_peak_import_gbp")
        or 0.40
    )
    min_spread = float(
        constraints.get("min_charge_spread_gbp")
        or bts.get("min_gap_gbp")
        or 0.15
    )
    cheap_enabled = constraints.get("cheap_charge_enabled")
    if cheap_enabled is False:
        rules.append("V15:FORCE_OFF")
        errors.append("V15:cheap_charge_disabled")
        return _disable_charge(plan), errors, rules

    import_now = rates.get("import_now_gbp_per_kwh")
    day = str(charge.get("day") or "").lower()
    if day == "tomorrow":
        import_pool = list(rates.get("tomorrow_import") or [])
    else:
        import_pool = list(
            rates.get("import_remaining_today")
            or rates.get("import_remaining_today_optional")
            or []
        )
        if not import_pool:
            import_pool = list(rates.get("tomorrow_import") or [])

    target_export = bts.get("best_export_gbp")
    try:
        target_export_f = float(target_export) if target_export is not None else None
    except (TypeError, ValueError):
        target_export_f = None

    agile = sur.get("agile_buy") or {}
    fill_bridge = bool(
        agile.get("fill_bridge")
        or (sur.get("horizon_hole_charge") or {}).get("fill_bridge")
    )
    shortfall = bool(agile.get("shortfall_fill"))

    def slot_ok_house(rate: float) -> bool:
        if fill_bridge and shortfall:
            return rate < 0.05 - 1e-12
        if fill_bridge:
            return rate <= 0
        if rate <= 0:
            return True
        return (value_use - rate) >= min_spread

    def slot_ok_buy_to_sell(rate: float) -> bool:
        if target_export_f is None:
            return False
        return (target_export_f - rate) + 1e-12 >= min_spread

    slot_ok = slot_ok_house if intent in ("house_need", "d18_refill") else slot_ok_buy_to_sell

    start_m = _hhmm_to_minutes(charge.get("start"))
    end_m = _hhmm_to_minutes(charge.get("end"))
    eligible = False
    window_rate = None

    if import_pool and start_m is not None and end_m is not None:
        for slot in import_pool:
            try:
                rate = float(slot.get("gbp_per_kwh"))
            except (TypeError, ValueError):
                continue
            s_m = _slot_start_minutes(slot)
            e_m = _slot_end_minutes(slot)
            if s_m is None or e_m is None:
                continue
            if e_m <= start_m or s_m >= end_m:
                continue
            if slot_ok(rate):
                eligible = True
                window_rate = rate
                break
    elif import_now is not None:
        try:
            window_rate = float(import_now)
            eligible = slot_ok(window_rate)
        except (TypeError, ValueError):
            eligible = False
    else:
        eligible = False

    # Buy-to-sell: also fail if pack says the day has no 15p export-import gap
    if intent == "buy_to_sell" and not bts.get("eligible", True):
        eligible = False

    meta = plan.get("meta") or {}
    meta["v15"] = {
        "value_use": value_use,
        "min_spread": min_spread,
        "eligible": eligible,
        "import_now": import_now,
        "intent": intent,
        "target_export": target_export_f,
        "window_rate": window_rate,
        "fill_bridge": fill_bridge,
    }
    plan["meta"] = meta

    if not eligible:
        rules.append("V15:FORCE_OFF")
        errors.append(
            "V15:buy_to_sell_gap"
            if intent == "buy_to_sell"
            else "V15:charge_window_not_eligible"
        )
        return _disable_charge(plan), errors, rules

    rules.append("V15:PASS")
    return plan, errors, rules


def v16_charge_ceiling(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V16: refuse charge if SOC already at/above charge ceiling."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    charge = plan.get("charge") or {}
    if not charge.get("enabled"):
        rules.append("V16:SKIP")
        return plan, errors, rules

    battery = context.get("battery") or {}
    constraints = context.get("constraints") or {}
    soc = float(battery.get("soc_pct") or 0.0)
    ceiling = float(constraints.get("charge_soc_ceiling") or 90.0)

    meta = plan.get("meta") or {}
    meta["v16"] = {"soc_pct": soc, "charge_soc_ceiling": ceiling}
    plan["meta"] = meta

    if soc >= ceiling:
        rules.append("V16:FORCE_OFF")
        errors.append(f"V16:soc={soc}>={ceiling}")
        plan["charge"] = {"enabled": False, "start": None, "end": None, "kwh": 0.0}
        plan["actions"] = [a for a in (plan.get("actions") or []) if a.get("type") != "charge"]
        if plan.get("mode") == "charge":
            plan["mode"] = "hold"
        elif plan.get("mode") == "export_and_charge":
            plan["mode"] = "export" if (plan.get("export") or {}).get("enabled") else "hold"
        return plan, errors, rules

    rules.append("V16:PASS")
    return plan, errors, rules


def v11_v12_control_gates(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V11/V12: record kill + phase; never enable inverter writes here."""
    from copy import deepcopy

    plan = deepcopy(plan)
    c = context.get("constraints") or {}
    phase = c.get("control_phase") or "plan_only"
    kill_on = bool(c.get("inverter_control_enabled"))
    may_write = (str(phase) == "inverter_live" and kill_on)

    meta = plan.get("meta") or {}
    meta["v11_v12"] = {
        "control_phase": phase,
        "inverter_control_enabled": kill_on,
        "may_write_inverter": may_write,
    }
    plan["meta"] = meta

    rules = [
        "V11:PASS" if not kill_on else "V11:KILL_ON",
        "V12:PASS" if str(phase) == "plan_only" else f"V12:phase={phase}",
    ]
    if may_write:
        # Phase 1 product still must not write; flag only
        rules.append("V11V12:MAY_WRITE_TRUE_PHASE1_STILL_STUB")
    return plan, [], rules



def v14b_surplus_tranche(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """V14b: cap export kWh to load-aware sellable surplus when surplus mode."""
    from copy import deepcopy

    errors: list[str] = []
    rules: list[str] = []
    plan = deepcopy(plan)
    sur = context.get("surplus") or {}
    if not sur:
        rules.append("V14b:SKIP")
        return plan, errors, rules

    export = plan.get("export") or {}
    pb = sur.get("pv_balance") or {}
    sellable = float(pb.get("sellable_surplus_kwh") or 0.0)

    if not export.get("enabled"):
        if sur.get("any_surplus_clears") and sellable >= 0.5:
            rules.append("V14b:SURPLUS_AVAILABLE")
        else:
            rules.append("V14b:SKIP")
        return plan, errors, rules

    if pb.get("surplus_mode") or sur.get("any_surplus_clears"):
        try:
            kwh = float(export.get("kwh") or sellable)
        except (TypeError, ValueError):
            kwh = sellable
        if kwh > sellable + 0.05:
            export["kwh"] = round(sellable, 3)
            plan["export"] = export
            for a in plan.get("actions") or []:
                if a.get("type") == "discharge":
                    a["kwh"] = export["kwh"]
                    a["reason"] = "V14b: capped to load-aware sellable surplus"
            rules.append("V14b:CLAMP_KWH")
        else:
            rules.append("V14b:PASS")
    else:
        rules.append("V14b:PASS")
    return plan, errors, rules


def validate_plan(
    plan: dict[str, Any], context: dict[str, Any]
) -> tuple[bool, list[str], dict[str, Any]]:
    """Run implemented rules. Returns (ok, errors, plan_out).

    ok=True means ACCEPT or CLAMP (plan still usable).
    ok=False means REJECT/FORCE_HOLD for export economics (plan_out is hold-safe).
    """
    rules_fired: list[str] = []
    errors: list[str] = []
    plan_out = deepcopy(plan) if isinstance(plan, dict) else {}

    # --- V1 ---
    v1 = v1_schema_internal(plan_out)
    if v1:
        errors.extend(v1)
        rules_fired.append("V1:REJECT")
        hold = make_hold_plan(context, "V1: plan schema invalid — " + "; ".join(v1))
        hold["meta"]["validator_rules_fired"] = rules_fired
        return False, errors, hold
    rules_fired.append("V1:PASS")

    # --- V2 ---
    plan_out, e2, r2 = v2_same_day(plan_out, context)
    errors.extend(e2)
    rules_fired.extend(r2)

    # --- V3 ---
    plan_out, e3, r3 = v3_window_shape(plan_out, context)
    errors.extend(e3)
    rules_fired.extend(r3)

    # --- V13 ---
    plan_out, e13, r13 = v13_single_window(plan_out, context)
    errors.extend(e13)
    rules_fired.extend(r13)

    # --- V14 ---
    plan_out, e14, r14 = v14_strip_export(plan_out, context)
    errors.extend(e14)
    rules_fired.extend(r14)

    # --- V14b ---
    plan_out, e14b, r14b = v14b_surplus_tranche(plan_out, context)
    errors.extend(e14b)
    rules_fired.extend(r14b)

    # --- V6 ---
    plan_out, e6, r6 = v6_no_export_on_free_import(plan_out, context)
    errors.extend(e6)
    rules_fired.extend(r6)

    # --- V7 / V7b ---
    plan_out, e7, r7 = v7_weather_spare(plan_out, context)
    errors.extend(e7)
    rules_fired.extend(r7)

    # --- V8 ---
    plan_out, e8, r8 = v8_conservative(plan_out, context)
    errors.extend(e8)
    rules_fired.extend(r8)

    # --- V5 ---
    plan_out, e5, r5 = v5_clamp_export_duration(plan_out, context)
    errors.extend(e5)
    rules_fired.extend(r5)

    # --- V4 ---
    plan_out, e4, r4 = v4_end_soc(plan_out, context)
    errors.extend(e4)
    rules_fired.extend(r4)

    # --- V10 ---
    plan_out, e10, r10 = v10_net_benefit(plan_out, context)
    errors.extend(e10)
    rules_fired.extend(r10)

    # --- V9 ---
    plan_out, e9, r9 = v9_confidence(plan_out, context)
    errors.extend(e9)
    rules_fired.extend(r9)

    # --- V15 ---
    plan_out, e15, r15 = v15_charge_eligibility(plan_out, context)
    errors.extend(e15)
    rules_fired.extend(r15)

    # --- V16 ---
    plan_out, e16, r16 = v16_charge_ceiling(plan_out, context)
    errors.extend(e16)
    rules_fired.extend(r16)

    # --- V11 / V12 ---
    plan_out, e1112, r1112 = v11_v12_control_gates(plan_out, context)
    errors.extend(e1112)
    rules_fired.extend(r1112)

    export_on = bool((plan_out.get("export") or {}).get("enabled"))
    # If V14 forced hold on export, still ok for publish
    ok = True
    if any(x.startswith("V1:REJECT") for x in rules_fired):
        ok = False
    if export_on is False and any("V14:no_" in e for e in e14):
        # Forced hold is a successful safe outcome
        ok = True

    meta = plan_out.get("meta") or {}
    meta["validator_rules_fired"] = rules_fired
    plan_out["meta"] = meta
    return ok, errors, plan_out
