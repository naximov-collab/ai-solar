"""xAI Grok client — lean wire format (Core Spec T1–T6).

Sends build_grok_view only (not full HA context). Structured JSON out; no essay.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

API_URL = "https://api.x.ai/v1/chat/completions"

# T6: short fixed system prompt (stable for caching). Rev 44: tips only.
SYSTEM_PROMPT = """You add optional short tips to an already-decided UK home battery plan (Surrey).
Policy (code) already chose mode, export window, charge window, and kWh. Those are ground truth.
Do NOT choose or change mode, export, charge, SOC targets, or inverter settings.
Do NOT return phase2_settings_proposal or any SolarSynk keys.
Facts in the user JSON are ground truth — do not invent power kW, rates, or SOC.
Phase 1: advice only. Tips are optional notes for the human (max 3 short strings).
Useful tip topics: weather peri-bridge (fill toward 100% on a p10 cloudy stretch), agile buy (cover until next cheap slot using planned PV; fill 100% only at import ≤0; 15p-vs-peak is cover-slice only), clip-only spill sell, why a slice sold tonight, tomorrow 4-7pm bank, negative-import refill, or "nothing to add".
Return ONLY compact JSON (no markdown):
{"tips":[]}
tips max 3 strings, each <= 200 chars, or []."""


def _minify(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True, default=str)


def _extract_json(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise ValueError("empty Grok content")
    # Strip markdown fences if present
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise
        return json.loads(m.group(0))


def call_grok_tips(
    *,
    api_key: str,
    grok_view: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    model: str = "grok-4.5-latest",
    timeout_s: float = 600,
    reasoning_effort: str = "high",
) -> dict[str, Any]:
    """Call xAI for optional tips only. Never treat the reply as the plan."""
    result = call_grok_plan(
        api_key=api_key,
        grok_view=grok_view,
        context=context,
        model=model,
        timeout_s=timeout_s,
        reasoning_effort=reasoning_effort,
    )
    plan = result.get("plan") or {}
    tips = plan.get("tips") or []
    if not isinstance(tips, list):
        tips = []
    clean = [str(t)[:200] for t in tips[:3] if str(t).strip()]
    result["tips"] = clean
    result["plan"] = {"tips": clean}
    meta = result.setdefault("meta", {})
    meta["source"] = "grok_tips"
    meta["path"] = "policy"
    return result


def call_grok_plan(
    *,
    api_key: str,
    grok_view: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    model: str = "grok-4.5-latest",
    timeout_s: float = 600,
    reasoning_effort: str = "high",
) -> dict[str, Any]:
    """Call xAI chat completions with slim grok_view.

    Prefer grok_view=. If only context= is passed (legacy), caller should have
    already slimmed; we still minify whatever object is provided as user payload.
    Rev 44: reply is tips-only; planner ignores mode/export/charge if present.
    """
    if not api_key:
        raise ValueError("xai_api_key missing")
    payload_obj = grok_view if grok_view is not None else context
    if payload_obj is None:
        raise ValueError("grok_view required")

    user_content = _minify(payload_obj)
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.2,
    }
    # Optional reasoning — ignore if API rejects (handled by caller retries not needed)
    if reasoning_effort:
        body["reasoning"] = {"effort": reasoning_effort}

    data = _minify(body).encode("utf-8")
    req = urllib.request.Request(
        API_URL,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:800]
        # Retry once without reasoning if unsupported
        if e.code in (400, 422) and "reasoning" in body:
            body.pop("reasoning", None)
            data = _minify(body).encode("utf-8")
            req = urllib.request.Request(
                API_URL,
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8")
        else:
            raise RuntimeError(f"Grok HTTP {e.code}: {err_body}") from e

    parsed = json.loads(raw)
    choices = parsed.get("choices") or []
    if not choices:
        raise RuntimeError("Grok returned no choices")
    content = (choices[0].get("message") or {}).get("content") or ""
    plan = _extract_json(content)
    usage = parsed.get("usage") or {}
    meta = {
        "source": "grok",
        "model": parsed.get("model") or model,
        "usage": usage,
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "path": "grok",
    }
    # Rev 44: Grok is tips-only. Ignore inverter / mode keys if the model adds them.
    plan.pop("phase2_settings_proposal", None)
    plan.pop("settings", None)
    if "confidence" not in plan:
        plan["confidence"] = 0.6
    return {"plan": plan, "meta": meta, "raw_content": content}


def grok_plan_to_internal(plan: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Map lean Grok JSON to internal plan shape used by validator / publisher."""
    mode = (plan.get("mode") or "hold").lower().strip()
    if mode not in ("hold", "export", "charge", "export_and_charge"):
        mode = "hold"

    exp_in = plan.get("export") if isinstance(plan.get("export"), dict) else {}
    chg_in = plan.get("charge") if isinstance(plan.get("charge"), dict) else {}
    pwr = (ctx.get("power") or {})
    cons = (ctx.get("constraints") or {})
    p_exp = pwr.get("p_export_kw") or cons.get("max_export_power_kw")
    p_chg = pwr.get("p_charge_kw") or cons.get("max_charge_power_kw")
    batt = ctx.get("battery") or {}

    def _fnum(v, default=None):
        try:
            if v is None or v == "":
                return default
            return float(v)
        except (TypeError, ValueError):
            return default

    export_enabled = bool(exp_in.get("enabled")) and mode in (
        "export",
        "export_and_charge",
    )
    charge_enabled = bool(chg_in.get("enabled")) and mode in (
        "charge",
        "export_and_charge",
    )

    export = {
        "enabled": export_enabled,
        "start": exp_in.get("start") if export_enabled else None,
        "end": exp_in.get("end") if export_enabled else None,
        "kwh": _fnum(exp_in.get("kwh"), 0.0) if export_enabled else 0.0,
        "power_kw": _fnum(exp_in.get("power_kw"), p_exp),
        "soc_start_pct": _fnum(exp_in.get("soc_start_pct"), batt.get("soc_pct")),
        "soc_end_pct": _fnum(exp_in.get("soc_end_pct")),
        "revenue_gbp": _fnum(exp_in.get("revenue_gbp")),  # rails may overwrite
    }
    charge = {
        "enabled": charge_enabled,
        "start": chg_in.get("start") if charge_enabled else None,
        "end": chg_in.get("end") if charge_enabled else None,
        "kwh": _fnum(chg_in.get("kwh"), 0.0) if charge_enabled else 0.0,
        "power_kw": _fnum(chg_in.get("power_kw"), p_chg),
        "soc_start_pct": _fnum(chg_in.get("soc_start_pct")),
        "soc_end_pct": _fnum(chg_in.get("soc_end_pct")),
        "cost_gbp": _fnum(chg_in.get("cost_gbp")),
    }

    actions: list[dict[str, Any]] = []
    if export_enabled and export.get("start") and export.get("end"):
        actions.append(
            {
                "type": "discharge",
                "start": export["start"],
                "end": export["end"],
                "kwh": export["kwh"],
                "reason": "grok_export",
            }
        )
    if charge_enabled and charge.get("start") and charge.get("end"):
        actions.append(
            {
                "type": "charge",
                "start": charge["start"],
                "end": charge["end"],
                "kwh": charge["kwh"],
                "reason": "grok_charge",
            }
        )

    why = plan.get("why") or plan.get("summary") or ""
    if isinstance(why, list):
        why = " ".join(str(x) for x in why)
    tips = plan.get("tips") or []
    if not isinstance(tips, list):
        tips = []

    conf = _fnum(plan.get("confidence"), 0.6) or 0.6

    out = {
        "mode": mode,
        "summary": str(why)[:500],
        "why": str(why)[:500],
        "confidence": conf,
        "benefit_lb_gbp": _fnum(plan.get("benefit_lb_gbp"), 0.0) or 0.0,
        "actions": actions,
        "export": export,
        "charge": charge,
        "tips": [str(t)[:200] for t in tips[:3]],
        "plan_date": plan.get("plan_date"),
        "meta": {
            "source": "grok_tips",
            "path": "policy",
        },
    }
    return out


def recompute_export_revenue_gbp(
    plan: dict[str, Any],
    ctx: dict[str, Any],
) -> float | None:
    """G9-lite: average remaining export rate × kWh when selling (approx)."""
    exp = plan.get("export") or {}
    if not exp.get("enabled"):
        return 0.0
    kwh = exp.get("kwh")
    try:
        kwh_f = float(kwh or 0)
    except (TypeError, ValueError):
        return None
    if kwh_f <= 0:
        return 0.0
    stats = (ctx.get("rates") or {}).get("export_stats_remaining") or {}
    # Prefer max of window if we only have stats — better: mean of remaining
    avg = stats.get("avg")
    mx = stats.get("max")
    rate = avg if avg is not None else mx
    if rate is None:
        return None
    try:
        return round(float(rate) * kwh_f, 2)
    except (TypeError, ValueError):
        return None
