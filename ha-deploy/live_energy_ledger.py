"""Permanent half-hour ledger for inverter energy, tariff prices, and Octopus costs.

Home Assistant keeps raw history for about ten days and permanent statistics
only by the hour. This file is the years-long record: one row per Europe/London
half hour. Inverter figures are the change in the lifetime counters over that
slot. Prices come from the published day-rate events of whatever import and
export tariff is in force (Agile until 19 Oct 2026, Flux import from 20 Oct;
the agile_* column names are historical). Meter kWh and
pounds are filled in when Octopus publishes the previous day's charges.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import appdaemon.plugins.hass.hassapi as hass
except ImportError:  # local check without AppDaemon
    hass = None

TZ = ZoneInfo("Europe/London")
DB_NAME = "energy_ledger.sqlite"

PV = "sensor.solarsynkv3_0000000000_pv_etotal"
GRID_OUT = "sensor.solarsynkv3_0000000000_grid_etotal_to"
GRID_IN = "sensor.solarsynkv3_0000000000_grid_etotal_from"
LOAD = "sensor.solarsynkv3_0000000000_load_total_used"
IMPORT_RATES = "event.octopus_energy_electricity_00x0000000_1000000000001_current_day_rates"
EXPORT_RATES = "event.octopus_energy_electricity_00x0000000_1000000000002_export_current_day_rates"
IMPORT_COST = "sensor.octopus_energy_electricity_00x0000000_1000000000001_previous_accumulative_cost"
EXPORT_COST = "sensor.octopus_energy_electricity_00x0000000_1000000000002_export_previous_accumulative_cost"
STATUS = "sensor.energy_half_hour_ledger"
VALUE = "sensor.solar_install_value"
# Closed reconstruction through 4 Oct 2026. Ledger rows before 5 Oct are not added again.
HISTORIC_THROUGH = "2026-10-05T00:00:00+01:00"
# Illustrative reconstructed totals for tests and empty-ledger display, not a real bill.
HISTORIC_AVOIDED_GBP = 440.00
HISTORIC_EXPORT_GBP = 105.00
# (YYYY-MM, reconstructed £). October 2026 here is 1–4 Oct only; the half-hours
# from 5 Oct are added to it, so each month is one row.
HISTORIC_MONTHS = (
    ("2026-04", 60.00),
    ("2026-05", 90.00),
    ("2026-06", 85.00),
    ("2026-07", 100.00),
    ("2026-08", 110.00),
    ("2026-09", 90.00),
    ("2026-10", 10.00),
)
FIRST_YEAR = 2026
MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def month_label(key: str) -> str:
    """'2026-11' -> 'November'; from 2027 on the year is added ('April 2027')."""
    year, month = int(key[:4]), int(key[5:7])
    name = MONTH_NAMES[month - 1]
    return name if year == FIRST_YEAR else f"{name} {year}"


def floor_half_hour(now: datetime) -> datetime:
    local = now.astimezone(TZ).replace(second=0, microsecond=0)
    return local.replace(minute=0 if local.minute < 30 else 30)


def _num(value) -> float | None:
    try:
        if value is None or value in ("unknown", "unavailable", ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _delta(now: float | None, then: float | None) -> float | None:
    if now is None or then is None:
        return None
    change = now - then
    if change < -0.05:
        return None
    return round(max(0.0, change), 3)


def ensure_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS slot (
                start TEXT PRIMARY KEY,
                pv_kwh REAL,
                export_kwh REAL,
                grid_import_kwh REAL,
                load_kwh REAL,
                agile_import_gbp REAL,
                agile_export_gbp REAL,
                meter_import_kwh REAL,
                meter_import_gbp REAL,
                meter_import_rate REAL,
                meter_export_kwh REAL,
                meter_export_gbp REAL,
                meter_export_rate REAL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS cursor (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                slot_start TEXT,
                pv REAL,
                export_kwh REAL,
                grid_import REAL,
                load_kwh REAL
            )
            """
        )


def upsert_slot(path: Path, start: str, fields: dict) -> None:
    clean = {k: v for k, v in fields.items() if v is not None}
    if not clean:
        return
    cols = ["start", *clean.keys()]
    ensure_db(path)
    with sqlite3.connect(path) as db:
        db.execute(
            f"INSERT OR IGNORE INTO slot ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [start, *clean.values()],
        )
        assigns = ", ".join(f"{k} = COALESCE(?, {k})" for k in clean)
        db.execute(
            f"UPDATE slot SET {assigns} WHERE start = ?",
            [*clean.values(), start],
        )


def read_cursor(path: Path) -> dict | None:
    if not path.is_file():
        return None
    with sqlite3.connect(path) as db:
        row = db.execute(
            "SELECT slot_start, pv, export_kwh, grid_import, load_kwh FROM cursor WHERE id = 1"
        ).fetchone()
    if row is None:
        return None
    return {
        "slot_start": row[0],
        "pv": row[1],
        "export_kwh": row[2],
        "grid_import": row[3],
        "load_kwh": row[4],
    }


def write_cursor(path: Path, slot_start: str, totals: dict) -> None:
    ensure_db(path)
    with sqlite3.connect(path) as db:
        db.execute(
            """
            INSERT INTO cursor (id, slot_start, pv, export_kwh, grid_import, load_kwh)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                slot_start = excluded.slot_start,
                pv = excluded.pv,
                export_kwh = excluded.export_kwh,
                grid_import = excluded.grid_import,
                load_kwh = excluded.load_kwh
            """,
            [
                slot_start,
                totals.get("pv"),
                totals.get("export_kwh"),
                totals.get("grid_import"),
                totals.get("load_kwh"),
            ],
        )


def slot_count(path: Path) -> tuple[int, int, str | None]:
    if not path.is_file():
        return 0, 0, None
    with sqlite3.connect(path) as db:
        total = db.execute("SELECT COUNT(*) FROM slot").fetchone()[0]
        settled = db.execute(
            "SELECT COUNT(*) FROM slot WHERE meter_import_gbp IS NOT NULL OR meter_export_gbp IS NOT NULL"
        ).fetchone()[0]
        last = db.execute("SELECT MAX(start) FROM slot").fetchone()[0]
    return int(total), int(settled), last


def install_value(path: Path) -> dict:
    """Bill avoided against buying every unit from the grid, plus export income.

    From 5 Oct 2026 a half-hour is house use times that slot's import price,
    minus grid import times that price, plus export times the export price.
    The price is the one Octopus billed (meter rate) once published, else the
    tariff's published rate for the slot, so Agile and Flux days are each
    priced at the tariff in force. A cheap charge is a cost in its own slot
    and a saving when that energy serves the house later. Months through
    4 Oct stay the reconstructed solar self-use plus export; those months
    have no half-hour house and import split. Each calendar month is one row
    (October = 1–4 Oct reconstructed + half-hours from 5 Oct); a new month
    gets its row from its first priced half-hour.
    """
    avoided = HISTORIC_AVOIDED_GBP
    export_gbp = HISTORIC_EXPORT_GBP
    pv = export_kwh = self_kwh = load_kwh = grid_kwh = 0.0
    priced = 0
    by_month = {key: float(gbp) for key, gbp in HISTORIC_MONTHS}
    if path.is_file():
        with sqlite3.connect(path) as db:
            rows = db.execute(
                """
                SELECT start, pv_kwh, export_kwh, grid_import_kwh, load_kwh,
                       COALESCE(meter_import_rate, agile_import_gbp),
                       COALESCE(meter_export_rate, agile_export_gbp)
                FROM slot
                WHERE start >= ?
                  AND load_kwh IS NOT NULL
                  AND grid_import_kwh IS NOT NULL
                ORDER BY start
                """,
                (HISTORIC_THROUGH,),
            ).fetchall()
        for start, pv_kwh, exp, grid, load, imp_rate, exp_rate in rows:
            pv_v = float(pv_kwh or 0.0)
            exp_v = float(exp or 0.0)
            grid_v = float(grid or 0.0)
            load_v = float(load or 0.0)
            pv += pv_v
            export_kwh += exp_v
            load_kwh += load_v
            grid_kwh += grid_v
            self_kwh += max(0.0, pv_v - exp_v)
            slot_gbp = 0.0
            if imp_rate is not None:
                slot_gbp += (load_v - grid_v) * float(imp_rate)
                avoided += (load_v - grid_v) * float(imp_rate)
                priced += 1
            if exp_rate is not None and exp_v > 0:
                slot_gbp += exp_v * float(exp_rate)
                export_gbp += exp_v * float(exp_rate)
            key = str(start)[:7]  # start is local Europe/London ISO
            by_month[key] = by_month.get(key, 0.0) + slot_gbp
    months = [
        {"month": month_label(key), "key": key, "gbp": round(gbp, 2)}
        for key, gbp in sorted(by_month.items())
    ]
    lines = [
        "| Month | Solar value |",
        "| --- | ---: |",
    ]
    for row in months:
        lines.append(f"| {row['month']} | £{row['gbp']:.2f} |")
    total = round(avoided + export_gbp, 2)
    return {
        "total_gbp": total,
        "avoided_gbp": round(avoided, 2),
        "export_gbp": round(export_gbp, 2),
        "ledger_pv_kwh": round(pv, 3),
        "ledger_export_kwh": round(export_kwh, 3),
        "ledger_self_kwh": round(self_kwh, 3),
        "ledger_load_kwh": round(load_kwh, 3),
        "ledger_grid_import_kwh": round(grid_kwh, 3),
        "priced_slots": priced,
        "months": months,
        "table_md": "\n".join(lines),
    }


def _rate_rows(attributes: dict | None) -> list[dict]:
    rates = (attributes or {}).get("rates") or []
    out = []
    for row in rates:
        if not isinstance(row, dict):
            continue
        start = row.get("start")
        value = _num(row.get("value_inc_vat"))
        if start and value is not None:
            out.append({"start": str(start), "gbp": value})
    return out


def _charge_rows(attributes: dict | None) -> list[dict]:
    charges = (attributes or {}).get("charges") or []
    out = []
    for row in charges:
        if not isinstance(row, dict) or not row.get("start"):
            continue
        out.append(
            {
                "start": str(row["start"]),
                "kwh": _num(row.get("consumption")),
                "gbp": _num(row.get("cost")),
                "rate": _num(row.get("rate")),
            }
        )
    return out


class EnergyLedger(hass.Hass if hass else object):
    """Append one half-hour row and keep it after the recorder purge."""

    def initialize(self) -> None:
        self.db_path = Path(__file__).resolve().parent / DB_NAME
        ensure_db(self.db_path)
        self._capture_prices()
        self._capture_published_costs()
        self._publish()
        nxt = floor_half_hour(self.datetime()) + timedelta(minutes=30)
        self.run_every(self._tick, nxt, 30 * 60)
        self.log(f"energy ledger ready at {self.db_path}")

    def _tick(self, kwargs) -> None:
        self._close_slot()
        self._capture_prices()
        self._capture_published_costs()
        self._publish()

    def _totals(self) -> dict:
        return {
            "pv": _num(self.get_state(PV)),
            "export_kwh": _num(self.get_state(GRID_OUT)),
            "grid_import": _num(self.get_state(GRID_IN)),
            "load_kwh": _num(self.get_state(LOAD)),
        }

    def _close_slot(self) -> None:
        boundary = floor_half_hour(self.datetime())
        totals = self._totals()
        previous = read_cursor(self.db_path)
        if previous is None:
            write_cursor(self.db_path, boundary.isoformat(), totals)
            self.log("energy ledger baseline stored; the first closed slot is the next one")
            return
        start = previous["slot_start"]
        if start == boundary.isoformat():
            return
        upsert_slot(
            self.db_path,
            start,
            {
                "pv_kwh": _delta(totals["pv"], previous["pv"]),
                "export_kwh": _delta(totals["export_kwh"], previous["export_kwh"]),
                "grid_import_kwh": _delta(totals["grid_import"], previous["grid_import"]),
                "load_kwh": _delta(totals["load_kwh"], previous["load_kwh"]),
            },
        )
        write_cursor(self.db_path, boundary.isoformat(), totals)

    def _capture_prices(self) -> None:
        import_state = self.get_state(IMPORT_RATES, attribute="all") or {}
        export_state = self.get_state(EXPORT_RATES, attribute="all") or {}
        import_attrs = import_state.get("attributes") if isinstance(import_state, dict) else None
        export_attrs = export_state.get("attributes") if isinstance(export_state, dict) else None
        for row in _rate_rows(import_attrs):
            upsert_slot(self.db_path, row["start"], {"agile_import_gbp": row["gbp"]})
        for row in _rate_rows(export_attrs):
            upsert_slot(self.db_path, row["start"], {"agile_export_gbp": row["gbp"]})

    def _capture_published_costs(self) -> None:
        for entity, prefix in ((IMPORT_COST, "meter_import"), (EXPORT_COST, "meter_export")):
            state = self.get_state(entity, attribute="all") or {}
            attrs = state.get("attributes") if isinstance(state, dict) else None
            for row in _charge_rows(attrs):
                upsert_slot(
                    self.db_path,
                    row["start"],
                    {
                        f"{prefix}_kwh": row["kwh"],
                        f"{prefix}_gbp": row["gbp"],
                        f"{prefix}_rate": row["rate"],
                    },
                )

    def _publish(self) -> None:
        total, settled, last = slot_count(self.db_path)
        self.set_state(
            STATUS,
            state=total,
            attributes={
                "friendly_name": "Energy half-hour ledger",
                "unit_of_measurement": "slots",
                "settled_slots": settled,
                "last_start": last,
                "db_path": str(self.db_path),
                "icon": "mdi:database-clock",
            },
        )
        value = install_value(self.db_path)
        self.set_state(
            VALUE,
            state=value["total_gbp"],
            attributes={
                "friendly_name": "Solar value since 1 Apr 2026",
                "unit_of_measurement": "GBP",
                "device_class": "monetary",
                "state_class": "total",
                "avoided_gbp": value["avoided_gbp"],
                "export_gbp": value["export_gbp"],
                "ledger_self_kwh": value["ledger_self_kwh"],
                "ledger_load_kwh": value["ledger_load_kwh"],
                "ledger_grid_import_kwh": value["ledger_grid_import_kwh"],
                "priced_slots": value["priced_slots"],
                "months": value["months"],
                "table_md": value["table_md"],
                "icon": "mdi:solar-power",
            },
        )


def _self_check() -> None:
    import tempfile

    folder = Path(tempfile.mkdtemp())
    path = folder / DB_NAME
    ensure_db(path)
    write_cursor(path, "2026-10-04T12:00:00+01:00", {"pv": 10, "export_kwh": 1, "grid_import": 2, "load_kwh": 3})
    upsert_slot(path, "2026-10-04T12:00:00+01:00", {"pv_kwh": _delta(10.4, 10.0), "agile_import_gbp": 0.071})
    upsert_slot(path, "2026-10-04T12:00:00+01:00", {"meter_import_kwh": 0.2, "meter_import_gbp": 0.014})
    assert _delta(9.0, 10.0) is None
    total, settled, last = slot_count(path)
    assert total == 1 and settled == 1 and last.startswith("2026-10-04T12:00")
    assert floor_half_hour(datetime(2026, 10, 4, 12, 17, tzinfo=TZ)).minute == 0
    assert len(_charge_rows({"charges": [{"start": "a", "consumption": 1, "cost": 0.2, "rate": 0.2}]})) == 1
    before = install_value(path)["total_gbp"]
    upsert_slot(
        path,
        "2026-10-05T12:00:00+01:00",
        {
            "pv_kwh": 2.0,
            "export_kwh": 0.5,
            "load_kwh": 3.0,
            "grid_import_kwh": 1.0,
            "agile_import_gbp": 0.20,
            "agile_export_gbp": 0.10,
        },
    )
    upsert_slot(
        path,
        "2026-10-05T00:30:00+01:00",
        {"load_kwh": 0.2, "grid_import_kwh": 2.0, "agile_import_gbp": 0.07, "pv_kwh": 0.0, "export_kwh": 0.0},
    )
    after = install_value(path)
    assert before == round(HISTORIC_AVOIDED_GBP + HISTORIC_EXPORT_GBP, 2)
    # Noon: 3 kWh used, 1 kWh bought, at 20p. Charge slot: bought 1.8 kWh extra at 7p.
    assert after["avoided_gbp"] == round(HISTORIC_AVOIDED_GBP + (3.0 - 1.0) * 0.20 + (0.2 - 2.0) * 0.07, 2)
    assert after["export_gbp"] == round(HISTORIC_EXPORT_GBP + 0.5 * 0.10, 2)
    october = [m for m in after["months"] if m["key"] == "2026-10"]
    assert len(october) == 1 and october[0]["month"] == "October"
    oct_seed = next(gbp for key, gbp in HISTORIC_MONTHS if key == "2026-10")
    assert october[0]["gbp"] == round(oct_seed + 2.0 * 0.20 + 0.5 * 0.10 + (0.2 - 2.0) * 0.07, 2)
    # A November slot makes its own row; billed meter rate wins over the published rate.
    upsert_slot(
        path,
        "2026-11-01T12:00:00+00:00",
        {"load_kwh": 1.0, "grid_import_kwh": 0.0, "agile_import_gbp": 0.27, "meter_import_rate": 0.2706,
         "pv_kwh": 1.0, "export_kwh": 0.0},
    )
    nov = install_value(path)["months"][-1]
    assert nov == {"month": "November", "key": "2026-11", "gbp": 0.27}
    assert month_label("2027-04") == "April 2027"
    assert sum(m["gbp"] for m in install_value(path)["months"]) == pytest_approx(install_value(path)["total_gbp"])
    print("ok")


def pytest_approx(value: float) -> object:
    class _A:
        def __eq__(self, other):
            return abs(other - value) < 0.02
    return _A()


if __name__ == "__main__":
    _self_check()
