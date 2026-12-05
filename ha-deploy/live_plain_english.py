"""Plain-English plan summaries — Core Spec section 7 contract (code-built)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")

# Detect Grok free-text that claims an action different from structured mode
_RE_EXPORT_ACTION = re.compile(
    r"\b("
    r"export\s+\d|"
    r"sell(?:ing)?\s+\d|"
    r"sell(?:ing)?\s*~?\s*\d|"
    r"sell(?:ing)?\s+(?:true\s+)?surplus|"
    r"export\s+(?:window|kwh|kw)|"
    r"discharge|"
    r"sell\s+window|"
    r"\d+(?:\.\d+)?\s*kwh\s+in\s+(?:peak|export)|"
    r"export\s+\d+(?:\.\d+)?\s*kwh"
    r")\b",
    re.I,
)
_RE_CHARGE_ACTION = re.compile(
    r"\b("
    r"charge\s+\d|"
    r"grid\s+charge|"
    r"import\s+charge|"
    r"charge\s+window|"
    r"charge\s+from\s+(?:the\s+)?grid"
    r")\b",
    re.I,
)
_RE_HOLD_ACTION = re.compile(
    r"\b("
    r"hold(?:ing)?|"
    r"keep\s+(?:for\s+)?(?:the\s+)?house|"
    r"do\s+not\s+sell|"
    r"no\s+sell|"
    r"not\s+selling"
    r")\b",
    re.I,
)


def _append_accuracy_lines(lines: list[str], acc_line: str) -> None:
    """§7: one completed day per row (rev 39). Compact 'Accuracy: a · b' stays for logs."""
    text = str(acc_line or "").strip()
    if not text:
        return
    if "\n" in text:
        first, *rest = text.splitlines()
        lines.append(f"  {first.strip()}")
        for part in rest:
            part = part.strip()
            if part:
                lines.append(f"    {part}")
        return
    if " · " not in text:
        lines.append(f"  {text}")
        return
    prefix, _, rest = text.partition(":")
    head = prefix.strip() or "Accuracy"
    lines.append(f"  {head}:")
    for part in rest.split(" · "):
        part = part.strip()
        if part:
            lines.append(f"    {part}")


def _f(val: Any, default: float | None = None) -> float | None:
    try:
        if val in (None, "", "unknown", "unavailable"):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _money(gbp: Any) -> str:
    try:
        return f"GBP {float(gbp):.2f}"
    except (TypeError, ValueError):
        return "n/a"


def _kwh(x: Any, places: int = 1) -> str:
    try:
        return f"{float(x):.{places}f} kWh"
    except (TypeError, ValueError):
        return "n/a"


def _pct(x: Any) -> str:
    try:
        return f"{float(x):.0f}%"
    except (TypeError, ValueError):
        return "n/a"


def _kw(x: Any) -> str:
    try:
        return f"{float(x):.1f} kW"
    except (TypeError, ValueError):
        return "n/a"


def decision_label(mode: str) -> str:
    m = (mode or "hold").lower()
    return {
        "hold": "Keep for the house",
        "export": "Sell surplus to the grid",
        "charge": "Charge from cheap grid",
        "export_and_charge": "Sell now, recharge tomorrow",
    }.get(m, m)


def _structured_actions(plan: dict[str, Any]) -> tuple[str, bool, bool]:
    mode = (plan.get("mode") or "hold").lower()
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    export_on = bool(exp.get("enabled")) and mode in ("export", "export_and_charge")
    charge_on = bool(chg.get("enabled")) and mode in ("charge", "export_and_charge")
    return mode, export_on, charge_on


def _hold_reason_code(plan: dict[str, Any], context: dict[str, Any]) -> str:
    """Code-built hold rationale aligned with pack + house-ROI (P1).

    Prefer economic reasons (self-use vs export p) over 'missing window' language.
    """
    b = context.get("battery") or {}
    sur = context.get("surplus") or {}
    pb = sur.get("pv_balance") or {}
    g = (context.get("derived") or {}).get("export_gate") or {}
    rates = context.get("rates") or {}
    stats = rates.get("export_stats_remaining") or {}
    meta = plan.get("meta") or {}
    spare = _f(b.get("spare_exportable_kwh"), 0.0) or 0.0
    sellable = _f(pb.get("sellable_surplus_kwh"), 0.0) or 0.0
    export_max = stats.get("max")
    if export_max is None:
        export_max = sur.get("export_max_gbp")
    min_sell = g.get("min_export_rate_to_sell")
    # Opportunity / self-use reference (same idea as export gate)
    opp = g.get("opportunity_cost_per_kwh")
    if opp is None and min_sell is not None and g.get("min_export_spread_gbp") is not None:
        try:
            opp = float(min_sell) - float(g.get("min_export_spread_gbp") or 0)
        except (TypeError, ValueError):
            opp = None
    import_now = rates.get("import_now_gbp_per_kwh")
    export_now = rates.get("export_now_gbp_per_kwh")
    src = str(meta.get("source") or meta.get("path") or "")

    if "pre_gate" in src.lower():
        return (
            "Hold: no spare, no open surplus path, and no strong cheap refill "
            "- nothing useful to optimise right now."
        )
    if spare <= 0 and sellable <= 0:
        return (
            "Hold: little or no energy above your keep-at-least reserve, "
            "so selling is not useful."
        )

    # D26: hold-only when reserve ate the sellable remainder (< 0.5 kWh)
    horizon_ok = pb.get("horizon_ok")
    horizon_reason = str(pb.get("horizon_reason") or "")
    weak = pb.get("horizon_weak_days")
    deficit = _f(pb.get("horizon_deficit_kwh"), 0.0) or 0.0
    days_n = pb.get("horizon_days_available")
    reserve_d26 = bool(
        sur.get("horizon_reserve_active")
        or pb.get("horizon_reserve_active")
        or (sur.get("horizon_deficit_hold") or {}).get("horizon_reserve_active")
        or meta.get("horizon_reserve_d26")
    )
    weather_bridge = bool(
        sur.get("weather_bridge_active")
        or pb.get("weather_bridge_active")
        or (pb.get("weather_bridge") or {}).get("weather_bridge_active")
        or meta.get("weather_bridge_d28")
    )
    if weather_bridge and sellable + 1e-12 < 0.5:
        p10_def = _f(pb.get("p10_deficit_kwh"), deficit) or deficit
        days_s = (
            f"{int(days_n)} day(s)" if days_n is not None else "the forward horizon"
        )
        extra = ""
        if weak is not None:
            extra = f", {int(weak)} weak day" + ("" if int(weak) == 1 else "s")
        agile = sur.get("agile_buy") or {}
        if agile.get("reason") == "wait_planned_pv_covers" or (
            agile.get("cover_ok") and not agile.get("prefer_charge")
        ):
            return (
                "Hold: planned PV covers us until the next cheap slot — not buying now"
                f" (~{p10_def:.1f} kWh p10 hole over {days_s}{extra}). "
                "Only expected spill above a full pack would be sold."
            )
        return (
            "Hold: cloudy stretch at p10 — filling toward 100% for a weather bridge"
            f" (~{p10_def:.1f} kWh p10 hole over {days_s}{extra}); "
            "only expected spill above a full pack would be sold."
        )
    d26_hold_only = bool(
        (
            sur.get("prefer_hold_for_horizon_deficit")
            or meta.get("horizon_deficit_d26")
            or reserve_d26
        )
        and sellable + 1e-12 < 0.5
    )
    if d26_hold_only:
        if horizon_reason == "no_forward_days":
            return (
                "Hold: no reliable forward PV days in the pack, so true surplus cannot be "
                "confirmed — keep battery for the house."
            )
        if horizon_reason == "horizon_marginal":
            label = "horizon marginal"
        elif horizon_ok is False:
            label = "horizon not covering load"
        else:
            label = "forward weather hole"
        days_s = (
            f"{int(days_n)} day(s)" if days_n is not None else "the forward horizon"
        )
        extra = ""
        if weak is not None:
            extra = f", {int(weak)} weak day" + ("" if int(weak) == 1 else "s")
        return (
            f"Hold: after reserving ~{deficit:.1f} kWh for the forward weather hole "
            f"over {days_s}{extra} ({label}), nothing useful is left to sell."
        )

    # D19: hold when tomorrow 4–7pm expected £/kWh beats remaining tonight
    # D25 split uses export mode + its own why — do not treat it as hold-all
    if (
        not sur.get("prefer_split_sell")
        and not meta.get("split_sell_d25")
        and (
            sur.get("prefer_hold_for_better_export")
            or (meta.get("forward_export_d19") and sellable > 0.5)
        )
    ):
        fwd = sur.get("forward_export") or meta.get("forward_export") or {}
        tom_eff = _f(fwd.get("tomorrow_eff_gbp"))
        tonight_eff = _f(fwd.get("tonight_eff_gbp"))
        if tom_eff is not None and tonight_eff is not None:
            return (
                f"Hold to maximise tomorrow export: tomorrow 4–7pm expected about "
                f"{tom_eff*100:.1f}p/kWh beats remaining tonight "
                f"(~{tonight_eff*100:.1f}p/kWh) by at least 1.5p. Bank spare "
                f"for the better evening window rather than thin-selling today."
            )
        tom_p = _f(fwd.get("export_max_tomorrow_gbp") or sur.get("export_max_tomorrow_gbp"))
        past_p = _f(fwd.get("export_avg_past_gbp") or sur.get("export_avg_past_gbp"))
        if tom_p is not None and past_p is not None:
            return (
                f"Hold to maximise tomorrow export: tomorrow 4–7pm expected about "
                f"{tom_p*100:.1f}p/kWh beats remaining tonight "
                f"(~{past_p*100:.1f}p/kWh). Bank spare for the better evening "
                f"window rather than thin-selling today."
            )
        return (
            "Hold to maximise tomorrow export: tomorrow's 4–7pm expected export "
            "beats remaining tonight by at least 1.5p — keep energy for tomorrow evening."
        )

    # True surplus: do not frame hold as "export < self-use import" (D17 spill tranche).
    # If pack prefers export surplus but plan is hold, say rates/window issue — not house ROI.
    surplus_mode = bool(pb.get("surplus_mode"))
    prefer_export = bool(sur.get("prefer_export_surplus") or sur.get("any_surplus_clears"))
    spill_tom = _f(pb.get("spill_tomorrow_kwh"), 0.0) or 0.0
    min_b = None
    try:
        min_b = (sur.get("tranches") or {}).get("min_export_rate_surplus")
        if min_b is None:
            min_b = g.get("min_export_rate_surplus")
    except Exception:
        min_b = None

    # Core ROI for HOUSE-RESERVE energy only (not true surplus vs peak import)
    try:
        if sellable > 0.5 and export_max is not None and not (surplus_mode and prefer_export):
            em = float(export_max)
            # Compare to opportunity cost and/or live import
            house_ref = None
            if opp is not None:
                house_ref = float(opp)
            if min_sell is not None:
                # Use the stricter "worth selling" line if available
                house_ref = max(house_ref or 0.0, float(min_sell) * 0.95)
            if import_now is not None:
                # Peak/self-use often near current expensive import in evening
                house_ref = max(house_ref or 0.0, float(import_now) * 0.85)
            sunny_bit = ""
            if pb.get("sunny_tomorrow"):
                sunny_bit = "tomorrow looks sunny, but "
            if house_ref is not None and em + 1e-9 < house_ref:
                return (
                    f"Hold for house ROI: ~{_kwh(sellable)} could be sold, and {sunny_bit}"
                    f"best remaining export is about {em*100:.1f}p/kWh, which is "
                    f"below the value of keeping power for the house "
                    f"(about {house_ref*100:.1f}p/kWh self-use / gate). "
                    f"Prefer self-use over thin export."
                )
            if min_sell is not None and em < float(min_sell):
                return (
                    f"Hold: ~{_kwh(sellable)} spare on paper, but export up to "
                    f"{em*100:.1f}p does not clear the sell line "
                    f"({float(min_sell)*100:.1f}p)."
                )
        if surplus_mode and sellable > 0.5 and export_max is not None and min_b is not None:
            em = float(export_max)
            if em + 1e-9 < float(min_b):
                return (
                    f"Hold: true surplus ~{_kwh(sellable)} but best export "
                    f"{em*100:.1f}p is below the surplus/spill sell line "
                    f"({float(min_b)*100:.1f}p) — not worth dumping today."
                )
            if spill_tom >= 0.5:
                return (
                    f"Hold: ~{_kwh(sellable)} true surplus and ~{_kwh(spill_tom)} spill risk "
                    f"tomorrow, but no suitable sell window cleared the surplus gate on this run."
                )
    except (TypeError, ValueError):
        pass

    # Live import vs export only for house-reserve energy (not true surplus)
    if (
        import_now is not None
        and export_now is not None
        and not (surplus_mode and prefer_export)
    ):
        try:
            if float(export_now) + 0.05 < float(import_now) and sellable > 0.5:
                return (
                    f"Hold for house ROI: live export {float(export_now)*100:.1f}p is well "
                    f"below live import {float(import_now)*100:.1f}p, so keeping ~{_kwh(sellable)} "
                    f"for the house beats selling at a thin export rate."
                )
        except (TypeError, ValueError):
            pass

    if surplus_mode and prefer_export and sellable > 0.5:
        return (
            f"Hold: ~{_kwh(sellable)} true surplus is flagged, but no valid same-day "
            f"export window remained after rails (need future half-hours ending by 23:30 "
            f"that clear the surplus floor)."
        )

    if pb.get("sunny_tomorrow") and sellable > 0.5:
        hz_note = ""
        if days_n is not None and int(days_n) <= 1:
            hz_note = " (tomorrow-only Solcast; enable Day 3–7 for a longer guard)."
        return (
            f"Hold: ~{_kwh(sellable)} sellable surplus and sunny tomorrow are real, "
            f"but the final decision is keep for the house "
            f"(self-use / rates preferred over selling on this run).{hz_note}"
        )
    return "Hold: keep battery for the house on this run."


def _soften_export_claims(text: str) -> str:
    """Rewrite action-like export phrasing into conditional context for hold plans."""
    t = text
    t = re.sub(
        r"\bexport\s+(\d+(?:\.\d+)?)\s*kwh\b",
        r"about \1 kWh could be sold",
        t,
        flags=re.I,
    )
    t = re.sub(
        r"\bsell(?:ing)?\s+(\d+(?:\.\d+)?)\s*kwh\b",
        r"about \1 kWh of surplus is available",
        t,
        flags=re.I,
    )
    t = re.sub(
        r"\bexport\s+(\d+(?:\.\d+)?)\s*kw\b",
        r"at up to \1 kW",
        t,
        flags=re.I,
    )
    t = re.sub(
        r"\bfor\s+max\s+£\s*ROI\b",
        "if selling were chosen for export ROI",
        t,
        flags=re.I,
    )
    return t


def reconcile_why(plan: dict[str, Any], context: dict[str, Any]) -> str:
    """Align Grok free-text why with structured mode/windows.

    - If why matches the final action, keep Grok's wording (preferred).
    - If why claims export/charge but plan is hold (or the reverse), reframe so
      the decision is unambiguous while preserving Grok's economic note.
    Mutates plan['why'] and plan['summary'] to the reconciled string.
    """
    mode, export_on, charge_on = _structured_actions(plan)
    meta = plan.setdefault("meta", {})
    # Already reconciled this run (planner + plain_summary both call us)
    if meta.get("why_reconciled") and (plan.get("why") or "").strip():
        return str(plan.get("why") or "")

    raw = (plan.get("why") or plan.get("summary") or "").strip()
    # Drop legacy long summaries that start with "Recommendation:"
    if raw.lower().startswith("recommendation:"):
        raw = ""
    # Already in reconciled hold form
    if (
        "context only - not the final action" in raw.lower()
        or "background (not a sell instruction)" in raw.lower()
    ):
        meta["why_reconciled"] = "hold_vs_export_text"
        plan["why"] = raw
        plan["summary"] = raw
        return raw

    claims_export = bool(raw and _RE_EXPORT_ACTION.search(raw))
    claims_charge = bool(raw and _RE_CHARGE_ACTION.search(raw))
    claims_hold = bool(raw and _RE_HOLD_ACTION.search(raw))

    aligned = raw

    if export_on and not charge_on:
        # D25 wording says "sell … hold the rest" — that is an export decision
        if (
            (sur_ctx := (context.get("surplus") or {}))
            and (sur_ctx.get("prefer_split_sell") or meta.get("split_sell_d25"))
            and raw
            and ("hold the rest" in raw.lower() or claims_export)
        ):
            aligned = raw
        elif raw and claims_export and not (claims_hold and not claims_export):
            aligned = raw
        elif raw and claims_hold and not claims_export:
            exp = plan.get("export") or {}
            aligned = (
                f"Sell about {_kwh(exp.get('kwh'))} "
                f"{exp.get('start')}-{exp.get('end')}. "
                f"Grok note: {raw}"
            )
        elif raw:
            aligned = raw
        else:
            exp = plan.get("export") or {}
            aligned = (
                f"Sell about {_kwh(exp.get('kwh'))} "
                f"between {exp.get('start')} and {exp.get('end')} "
                f"while keeping reserve."
            )

    elif charge_on and not export_on:
        if raw and claims_charge:
            aligned = raw
        elif raw and claims_export and not claims_charge:
            chg = plan.get("charge") or {}
            aligned = (
                f"Charge about {_kwh(chg.get('kwh'))} "
                f"{chg.get('start')}-{chg.get('end')}. "
                f"Grok note: {raw}"
            )
        elif raw:
            aligned = raw
        else:
            chg = plan.get("charge") or {}
            aligned = (
                f"Charge about {_kwh(chg.get('kwh'))} "
                f"between {chg.get('start')} and {chg.get('end')}."
            )

    elif export_on and charge_on:
        if raw:
            aligned = raw
        else:
            aligned = "Mixed sell and charge windows as published above."

    else:
        # HOLD is final structured action
        hold_core = _hold_reason_code(plan, context)
        if not raw:
            aligned = hold_core
            meta["why_reconciled"] = "hold_code"
        elif claims_export or claims_charge:
            # Keep Grok economics, but strip action voice so it cannot read as the plan
            soft = _soften_export_claims(raw)
            aligned = (
                f"{hold_core} "
                f"Background (not a sell instruction): {soft}"
            )
            meta["why_reconciled"] = "hold_vs_export_text"
        elif claims_hold or not (claims_export or claims_charge):
            # Generic policy stub — prefer the £/kWh hold reason
            if raw.lower().startswith("policy hold"):
                aligned = hold_core
                meta["why_reconciled"] = "policy_stub"
            else:
                aligned = raw
                meta["why_reconciled"] = "matched"
        else:
            aligned = hold_core
            meta["why_reconciled"] = "hold_code"

    if not meta.get("why_reconciled"):
        meta["why_reconciled"] = "ok"
    plan["why"] = aligned
    plan["summary"] = aligned
    return aligned


def _charge_cost_gbp(chg: dict[str, Any]) -> float | None:
    """Buy cost in £. Negative when the grid pays to import."""
    cost = chg.get("cost_gbp")
    if cost is not None:
        try:
            return float(cost)
        except (TypeError, ValueError):
            return None
    rate = chg.get("avg_rate_gbp")
    if rate is None:
        rate = chg.get("avg_rate")
    kwh = chg.get("kwh")
    try:
        if rate is None or kwh is None:
            return None
        return float(kwh) * float(rate)
    except (TypeError, ValueError):
        return None


def _rate_pence(block: dict[str, Any]) -> str:
    rate = block.get("avg_rate_gbp")
    if rate is None:
        rate = block.get("avg_rate")
    if rate is None:
        rate = block.get("avg_import")
    if rate is None:
        try:
            kwh = float(block.get("kwh"))
            rev = block.get("revenue_gbp")
            if rev is None:
                rev = block.get("cost_gbp")
            if kwh:
                rate = float(rev) / kwh
        except (TypeError, ValueError):
            rate = None
    try:
        if rate is None:
            return ""
        return f"{float(rate) * 100:.1f}p"
    except (TypeError, ValueError):
        return ""


def _export_revenue_gbp(exp: dict[str, Any]) -> float | None:
    rev = exp.get("revenue_gbp")
    if rev is not None:
        try:
            return float(rev)
        except (TypeError, ValueError):
            return None
    rate = exp.get("avg_rate_gbp")
    if rate is None:
        rate = exp.get("avg_rate")
    kwh = exp.get("kwh")
    try:
        if rate is None or kwh is None:
            return None
        return float(kwh) * float(rate)
    except (TypeError, ValueError):
        return None


def _window_phrase(block: dict[str, Any], *, verb: str) -> str:
    """'Selling during 17:00–19:00 at 15.2p, about £0.61'."""
    if not (block.get("start") and block.get("end")):
        return ""
    day_s = " tomorrow" if block.get("day") == "tomorrow" else ""
    price = _rate_pence(block)
    price_s = f" at {price}" if price else ""
    if verb == "Selling":
        amount = _export_revenue_gbp(block)
        money = f", about {_money_short(amount)}" if amount is not None else ""
    else:
        amount = _charge_cost_gbp(block)
        if amount is not None and amount < 0:
            money = f", grid pays about {_money_short(abs(amount))}"
        elif amount is not None:
            money = f", about {_money_short(amount)}"
        else:
            money = ""
    return f"{verb} during{day_s} {block.get('start')}–{block.get('end')}{price_s}{money}."


def _money_short(gbp: Any) -> str:
    try:
        v = float(gbp)
        if abs(v) < 0.005:
            return "£0"
        return f"£{v:.2f}"
    except (TypeError, ValueError):
        return "n/a"


def _kwh_short(x: Any, places: int = 1) -> str:
    try:
        return f"{float(x):.{places}f}"
    except (TypeError, ValueError):
        return "n/a"


def _short_day_label(label: Any) -> str:
    """Sunday 30 Aug 2026 → Sun 30; keep short tokens as-is."""
    raw = str(label or "").strip()
    if not raw:
        return "next day"
    parts = raw.replace(",", " ").split()
    if len(parts) >= 2 and parts[1].isdigit():
        wd = parts[0][:3]
        return f"{wd} {parts[1]}"
    if len(raw) > 12:
        return raw[:12].rstrip()
    return raw


def _house_why_lines(plan: dict[str, Any], context: dict[str, Any]) -> list[str]:
    """1–2 short house-facing why lines (no p10 / dampen / engineer flags)."""
    mode, export_on, charge_on = _structured_actions(plan)
    sur = context.get("surplus") or {}
    pb = sur.get("pv_balance") or {}
    meta = plan.get("meta") or {}
    agile = sur.get("agile_buy") or meta.get("agile_buy") or {}
    weather_bridge = bool(
        sur.get("weather_bridge_active")
        or pb.get("weather_bridge_active")
        or (pb.get("weather_bridge") or {}).get("weather_bridge_active")
        or meta.get("weather_bridge_d28")
    )
    why = str(plan.get("why") or plan.get("summary") or "").strip()

    if meta.get("forecast_plunge_hold") and not charge_on:
        clock = meta.get("forecast_plunge_clock") or "the next day"
        return [
            f"Holding the paid buy. The forecast band is still at or below 0p from {clock}."
        ]
    if meta.get("forecast_dearer_fill") and charge_on:
        return [
            "Filling this window because the next few days are cloudy and nothing cheaper is ahead."
        ]
    rung = meta.get("price_ladder_pct")
    if charge_on and rung in (25, 30):
        # Keep this off the House/Sun lines. The explanation card matches
        # "holds nearer 25%" / "holds nearer 30%" and must not see
        # "left today" or "Tomorrow (" in this sentence.
        if int(rung) == 30:
            return [
                "Buying a little extra on today's cheap window so the battery holds nearer 30%. "
                "The next price is at least 3p dearer, and the days after that still look dearer, "
                "so this hedges a price that may keep rising. This is not a fill of the battery."
            ]
        return [
            "Buying a little extra on today's cheap window so the battery holds nearer 25%. "
            "The next price is at least 3p dearer than today's cheap window, "
            "so this hedges a price that may rise. This is not a fill of the battery."
        ]
    if charge_on and meta.get("opportunity_fill"):
        return [
            "Buying on today's cheap window so the battery reaches the next cheap slot above 20%. "
            "This uses the cheap opportunity we can already see. This is not a fill of the battery."
        ]

    # The small-buy line names the charge the writer will apply. Surplus
    # agile_buy.bms_emergency is not that charge: a hold was still described
    # as a buy (09:38). v1 stores the flag on the plan itself.
    chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    plan_agile = meta.get("agile_buy") if isinstance(meta.get("agile_buy"), dict) else {}
    kind = str(chg.get("kind") or "")
    # A later floor flag can sit on the plan while the live charge is still
    # a pack fill. Name the small buy only for the charge being applied.
    small_buy = bool(
        charge_on
        and chg.get("start")
        and chg.get("end")
        and kind not in ("fill_bridge", "d18_refill")
        and (
            kind == "bms_slice"
            or meta.get("bms_floor_d30")
            or plan_agile.get("bms_emergency")
        )
    )
    if small_buy:
        if not chg.get("day"):
            chg = dict(chg)
            chg["day"] = (meta.get("arbitrage_charge") or {}).get("day")
        day = "tomorrow " if chg.get("day") == "tomorrow" else ""
        when = f"The {day}{chg.get('start')}–{chg.get('end')} window is only a small buy"
        return [
            f"{when}, so the inverter does not start a charge at the price in force now."
        ]
    if not export_on and not charge_on and weather_bridge:
        if agile.get("reason") == "wait_planned_pv_covers" or (
            agile.get("cover_ok") and not agile.get("prefer_charge")
        ):
            return [
                "Planned sun covers us until the next cheap slot — not buying now.",
                "Only unexpected spill would be sold.",
            ]
        return [
            "Cloudy stretch ahead: hold and fill toward full.",
            "Only unexpected spill would be sold.",
        ]
    if (
        not export_on
        and not charge_on
        and (
            sur.get("prefer_hold_for_better_export")
            or meta.get("forward_export_d19")
        )
    ):
        return ["Holding for tomorrow's better evening export."]
    if export_on and (
        sur.get("prefer_split_sell") or meta.get("split_sell_d25")
    ):
        if why and "hold the rest" in why.lower():
            # Keep first sentence of D25 why if already house-friendly
            first = why.split(". ")[0].strip().rstrip(".") + "."
            if len(first) < 140:
                return [first]
        return ["Sell a slice tonight; hold the rest for tomorrow evening."]
    if weather_bridge and export_on:
        return ["Cloudy stretch — selling only expected spill; rest fills toward full."]
    if weather_bridge and charge_on:
        chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
        try:
            bought = float(chg.get("kwh") or 0.0)
        except (TypeError, ValueError):
            bought = 0.0
        rate = chg.get("avg_rate_gbp")
        if rate is None:
            rate = chg.get("avg_rate")
        try:
            rate_f = float(rate) if rate is not None else None
        except (TypeError, ValueError):
            rate_f = None
        try:
            target = float(chg.get("soc_end_pct"))
        except (TypeError, ValueError):
            target = None
        kind = str(chg.get("kind") or "")
        # A 0 kWh or 41% nudge is not a pack fill. The fill flag can still
        # be set for a later window that is not the charge printed above.
        fills_the_pack = (
            bought >= 0.5
            and target is not None
            and target >= 80.0
            and (
                kind in ("fill_bridge", "d18_refill")
                or (rate_f is not None and rate_f <= 0.0)
            )
        )
        if fills_the_pack:
            return ["Charging on cheap/negative import to fill toward full."]
        return ["Buying enough to cover until the next cheap slot."]

    if why and not why.lower().startswith("recommendation:"):
        # Soften engineer tokens; keep at most two short sentences
        soft = why
        soft = re.sub(r"\bp10[_\s-]*\w*\b", "", soft, flags=re.I)
        soft = re.sub(r"\s{2,}", " ", soft).strip()
        soft = soft.replace("Background (not a sell instruction):", "").strip()
        chunks = [c.strip() for c in re.split(r"(?<=[.!?])\s+", soft) if c.strip()]
        out: list[str] = []
        for c in chunks:
            if "context only" in c.lower():
                continue
            if len(c) > 160:
                c = c[:157].rstrip() + "…"
            out.append(c if c.endswith((".", "!", "?")) else c + ".")
            if len(out) >= 2:
                break
        if out:
            return out
    if mode == "hold":
        return ["Keep battery for the house on this run."]
    return []


def _with_sale_sentence(lines: list[str], plan: dict[str, Any]) -> list[str]:
    """Put the sell window, its price, and the estimated proceeds on the card."""
    mode, export_on, _charge_on = _structured_actions(plan)
    if not export_on:
        return lines
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    sentence = _window_phrase(exp, verb="Selling")
    if not sentence:
        return lines
    start = str(exp.get("start") or "")
    if any(start and start in line for line in lines):
        return lines
    return [sentence, *lines]


def plain_summary(plan: dict[str, Any], context: dict[str, Any]) -> str:
    """§7 Option B house card — slim decision + summarised House/Sun forecasts."""
    reconcile_why(plan, context)

    b = context.get("battery") or {}
    pv = context.get("pv") or {}
    sur = context.get("surplus") or {}
    pb = sur.get("pv_balance") or {}
    lf = sur.get("load_forecast") or {}
    cons = context.get("constraints") or {}
    meta = plan.get("meta") or {}

    mode = (plan.get("mode") or "hold").lower()
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    export_on = bool(exp.get("enabled")) and mode in ("export", "export_and_charge")
    charge_on = bool(chg.get("enabled")) and mode in ("charge", "export_and_charge")

    # --- Header: weekday date · time ---
    plan_date = plan.get("plan_date") or (context.get("meta") or {}).get("actuation_date")
    try:
        if plan_date:
            d = datetime.fromisoformat(str(plan_date)[:10]).date()
            date_part = d.strftime("%A %d %b")
        else:
            date_part = datetime.now(TZ).strftime("%A %d %b")
    except ValueError:
        date_part = str(plan_date or "today")[:16]

    gen_at = (context.get("meta") or {}).get("generated_at")
    try:
        if gen_at:
            gt = datetime.fromisoformat(str(gen_at).replace("Z", "+00:00"))
            if gt.tzinfo is None:
                gt = gt.replace(tzinfo=TZ)
            time_part = gt.astimezone(TZ).strftime("%H:%M")
        else:
            time_part = datetime.now(TZ).strftime("%H:%M")
    except ValueError:
        time_part = "now"

    lines: list[str] = [f"{date_part} · {time_part}", ""]

    ex = meta.get("explain") if isinstance(meta.get("explain"), dict) else None
    if ex and ex.get("strategy") == "flux":
        return _flux_plain_summary(lines, plan, context, ex)

    # Path only on unusual non-policy sources (omit routine "Path: Policy")
    path = str(meta.get("path") or meta.get("source") or "")
    path_l = path.lower()
    src_l = str(meta.get("source") or "").lower()
    if "fallback" in path_l or "fallback" in src_l or "error" in path_l:
        reason = meta.get("fallback_reason") or path or "fallback"
        lines.append(f"Note: planner fallback ({reason})")
        lines.append("")

    # The card heading is sensor.ai_solar_plan_mode, so the usual mode name
    # is not repeated here. The arbitrage title is not that heading.
    if (
        mode == "export_and_charge"
        and (
            sur.get("prefer_negative_arbitrage")
            or sur.get("arbitrage_mode")
            or meta.get("arbitrage_mode")
            or meta.get("tranche") == "arbitrage_D18"
        )
    ):
        lines.append("Sell deep + recharge on negative import")
    elif not export_on and not charge_on:
        lines.append("No sell or charge tonight")

    if export_on:
        day_note = exp.get("day")
        day_s = " tomorrow" if day_note == "tomorrow" else ""
        rev = _export_revenue_gbp(exp)
        pence = _rate_pence(exp)
        bits: list[str] = []
        if pence:
            bits.append(pence)
        if rev is not None:
            bits.append(f"about {_money_short(rev)}")
        money = (" · " + " · ".join(bits)) if bits else ""
        lines.append(
            f"Sell{day_s} {exp.get('start')}–{exp.get('end')} · "
            f"~{_kwh_short(exp.get('kwh'))} kWh{money}"
        )
    if charge_on:
        day_note = chg.get("day") or (meta.get("arbitrage_charge") or {}).get("day")
        day_s = " tomorrow" if day_note == "tomorrow" else ""
        cost = _charge_cost_gbp(chg)
        pence = _rate_pence(chg)
        bits: list[str] = []
        if pence:
            bits.append(pence)
        if cost is not None and cost < 0:
            bits.append(f"grid pays about {_money_short(abs(cost))}")
        elif cost is not None:
            bits.append(f"about {_money_short(cost)}")
        money = (" · " + " · ".join(bits)) if bits else ""
        lines.append(
            f"Charge{day_s} {chg.get('start')}–{chg.get('end')} · "
            f"~{_kwh_short(chg.get('kwh'))} kWh{money}"
        )
    if export_on and charge_on:
        rev = _export_revenue_gbp(exp) or 0.0
        cost = _charge_cost_gbp(chg) or 0.0
        lines.append(f"Net for these windows about {_money_short(rev - cost)}")

    soc = b.get("soc_pct")
    soc_waiting = (
        b.get("soc_deferred")
        or b.get("soc_valid") is False
        or soc is None
    )
    arb_mode = bool(
        b.get("arbitrage_mode")
        or sur.get("prefer_negative_arbitrage")
        or sur.get("arbitrage_mode")
        or meta.get("arbitrage_mode")
    )
    target = (
        b.get("arbitrage_keep_soc_pct")
        if arb_mode and b.get("arbitrage_keep_soc_pct") is not None
        else b.get("post_export_target_soc_pct")
    )

    if soc_waiting:
        lines.append("Battery — (waiting for inverter)")
    elif export_on and charge_on and exp.get("soc_end_pct") is not None:
        lines.append(
            f"Battery ~{_pct(soc)} → ~{_pct(exp.get('soc_end_pct'))} after sell; "
            f"~{_pct(chg.get('soc_end_pct'))} after charge"
        )
    elif export_on and exp.get("soc_end_pct") is not None:
        lines.append(f"Battery ~{_pct(soc)} → ~{_pct(exp.get('soc_end_pct'))}")
    elif charge_on and chg.get("soc_end_pct") is not None:
        lines.append(f"Battery ~{_pct(soc)} → ~{_pct(chg.get('soc_end_pct'))}")
    elif soc is not None:
        lines.append(f"Battery ~{_pct(soc)}")

    # Keep-floor only on sell days (confusing on hold)
    if export_on and target is not None:
        if arb_mode:
            lines.append(f"Keep at least {_pct(target)} after sell (arbitrage floor)")
        else:
            lines.append(f"Keep at least {_pct(target)} after sell")

    lines.append("")
    why_lines = _house_why_lines(plan, context)
    if charge_on and meta.get("live_load_ceiling"):
        extra = (
            "The house is using more than usual right now, "
            "so this charge is sized to keep the battery above 20%."
        )
        if extra not in why_lines:
            why_lines.append(extra)
    for why_line in why_lines:
        lines.append(why_line)
    lines.append("")

    # --- Summarised House / Sun (not engineer dump) ---
    tom_lab = _short_day_label(
        lf.get("tomorrow_label") or pv.get("tomorrow_label") or "next day"
    )
    rem_load = lf.get("remaining_today_kwh")
    used = lf.get("today_used_kwh")
    full_day = lf.get("full_day_today_kwh") or lf.get("assumed_daily_load_kwh")
    tom_load = lf.get("tomorrow_kwh")
    overnight = lf.get("overnight_kwh_est")
    rem_pv = (
        pv.get("solcast_remaining_today_kwh_dampened")
        if pv.get("solcast_remaining_today_kwh_dampened") is not None
        else pv.get("solcast_remaining_today_kwh")
    )
    tom_pv = (
        pv.get("solcast_tomorrow_kwh_dampened")
        if pv.get("solcast_tomorrow_kwh_dampened") is not None
        else pv.get("solcast_tomorrow_kwh")
    )
    so_far_pv = pv.get("pv_etoday_kwh")

    lines.append("House")
    house_bits: list[str] = []
    if used is not None:
        house_bits.append(f"used ~{_kwh_short(used)} kWh")
    if rem_load is not None:
        house_bits.append(f"left today ~{_kwh_short(rem_load)} kWh")
    if full_day is not None and used is not None:
        house_bits.append(f"full day ~{_kwh_short(full_day)} kWh")
    if house_bits:
        lines.append(f"  {' · '.join(house_bits[:3])}")
    tom_bits: list[str] = []
    if tom_load is not None:
        tom_bits.append(f"Tomorrow ({tom_lab}) ~{_kwh_short(tom_load)} kWh")
    if overnight is not None:
        tom_bits.append(f"overnight ~{_kwh_short(overnight)} kWh")
    if tom_bits:
        lines.append(f"  {' · '.join(tom_bits)}")
    if lf.get("holiday_applied"):
        h_kwh = lf.get("holiday_daily_kwh")
        lines.append(
            f"  Holiday / away: empty-house load ~{_kwh_short(h_kwh)} kWh/day"
        )

    lines.append("Sun")
    sun_bits: list[str] = []
    if so_far_pv is not None:
        sun_bits.append(f"so far ~{_kwh_short(so_far_pv)} kWh")
    if rem_pv is not None:
        sun_bits.append(f"left today ~{_kwh_short(rem_pv)} kWh")
    if sun_bits:
        lines.append(f"  {' · '.join(sun_bits)}")
    if tom_pv is not None:
        lines.append(f"  Tomorrow ({tom_lab}) ~{_kwh_short(tom_pv)} kWh")
    elif not sun_bits:
        lines.append("  Forecast not available")

    # Rev 76: walk usage, after both "left today" lines so the explanation
    # card's first match stays the House total and the second stays the Sun.
    walk = meta.get("walk_load") if isinstance(meta, dict) else None
    if isinstance(walk, dict):
        expect: list[str] = []
        if walk.get("left_today_kwh") is not None:
            expect.append(f"~{_kwh_short(walk.get('left_today_kwh'))} kWh still today")
        if walk.get("tomorrow_kwh") is not None:
            expect.append(f"~{_kwh_short(walk.get('tomorrow_kwh'))} kWh tomorrow")
        if expect:
            lines.append(f"  Decision expects {' · '.join(expect)}")

    # Safety alert only when unusual (kill OFF / advice-only)
    phase = cons.get("control_phase") or "plan_only"
    kill = cons.get("inverter_control_enabled")
    if not kill or str(phase) != "inverter_live":
        lines.append("")
        if not kill:
            lines.append("Alert: kill switch OFF — AI Solar will not change the inverter.")
        else:
            lines.append("Alert: advice-only phase — inverter overlay not armed.")

    tips = plan.get("tips") or []
    if isinstance(tips, list) and tips:
        lines.append("")
        lines.append("Tip (optional)")
        for t in tips[:3]:
            lines.append(f"  - {t}")

    return "\n".join(lines)


def _sun_lines(context: dict[str, Any]) -> list[str]:
    """Sun block, same sources and wording as the Agile card."""
    pv = context.get("pv") or {}
    lf = (context.get("surplus") or {}).get("load_forecast") or {}
    tom_lab = _short_day_label(lf.get("tomorrow_label") or pv.get("tomorrow_label") or "next day")
    rem_pv = (
        pv.get("solcast_remaining_today_kwh_dampened")
        if pv.get("solcast_remaining_today_kwh_dampened") is not None
        else pv.get("solcast_remaining_today_kwh")
    )
    tom_pv = (
        pv.get("solcast_tomorrow_kwh_dampened")
        if pv.get("solcast_tomorrow_kwh_dampened") is not None
        else pv.get("solcast_tomorrow_kwh")
    )
    so_far_pv = pv.get("pv_etoday_kwh")
    out = ["Sun"]
    bits: list[str] = []
    if so_far_pv is not None:
        bits.append(f"so far ~{_kwh_short(so_far_pv)} kWh")
    if rem_pv is not None:
        bits.append(f"left today ~{_kwh_short(rem_pv)} kWh")
    if bits:
        out.append(f"  {' · '.join(bits)}")
    if tom_pv is not None:
        out.append(f"  Tomorrow ({tom_lab}) ~{_kwh_short(tom_pv)} kWh")
    elif not bits:
        out.append("  Forecast not available")
    return out


def _flux_plain_summary(
    lines: list[str], plan: dict[str, Any], context: dict[str, Any], ex: dict[str, Any]
) -> str:
    """Flux card 2: every window of the decision, band prices, one load figure set.

    Built from plan.meta.explain (explain.py), the same block card_feed shows.
    """
    try:
        exm = __import__("ai_solar.explain", fromlist=["*"])
    except ImportError:
        try:
            exm = __import__("explain")
        except ImportError:
            exm = __import__("live_explain")
    gen_at = (context.get("meta") or {}).get("generated_at")
    try:
        now = datetime.fromisoformat(str(gen_at).replace("Z", "+00:00")) if gen_at else datetime.now(TZ)
        if now.tzinfo is None:
            now = now.replace(tzinfo=TZ)
    except ValueError:
        now = datetime.now(TZ)
    meta = plan.get("meta") or {}
    path = str(meta.get("path") or meta.get("source") or "").lower()
    if "fallback" in path or "error" in path:
        lines.append(f"Note: planner fallback ({meta.get('fallback_reason') or path})")
        lines.append("")
    b = context.get("battery") or {}
    if b.get("soc_deferred") or b.get("soc_valid") is False or b.get("soc_pct") is None:
        lines.append("Battery — (waiting for inverter)")
    lines.extend(exm.summary_lines(ex, plan, now))
    lines.append("")
    lines.extend(exm.house_lines(ex, _kwh_short))
    lines.extend(_sun_lines(context))
    cons = context.get("constraints") or {}
    phase = cons.get("control_phase") or "plan_only"
    kill = cons.get("inverter_control_enabled")
    if not kill or str(phase) != "inverter_live":
        lines.append("")
        if not kill:
            lines.append("Alert: kill switch OFF — AI Solar will not change the inverter.")
        else:
            lines.append("Alert: advice-only phase — inverter overlay not armed.")
    return "\n".join(lines)


def _brief_n(v: Any) -> str:
    f = _f(v)
    return "—" if f is None else f"{f:.0f}"


def brief(plan: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Card 2 (22 Oct): the one decision and why, as a short title and 2-3 lines.

    Flux takes the brief from plan.meta.explain. Agile builds it here from the
    same plan figures plain_summary uses; the Agile decision is not changed.
    The long plain_summary text stays in the sensor attributes for debugging.
    """
    meta = plan.get("meta") or {}
    ex = meta.get("explain") if isinstance(meta.get("explain"), dict) else None
    if ex and ex.get("strategy") == "flux" and isinstance(ex.get("brief"), dict):
        return dict(ex["brief"])
    mode, export_on, charge_on = _structured_actions(plan)
    exp = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    chg = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    pv = context.get("pv") or {}
    lf = (context.get("surplus") or {}).get("load_forecast") or {}
    walk = meta.get("walk_load") if isinstance(meta.get("walk_load"), dict) else {}
    sun_today = pv.get("solcast_remaining_today_kwh_dampened")
    if sun_today is None:
        sun_today = pv.get("solcast_remaining_today_kwh")
    sun_tom = pv.get("solcast_tomorrow_kwh_dampened")
    if sun_tom is None:
        sun_tom = pv.get("solcast_tomorrow_kwh")
    house_today = walk.get("left_today_kwh") if walk.get("left_today_kwh") is not None else lf.get("remaining_today_kwh")
    house_tom = walk.get("tomorrow_kwh") if walk.get("tomorrow_kwh") is not None else lf.get("tomorrow_kwh")
    use = (f"Rest of today: house {_brief_n(house_today)} kWh, sun {_brief_n(sun_today)} kWh · "
           f"Tomorrow: house {_brief_n(house_tom)} kWh, sun {_brief_n(sun_tom)} kWh")
    lines: list[str] = []
    if export_on:
        rev = _export_revenue_gbp(exp)
        day_s = "Tomorrow " if exp.get("day") == "tomorrow" else ""
        bits = [f"{day_s}{exp.get('start')}–{exp.get('end')}", f"sell {_kwh_short(exp.get('kwh'))} kWh"]
        if _rate_pence(exp):
            bits[-1] += f" at {_rate_pence(exp)}"
        if rev is not None:
            bits.append(_money_short(rev))
        lines.append(" · ".join(bits))
    if charge_on:
        cost = _charge_cost_gbp(chg)
        day_s = "Tomorrow " if chg.get("day") == "tomorrow" else ""
        bits = [f"{day_s}{chg.get('start')}–{chg.get('end')}", f"buy {_kwh_short(chg.get('kwh'))} kWh"]
        if _rate_pence(chg):
            bits[-1] += f" at {_rate_pence(chg)}"
        if cost is not None:
            bits.append(f"grid pays {_money_short(abs(cost))}" if cost < 0 else _money_short(cost))
        if chg.get("soc_end_pct") is not None:
            bits[-1] += f" → {_pct(chg.get('soc_end_pct'))}"
        lines.append(" · ".join(bits))
    if not lines:
        lines.append("No sell or charge planned: the battery runs the house.")
    why = next((w for w in _house_why_lines(plan, context) if str(w).strip()), "")
    why = str(why or "").strip().split(". ")[0].rstrip(".")
    jargon = re.search(r"\b[DPI]\d+\b|\bpath\b|tranche|bridge|—|\bfp\b|\bHH\b", why)
    if not why or jargon:
        cost = _charge_cost_gbp(chg) if charge_on else None
        if charge_on and cost is not None and cost < 0:
            why = "The import price is below zero here, so the grid pays to fill the battery"
        elif charge_on:
            why = "Buys at a cheap price so the battery covers the house until the next cheap slot"
        elif export_on:
            why = "Sells what the house will not need before the next cheap slot"
        else:
            why = "The battery has enough for the house until the next cheap slot"
    lines.append(why + ".")
    lines.append(use)
    return {"title": decision_label(mode), "lines": lines[:4]}
