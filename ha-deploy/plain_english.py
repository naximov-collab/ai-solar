"""Plain-English plan summaries for the Plan dashboard."""

from __future__ import annotations

from typing import Any


def plain_summary(plan: dict[str, Any], context: dict[str, Any]) -> str:
    """Build a lay-person explanation of the decision."""
    b = context.get("battery") or {}
    g = (context.get("derived") or {}).get("export_gate") or {}
    rates = context.get("rates") or {}
    stats = rates.get("export_stats_remaining") or {}
    tr = rates.get("tomorrow_refill") or {}

    mode = (plan.get("mode") or "hold").lower()
    soc = b.get("soc_pct")
    spare = b.get("spare_exportable_kwh")
    target = b.get("post_export_target_soc_pct")
    min_sell = g.get("min_export_rate_to_sell")
    export_max = stats.get("max")
    clears = g.get("any_remaining_slot_clears_gate")
    refill_h = tr.get("refill_hours") or 0
    refill_s = tr.get("refill_strength") or 0

    def pence(x: Any) -> str:
        try:
            return f"{float(x) * 100:.1f}p"
        except (TypeError, ValueError):
            return "n/a"

    def money(x: Any) -> str:
        try:
            return f"£{float(x):.2f}"
        except (TypeError, ValueError):
            return "n/a"

    parts: list[str] = []

    if mode in ("hold",) or not plan.get("export", {}).get("enabled"):
        parts.append(
            "Recommendation: keep the battery for the house (do not sell right now)."
        )
        if clears is False and export_max is not None and min_sell is not None:
            parts.append(
                f"Export prices left today only go up to about {pence(export_max)}/kWh, "
                f"but selling only makes sense above about {pence(min_sell)}/kWh "
                f"(value of saving that power for evening/overnight use at home)."
            )
        elif spare is not None and float(spare) <= 0:
            parts.append(
                "There is little or no spare energy above your reserve target, "
                "so there is nothing sensible to sell."
            )
        else:
            parts.append(
                "Keeping energy stored is expected to save more money than selling "
                "it at current rates."
            )
    else:
        exp = plan.get("export") or {}
        parts.append(
            "Recommendation: sell a limited amount of surplus to the grid."
        )
        if exp.get("start") and exp.get("end"):
            parts.append(
                f"Suggested sell window: {exp['start']}–{exp['end']} "
                f"(about {exp.get('kwh') or '?'} kWh if conditions hold)."
            )
        parts.append(
            "Phase 1 is advice only; the inverter is not changed unless you later "
            "enable Phase 2 with the kill switch ON."
        )

    if soc is not None and target is not None:
        parts.append(
            f"Battery is about {float(soc):.0f}% full; we aim to keep at least "
            f"{float(target):.0f}% after any sale (overnight use + safety buffer)."
        )
    if spare is not None:
        parts.append(f"Spare above that reserve: about {float(spare):.1f} kWh.")

    if refill_s and float(refill_s) >= 0.5:
        parts.append(
            f"Next calendar day: Octopus shows a strong cheap/negative import period "
            f"(about {float(refill_h):.1f} hours), so the battery could be refilled "
            f"from the grid tomorrow if needed. Export still must beat the price gate."
        )
    elif tr.get("rates_available"):
        parts.append(
            "Next calendar day: no large cheap grid refill window expected, "
            "so stored energy is treated carefully."
        )

    text = " ".join(parts)
    # Entity state ~255 chars; store longer text in attributes via caller if needed
    if len(text) > 255:
        text = text[:252] + "..."
    return text


def decision_label(mode: str) -> str:
    m = (mode or "hold").lower()
    return {
        "hold": "Keep for the house",
        "export": "Sell surplus to grid",
        "charge": "Charge from cheap grid",
        "export_and_charge": "Mixed sell + charge",
    }.get(m, m)
