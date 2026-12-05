"""Region J Agile forecast from agileforecast.co.uk.

Published Octopus rates stay the charge book. This feed only does two
things: postpone a positive buy when an unpublished 24–48h cluster is
still at or below 0p on its upper band, and allow a headroom fill on a
window the published rules already allow when the next 48 hours stay
dearer even on the optimistic band.

Prices on the wire are pence per kWh. Internal rates are pounds.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from urllib.request import urlopen
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
REGION = "J"
URL = "https://agileforecast.co.uk/api/J/?hours=48"
MAX_AGE = timedelta(hours=6)
MIN_HH = 4


def fetch_region(timeout: float = 8.0) -> dict:
    """Return {ok, created_at, prices} or {ok: False, reason}."""
    try:
        with urlopen(URL, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "reason": type(exc).__name__}
    row = raw[0] if isinstance(raw, list) and raw else raw
    if not isinstance(row, dict):
        return {"ok": False, "reason": "shape"}
    created = _parse_utc(row.get("created_at"))
    now = datetime.now(timezone.utc)
    if created is None or now - created > MAX_AGE:
        return {"ok": False, "reason": "stale", "created_at": row.get("created_at")}
    prices = row.get("prices")
    if not isinstance(prices, list):
        return {"ok": False, "reason": "no_prices"}
    return {
        "ok": True,
        "created_at": created.isoformat(),
        "prices": prices,
        "region": REGION,
    }


def assess(payload: dict | None, now: datetime, *, window_gbp: float | None = None) -> dict:
    """Plunge cut and whether the next 48h stay above today's window price."""
    empty = {
        "ok": False,
        "plunge": False,
        "cut_utc": None,
        "clock": None,
        "later_dearer": False,
    }
    if not isinstance(payload, dict) or not payload.get("ok"):
        return empty
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    else:
        now = now.astimezone(TZ)
    start = now + timedelta(hours=24)
    end = now + timedelta(hours=48)
    slots = []
    for row in payload.get("prices") or []:
        if not isinstance(row, dict):
            continue
        ts = _parse_utc(row.get("date_time"))
        if ts is None:
            continue
        local = ts.astimezone(TZ)
        if local < start or local > end:
            continue
        slots.append(
            {
                "utc": ts.timestamp(),
                "local": local,
                "high": _pence(row.get("agile_high")),
                "low": _pence(row.get("agile_low")),
                "published": bool(row.get("is_published")),
            }
        )
    slots.sort(key=lambda s: s["utc"])
    plunge = _first_run(
        slots,
        ok=lambda s: (not s["published"]) and s["high"] is not None and s["high"] <= 1e-9,
    )
    out = dict(empty)
    out["ok"] = True
    if plunge:
        out["plunge"] = True
        out["cut_utc"] = plunge["utc"]
        out["clock"] = plunge["local"].strftime("%a %H:%M")
    if window_gbp is not None:
        ceiling = float(window_gbp)
        cheaper = _first_run(
            slots,
            ok=lambda s: s["low"] is not None and s["low"] <= ceiling + 1e-9,
        )
        out["later_dearer"] = cheaper is None and bool(slots)
    return out


def tomorrow_optimistic_low(payload: dict | None, now: datetime) -> float | None:
    """Cheapest agile_low on tomorrow's London date, in £/kWh. None if unknown."""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    else:
        now = now.astimezone(TZ)
    tomorrow = (now + timedelta(days=1)).date()
    lows: list[float] = []
    for row in payload.get("prices") or []:
        if not isinstance(row, dict):
            continue
        ts = _parse_utc(row.get("date_time"))
        if ts is None:
            continue
        if ts.astimezone(TZ).date() != tomorrow:
            continue
        low = _pence(row.get("agile_low"))
        if low is not None:
            lows.append(low)
    if not lows:
        return None
    return min(lows)


def should_upgrade_cover(
    *,
    avg_gbp: float | None,
    day: str | None,
    later_dearer: bool,
    material_hole: bool,
    plunge: bool,
    already_fill: bool,
) -> bool:
    """Headroom only on today's already-legal strictly-below-5p window."""
    if already_fill or plunge or not later_dearer or not material_hole:
        return False
    if str(day or "") != "today":
        return False
    try:
        avg = float(avg_gbp)
    except (TypeError, ValueError):
        return False
    return 1e-12 < avg < 0.05 - 1e-12


def _first_run(slots: list[dict], *, ok) -> dict | None:
    run: list[dict] = []
    for slot in slots:
        if ok(slot):
            run.append(slot)
            if len(run) >= MIN_HH:
                return run[0]
        else:
            run = []
    return None


def _pence(val) -> float | None:
    try:
        if val is None or val == "":
            return None
        return float(val) / 100.0
    except (TypeError, ValueError):
        return None


def _parse_utc(val) -> datetime | None:
    if not val:
        return None
    try:
        text = str(val).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
