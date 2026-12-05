"""v2 Present — card, sensors, JSONL history. No Grok API.

ROI review only on primary_daily / midnight_arm (F-07).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
HISTORY_JSONL = "/config/ai_solar/decision_history.jsonl"
HOURLY_RESET_ISO = "2026-09-10T21:40:00+01:00"
INTENT_SENSOR = "sensor.ai_solar_intent"
_FILL_100_KINDS = frozenset({"fill_bridge", "d18_refill"})
ROI_TRIGGERS = frozenset({"primary_daily", "midnight_arm"})
INTENT_ATTRS = ("sell_state", "charge_state", "intent", "timers", "expected_payload")


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


def should_run_performance(trigger: str) -> bool:
    return str(trigger) in ROI_TRIGGERS


def clip_alert_needed(horizon: dict[str, Any] | None) -> bool:
    if not isinstance(horizon, dict):
        return False
    return int(horizon.get("clip_streak_days") or 0) >= 3


def maybe_clip_notification(hass: Any, facts: Any) -> bool:
    """T-P2-04: persistent notice when pv_scale sits on a clip bound ≥3 days."""
    extras = getattr(facts, "extras", None) or {}
    hz = extras.get("horizon") or (getattr(facts, "data_quality", None) or {}).get("horizon")
    if not clip_alert_needed(hz if isinstance(hz, dict) else None):
        return False
    if hass is None:
        return True
    try:
        hass.call_service(
            "persistent_notification/create",
            title="AI Solar — PV scale clipped",
            message=(
                f"pv_scale={hz.get('pv_scale')} has sat on a 0.50/1.10 clip "
                f"for {hz.get('clip_streak_days')} completed days. "
                "Check the Solcast site capacity (operational homework)."
            ),
            notification_id="ai_solar_pv_scale_clip",
        )
    except Exception:
        pass
    return True


def plan_from_intent(intent, facts) -> dict[str, Any]:
    plan = dict(getattr(intent, "plan", None) or {})
    plan.setdefault("mode", intent.mode)
    plan.setdefault("meta", {})
    plan["meta"]["architecture"] = "v2"
    plan["meta"]["path"] = "policy"
    plan["meta"]["intent_fingerprint"] = getattr(intent, "fingerprint", "")
    plan["meta"]["ok"] = bool(getattr(intent, "ok", True))
    intent_meta = getattr(intent, "meta", None) or {}
    for key in (
        "forecast_plunge_hold",
        "forecast_plunge_floor",
        "forecast_plunge_clock",
        "forecast_dearer_fill",
    ):
        if intent_meta.get(key):
            plan["meta"][key] = intent_meta[key]
    if intent.sell:
        sell_avg = intent.sell.avg_import
        sell_rev = None
        if intent.sell.kwh is not None and sell_avg is not None:
            try:
                sell_rev = round(float(intent.sell.kwh) * float(sell_avg), 3)
            except (TypeError, ValueError):
                sell_rev = None
        plan["export"] = {
            "enabled": True,
            "start": intent.sell.start,
            "end": intent.sell.end,
            "date": intent.sell.date,
            "day": intent.sell.day,
            "kwh": intent.sell.kwh,
            "soc_end_pct": intent.sell.soc_end,
            "keep_soc_pct": intent.keep_soc,
            "avg_rate_gbp": sell_avg,
            "revenue_gbp": sell_rev,
        }
    else:
        plan.setdefault("export", {"enabled": False, "start": None, "end": None, "kwh": 0.0})
    if intent.charge:
        plan["charge"] = {
            "enabled": True,
            "start": intent.charge.start,
            "end": intent.charge.end,
            "date": intent.charge.date,
            "day": intent.charge.day,
            "kwh": intent.charge.kwh,
            "soc_end_pct": intent.charge.soc_end,
            "kind": intent.charge.kind,
            "avg_rate_gbp": intent.charge.avg_import,
            "cost_gbp": (
                round(float(intent.charge.kwh) * float(intent.charge.avg_import), 3)
                if intent.charge.kwh is not None and intent.charge.avg_import is not None
                else None
            ),
        }
    else:
        plan.setdefault("charge", {"enabled": False, "start": None, "end": None, "kwh": 0.0})
    today = str(getattr(facts, "today", "") or "")[:10]
    for pend in (
        getattr(intent, "pending_charge", None),
        getattr(intent, "pending_later", None),
    ):
        if not (pend and getattr(pend, "start", None)):
            continue
        on = str(getattr(pend, "date", None) or today)[:10]
        key = "pending_tomorrow_fill" if today and on > today else "pending_today_fill"
        if (plan.get("meta") or {}).get(key):
            continue
        plan.setdefault("meta", {})[key] = {
            "start": pend.start,
            "end": pend.end,
            "date": pend.date,
            "kwh": pend.kwh,
            "target": pend.soc_end,
            "avg_rate": pend.avg_import,
        }
    if not plan.get("why"):
        plan["why"] = "; ".join(intent.reasons) or intent.mode
    if not plan.get("summary"):
        plan["summary"] = plan["why"]
    return plan


def _slot_load_bits(slot: Any) -> tuple[float, str, float]:
    if isinstance(slot, dict):
        st = float(slot.get("start_utc") or 0.0)
        day = str(slot.get("day") or "")
        load = float(slot.get("load_kwh") or 0.0)
        return st, day, load
    return (
        float(getattr(slot, "start_utc", 0.0) or 0.0),
        str(getattr(slot, "day", "") or ""),
        float(getattr(slot, "load_kwh", 0.0) or 0.0),
    )


def stamp_walk_load(plan: dict[str, Any], facts: Any, now: datetime | None = None) -> None:
    """Usage the walk subtracts. Finished half-hours are skipped; the current one counts whole."""
    slots = list(getattr(facts, "slots", None) or [])
    if not slots:
        return
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    else:
        now = now.astimezone(TZ)
    now_utc = now.timestamp()
    left = 0.0
    tomorrow = 0.0
    for slot in slots:
        st, day, load = _slot_load_bits(slot)
        load = max(0.0, load)
        if day == "tomorrow":
            tomorrow += load
        elif day == "today" and st + 1.0 >= now_utc:
            left += load
    meta = plan.setdefault("meta", {})
    if not isinstance(meta, dict):
        return
    meta["walk_load"] = {
        "left_today_kwh": round(left, 2),
        "tomorrow_kwh": round(tomorrow, 2),
    }


def stamp_explain(plan: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Strategy-aware card explanation (Flux only; Agile keeps its own wording).

    Stamped on plan["meta"]["explain"] so the archive carries it to card_feed.
    Display only: never read by a decision, the rails or the writer.
    """
    meta = plan.setdefault("meta", {})
    if not isinstance(meta, dict):
        return None
    meta.pop("explain", None)
    try:
        ex = _imp("explain").build(plan, ctx)
    except Exception as e:  # a card must never break a plan
        meta["explain_error"] = str(e)[:200]
        return None
    if ex:
        meta["explain"] = ex
    return ex


def decorate_plain(plan: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    try:
        pe = _imp("plain_english")
        reconcile = getattr(pe, "reconcile_why", None)
        if reconcile:
            reconcile(plan, ctx)
        ex = stamp_explain(plan, ctx)
        plain = pe.plain_summary(plan, ctx)
        plan["summary_plain_full"] = plain
        plan["summary_plain"] = plain
        plan["decision_label"] = (ex or {}).get("decision_label") or pe.decision_label(plan.get("mode") or "hold")
        try:
            br = pe.brief(plan, ctx) if hasattr(pe, "brief") else None
        except Exception as e:  # the short card text must never break a plan
            br = None
            plan.setdefault("meta", {})["brief_error"] = str(e)[:200]
        if isinstance(br, dict) and isinstance(plan.get("meta"), dict):
            plan["meta"]["brief"] = br
    except Exception:
        plan.setdefault("summary_plain_full", plan.get("why") or plan.get("summary") or "")
        plan.setdefault("summary_plain", plan["summary_plain_full"])
        plan.setdefault("decision_label", plan.get("mode") or "hold")
    return plan


def append_jsonl(path: str | Path, record: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, default=str)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def present_key(
    architecture: str,
    plan: dict[str, Any],
    writer_result: dict[str, Any] | None = None,
) -> tuple:
    wr = writer_result or {}
    return (
        architecture,
        (plan.get("meta") or {}).get("intent_fingerprint"),
        wr.get("sell_state"),
        wr.get("charge_state"),
        bool(wr.get("wrote_mailbox")),
        wr.get("expected_payload"),
    )


def should_publish(hass: Any, key: tuple) -> bool:
    """F-15: skip timestamp-only writes when fingerprint + writer state match."""
    last = getattr(hass, "_v2_present_key", None) if hass is not None else None
    if last == key:
        return False
    if hass is not None:
        hass._v2_present_key = key
    return True














def facts_summary_from_ctx(ctx: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    rates = ctx.get("rates") or {}
    sur = ctx.get("surplus") or {}
    batt = ctx.get("battery") or {}
    agile = sur.get("agile_buy") or {}
    out = {
        "soc": batt.get("soc_pct"),
        "battery": {
            "soc_pct": batt.get("soc_pct"),
            "energy_kwh": batt.get("energy_kwh"),
            "capacity_kwh": batt.get("capacity_kwh"),
            "spare_exportable_kwh": batt.get("spare_exportable_kwh"),
            "arbitrage_keep_soc_pct": batt.get("arbitrage_keep_soc_pct"),
        },
        "rates": {
            "tomorrow_import": rates.get("tomorrow_import") or [],
            "export_tomorrow": rates.get("export_tomorrow") or [],
            "export_remaining_today": rates.get("export_remaining_today") or [],
            "import_remaining_today": rates.get("import_remaining_today") or [],
        },
        "pv": {
            "tomorrow_kwh": (ctx.get("pv") or {}).get("tomorrow_kwh"),
            "horizon": (ctx.get("pv") or {}).get("horizon"),
        },
        "pv_hh": (ctx.get("pv") or {}).get("hh"),
        "load": (sur.get("load_forecast") or {}),
        "surplus_flags": {
            "weather_bridge_active": bool(sur.get("weather_bridge_active")),
            "prefer_negative_arbitrage": bool(
                sur.get("prefer_negative_arbitrage") or sur.get("arbitrage_mode")
            ),
            "prefer_charge_horizon_hole": bool(sur.get("prefer_charge_horizon_hole")),
            "prefer_export_surplus": bool(
                sur.get("prefer_export_surplus") or sur.get("any_surplus_clears")
            ),
            "prefer_split_sell": bool(sur.get("prefer_split_sell")),
            "prefer_hold_for_better_export": bool(sur.get("prefer_hold_for_better_export")),
            "fill_bridge": bool(agile.get("fill_bridge")),
            "pending_tomorrow_fill": bool(agile.get("pending_tomorrow_fill")),
            "bms_emergency": bool(agile.get("bms_emergency")),
            "recommended_mode_hint": sur.get("recommended_mode_hint"),
        },
    }
    if extra:
        out.update(extra)
    return out


def intent_sensor_body(
    architecture: str,
    plan: dict[str, Any],
    ok: bool,
    writer_result: dict[str, Any] | None = None,
    *,
    shadow: bool = False,
) -> dict[str, Any]:
    wr = writer_result or {}
    return {
        "architecture": architecture,
        "shadow": shadow,
        "mode": plan.get("mode"),
        "ok": ok,
        "fingerprint": (plan.get("meta") or {}).get("intent_fingerprint"),
        "sell_state": wr.get("sell_state"),
        "charge_state": wr.get("charge_state"),
        "intent": {
            "mode": plan.get("mode"),
            "export": plan.get("export"),
            "charge": plan.get("charge"),
        },
        "writer": wr.get("state"),
        "timers": wr.get("timers"),
        "expected_payload": wr.get("expected_payload"),
        "writer_ok": wr.get("writer_ok", wr.get("ok")),
    }


def publish_intent_sensor(
    hass: Any,
    *,
    architecture: str,
    plan: dict[str, Any],
    ok: bool,
    writer_result: dict[str, Any] | None = None,
    shadow: bool = False,
) -> bool:
    """T-P3-04: mirror sell/charge state, intent, timers, expected_payload.

    Shadow publishes are compute-only (no plan_summary / last_status / helpers).
    """
    if hass is None:
        return False
    wr = writer_result or {}
    key = (
        architecture,
        bool(shadow),
        (plan.get("meta") or {}).get("intent_fingerprint"),
        wr.get("sell_state"),
        wr.get("charge_state"),
        wr.get("expected_payload"),
    )
    last = getattr(hass, "_v2_intent_key", None)
    if last == key:
        return False
    hass._v2_intent_key = key
    body = intent_sensor_body(
        architecture, plan, ok, wr, shadow=shadow
    )
    try:
        hass.set_state(
            INTENT_SENSOR,
            state=str(plan.get("mode") or "hold")[:255],
            attributes={
                "friendly_name": "AI Solar — Intent (v2)",
                "icon": "mdi:source-branch",
                **{
                    k: (json.dumps(v, default=str) if isinstance(v, (dict, list)) else v)
                    for k, v in body.items()
                },
            },
            replace=True,
        )
        return True
    except TypeError:
        try:
            hass.set_state(INTENT_SENSOR, str(plan.get("mode") or "hold")[:255])
        except Exception:
            pass
        return False
    except Exception:
        return False


def publish_architecture(
    hass: Any,
    *,
    architecture: str,
    plan: dict[str, Any],
    ok: bool,
    writer_result: dict[str, Any] | None = None,
) -> None:
    """Patch architecture onto the two required sensors + last_status."""
    if hass is None:
        return
    wr = writer_result or {}
    key = present_key(architecture, plan, wr)
    if not should_publish(hass, key):
        return
    try:
        # Re-read isn't possible; set_state replace=True would wipe.
        # Planner._publish_sensors already ran — overlay via a second set_state
        # that includes architecture on the known entities.
        full = str(plan.get("summary_plain_full") or plan.get("summary") or "")
        hass.set_state(
            "sensor.ai_solar_plan_summary",
            state=(full[:120].replace("\n", " ") + ("..." if len(full) > 120 else "")),
            attributes={
                "friendly_name": "AI Solar — What it means",
                "icon": "mdi:text",
                "full_text": full,
                "technical_summary": str(plan.get("why") or plan.get("summary") or ""),
                "brief_title": ((plan.get("meta") or {}).get("brief") or {}).get("title"),
                "brief_text": "\n".join(((plan.get("meta") or {}).get("brief") or {}).get("lines") or []),
                "path": (plan.get("meta") or {}).get("path") or "policy",
                "architecture": architecture,
                "intent_fingerprint": (plan.get("meta") or {}).get("intent_fingerprint"),
                "valid": ok,
            },
            replace=True,
        )
    except TypeError:
        try:
            hass.set_state(
                "sensor.ai_solar_plan_summary",
                state=str(plan.get("mode") or "hold")[:255],
                attributes={"architecture": architecture},
            )
        except Exception:
            pass
    except Exception:
        pass

    try:
        act = wr.get("state") or {}
        hass.set_state(
            "sensor.ai_solar_actuator_status",
            state=f"{architecture}|{wr.get('sell_state')}|{wr.get('charge_state')}"[:255],
            attributes={
                "friendly_name": "AI Solar — Actuator",
                "icon": "mdi:transmission-tower",
                "architecture": architecture,
                "sell_state": wr.get("sell_state"),
                "charge_state": wr.get("charge_state"),
                "wrote_mailbox": bool(wr.get("wrote_mailbox")),
                "notes": str(wr.get("notes") or "")[:255],
                "applied": wr.get("applied"),
                **{k: act.get(k) for k in ("charge_start", "charge_end", "charge_target", "sell_start", "sell_end")},
            },
            replace=True,
        )
    except Exception:
        pass

    publish_intent_sensor(
        hass,
        architecture=architecture,
        plan=plan,
        ok=ok,
        writer_result=wr,
        shadow=False,
    )

    label = plan.get("decision_label") or plan.get("mode") or "?"
    status = f"arch={architecture}|{label}|ok={ok}|{(plan.get('summary_plain_full') or '')[:60]}"
    try:
        hass.call_service(
            "input_text/set_value",
            entity_id="input_text.ai_solar_last_status",
            value=status[:255],
        )
    except Exception:
        pass


def maybe_performance(hass: Any, plan: dict[str, Any], ctx: dict[str, Any], trigger: str) -> str:
    if not should_run_performance(trigger):
        return ""
    try:
        perf = _imp("performance")
        review = perf.build_performance_review()
        plan.setdefault("meta", {})["performance_review"] = {
            "plans_sampled": review.get("plans_sampled"),
            "counts": review.get("counts"),
            "roi": review.get("roi"),
            "brief": review.get("brief"),
        }
        ctx["performance_review"] = review
        if hass is not None:
            hass._last_performance_review = review
        rec = ""
        if hasattr(perf, "format_recommendations_for_notify"):
            rec = perf.format_recommendations_for_notify(review) or ""
        return rec
    except Exception:
        return ""












































































































































































































def json_safe(obj: Any, problems: list[str] | None = None, path: str = "$", _seen: set | None = None,
              _depth: int = 0) -> Any:
    """A JSON-safe copy: str keys, lists for tuples/sets, dataclasses as dicts,
    other objects as str, a cycle or very deep nesting cut to a marker string.
    Each coerced spot is noted in problems (path: what)."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    note = problems.append if problems is not None else (lambda _m: None)
    if _depth > 60:
        note(f"{path}: too deep")
        return "<too deep>"
    seen = _seen if _seen is not None else set()
    if isinstance(obj, (dict, list, tuple, set, frozenset)) or hasattr(obj, "__dataclass_fields__"):
        if id(obj) in seen:
            note(f"{path}: cycle ({type(obj).__name__})")
            return "<cycle>"
        seen.add(id(obj))
        try:
            if hasattr(obj, "__dataclass_fields__") and not isinstance(obj, type):
                return {k: json_safe(getattr(obj, k, None), problems, f"{path}.{k}", seen, _depth + 1)
                        for k in obj.__dataclass_fields__}
            if isinstance(obj, dict):
                out: dict[str, Any] = {}
                for k, v in obj.items():
                    if isinstance(k, str):
                        key = k
                    elif k is None or isinstance(k, (bool, int, float)):
                        key = json.dumps(k)
                    else:
                        key = k.isoformat() if isinstance(k, (datetime, date)) else str(k)
                        note(f"{path}: key {type(k).__name__} {key[:40]}")
                    out[key] = json_safe(v, problems, f"{path}.{key}", seen, _depth + 1)
                return out
            return [json_safe(v, problems, f"{path}[{i}]", seen, _depth + 1) for i, v in enumerate(obj)]
        finally:
            seen.discard(id(obj))
    note(f"{path}: {type(obj).__name__}")
    return str(obj)


def _archive_part(problems: list[str], name: str, fn):
    try:
        return fn()
    except Exception as e:  # a display archive must never lose the whole record
        problems.append(f"{name}: {type(e).__name__}: {e}"[:200])
        return None


def _extras(facts: Any, key: str) -> dict[str, Any]:
    ex = getattr(facts, "extras", None)
    val = ex.get(key) if isinstance(ex, dict) else None
    return val if isinstance(val, dict) else {}


def _window_dict(win: Any) -> Any:
    """A charge/sell window as a dict. The writer pins a live window as a bare
    stub object (writer._W, no to_dict), so fall back to its attributes."""
    if win is None or isinstance(win, dict):
        return win
    if hasattr(win, "to_dict"):
        try:
            return win.to_dict()
        except Exception:  # noqa: BLE001 - fall through to the attributes
            pass
    return dict(vars(win)) if hasattr(win, "__dict__") else str(win)


def _intent_dict(intent: Any) -> dict[str, Any]:
    """Intent.to_dict(), tolerant of a writer-pinned stub window (23 Oct: every
    plan during a live hold/charge lost its archive to this)."""
    if intent is None:
        return {}
    try:
        return intent.to_dict() if hasattr(intent, "to_dict") else {}
    except AttributeError:
        pass
    out: dict[str, Any] = {}
    for key in ("mode", "sell", "charge", "pending_charge", "pending_later", "keep_soc",
                "reasons", "fingerprint", "ok", "meta"):
        if not hasattr(intent, key):
            continue
        val = getattr(intent, key)
        if key in ("sell", "charge", "pending_charge", "pending_later"):
            val = _window_dict(val)
        elif key == "reasons":
            val = list(val or [])
        elif key == "meta":
            val = dict(val or {})
        out[key] = val
    return out


def archive_slim(
    ctx: dict[str, Any],
    intent,
    plan: dict[str, Any],
    ok: bool,
    facts: Any = None,
) -> None:
    """Save plan_<stamp>_v2.json (the card reads the newest one).

    Every part is built on its own and made JSON-safe, so one odd value cannot
    stop the save (23 Oct: saves were silently lost while a hold was live).
    Raises RuntimeError after saving when something was coerced or the save
    failed, so v2 logs "v2 archive failed: ..." with the cause.
    """
    now = datetime.now(TZ)
    hist_dir = Path("/config/ai_solar/history")
    problems: list[str] = []
    saved = False
    meta = plan.get("meta") if isinstance(plan.get("meta"), dict) else {}
    try:
        hist_dir.mkdir(parents=True, exist_ok=True)
        stamp = now.strftime("%Y-%m-%d_%H%M%S")
        intent_d = _archive_part(problems, "intent", lambda: _intent_dict(intent))
        extra: dict[str, Any] = {"fingerprint": meta.get("facts_fingerprint")}
        if facts is not None:
            traj = _extras(facts, "trajectory")
            mf = _extras(facts, "mode_facts")
            extra.update({
                "need_expected": traj.get("need_expected"),
                "need_p10": traj.get("need_p10"),
                "keep_kwh": mf.get("keep_kwh"),
                "sellable_kwh": mf.get("sellable_kwh"),
                "mode_facts": mf or None,
            })
        summary = _archive_part(problems, "facts_summary", lambda: facts_summary_from_ctx(ctx, extra))
        record = {
            "saved_at": now.isoformat(),
            "architecture": "v2",
            "ok": ok,
            "intent": intent_d if intent_d is not None else {},
            "plan": {
                "mode": plan.get("mode"),
                "why": plan.get("why"),
                "export": plan.get("export"),
                "charge": plan.get("charge"),
                "meta": meta,
            },
            "facts_summary": summary if summary is not None else {},
        }
        safe = json_safe(record, problems)
        _imp("writer_io").atomic_write_json(hist_dir / f"plan_{stamp}_v2.json", safe)
        saved = True
    except Exception as e:
        problems.append(f"save: {type(e).__name__}: {e}"[:200])
    finally:
        try:
            append_jsonl(
                HISTORY_JSONL,
                {
                    "saved_at": now.isoformat(),
                    "architecture": "v2",
                    "mode": plan.get("mode"),
                    "ok": ok,
                    "fingerprint": meta.get("intent_fingerprint"),
                    "full_text": plan.get("summary_plain_full") or plan.get("why"),
                },
            )
        except Exception:
            pass
    if problems:
        head = "saved" if saved else "NOT saved"
        raise RuntimeError(f"plan archive {head}; " + "; ".join(problems[:6])[:600])
