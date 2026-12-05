"""Fetch missing smart-meter days straight from the Octopus REST API.

The Octopus integration's meter sensors sometimes skip a day (25 Oct 2026).
This module fills such gaps into a supplementary half-hour store that
tariff_compare merges in. Pure functions + an injectable ``get`` so it is
unit-tested without network. The API key is read from a file on the HA config
share (never in git, never logged, never in a URL: it is sent only as the basic
auth user name).

Store (/config/tariff_compare/supplementary_halfhours.json)
    {"import": {utc_start: kWh}, "export": {...},
     "tried": {"YYYY-MM-DD": iso time of last fetch attempt},
     "meters": {"import": [mpan, serial], "export": [mpan, serial]},
     "status": "...", "checked_at": iso}
"""
from __future__ import annotations

import base64
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    from . import tariff_compare_core as core
except ImportError:  # flat layout / tests
    import tariff_compare_core as core

UTC = timezone.utc
BASE = "https://api.octopus.energy/v1"
KEY_PATH = "/config/octopus/api_key.txt"
ACCOUNT = "A-00000000"
RETRY_H = 6          # retry an unfinished day no sooner than this
MAX_DAYS = 10        # never fetch more than this many days in one check


class BackfillError(Exception):
    """Message is safe to log (no key, no URL query)."""


def read_key(path: str = KEY_PATH) -> str | None:
    try:
        k = Path(path).read_text().strip()
    except OSError:
        return None
    return k or None


def make_get(key: str, timeout: float = 30.0):
    token = base64.b64encode(f"{key}:".encode()).decode()

    def _get(url: str) -> dict:
        req = Request(url, headers={"Authorization": f"Basic {token}",
                                    "User-Agent": "ha-appdaemon-tariff-compare/1"})
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            raise BackfillError(f"Octopus API HTTP {e.code}") from None
        except (URLError, TimeoutError, ValueError) as e:
            raise BackfillError(f"Octopus API {type(e).__name__}") from None

    return _get


def discover_meters(get, account: str = ACCOUNT) -> dict:
    """{'import': (mpan, serial), 'export': (mpan, serial)} from the account endpoint.

    Uses each meter point's newest meter; the point whose agreement lists no
    ``is_export`` flag is import. Raises BackfillError when either is missing.
    """
    data = get(f"{BASE}/accounts/{account}/")
    out: dict = {}
    for prop in data.get("properties") or []:
        for mp in prop.get("electricity_meter_points") or []:
            meters = [m for m in (mp.get("meters") or []) if m.get("serial_number")]
            if not mp.get("mpan") or not meters:
                continue
            # newest meter (no end date) preferred
            meters.sort(key=lambda m: str(m.get("installation_date") or ""))
            kind = "export" if mp.get("is_export") else "import"
            out[kind] = (str(mp["mpan"]), str(meters[-1]["serial_number"]))
    if "import" not in out or "export" not in out:
        raise BackfillError("account has no import+export meter point")
    return out


def fetch_consumption(get, mpan: str, serial: str, start: datetime, end: datetime,
                      max_pages: int = 10) -> dict[datetime, float]:
    q = {"period_from": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "period_to": end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "page_size": 1500, "order_by": "period"}
    url = f"{BASE}/electricity-meter-points/{mpan}/meters/{serial}/consumption/?{urlencode(q)}"
    out: dict[datetime, float] = {}
    for _ in range(max_pages):
        data = get(url)
        for r in data.get("results") or []:
            s, e, v = core.parse_ts(r.get("interval_start")), core.parse_ts(r.get("interval_end")), r.get("consumption")
            if s is None or v is None or (e is not None and e - s != core.HH):
                continue
            try:
                out[s] = float(v)
            except (TypeError, ValueError):
                continue
        url = data.get("next")
        if not url:
            break
    return out


# ------------------------------------------------------------ store ----
def load(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        raw = {}
    out = {k: {core.parse_ts(t): float(v) for t, v in (raw.get(k) or {}).items() if core.parse_ts(t)}
           for k in ("import", "export")}
    out["tried"] = dict(raw.get("tried") or {})
    out["meters"] = raw.get("meters") or {}
    out["status"] = raw.get("status")
    out["checked_at"] = raw.get("checked_at")
    return out


def save(path: Path, st: dict, keep_days: int, now: datetime) -> None:
    cut = now.astimezone(UTC) - timedelta(days=keep_days)
    blob = {k: {t.strftime("%Y-%m-%dT%H:%M:%SZ"): v for t, v in sorted(st[k].items()) if t >= cut}
            for k in ("import", "export")}
    blob.update({"tried": st.get("tried") or {}, "meters": st.get("meters") or {},
                 "status": st.get("status"), "checked_at": st.get("checked_at")})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(blob, separators=(",", ":")))
    os.replace(tmp, path)


# ------------------------------------------------------------ logic ----
def merge_into(base: dict, extra: dict) -> dict:
    """Add ``extra`` slots that ``base`` lacks (the integration's own value wins)."""
    for t, v in extra.items():
        base.setdefault(t, v)
    return base


def days_to_fetch(imp: dict, exp: dict, now: datetime, days: int, tried: dict,
                  tz=core.TZ, retry_h: int = RETRY_H, max_days: int = MAX_DAYS) -> list[date]:
    """Local days in the window (last ``days`` up to yesterday) not complete on both
    meters, skipping days tried within ``retry_h`` hours. Oldest first, capped."""
    today = now.astimezone(tz).date()
    done = core.complete_days(imp, tz) & core.complete_days(exp, tz)
    out = []
    for n in range(days + 2, 0, -1):
        d = today - timedelta(days=n)
        if d in done:
            continue
        last = core.parse_ts(tried.get(d.isoformat()))
        if last is not None and now - last < timedelta(hours=retry_h):
            continue
        out.append(d)
    return out[-max_days:]


def check(store_path: Path, imp: dict, exp: dict, now: datetime, days: int, *,
          key_path: str = KEY_PATH, get=None, keep_days: int = 75) -> dict:
    """Fill gaps. Merges supplementary slots into ``imp``/``exp`` (in place) and
    returns {status, fetched_days, missing_after, error}. Never raises."""
    st = load(store_path)
    merge_into(imp, st["import"])
    merge_into(exp, st["export"])
    info = {"status": "ok", "fetched_days": [], "error": None}
    todo = days_to_fetch(imp, exp, now, days, st["tried"])
    if not todo:
        info["status"] = "nothing_missing"
    else:
        try:
            if get is None:
                key = read_key(key_path)
                if not key:
                    raise BackfillError("no API key file")
                get = make_get(key)
            meters = discover_meters(get)
            st["meters"] = {k: list(v) for k, v in meters.items()}
            start = core.day_slots(todo[0])[0]
            end = core.day_slots(todo[-1])[-1] + core.HH
            got = {k: fetch_consumption(get, *meters[k], start, end) for k in ("import", "export")}
            for k, tgt in (("import", imp), ("export", exp)):
                st[k].update(got[k])
                merge_into(tgt, got[k])
            for d in todo:
                st["tried"][d.isoformat()] = now.astimezone(UTC).isoformat()
            done = core.complete_days(imp) & core.complete_days(exp)
            info["fetched_days"] = [d.isoformat() for d in todo if d in done]
            info["status"] = "filled" if info["fetched_days"] else "no_new_data"
        except BackfillError as e:
            info["status"], info["error"] = "error", str(e)
        except Exception as e:  # never break the comparison
            info["status"], info["error"] = "error", type(e).__name__
    st["status"] = info["status"] if not info["error"] else f"{info['status']}: {info['error']}"
    st["checked_at"] = now.astimezone(UTC).isoformat()
    st["tried"] = {k: v for k, v in st["tried"].items() if k >= (now - timedelta(days=keep_days)).date().isoformat()}
    try:
        save(store_path, st, keep_days, now)
    except OSError as e:
        info["error"] = info["error"] or f"store {type(e).__name__}"
    return info
