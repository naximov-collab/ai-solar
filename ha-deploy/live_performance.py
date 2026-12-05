"""Historic plan performance review + ROI metrics + tips (Core Spec section 8).

Advisory only — never auto-applies settings.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

HIST_DIR = Path("/config/ai_solar/history")
REC_JSONL = HIST_DIR / "recommendations.jsonl"
TZ = ZoneInfo("Europe/London")


def _f(x: Any, default: float = 0.0) -> float:
    try:
        if x in (None, "", "unknown", "unavailable"):
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


def load_recent_plans(limit: int = 30) -> list[dict[str, Any]]:
    if not HIST_DIR.is_dir():
        return []
    files = sorted(HIST_DIR.glob("plan_*.json"))[-limit:]
    out = []
    for f in files:
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def append_recommendations_audit(review: dict[str, Any]) -> None:
    """Append each recommendation to history/recommendations.jsonl."""
    recs = review.get("recommendations") or []
    if not recs:
        return
    try:
        HIST_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    now = datetime.now(TZ).isoformat()
    try:
        with REC_JSONL.open("a", encoding="utf-8") as f:
            for r in recs:
                row = {
                    "saved_at": now,
                    "plans_sampled": review.get("plans_sampled"),
                    "counts": review.get("counts"),
                    "roi": review.get("roi"),
                    "recommendation": r,
                    "auto_apply_allowed": False,
                }
                f.write(json.dumps(row, default=str) + "\n")
    except OSError:
        return


def _plan_path(rec: dict[str, Any]) -> str:
    plan = rec.get("plan") or {}
    meta = plan.get("meta") or {}
    path = str(meta.get("path") or meta.get("source") or "unknown").lower()
    if path in ("grok",) or meta.get("source") == "grok":
        return "grok"
    if "pre_gate" in path or meta.get("source") == "pre_gate_hold":
        return "pre_gate"
    if path in ("fallback",) or "surplus" in path or "fallback" in str(meta.get("source", "")):
        return "fallback"
    src = str(meta.get("source") or "").lower()
    if "grok" in src:
        return "grok"
    if "pre_gate" in src:
        return "pre_gate"
    if "surplus" in src or "fallback" in src or "deterministic" in src:
        return "fallback"
    return "other"


def build_performance_review(plans: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    plans = plans if plans is not None else load_recent_plans()
    n = len(plans)
    if n == 0:
        return {
            "plans_sampled": 0,
            "counts": {},
            "roi": {},
            "tokens": {},
            "recommendations": [],
            "note": "No history yet - keep running daily plans.",
        }

    export_n = hold_n = charge_n = 0
    surplus_hints = 0
    held_while_surplus = 0
    path_grok = path_fallback = path_pre_gate = path_other = 0
    planned_export_gbp = 0.0
    planned_buy_gbp = 0.0
    export_kwh = 0.0
    charge_kwh = 0.0
    prompt_tok = 0
    completion_tok = 0
    grok_calls = 0
    selfuse_weights: list[float] = []
    peak_imports: list[float] = []

    for rec in plans:
        plan = rec.get("plan") or {}
        mode = (plan.get("mode") or "hold").lower()
        exp = plan.get("export") or {}
        chg = plan.get("charge") or {}
        export_on = mode in ("export", "export_and_charge") or bool(exp.get("enabled"))
        charge_on = mode in ("charge", "export_and_charge") or bool(chg.get("enabled"))

        if export_on:
            export_n += 1
            planned_export_gbp += _f(exp.get("revenue_gbp"), 0.0)
            export_kwh += _f(exp.get("kwh"), 0.0)
        if charge_on:
            charge_n += 1
            planned_buy_gbp += _f(chg.get("cost_gbp"), 0.0)
            charge_kwh += _f(chg.get("kwh"), 0.0)
        if not export_on and not charge_on:
            hold_n += 1

        p = _plan_path(rec)
        if p == "grok":
            path_grok += 1
        elif p == "pre_gate":
            path_pre_gate += 1
        elif p == "fallback":
            path_fallback += 1
        else:
            path_other += 1

        meta = plan.get("meta") or {}
        usage = meta.get("usage") or {}
        if usage or meta.get("source") == "grok" or p == "grok":
            pt = usage.get("prompt_tokens")
            ct = usage.get("completion_tokens")
            if pt is not None or ct is not None:
                grok_calls += 1
                prompt_tok += int(pt or 0)
                completion_tok += int(ct or 0)

        sur = rec.get("surplus") or {}
        if sur.get("recommended_mode_hint") == "export_surplus_today" or sur.get(
            "any_surplus_clears"
        ):
            surplus_hints += 1
            if not export_on:
                held_while_surplus += 1

        hs = rec.get("helpers_snapshot") or {}
        if hs.get("selfuse_weight") not in (None, "unknown"):
            selfuse_weights.append(_f(hs.get("selfuse_weight"), 0.85))
        if hs.get("peak_import") not in (None, "unknown"):
            peak_imports.append(_f(hs.get("peak_import"), 0.40))

    avg_w = sum(selfuse_weights) / len(selfuse_weights) if selfuse_weights else 0.85
    avg_peak = sum(peak_imports) / len(peak_imports) if peak_imports else 0.40
    fallback_rate = round((path_fallback + path_pre_gate) / n, 3) if n else 0.0
    grok_rate = round(path_grok / n, 3) if n else 0.0

    roi = {
        "planned_export_revenue_gbp": round(planned_export_gbp, 2),
        "planned_buy_cost_gbp": round(planned_buy_gbp, 2),
        "planned_export_kwh": round(export_kwh, 2),
        "planned_charge_kwh": round(charge_kwh, 2),
        "net_planned_cash_gbp": round(planned_export_gbp - planned_buy_gbp, 2),
        "note": "Planned figures from archived plans (G9 revenue when present). Not actual meter ROI yet.",
    }
    tokens = {
        "grok_calls_with_usage": grok_calls,
        "prompt_tokens_sum": prompt_tok,
        "completion_tokens_sum": completion_tok,
        "prompt_tokens_avg": round(prompt_tok / grok_calls, 1) if grok_calls else None,
        "completion_tokens_avg": (
            round(completion_tok / grok_calls, 1) if grok_calls else None
        ),
    }
    counts = {
        "export": export_n,
        "hold": hold_n,
        "charge": charge_n,
        "surplus_hints": surplus_hints,
        "held_while_surplus": held_while_surplus,
        "path_grok": path_grok,
        "path_fallback": path_fallback,
        "path_pre_gate": path_pre_gate,
        "path_other": path_other,
        "fallback_rate": fallback_rate,
        "grok_rate": grok_rate,
    }

    recommendations: list[dict[str, Any]] = []

    if held_while_surplus >= 2 and surplus_hints >= 2:
        suggested_w = max(0.55, round(avg_w - 0.05, 2))
        if suggested_w < avg_w - 0.001:
            recommendations.append(
                {
                    "id": "rec_selfuse_weight_ease",
                    "priority": "medium",
                    "helper_entity_id": "input_number.ai_solar_selfuse_weight",
                    "current_value": round(avg_w, 2),
                    "suggested_value": suggested_w,
                    "direction": "decrease",
                    "rationale_plain": (
                        f"In {held_while_surplus} of the last {n} plans, surplus-sell looked open "
                        f"but the final decision was hold. Consider lowering Self-use weight from "
                        f"{avg_w:.2f} toward {suggested_w:.2f} on Config (not auto-applied)."
                    ),
                    "evidence": {
                        "plans_sampled": n,
                        "held_while_surplus": held_while_surplus,
                        "surplus_hints": surplus_hints,
                    },
                    "safety_bounds": {"min": 0.55, "max": 0.95},
                    "auto_apply_allowed": False,
                }
            )

    if export_n == 0 and n >= 5 and surplus_hints == 0:
        recommendations.append(
            {
                "id": "rec_all_hold_check_rates",
                "priority": "low",
                "helper_entity_id": "input_number.ai_solar_assumed_peak_import",
                "current_value": round(avg_peak, 2),
                "suggested_value": None,
                "direction": "review",
                "rationale_plain": (
                    f"Last {n} plans had no export windows and little surplus-mode activity. "
                    "That may be correct if the battery is at reserve or export rates are weak. "
                    f"Optionally check Peak self-use value ({avg_peak:.2f}) vs real evening peaks."
                ),
                "evidence": {"plans_sampled": n, "export_plans": export_n},
                "auto_apply_allowed": False,
            }
        )

    # High pre-gate share is normal at night; only tip if no Grok ever and many plans
    if n >= 10 and path_grok == 0 and path_pre_gate >= 8:
        recommendations.append(
            {
                "id": "rec_grok_rarely_called",
                "priority": "low",
                "helper_entity_id": None,
                "current_value": None,
                "suggested_value": None,
                "direction": "info",
                "rationale_plain": (
                    f"Last {n} plans: Grok path 0, pre-gate {path_pre_gate}. "
                    "Pre-gate saves tokens when there is no spare/surplus. "
                    "Grok should appear on sunny high-SOC afternoons or with force smoke test. "
                    "No config change required if that matches your days."
                ),
                "evidence": {
                    "plans_sampled": n,
                    "path_grok": path_grok,
                    "path_pre_gate": path_pre_gate,
                },
                "auto_apply_allowed": False,
            }
        )

    if planned_export_gbp > 0 and export_n >= 1:
        # Positive reinforcement style tip - skip if too chatty; only if high hold rate after sells?
        pass

    recommendations = recommendations[:3]

    review = {
        "plans_sampled": n,
        "counts": counts,
        "roi": roi,
        "tokens": tokens,
        "averages": {
            "selfuse_weight": round(avg_w, 3),
            "peak_import": round(avg_peak, 3),
        },
        "recommendations": recommendations,
        "note": "Recommendations are advisory only - apply on Config yourself. ROI is planned, not actual meter settlement.",
        "brief": format_roi_brief(
            {
                "plans_sampled": n,
                "counts": counts,
                "roi": roi,
                "tokens": tokens,
            }
        ),
    }
    append_recommendations_audit(review)
    return review


def format_roi_brief(review: dict[str, Any]) -> str:
    """One short line for sensors / status."""
    n = review.get("plans_sampled") or 0
    if not n:
        return "No plan history yet"
    c = review.get("counts") or {}
    r = review.get("roi") or {}
    t = review.get("tokens") or {}
    parts = [
        f"{n} plans",
        f"export {c.get('export', 0)}",
        f"hold {c.get('hold', 0)}",
        f"grok {c.get('path_grok', 0)}",
        f"fallback {c.get('path_fallback', 0)}",
        f"pre-gate {c.get('path_pre_gate', 0)}",
    ]
    if r.get("planned_export_revenue_gbp"):
        parts.append(f"plan export ~GBP {r['planned_export_revenue_gbp']:.2f}")
    if r.get("planned_buy_cost_gbp"):
        parts.append(f"plan buy ~GBP {r['planned_buy_cost_gbp']:.2f}")
    if t.get("prompt_tokens_avg") is not None:
        parts.append(f"avg prompt tok {t['prompt_tokens_avg']}")
    return " | ".join(parts)


def format_recommendations_for_notify(review: dict[str, Any]) -> str:
    recs = review.get("recommendations") or []
    brief = review.get("brief") or format_roi_brief(review)
    lines = ["", f"How am I doing? {brief}"]
    if not recs:
        return "\n".join(lines)
    lines.append("Suggested setting updates (not applied automatically):")
    for r in recs[:3]:
        lines.append(f"- {r.get('rationale_plain')}")
    return "\n".join(lines)

