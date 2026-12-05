"""AppDaemon app: what the last 30 days of grid use cost on Agile vs Flux.

Publishes
    sensor.tariff_compare_agile_30d   net £ on Agile import + Agile Outgoing
    sensor.tariff_compare_flux_30d    net £ on Flux import + Flux export
    sensor.tariff_compare_30d         cheaper plan, difference, completeness
    sensor.tariff_compare_cosy_30d    net £ on Cosy import + Agile Outgoing (12 Nov 2026)
    sensor.tariff_compare_agile_vs_cosy_30d   Agile vs Cosy: cheaper plan, difference

Data: the Octopus integration's smart-meter half-hours (attribute ``charges``
of the two ``previous_accumulative_consumption`` sensors, one day per state,
about two days behind). Each run merges recorder history into a local store
(/config/tariff_compare/meter_halfhours.json) so the rolling window survives
the recorder purge. Rates and standing charges come from the public Octopus
API for region J. Maths: ``tariff_compare_core`` (pure, tested).

Independent of the AI Solar planner: it imports nothing from ai_solar and
writes only its own three sensors and its own store.

Schedule: once at start-up, daily at 06:00 local, and 10 minutes after
either meter sensor changes (new meter day arrived). Cached results are
re-published every 30 minutes so the sensors come back after an HA restart.
"""
from __future__ import annotations

import importlib
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    import appdaemon.plugins.hass.hassapi as hass
except ImportError:  # local tests without AppDaemon
    hass = None

try:
    from . import tariff_compare_core as core
except ImportError:  # flat layout / tests
    import tariff_compare_core as core

# AppDaemon reloads this module when it changes but not the core it imports,
# so pull the current core in explicitly each time this module is (re)loaded.
core = importlib.reload(core)
try:
    from . import octopus_backfill as backfill
except ImportError:
    import octopus_backfill as backfill
backfill = importlib.reload(backfill)

TZ = core.TZ
UTC = timezone.utc
API = "https://api.octopus.energy/v1/products"

DEFAULTS = {
    "region": "J",
    "days": 30,
    "run_at": "06:00:00",
    "min_completeness_pct": 80.0,   # below this the figures are hidden
    "import_meter": "sensor.octopus_energy_electricity_00x0000000_1000000000001_previous_accumulative_consumption",
    "export_meter": "sensor.octopus_energy_electricity_00x0000000_1000000000002_export_previous_accumulative_consumption",
    # product codes; "auto" for agile_import picks the newest open AGILE import product
    "agile_import_product": "auto",
    "agile_export_product": "AGILE-OUTGOING-19-05-13",
    "flux_import_product": "FLUX-IMPORT-23-02-14",
    "flux_export_product": "FLUX-EXPORT-23-02-14",
    "cosy_import_product": "COSY-22-12-08",   # "" turns the Cosy column off
    "strategy_switch_date": "2026-10-20",   # battery ran the Flux strategy from this day
    "store_path": "/config/tariff_compare/meter_halfhours.json",
    "keep_days": 75,
    "backfill": True,              # fill missing meter days from the Octopus REST API
    "backfill_store": "/config/tariff_compare/supplementary_halfhours.json",
    "backfill_key_path": "/config/octopus/api_key.txt",
    "history_days_cold": 45,
    "republish_s": 1800,
}

S_AGILE = "sensor.tariff_compare_agile_30d"
S_FLUX = "sensor.tariff_compare_flux_30d"
S_MAIN = "sensor.tariff_compare_30d"
S_COSY = "sensor.tariff_compare_cosy_30d"
S_VS_COSY = "sensor.tariff_compare_agile_vs_cosy_30d"


# ------------------------------------------------------- Octopus API ----
def _get_json(url: str, timeout: float = 20.0) -> dict:
    req = Request(url, headers={"User-Agent": "ha-appdaemon-tariff-compare/1"})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_rows(url: str, period_from: datetime | None = None, period_to: datetime | None = None,
               get=_get_json, max_pages: int = 20) -> list[dict]:
    q = {"page_size": 1500}
    if period_from:
        q["period_from"] = period_from.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if period_to:
        q["period_to"] = period_to.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    nxt = f"{url}?{urlencode(q)}"
    rows: list[dict] = []
    for _ in range(max_pages):
        data = get(nxt)
        rows.extend(data.get("results") or [])
        nxt = data.get("next")
        if not nxt:
            break
    return rows


def tariff_code(product: str, region: str) -> str:
    return f"E-1R-{product}-{region}"


def resolve_agile_import(get=_get_json) -> str:
    """Newest open Agile import product (not Outgoing), e.g. AGILE-24-10-01."""
    data = get(f"{API}/?brand=OCTOPUS_ENERGY&is_variable=true&page_size=100")
    best = None
    for p in data.get("results") or []:
        code = str(p.get("code") or "")
        if not code.startswith("AGILE-") or "OUTGOING" in code:
            continue
        if p.get("direction") not in (None, "IMPORT") or p.get("available_to"):
            continue
        key = str(p.get("available_from") or "")
        if best is None or key > best[0]:
            best = (key, code)
    if best is None:
        raise RuntimeError("no open Agile import product listed")
    return best[1]


def fetch_books(products: dict, region: str, start: datetime, end: datetime, get=_get_json) -> dict:
    """RateBooks for the four tariffs over [start, end) plus standing charges."""
    books: dict = {}
    for key, product in products.items():
        base = f"{API}/{product}/electricity-tariffs/{tariff_code(product, region)}"
        books[key] = core.RateBook(fetch_rows(f"{base}/standard-unit-rates/", start, end, get))
        books[key + "_sc"] = core.RateBook(fetch_rows(f"{base}/standing-charges/", None, None, get))
    return books


# ------------------------------------------------------------- store ----
def load_store(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"import": {}, "export": {}}
    out = {}
    for k in ("import", "export"):
        out[k] = {core.parse_ts(t): float(v) for t, v in (raw.get(k) or {}).items()
                  if core.parse_ts(t) is not None}
    out["result"] = raw.get("result")
    return out


def save_store(path: Path, imp: dict, exp: dict, result: dict | None, keep_days: int, now: datetime) -> None:
    cut = now.astimezone(UTC) - timedelta(days=keep_days)
    blob = {
        "import": {t.strftime("%Y-%m-%dT%H:%M:%SZ"): v for t, v in sorted(imp.items()) if t >= cut},
        "export": {t.strftime("%Y-%m-%dT%H:%M:%SZ"): v for t, v in sorted(exp.items()) if t >= cut},
        "result": result,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(blob, separators=(",", ":")))
    os.replace(tmp, path)


# ------------------------------------------------------------ sensors ----
def build_states(res: dict, updated: datetime) -> dict:
    """{entity_id: (state, attributes)} for the three sensors."""
    upd = updated.astimezone(TZ)
    common = {
        "status": res.get("status"),
        "window_start": res.get("window_start"),
        "window_end": res.get("window_end"),
        "days_covered": res.get("days"),
        "completeness_pct": res.get("completeness_pct"),
        "partial": bool(res.get("partial")),
        "days_with_data": res.get("days_with_data"),
        "missing_days": res.get("missing_days") or [],
        "missing_days_text": missing_days_text(res.get("missing_days") or []),
        "last_updated": upd.isoformat(timespec="seconds"),
        "updated_text": upd.strftime("%-d %b %H:%M"),
    }
    out = {}
    for ent, key, name, codes in (
        (S_AGILE, "agile", "Agile 30-day cost", "Agile import + Agile Outgoing"),
        (S_FLUX, "flux", "Flux 30-day cost", "Flux import + Flux export"),
    ):
        p = res.get(key) or {}
        state = p.get("net_gbp") if res.get("ok") else None
        out[ent] = (state if state is not None else "unknown", {
            **p, **common, "tariffs": codes,
            "products": (res.get("products") or {}).get(key),
            "friendly_name": name, "unit_of_measurement": "GBP",
            "device_class": "monetary", "icon": "mdi:cash-multiple",
        })
    cheaper = res.get("cheaper")
    label = {"agile": "Agile", "flux": "Flux", "tie": "Tie"}.get(cheaper)
    if label is None:
        label = "No data" if res.get("status") == "no_data" else "Incomplete"
    out[S_MAIN] = (label, {
        **common,
        "cheaper": cheaper,
        "difference_gbp": res.get("difference_gbp"),
        "difference_pct": res.get("difference_pct"),
        "per_month_gbp": res.get("per_month_gbp"),
        "agile_net_gbp": (res.get("agile") or {}).get("net_gbp"),
        "flux_net_gbp": (res.get("flux") or {}).get("net_gbp"),
        "flux_import_agile_outgoing": res.get("flux_import_agile_outgoing"),
        "import_kwh": (res.get("agile") or {}).get("import_kwh"),
        "export_kwh": (res.get("agile") or {}).get("export_kwh"),
        "expected_slots": res.get("expected_slots"),
        "priced_slots": res.get("priced_slots"),
        "data_age_days": res.get("data_age_days"),
        "price_changed": res.get("price_changed"),
        "price_changes": res.get("price_changes"),
        "price_change_text": price_change_text(res.get("price_changes") or []),
        "price_change_short": price_change_short(res.get("price_changes") or []),
        "by_strategy": res.get("by_strategy"),
        "products": res.get("products"),
        "note": res.get("note"),
        "error": res.get("error"),
        "backfill": res.get("backfill"),
        "friendly_name": "Agile vs Flux (30 days)",
        "icon": "mdi:scale-balance",
    })
    if res.get("cosy") is not None:
        p = res.get("cosy") or {}
        state = p.get("net_gbp") if res.get("ok") else None
        out[S_COSY] = (state if state is not None else "unknown", {
            **p, **common, "tariffs": "Cosy import + Agile Outgoing",
            "products": (res.get("products") or {}).get("cosy"),
            "friendly_name": "Cosy 30-day cost", "unit_of_measurement": "GBP",
            "device_class": "monetary", "icon": "mdi:cash-multiple",
        })
        cc = res.get("cosy_cheaper")
        clabel = {"agile": "Agile", "cosy": "Cosy", "tie": "Tie"}.get(cc)
        if clabel is None:
            clabel = "No data" if res.get("status") == "no_data" else "Incomplete"
        bs = res.get("by_strategy") or None
        out[S_VS_COSY] = (clabel, {
            **common,
            "cheaper": cc,
            "difference_gbp": res.get("cosy_difference_gbp"),
            "difference_pct": res.get("cosy_difference_pct"),
            "per_month_gbp": res.get("cosy_per_month_gbp"),
            "agile_net_gbp": (res.get("agile") or {}).get("net_gbp"),
            "cosy_net_gbp": p.get("net_gbp"),
            "import_kwh": (res.get("agile") or {}).get("import_kwh"),
            "export_kwh": (res.get("agile") or {}).get("export_kwh"),
            "expected_slots": res.get("expected_slots"),
            "priced_slots": res.get("priced_slots"),
            "data_age_days": res.get("data_age_days"),
            "price_changed": res.get("price_changed"),
            "price_changes": res.get("price_changes"),
            "price_change_text": price_change_text(res.get("price_changes") or []),
            "price_change_short": price_change_short(res.get("price_changes") or []),
            "by_strategy": bs,
            "products": {k: (res.get("products") or {}).get(k) for k in ("agile", "cosy")},
            "note": res.get("note"),
            "error": res.get("error"),
            "friendly_name": "Agile vs Cosy (30 days)",
            "icon": "mdi:scale-balance",
        })
    return out


def missing_days_text(days: list[str]) -> str:
    """["2026-10-25"] -> "25 Oct"; several -> "25 Oct, 3 Nov"."""
    out = []
    for d in days:
        try:
            out.append(date.fromisoformat(d).strftime("%-d %b"))
        except (TypeError, ValueError):
            continue
    return ", ".join(out)


def price_change_short(changes: list[dict]) -> str:
    """One short phrase for the card: "1 Oct VAT · 19 Oct rates, standing charge"."""
    label = {"standing charge": "standing charge", "unit rates": "rates", "VAT on unit rates": "VAT"}
    by_day: dict[str, list[str]] = {}
    for c in changes:
        w = label.get(c["what"], c["what"])
        if w not in by_day.setdefault(c["from_date"], []):
            by_day[c["from_date"]].append(w)
    return " · ".join(f"{date.fromisoformat(d).strftime('%-d %b')} {', '.join(ws)}"
                      for d, ws in sorted(by_day.items()))


def price_change_text(changes: list[dict]) -> str:
    if not changes:
        return ""
    parts = []
    for c in changes:
        d = date.fromisoformat(c["from_date"]).strftime("%-d %b")
        if c["what"] == "standing charge":
            parts.append(f"{c['product']} standing charge {c['old_p']:.2f}p → {c['new_p']:.2f}p/day from {d}")
        elif c["what"] == "unit rates":
            parts.append(f"{c['product']} rates {'/'.join(f'{x:.2f}' for x in c['old_p'])}p → "
                         f"{'/'.join(f'{x:.2f}' for x in c['new_p'])}p from {d}")
        else:
            parts.append(f"{c['product']} {c['what']} {c['old_p']} → {c['new_p']} from {d}")
    return "; ".join(parts)


# --------------------------------------------------------------- app ----
class TariffCompare(hass.Hass if hass else object):

    def initialize(self) -> None:
        self.cfg = {**DEFAULTS, **{k: v for k, v in (self.args or {}).items() if k in DEFAULTS}}
        self.store_path = Path(self.cfg["store_path"])
        self._pending = None
        self._last = None
        st = load_store(self.store_path)
        if st.get("result"):
            self._last = st["result"]
            self._publish_cached({})
        self.run_in(self._run, 20)
        self.run_daily(self._run, self.cfg["run_at"])
        self.run_every(self._publish_cached, f"now+{int(self.cfg['republish_s'])}",
                       int(self.cfg["republish_s"]))
        for ent in (self.cfg["import_meter"], self.cfg["export_meter"]):
            self.listen_state(self._meter_changed, ent, attribute="latest_consumption_timestamp")
        self.log("tariff_compare loaded (daily %s, rolling %s days)" % (self.cfg["run_at"], self.cfg["days"]))

    # ----- triggers
    def _meter_changed(self, entity, attribute, old, new, kwargs) -> None:
        if new == old:
            return
        if self._pending is not None:
            try:
                self.cancel_timer(self._pending)
            except Exception:
                pass
        self._pending = self.run_in(self._run, 600)

    def _publish_cached(self, kwargs) -> None:
        if not self._last:
            return
        res = self._last
        upd = core.parse_ts(res.get("computed_at")) or datetime.now(UTC)
        for ent, (state, attrs) in build_states(res, upd).items():
            self.set_state(ent, state=state, attributes=attrs, replace=True)

    # ----- the job
    def _history(self, entity: str, start: datetime, end: datetime) -> list:
        # The meter sensors change mostly in attributes (one day per state);
        # HA's REST history drops attribute-only changes unless
        # significant_changes_only is off. AppDaemon 4.5 strips False kwargs
        # before the request, so the string "0" is what reaches HA.
        try:
            raw = self.get_history(entity_id=entity, start_time=start, end_time=end,
                                   significant_changes_only="0")
        except TypeError:
            raw = self.get_history(entity_id=entity, start_time=start, end_time=end)
        if isinstance(raw, list) and raw and isinstance(raw[0], list):
            raw = raw[0]
        rows = list(raw or [])
        cur = self.get_state(entity, attribute="all")
        if isinstance(cur, dict):
            rows.append(cur)
        return rows

    def _run(self, kwargs) -> None:
        self._pending = None
        now = datetime.now(UTC)
        try:
            res = self.compute(now)
        except Exception as exc:  # keep the last good figures, say why
            self.log(f"tariff_compare failed: {type(exc).__name__}: {exc}", level="WARNING")
            res = dict(self._last or {"ok": False, "status": "error"})
            res["error"] = f"{type(exc).__name__}: {exc}"[:200]
            if not self._last:
                res["computed_at"] = now.isoformat()
        self._last = res
        self._publish_cached({})

    def compute(self, now: datetime) -> dict:
        st = load_store(self.store_path)
        imp, exp = st["import"], st["export"]
        days = int(self.cfg["days"])
        if imp:
            start = max(imp) - timedelta(days=3)
            start = max(start, now - timedelta(days=int(self.cfg["history_days_cold"])))
        else:
            start = now - timedelta(days=int(self.cfg["history_days_cold"]))
        imp.update(core.merge_history(self._history(self.cfg["import_meter"], start, now)))
        exp.update(core.merge_history(self._history(self.cfg["export_meter"], start, now)))

        bf = None
        if self.cfg.get("backfill"):
            bf = backfill.check(Path(self.cfg["backfill_store"]), imp, exp, now, days,
                                key_path=self.cfg["backfill_key_path"],
                                keep_days=int(self.cfg["keep_days"]))
            if bf["status"] in ("error", "filled"):
                self.log(f"tariff_compare backfill {bf['status']} days={bf['fetched_days']} {bf['error'] or ''}",
                         level="WARNING" if bf["error"] else "INFO")
        win = core.choose_window(imp, exp, days)
        products = {
            "agile_import": self.cfg["agile_import_product"],
            "agile_export": self.cfg["agile_export_product"],
            "flux_import": self.cfg["flux_import_product"],
            "flux_export": self.cfg["flux_export_product"],
        }
        if self.cfg.get("cosy_import_product"):
            products["cosy_import"] = self.cfg["cosy_import_product"]
        if products["agile_import"] == "auto":
            products["agile_import"] = resolve_agile_import()
        if win is None:
            res = core.compare(imp, exp, {}, days=days, now=now)
        else:
            ws = core.day_slots(win[0])[0]
            we = core.day_slots(win[1])[-1] + core.HH
            books = fetch_books(products, self.cfg["region"], ws, we)
            sw = self.cfg.get("strategy_switch_date")
            res = core.compare(imp, exp, books, days=days,
                               min_completeness_pct=float(self.cfg["min_completeness_pct"]),
                               strategy_switch=date.fromisoformat(sw) if sw else None, now=now)
        region = self.cfg["region"]
        res["products"] = {
            "agile": [tariff_code(products["agile_import"], region), tariff_code(products["agile_export"], region)],
            "flux": [tariff_code(products["flux_import"], region), tariff_code(products["flux_export"], region)],
        }
        if products.get("cosy_import"):
            res["products"]["cosy"] = [tariff_code(products["cosy_import"], region),
                                       tariff_code(products["agile_export"], region)]
        res["computed_at"] = now.isoformat()
        if bf is not None:
            res["backfill"] = {"status": bf["status"], "fetched_days": bf["fetched_days"], "error": bf["error"]}
        save_store(self.store_path, imp, exp, res, int(self.cfg["keep_days"]), now)
        self.log("tariff_compare %s %s..%s agile £%s flux £%s cosy £%s complete %s%% missing days %s" % (
            res.get("status"), res.get("window_start"), res.get("window_end"),
            (res.get("agile") or {}).get("net_gbp"), (res.get("flux") or {}).get("net_gbp"),
            (res.get("cosy") or {}).get("net_gbp"),
            res.get("completeness_pct"), res.get("missing_days") or "none"))
        return res
