"""Strategy switch: one decide(facts) for v2, picking the policy by tariff.

  agile -> policy.decide (unchanged)
  flux  -> flux_policy.decide
  cosy  -> cosy_policy.decide (12 Nov 2026)

The tariff is read once per plan into ctx["tariff"] (v2.stamp_tariff) and is
in facts.ctx. apps.yaml ``tariff_mode: auto|agile|flux`` (default auto)
overrides detection.

Fail safe (audit C1, 24 Oct 2026):
  * Flux policy exception -> a Flux SAFE HOLD (no new windows; WriterState,
    helpers and armed windows left as they are; idle caps stay 18 %), never the
    Agile policy.
  * Unknown tariff (Octopus unavailable, codes disagree) -> Flux safe hold when
    the last definite tariff (ctx["tariff"]["sticky_family"], persisted by
    writer_io) was Flux; otherwise Agile, as before. Both logged as WARNING.
  * Cosy the same: a Cosy policy exception, or an unknown tariff after Cosy, is a
    Cosy safe hold (strategy "cosy", reason "cosy_safe_hold:..."), never Agile.
"""

from __future__ import annotations

from typing import Any, Callable


def _imp(name: str):
    try:
        return __import__(f"ai_solar.{name}", fromlist=["*"])
    except ImportError:
        try:
            return __import__(name)
        except ImportError:
            return __import__(f"live_{name}")


def _stamp(intent: Any, name: str, reason: str, det: dict[str, Any]) -> Any:
    for box in (getattr(intent, "meta", None), (getattr(intent, "plan", None) or {}).get("meta")):
        if isinstance(box, dict):
            box["strategy"] = name
            box["strategy_reason"] = reason
            box["tariff_detect"] = dict(det)
    return intent


def decide(facts: Any, *, log: Callable[[str, str], None] | None = None) -> Any:
    tariff_m = _imp("tariff")
    policy_m = _imp("policy")
    info = (getattr(facts, "ctx", None) or {}).get("tariff") or {}
    name, reason, det = tariff_m.select_strategy(info)
    if log is not None:
        level = "WARNING" if reason.startswith("fallback") else "INFO"
        log(
            f"strategy={name} reason={reason} import={det.get('import_code')} "
            f"export={det.get('export_code')}",
            level,
        )
    if name == tariff_m.FLUX:
        try:
            intent = _imp("flux_policy").decide(facts, tariff=det)
            return _stamp(intent, name, reason, det)
        except Exception as e:  # fail safe: hold on Flux, never Agile
            if log is not None:
                log(f"strategy=flux failed ({e}); Flux safe hold (18 % caps, windows unchanged)", "WARNING")
            return safe_hold(facts, policy_m, f"flux_exception({e})", det)
    cosy = getattr(tariff_m, "COSY", "cosy")
    if name == cosy:
        try:
            intent = _imp("cosy_policy").decide(facts, tariff=det)
            return _stamp(intent, name, reason, det)
        except Exception as e:  # fail safe: hold on Cosy, never Agile
            if log is not None:
                log(f"strategy=cosy failed ({e}); Cosy safe hold (18 % caps, windows unchanged)", "WARNING")
            return safe_hold(facts, policy_m, f"cosy_exception({e})", det, family=cosy)
    if reason.startswith("fallback") and info.get("sticky_family") == tariff_m.FLUX:
        if log is not None:
            log(f"strategy unknown ({reason}); last tariff was Flux -> Flux safe hold", "WARNING")
        return safe_hold(facts, policy_m, reason, det)
    if reason.startswith("fallback") and info.get("sticky_family") == cosy:
        if log is not None:
            log(f"strategy unknown ({reason}); last tariff was Cosy -> Cosy safe hold", "WARNING")
        return safe_hold(facts, policy_m, reason, det, family=cosy)
    return _stamp(policy_m.decide(facts), name, reason, det)


SAFE_HOLD_PREFIX = "flux_safe_hold:"
COSY_SAFE_HOLD_PREFIX = "cosy_safe_hold:"


def safe_hold(facts: Any, policy_m: Any, why: str, det: dict[str, Any], family: str = "flux") -> Any:
    """Hold Intent stamped as Flux (or Cosy), flagged meta["safe_hold"]: v2 publishes it and
    does not call writer.apply, so armed windows / helpers are not touched."""
    label, prefix = ("Cosy", COSY_SAFE_HOLD_PREFIX) if family == "cosy" else ("Flux", SAFE_HOLD_PREFIX)
    intent = policy_m.hold_intent(f"{label} safe hold: {why}"[:300], facts=facts, ok=False)
    _stamp(intent, "cosy" if family == "cosy" else "flux", f"{prefix}{why}"[:300], det)
    for box in (getattr(intent, "meta", None), (getattr(intent, "plan", None) or {}).get("meta")):
        if isinstance(box, dict):
            box["safe_hold"] = True
    return intent
