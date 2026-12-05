"""Tariff detection: which Octopus import tariff is live, and which strategy plans it.

Pure classification plus one HA reader. The planner keeps reading rates from
the same Octopus Energy entities whatever the tariff; only the policy that turns
facts into an Intent changes (strategy.py).

Detection source (BottlecapDave Octopus Energy integration):
  sensor.octopus_energy_electricity_<serial>_<mpan>_current_rate   attribute ``tariff``
  event.octopus_energy_electricity_<serial>_<mpan>_current_day_rates attribute ``tariff_code``
e.g. E-1R-FLUX-IMPORT-23-02-14-J (Flux), E-1R-AGILE-24-10-01-J (Agile) or
E-1R-COSY-22-12-08-J (Cosy, from 12 Nov 2026).

Fail safe: anything that is not clearly Agile or Flux is "unknown", and an
unknown tariff plans with the Agile policy (the behaviour before Flux existed).
"""

from __future__ import annotations

from typing import Any

AGILE = "agile"
FLUX = "flux"
COSY = "cosy"
UNKNOWN = "unknown"
MODES = ("auto", AGILE, FLUX, COSY)
DEFINITE = (AGILE, FLUX, COSY)
DEFAULT_MODE = "auto"

# Same entity ids planner.py reads rates from (planner.py:202-222).
IMPORT_NOW = "sensor.octopus_energy_electricity_00x0000000_1000000000001_current_rate"
IMPORT_TODAY = "event.octopus_energy_electricity_00x0000000_1000000000001_current_day_rates"
IMPORT_TOMORROW = "event.octopus_energy_electricity_00x0000000_1000000000001_next_day_rates"
EXPORT_NOW = "sensor.octopus_energy_electricity_00x0000000_1000000000002_export_current_rate"
EXPORT_TODAY = "event.octopus_energy_electricity_00x0000000_1000000000002_export_current_day_rates"


def classify(code: Any) -> str:
    """Tariff family from an Octopus tariff or product code.

    Intelligent Octopus Flux is not Flux: its cheap periods follow dispatches,
    not fixed clocks, so it stays unknown (Agile fallback) until it has its own path.
    """
    s = str(code or "").strip().upper()
    if not s or s in ("NONE", "UNKNOWN", "UNAVAILABLE"):
        return UNKNOWN
    if "INTELLI" in s:
        return UNKNOWN
    if "FLUX" in s:
        return FLUX
    if "COSY" in s:
        return COSY
    if "AGILE" in s:
        return AGILE
    return UNKNOWN


def normalise_mode(raw: Any) -> str:
    s = str(raw or DEFAULT_MODE).strip().lower()
    return s if s in MODES else DEFAULT_MODE


def _attr(hass: Any, entity_id: str, attribute: str) -> str | None:
    try:
        val = hass.get_state(entity_id, attribute=attribute)
    except Exception:
        return None
    if val in (None, "", "unknown", "unavailable"):
        return None
    return str(val)


def read_tariff(hass: Any) -> dict[str, Any]:
    """Read tariff codes from HA. Never raises; missing values stay None."""
    imp_now = _attr(hass, IMPORT_NOW, "tariff")
    imp_day = _attr(hass, IMPORT_TODAY, "tariff_code")
    imp_tom = _attr(hass, IMPORT_TOMORROW, "tariff_code")
    exp_now = _attr(hass, EXPORT_NOW, "tariff")
    exp_day = _attr(hass, EXPORT_TODAY, "tariff_code")
    mode = DEFAULT_MODE
    try:
        mode = normalise_mode((getattr(hass, "args", None) or {}).get("tariff_mode"))
    except Exception:
        mode = DEFAULT_MODE
    return {
        "mode": mode,
        "import_code": imp_now or imp_day,
        "import_source": "current_rate.tariff" if imp_now else ("current_day_rates.tariff_code" if imp_day else None),
        "import_now_code": imp_now,
        "import_today_code": imp_day,
        "import_tomorrow_code": imp_tom,
        "export_code": exp_now or exp_day,
    }


def detect(info: dict[str, Any] | None) -> dict[str, Any]:
    """Family of the live import tariff, with the evidence used.

    Both import readings must agree when both exist; a disagreement is unknown.
    """
    info = dict(info or {})
    now_f = classify(info.get("import_now_code"))
    day_f = classify(info.get("import_today_code"))
    if info.get("import_now_code") is None and info.get("import_today_code") is None:
        fam = classify(info.get("import_code"))
        why = "import_code" if fam != UNKNOWN else "no_tariff_code"
    elif now_f != UNKNOWN and day_f != UNKNOWN and now_f != day_f:
        fam, why = UNKNOWN, f"import_codes_disagree:{now_f}/{day_f}"
    else:
        fam = now_f if now_f != UNKNOWN else day_f
        why = "current_rate.tariff" if now_f != UNKNOWN else (
            "current_day_rates.tariff_code" if day_f != UNKNOWN else "unrecognised_tariff_code"
        )
    return {
        "family": fam,
        "why": why,
        "import_code": info.get("import_code"),
        "export_code": info.get("export_code"),
        "export_family": classify(info.get("export_code")),
        "tomorrow_family": classify(info.get("import_tomorrow_code")),
    }


def select_strategy(info: dict[str, Any] | None) -> tuple[str, str, dict[str, Any]]:
    """(strategy, reason, detection). Strategy is AGILE, FLUX or COSY, never unknown."""
    info = dict(info or {})
    mode = normalise_mode(info.get("mode"))
    det = detect(info)
    if mode == FLUX:
        return FLUX, "override:tariff_mode=flux", det
    if mode == AGILE:
        return AGILE, "override:tariff_mode=agile", det
    if mode == COSY:
        return COSY, "override:tariff_mode=cosy", det
    if det["family"] == FLUX:
        return FLUX, f"auto:{det['why']}={det['import_code']}", det
    if det["family"] == AGILE:
        return AGILE, f"auto:{det['why']}={det['import_code']}", det
    if det["family"] == COSY:
        return COSY, f"auto:{det['why']}={det['import_code']}", det
    return AGILE, f"fallback:tariff_unknown({det['why']}, code={det['import_code']})", det
