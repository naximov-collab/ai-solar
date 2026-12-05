import json
import time as _time
from pathlib import Path
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import appdaemon.plugins.hass.hassapi as hass

from ai_solar.packager import (
    _f,
    build_battery_context,
    build_context_v1,
    build_history_signals,
    build_pv_horizon,
    build_pv_pack,
    compute_tomorrow_refill,
    derive_inverter_power,
    elapsed_today,
    export_opportunity_gate,
    parse_ha_float,
    parse_octopus_rates,
    remaining_today,
    resolve_battery_reading,
    site_pv_bias,
    solcast_mean_dampen_factor,
    SOC_NEAR_EMPTY_PCT,
)
from ai_solar.surplus import (
    apply_d19_d25_to_surplus,
    apply_holiday_load,
    armed_charge_window_now,
    armed_export_window_now,
    build_surplus_economics,
    compute_pv_balance,
    daily_peaks_from_history,
    daily_peaks_from_statistics,
    evaluate_horizon_deficit_hold,
    evaluate_negative_arbitrage,
    extra_live_window_skip_reason,
    extra_soc_skip_reason,
    clamp_hard_min_soc_pct,
    drain_until_refill_starts_kwh,
    holiday_days_in_window,
    live_agile_peak_import_gbp,
    import_rates_by_day_from_history,
    daily_mean_from_statistics,
    forecast_day_mean_c,
    guest_day_map,
    schedule_guest_vector,
    on_fraction_by_day,
    parse_guest_stays,
    merge_daily_peaks,
    outdoor_c_from_forecast,
    parse_holiday_datetime,
    slot_series_from_history,
    ufh_kwh_per_hh,
)
try:
    from ai_solar.v2 import control_resumed, run_v2_plan
except ImportError:  # tests / local load
    from v2 import control_resumed, run_v2_plan  # type: ignore
from ai_solar.forecast_accuracy import (
    apply_load_accuracy_scale,
    apply_pv_accuracy_scale,
    hourly_kwh_by_day,
    known_holiday_days,
    load_ledger,
    mark_holiday_days,
    record_forecasts,
    refresh_accuracy,
    save_ledger,
    sensor_payload as accuracy_sensor_payload,
)

TZ = ZoneInfo("Europe/London")


EXTRA_DEBOUNCE_S = 600
EXTRA_COALESCE_S = 20
SOC_EXTRA_PP = 5.0
COVER_SOC_EXTRA_PP = 2.0
BMS_SOC_EXTRA_PP = 1.0
BMS_NEAR_SOC_PCT = 23.0
SOLCAST_EXTRA_KWH = 2.0
SOLCAST_REMAINING_EXTRA_KWH = 1.0
AGILE_MIN_SLOTS = 12

# --- recorder / LTS history cache ---
# Extras re-fetch the same expensive recorder windows within minutes.
# 30 min is mid-band (15–60): cuts repeat extras without going stale overnight.
# primary_daily / midnight_arm flush so those runs always hit recorder fresh.
HISTORY_CACHE_TTL_S = 30 * 60
SOC_STARTUP_RETRY_S = 30
SOC_STARTUP_MAX_RETRIES = 8


def _hist_cache_key_entity(entity_id: str, days: int) -> tuple:
    return ("hist", str(entity_id or ""), int(days))


def _hist_cache_key_lts(statistic_id: str, days: int, types) -> tuple:
    type_key = tuple(sorted(str(t) for t in (types or ("change", "state"))))
    return ("lts", str(statistic_id or ""), int(days), type_key)


def _hist_cache_lookup_v2(
    cache: dict,
    key: tuple,
    now_mono: float,
    ttl_s: float = HISTORY_CACHE_TTL_S,
    empty_ttl_s: float = 5 * 60,
):
    """Empty recorder results cache for empty_ttl_s (F-24)."""
    if not isinstance(cache, dict):
        return None
    ent = cache.get(key)
    if not ent:
        return None
    try:
        ts, rows = ent
        age = float(now_mono) - float(ts)
    except (TypeError, ValueError):
        cache.pop(key, None)
        return None
    if not isinstance(rows, list):
        cache.pop(key, None)
        return None
    ttl = empty_ttl_s if not rows else ttl_s
    if age > float(ttl) or age < 0:
        cache.pop(key, None)
        return None
    return list(rows)


def _hist_cache_store_v2(
    cache: dict, key: tuple, rows: list, now_mono: float
) -> None:
    if not isinstance(cache, dict):
        return
    cache[key] = (float(now_mono), list(rows or []))


# --- end recorder / LTS history cache ---

# --- schedule gates ---
def tomorrow_sides_present(
    import_slots, export_slots, min_slots: int = AGILE_MIN_SLOTS
) -> tuple[bool, bool, bool]:
    """Tomorrow Agile is complete only when both import and export exist."""
    has_imp = len(import_slots or []) >= int(min_slots)
    has_exp = len(export_slots or []) >= int(min_slots)
    return has_imp, has_exp, has_imp and has_exp


def seconds_until_todays_primary(now: datetime, primary: time) -> float:
    """Seconds until today's primary clock. Negative if it has already passed."""
    target = now.replace(
        hour=primary.hour, minute=primary.minute, second=0, microsecond=0
    )
    return (target - now).total_seconds()


def extra_defer_to_primary(
    secs_until_primary: float, debounce_s: float = EXTRA_DEBOUNCE_S
) -> bool:
    """True when an extra would land in the 16:05 window — drop it."""
    return 0 < float(secs_until_primary) <= float(debounce_s)


def agile_extra_skip_reason(
    *,
    both_complete: bool,
    last_plan_complete: bool,
    secs_until_primary: float,
    plan_busy: bool = False,
) -> str | None:
    """Why not to extra_agile, or None to run. 16:05 is the Agile-complete run."""
    if plan_busy:
        return "plan_busy"
    if not both_complete:
        return "waiting_for_both_sides"
    if last_plan_complete:
        return "already_complete"
    if float(secs_until_primary) > 0:
        return "before_primary"
    return None


# --- end schedule gates ---


class AiSolarPlanner(hass.Hass):
    """AI Solar Phase 1 — plan only; never writes inverter settings."""

    ENTITY_SOC = "sensor.solarsynkv3_0000000000_battery_soc"
    ENTITY_ENERGY = "sensor.battery_soc_kwh"
    ENTITY_AH = "sensor.solarsynkv3_0000000000_battery_capacity"
    ENTITY_LOAD = "sensor.solarsynkv3_0000000000_load_or_eps_power"
    ENTITY_LOAD_DAILY = "sensor.solarsynkv3_0000000000_load_daily_used"
    # Lifetime total — LTS daily *change* is best multi-month house load series
    ENTITY_LOAD_TOTAL = "sensor.solarsynkv3_0000000000_load_total_used"
    # Core Spec §4.1 — inverter-derived P (no fixed 5 kW)
    ENTITY_BATT_V = "sensor.solarsynkv3_0000000000_battery_voltage"
    ENTITY_I_CHG = "sensor.solarsynkv3_0000000000_batterymaxcurrentcharge"
    ENTITY_I_DIS = "sensor.solarsynkv3_0000000000_batterymaxcurrentdischarge"
    ENTITY_PV_MAX = "sensor.solarsynkv3_0000000000_pvmaxlimit"
    ENTITY_SELL_MAX = "sensor.solarsynkv3_0000000000_solarmaxsellpower"
    ENTITY_IMPORT_NOW = (
        "sensor.octopus_energy_electricity_00x0000000_1000000000001_current_rate"
    )
    ENTITY_OUTDOOR = "sensor.met_office_home_temperature"
    # Annexe guests: dated stays text (check-in>check-out;...) and the manual toggle
    ENTITY_GUEST_STAYS = "input_text.annexe_guest_stays"
    ENTITY_GUESTS_IN = "input_boolean.annexe_guests_in"
    ENTITY_ANNEXE_CONTROL = "sensor.annexe_control"
    ENTITY_WEATHER = "weather.met_office_home"
    ENTITY_UFH_CLIMATE = "climate.kitchen_kitchen"
    ENTITY_EXPORT_NOW = (
        "sensor.octopus_energy_electricity_00x0000000_1000000000002_export_current_rate"
    )
    ENTITY_EXPORT_RATES = (
        "event.octopus_energy_electricity_00x0000000_1000000000002_export_current_day_rates"
    )
    ENTITY_EXPORT_TOMORROW = (
        "event.octopus_energy_electricity_00x0000000_1000000000002_export_next_day_rates"
    )
    ENTITY_IMPORT_TOMORROW = (
        "event.octopus_energy_electricity_00x0000000_1000000000001_next_day_rates"
    )
    ENTITY_IMPORT_TODAY = (
        "event.octopus_energy_electricity_00x0000000_1000000000001_current_day_rates"
    )
    ENTITY_SOLCAST_TODAY = "sensor.solcast_pv_forecast_forecast_today"
    ENTITY_SOLCAST_TOMORROW = "sensor.solcast_pv_forecast_forecast_tomorrow"
    ENTITY_SOLCAST_REMAINING = "sensor.solcast_pv_forecast_forecast_remaining_today"
    # Solcast day 3..7 (day+2 .. day+6) — disabled by default in the integration
    ENTITY_SOLCAST_DAYS = {
        2: "sensor.solcast_pv_forecast_forecast_day_3",
        3: "sensor.solcast_pv_forecast_forecast_day_4",
        4: "sensor.solcast_pv_forecast_forecast_day_5",
        5: "sensor.solcast_pv_forecast_forecast_day_6",
        6: "sensor.solcast_pv_forecast_forecast_day_7",
    }
    ENTITY_PV_ETODAY = "sensor.solarsynkv3_0000000000_pv_etoday"
    ENTITY_PV_ETOTAL = "sensor.solarsynkv3_0000000000_pv_etotal"
    ENTITY_GRID_FROM = "sensor.solarsynkv3_0000000000_grid_etotal_from"
    ENTITY_GRID_TO = "sensor.solarsynkv3_0000000000_grid_etotal_to"
    ENTITY_BATT_ETODAY_CHG = "sensor.solarsynkv3_0000000000_battery_etoday_charge"
    ENTITY_BATT_ETODAY_DIS = "sensor.solarsynkv3_0000000000_battery_etoday_discharge"
    ENTITY_BATT_ETOTAL_CHG = "sensor.solarsynkv3_0000000000_battery_etotal_charge"
    ENTITY_BATT_ETOTAL_DIS = "sensor.solarsynkv3_0000000000_battery_etotal_discharge"
    ENTITY_RUN_NOW = "input_button.ai_solar_run_now"
    ENTITY_PRIMARY_TIME = "input_datetime.ai_solar_primary_run_time"
    ENTITY_RETRY_UNTIL = "input_datetime.ai_solar_retry_until_time"
    ENTITY_HOLIDAY = "input_boolean.ai_solar_holiday_mode"
    ENTITY_HOLIDAY_FROM = "input_datetime.ai_solar_holiday_from"
    ENTITY_HOLIDAY_TO = "input_datetime.ai_solar_holiday_to"
    def initialize(self):
        self.log("AI Solar planner loaded (schedule + sensors)")
        self._last_performance_review = {}
        self._last_forecast_accuracy = {}
        self._last_plan_mono = 0.0
        self._last_plan_soc = None
        self._last_good_soc = None
        self._last_good_energy = None
        self._last_good_soc_mono = None
        self._soc_retry_count = 0
        self._last_plan_solcast_tom = None
        self._last_plan_agile_complete = False
        self._last_weather_bridge = False
        self._last_cover_ok = True
        self._last_plan_solcast_rem = None
        self._extra_timer = None
        self._extra_pending = None
        # F-05 rate retry. Writer timers own charge and sell arming.
        self._retry_timer = None
        self._v2_retry_step = 0
        self._v2_last_fingerprint = None
        self._v2_arm_timer = None
        self._v2_end_timer = None
        self._v2_end_charge_timer = None
        self._v2_end_sell_timer = None
        self._v2_restamp_timer = None
        self._v2_watchdog = None
        self._v2_sync = None
        self._v2_last_intent = None
        self._plan_busy = False
        self._primary_queued = False
        self._history_cache: dict = {}
        self._hydrate_last_good_soc()
        self.listen_state(self._on_run_now_state, self.ENTITY_RUN_NOW)
        self.listen_state(self._on_soc_extra, self.ENTITY_SOC)
        self.listen_state(self._on_solcast_extra, self.ENTITY_SOLCAST_TOMORROW)
        self.listen_state(self._on_solcast_remaining_extra, self.ENTITY_SOLCAST_REMAINING)
        self.listen_state(self._on_agile_extra, self.ENTITY_IMPORT_TOMORROW)
        self.listen_state(self._on_agile_extra, self.ENTITY_EXPORT_TOMORROW)
        self.listen_state(self._on_holiday_extra, self.ENTITY_HOLIDAY)
        self.listen_state(self._on_holiday_extra, self.ENTITY_HOLIDAY_FROM)
        self.listen_state(self._on_holiday_extra, self.ENTITY_HOLIDAY_TO)
        # Off writes nothing. Off → on recalculates, then the writer sends.
        self.listen_state(
            self._on_control_resume, "input_boolean.ai_solar_planner_enabled"
        )
        self.listen_state(
            self._on_control_resume,
            "input_boolean.ai_solar_inverter_control_enabled",
        )
        self._schedule_primary()
        self.run_daily(self._run_plan_cb, time(6, 30), trigger="extra_solcast_morning")
        self.log("scheduled Solcast remaining-today refresh at 06:30 Europe/London")
        # 00:05 replans. Writer timers arm a reserved charge; this run is
        # the midnight replan those timers do not replace.
        self.run_daily(self._arm_pending_charge_cb, time(0, 5))
        self.run_in(self._run_plan_cb, 2, trigger="startup")
        try:
            from ai_solar.v2 import ensure_sync_tick
        except ImportError:
            from live_v2 import ensure_sync_tick
        try:
            ensure_sync_tick(self)
        except Exception as e:
            self.log(f"v2 c16 sync init skipped: {e}", level="WARNING")

    def _parse_hhmm(self, entity_id: str, default: time) -> time:
        raw = self.get_state(entity_id) or ""
        try:
            parts = str(raw).split(":")
            return time(int(parts[0]), int(parts[1]))
        except (ValueError, IndexError):
            return default

    def _schedule_primary(self):
        t = self._parse_hhmm(self.ENTITY_PRIMARY_TIME, time(16, 5))
        self.run_daily(self._run_plan_cb, t, trigger="primary_daily")
        self.log(f"scheduled primary daily at {t.isoformat()} Europe/London")

    def _live_window_extra_skip(self) -> str | None:
        skip = extra_live_window_skip_reason(
            in_export_window=self._in_armed_export_window(),
            in_charge_window=self._in_armed_charge_window(),
            charge_pending_today=False,
        )
        if skip == "in_charge_window" and self._backup_replan_open():
            return None  # running Flux top-up: raise-only replans until 15:55
        return skip

    def _backup_replan_open(self) -> bool:
        try:
            try:
                from ai_solar import v2 as _v2m, writer as _wm
            except ImportError:
                import live_v2 as _v2m, live_writer as _wm
            fn = getattr(_v2m, "backup_replan_open", None)
            return bool(fn and fn(_wm.load_state(), datetime.now(TZ)))
        except Exception:
            return False

    def _on_holiday_extra(self, entity, attribute, old, new, kwargs):
        if new in (None, old, "unknown", "unavailable"):
            return
        skip = self._live_window_extra_skip()
        if skip:
            self.log(f"extra_holiday skipped reason={skip}")
            return
        self._request_extra_plan("extra_holiday")

    def _holiday_window(self):
        enabled = str(self.get_state(self.ENTITY_HOLIDAY) or "").lower() == "on"
        start = parse_holiday_datetime(
            self.get_state(self.ENTITY_HOLIDAY_FROM), TZ
        )
        end = parse_holiday_datetime(self.get_state(self.ENTITY_HOLIDAY_TO), TZ)
        if start is not None and end is not None and end < start:
            start, end = end, start
        return enabled, start, end

    def _on_control_resume(self, entity, attribute, old, new, kwargs):
        """Planner or Send commands off → on: recalculate, then send."""
        if not control_resumed(old, new):
            return
        self.log(f"control resume: {entity} {old} -> {new}")
        self.run_plan(trigger="resume")

    def _hold_inverter_writes(self) -> None:
        """Block mailbox automations until this plan has replaced the helpers."""
        try:
            self.call_service(
                "input_text/set_value",
                entity_id="input_text.ai_solar_last_status",
                value="resume|recalculating",
            )
        except Exception as e:
            self.log(f"resume hold failed: {e}", level="WARNING")

    def _release_resume_hold(self) -> None:
        """A published plan replaces the hold. A failed plan leaves it so nothing stale is sent."""
        try:
            cur = str(self.get_state("input_text.ai_solar_last_status") or "")
        except Exception:
            return
        if cur.startswith("resume|"):
            self.log(
                "resume hold left in place — plan did not publish",
                level="WARNING",
            )

    def _on_run_now_state(self, entity, attribute, old, new, kwargs):
        if new not in (None, old, "unknown", "unavailable"):
            self.log(f"run_now state change: {old} -> {new}")
            self.run_plan(trigger="button_state")

    def _primary_clock(self) -> time:
        return self._parse_hhmm(self.ENTITY_PRIMARY_TIME, time(16, 5))

    def _secs_until_primary(self) -> float:
        return seconds_until_todays_primary(datetime.now(TZ), self._primary_clock())

    def _cancel_pending_extra(self, reason: str) -> None:
        pending = self._extra_pending
        handle = self._extra_timer
        self._extra_pending = None
        self._extra_timer = None
        if handle is not None:
            try:
                self.cancel_timer(handle)
            except Exception:
                pass
        if pending or handle is not None:
            self.log(f"extra_plan cancelled trigger={pending} reason={reason}")

    def _request_extra_plan(self, trigger: str) -> None:
        """Coalesce extra policy runs; 10 min debounce after the last plan. No Grok."""
        secs = self._secs_until_primary()
        if extra_defer_to_primary(secs, EXTRA_DEBOUNCE_S):
            self.log(
                f"extra_plan deferred to primary trigger={trigger} "
                f"primary_in_s={secs:.0f}"
            )
            return
        if self._plan_busy:
            self._extra_pending = trigger
            self.log(f"extra_plan stashed (busy) trigger={trigger}")
            return
        self._extra_pending = trigger
        elapsed = _time.monotonic() - float(self._last_plan_mono or 0.0)
        wait = EXTRA_COALESCE_S
        if self._last_plan_mono and elapsed < EXTRA_DEBOUNCE_S:
            wait = max(EXTRA_COALESCE_S, EXTRA_DEBOUNCE_S - elapsed)
        if self._extra_timer is not None:
            return
        self._extra_timer = self.run_in(self._run_extra_cb, wait, trigger=trigger)
        self.log(f"extra_plan scheduled trigger={trigger} wait_s={wait:.0f}")

    def _run_extra_cb(self, kwargs):
        self._extra_timer = None
        trigger = self._extra_pending or (kwargs or {}).get("trigger") or "extra"
        self._extra_pending = None
        skip = self._live_window_extra_skip()
        if skip and trigger != "extra_tail":
            self.log(f"extra_plan skipped at fire trigger={trigger} reason={skip}")
            return
        self.run_plan(trigger=trigger)

    def _on_soc_extra(self, entity, attribute, old, new, kwargs):
        if new in (None, old, "unknown", "unavailable"):
            return
        if self._last_plan_soc is None:
            return
        try:
            soc = float(new)
        except (TypeError, ValueError):
            return
        # Restart glitch: brief 0 after a healthy reading — ignore.
        if soc <= SOC_NEAR_EMPTY_PCT and float(self._last_plan_soc) >= 18.0:
            self.log(
                f"extra_soc skipped reason=soc_zero_after_high "
                f"soc={soc:.1f} last={float(self._last_plan_soc):.1f}"
            )
            return
        delta = abs(soc - float(self._last_plan_soc))
        near_bms = soc <= BMS_NEAR_SOC_PCT
        min_pp = (
            BMS_SOC_EXTRA_PP
            if near_bms
            else (COVER_SOC_EXTRA_PP if self._last_weather_bridge else SOC_EXTRA_PP)
        )
        if delta + 1e-9 < min_pp:
            return
        if (
            not near_bms
            and delta + 1e-9 < SOC_EXTRA_PP
            and not self._last_weather_bridge
        ):
            return
        skip = self._live_window_extra_skip()
        if skip:
            self.log(f"extra_soc skipped reason={skip} soc={soc:.1f}")
            return
        trigger = "extra_soc" if delta + 1e-9 >= SOC_EXTRA_PP else "extra_cover"
        self._request_extra_plan(trigger)

    def _in_armed_export_window(self) -> bool:
        return armed_export_window_now(
            enabled=self.get_state("input_boolean.export_schedule_enabled") == "on",
            valid_date=self.get_state("input_datetime.export_schedule_valid_date"),
            start=self.get_state("input_datetime.export_start_time"),
            end=self.get_state("input_datetime.export_end_time"),
            now=datetime.now(TZ),
        )

    def _in_armed_charge_window(self) -> bool:
        return armed_charge_window_now(
            enabled=self.get_state("input_boolean.force_battery_charge") == "on",
            valid_date=self.get_state("input_datetime.force_grid_charge_valid_date"),
            start=self.get_state("input_datetime.force_grid_charge_start"),
            end=self.get_state("input_datetime.force_grid_charge_end"),
            now=datetime.now(TZ),
        )

    def _on_solcast_extra(self, entity, attribute, old, new, kwargs):
        if new in (None, old, "unknown", "unavailable"):
            return
        if self._last_plan_solcast_tom is None:
            return
        try:
            val = float(new)
        except (TypeError, ValueError):
            return
        if abs(val - float(self._last_plan_solcast_tom)) + 1e-9 < SOLCAST_EXTRA_KWH:
            return
        skip = self._live_window_extra_skip()
        if skip:
            self.log(f"extra_solcast skipped reason={skip}")
            return
        self._request_extra_plan("extra_solcast")

    def _on_solcast_remaining_extra(self, entity, attribute, old, new, kwargs):
        """D29: remaining-today PV miss can flip cover / p10 before tomorrow moves."""
        if new in (None, old, "unknown", "unavailable"):
            return
        if self._last_plan_solcast_rem is None:
            return
        try:
            val = float(new)
        except (TypeError, ValueError):
            return
        if abs(val - float(self._last_plan_solcast_rem)) + 1e-9 < SOLCAST_REMAINING_EXTRA_KWH:
            return
        skip = self._live_window_extra_skip()
        if skip:
            self.log(f"extra_solcast remaining skipped reason={skip}")
            return
        self._request_extra_plan("extra_solcast")

    def _tomorrow_agile_sides(self) -> tuple[bool, bool, bool]:
        imp = parse_octopus_rates(
            self.get_state(self.ENTITY_IMPORT_TOMORROW, attribute="rates")
        )
        exp = parse_octopus_rates(
            self.get_state(self.ENTITY_EXPORT_TOMORROW, attribute="rates")
        )
        return tomorrow_sides_present(imp, exp)

    def _on_agile_extra(self, entity, attribute, old, new, kwargs):
        """Catch-up only: both tomorrow sides in, and 16:05 did not already have them."""
        if new in (None, old, "unknown", "unavailable"):
            return
        has_imp, has_exp, both = self._tomorrow_agile_sides()
        skip = agile_extra_skip_reason(
            both_complete=both,
            last_plan_complete=bool(self._last_plan_agile_complete),
            secs_until_primary=self._secs_until_primary(),
            plan_busy=False,  # busy stashes inside _request_extra_plan
        )
        if skip:
            self.log(
                f"agile extra skipped reason={skip} "
                f"import={has_imp} export={has_exp} entity={entity}"
            )
            return
        live_skip = self._live_window_extra_skip()
        if live_skip:
            self.log(f"agile extra skipped reason={live_skip}")
            return
        self._request_extra_plan("extra_agile")

    def _hydrate_last_good_soc(self) -> None:
        """Recover last-good SOC from plan_summary after AppDaemon restart."""
        try:
            soc = parse_ha_float(
                self.get_state(
                    "sensor.ai_solar_plan_summary", attribute="last_good_soc_pct"
                )
            )
            energy = parse_ha_float(
                self.get_state(
                    "sensor.ai_solar_plan_summary", attribute="last_good_energy_kwh"
                )
            )
            if soc is not None and soc > SOC_NEAR_EMPTY_PCT:
                self._last_good_soc = float(soc)
                self._last_good_soc_mono = _time.monotonic()
                if energy is not None and energy > 0:
                    self._last_good_energy = float(energy)
                self.log(
                    f"soc last_good hydrated from plan_summary "
                    f"soc={soc} energy={energy}"
                )
        except Exception as e:
            self.log(f"soc last_good hydrate failed: {e}", level="WARNING")

    def _schedule_soc_retry(self, trigger: str) -> None:
        if self._soc_retry_count >= SOC_STARTUP_MAX_RETRIES:
            self.log(
                f"soc deferred: giving up after {self._soc_retry_count} retries "
                f"(last trigger={trigger})",
                level="WARNING",
            )
            return
        self._soc_retry_count += 1
        self.log(
            f"soc deferred: retry {self._soc_retry_count}/{SOC_STARTUP_MAX_RETRIES} "
            f"in {SOC_STARTUP_RETRY_S}s"
        )
        self.run_in(
            self._run_plan_cb,
            SOC_STARTUP_RETRY_S,
            trigger=f"soc_retry_{self._soc_retry_count}",
        )

    def _publish_soc_waiting(self, ctx: dict, *, trigger: str, reason: str) -> None:
        """Publish waiting card; do not arm charge/sell from a false empty pack."""
        now = datetime.now(TZ)
        stamp = (
            f"{now.strftime('%A')} {now.day} {now.strftime('%b')} · "
            f"{now.strftime('%H:%M')}"
        )
        full = (
            f"{stamp}\n\n"
            "Waiting for inverter — battery reading not ready\n"
            "Battery — (waiting for inverter)\n\n"
            "Holding previous safe overlay until SOC is credible."
        )
        try:
            self.set_state(
                "sensor.ai_solar_plan_summary",
                state=(full[:120].replace("\n", " ") + ("..." if len(full) > 120 else "")),
                attributes={
                    "friendly_name": "AI Solar — What it means",
                    "icon": "mdi:text",
                    "full_text": full,
                    "technical_summary": f"SOC deferred ({reason}); trigger={trigger}",
                    "path": "soc_deferred",
                    "soc_deferred": True,
                    "soc_deferred_reason": reason,
                    "last_good_soc_pct": self._last_good_soc,
                    "last_good_energy_kwh": self._last_good_energy,
                },
                replace=True,
            )
        except TypeError:
            self.set_state(
                "sensor.ai_solar_plan_summary",
                state=full[:255].replace("\n", " "),
                attributes={
                    "full_text": full,
                    "soc_deferred": True,
                    "soc_deferred_reason": reason,
                },
            )
        except Exception as e:
            self.log(f"soc waiting publish failed: {e}", level="WARNING")
        try:
            self.call_service(
                "input_text/set_value",
                entity_id="input_text.ai_solar_last_status",
                value=f"soc_deferred|{reason}|{trigger}"[:255],
            )
        except Exception:
            pass

    def _remember_plan_inputs(self, ctx: dict) -> None:
        self._last_plan_mono = _time.monotonic()
        try:
            batt = ctx.get("battery") or {}
            soc = batt.get("soc_pct")
            if batt.get("soc_valid") and soc is not None:
                soc_f = float(soc)
                # Never remember a bogus empty as last-good.
                if soc_f > SOC_NEAR_EMPTY_PCT or batt.get("soc_source") == "live":
                    self._last_plan_soc = soc_f
                    if batt.get("soc_source") == "live" or soc_f > SOC_NEAR_EMPTY_PCT:
                        self._last_good_soc = soc_f
                        self._last_good_soc_mono = _time.monotonic()
                        en = batt.get("energy_kwh")
                        if en is not None and float(en) > 0:
                            self._last_good_energy = float(en)
        except (TypeError, ValueError):
            pass
        pv = ctx.get("pv") or {}
        raw = pv.get("solcast_tomorrow_kwh_raw")
        if raw is None:
            raw = pv.get("solcast_tomorrow_kwh")
        try:
            if raw is not None:
                self._last_plan_solcast_tom = float(raw)
        except (TypeError, ValueError):
            pass
        rem_raw = pv.get("solcast_remaining_today_kwh_raw")
        if rem_raw is None:
            rem_raw = pv.get("solcast_remaining_today_kwh")
        try:
            if rem_raw is not None:
                self._last_plan_solcast_rem = float(rem_raw)
        except (TypeError, ValueError):
            pass
        sur = ctx.get("surplus") or {}
        pb = sur.get("pv_balance") or {}
        self._last_weather_bridge = bool(
            sur.get("weather_bridge_active") or pb.get("weather_bridge_active")
        )
        agile = sur.get("agile_buy") or {}
        if "cover_ok" in agile:
            prev_cover = self._last_cover_ok
            self._last_cover_ok = bool(agile.get("cover_ok"))
            if prev_cover is True and self._last_cover_ok is False:
                self._request_extra_plan("extra_cover")
        rates = ctx.get("rates") or {}
        _has_i, _has_e, both = tomorrow_sides_present(
            rates.get("tomorrow_import"),
            rates.get("export_tomorrow"),
        )
        self._last_plan_agile_complete = bool(both)
        self.log(
            f"agile_sides last_plan import={_has_i} export={_has_e} complete={both}"
        )

    def _run_plan_cb(self, kwargs):
        trigger = (kwargs or {}).get("trigger", "timer")
        self.run_plan(trigger=trigger)

    def _begin_plan_run(self, trigger: str) -> bool:
        """Single-flight: never overlap a running plan. 16:05 cancels extras."""
        t = str(trigger or "")
        if t == "primary_daily":
            self._cancel_pending_extra("primary")
        if self._plan_busy:
            if t == "primary_daily":
                self._primary_queued = True
                self.log("run_plan overlap: queue primary")
            elif t == "resume":
                self._extra_pending = "resume"
                self.log("run_plan overlap: queue resume")
            elif t.startswith("extra"):
                if self._extra_pending != "resume":
                    self._extra_pending = t
                self.log(f"run_plan overlap: stash {t}")
            else:
                self.log(f"run_plan overlap: drop {t}")
            return False
        if t.startswith("extra") and extra_defer_to_primary(
            self._secs_until_primary(), EXTRA_DEBOUNCE_S
        ):
            self.log(f"run_plan extra deferred to primary trigger={t}")
            return False
        if t.startswith("extra") and t not in ("extra_tail", "extra_solcast_morning"):
            skip = self._live_window_extra_skip()
            if skip:
                self.log(f"run_plan extra skipped reason={skip} trigger={t}")
                return False
        self._plan_busy = True
        return True

    def _end_plan_run(self) -> None:
        self._plan_busy = False
        if self._primary_queued:
            self._primary_queued = False
            self._cancel_pending_extra("queued_primary")
            self.run_in(self._run_plan_cb, 1, trigger="primary_daily")
            return
        pending = self._extra_pending
        if pending == "resume":
            self._extra_pending = None
            self.run_in(self._run_plan_cb, 1, trigger="resume")
            return
        if pending == "extra_agile" and self._last_plan_agile_complete:
            self._cancel_pending_extra("already_complete")
            return
        if pending and self._extra_timer is None:
            self._extra_pending = None
            self._request_extra_plan(pending)

    def run_plan(self, trigger: str = "manual") -> None:
        if not self._begin_plan_run(trigger):
            return
        try:
            self._run_plan_body(trigger)
        finally:
            self._end_plan_run()

    def _run_plan_body(self, trigger: str = "manual") -> None:
        self.log(f"run_plan trigger={trigger}")
        resuming = str(trigger) == "resume"
        if resuming:
            self._hold_inverter_writes()
        try:
            run_v2_plan(self, trigger)
        finally:
            if resuming:
                self._release_resume_hold()

    def _before_retry_until(self) -> bool:
        now = datetime.now(TZ).time()
        until = self._parse_hhmm(self.ENTITY_RETRY_UNTIL, time(18, 0))
        return now < until

    def _planner_enabled(self) -> bool:
        return self.get_state("input_boolean.ai_solar_planner_enabled") == "on"

    def _notify_plan(self, plan: dict, ok: bool, extra: str = "") -> None:
        mode = plan.get("mode") or "?"
        summary = plan.get("summary") or ""
        title = f"AI Solar plan: {mode}"
        # Prefer full §7 plain text for the notification body
        body = (
            plan.get("summary_plain_full")
            or plan.get("summary_plain")
            or summary
            or ""
        )
        message = (
            f"{body}\n\n"
            f"valid={ok} path={(plan.get('meta') or {}).get('path') or (plan.get('meta') or {}).get('source')}\n"
            f"{extra or ''}"
        )
        self.call_service(
            "persistent_notification/create",
            notification_id="ai_solar_plan",
            title=title,
            message=message,
        )
        self.log(f"persistent_notification: {title}")


    def _publish_sensors(self, ctx: dict, plan: dict, ok: bool) -> None:
        b = ctx.get("battery") or {}
        g = (ctx.get("derived") or {}).get("export_gate") or {}
        tr = (ctx.get("rates") or {}).get("tomorrow_refill") or {}
        sur = ctx.get("surplus") or {}
        pb = sur.get("pv_balance") or {}
        trn = sur.get("tranches") or {}
        lf = sur.get("load_forecast") or {}
        rev = getattr(self, "_last_performance_review", None) or {}
        counts = rev.get("counts") or {}
        recs = rev.get("recommendations") or []
        rec0 = recs[0] if recs else {}
        acc = (
            ctx.get("forecast_accuracy")
            or getattr(self, "_last_forecast_accuracy", None)
            or {}
        )
        _acc_sensor = accuracy_sensor_payload(acc)

        full_plain = str(
            plan.get("summary_plain_full")
            or plan.get("summary_plain")
            or plan.get("summary")
            or ""
        )

        pwr = ctx.get("power") or {}
        sensors = {
            "sensor.ai_solar_export_power_kw": {
                "state": pwr.get("p_export_kw")
                if pwr.get("p_export_kw") is not None
                else "unknown",
                "attributes": {
                    "friendly_name": "AI Solar — Export power (inverter)",
                    "unit_of_measurement": "kW",
                    "icon": "mdi:lightning-bolt",
                    "device_class": "power",
                    "p_charge_kw": pwr.get("p_charge_kw"),
                    "source": pwr.get("source"),
                    "battery_voltage_v": pwr.get("battery_voltage_v"),
                    "max_charge_current_a": pwr.get("max_charge_current_a"),
                    "max_discharge_current_a": pwr.get("max_discharge_current_a"),
                    "ok": pwr.get("ok"),
                },
            },
            "sensor.ai_solar_plan_mode": {
                "state": plan.get("decision_label") or plan.get("mode") or "unknown",
                "attributes": {
                    "friendly_name": "AI Solar — Decision",
                    "icon": "mdi:solar-power",
                    "mode_code": plan.get("mode"),
                    "valid": ok,
                    "source": (plan.get("meta") or {}).get("source"),
                    "path": (plan.get("meta") or {}).get("path")
                    or (plan.get("meta") or {}).get("source"),
                    "architecture": (plan.get("meta") or {}).get("architecture")
                    or "v2",
                },
            },
            "sensor.ai_solar_plan_summary": {
                "state": full_plain[:120].replace("\n", " ")
                + ("..." if len(full_plain) > 120 else ""),
                "attributes": {
                    "friendly_name": "AI Solar — What it means",
                    "icon": "mdi:text",
                    "full_text": full_plain,
                    "technical_summary": str(plan.get("why") or plan.get("summary") or ""),
                    "path": (plan.get("meta") or {}).get("path")
                    or (plan.get("meta") or {}).get("source"),
                    "architecture": (plan.get("meta") or {}).get("architecture")
                    or "v2",
                    "last_good_soc_pct": b.get("soc_pct")
                    if b.get("soc_valid", True)
                    else self._last_good_soc,
                    "last_good_energy_kwh": b.get("energy_kwh")
                    if b.get("soc_valid", True)
                    else self._last_good_energy,
                    "soc_source": b.get("soc_source"),
                    "soc_valid": b.get("soc_valid", True),
                },
            },
            "sensor.ai_solar_spare_kwh": {
                "state": b.get("spare_exportable_kwh", 0),
                "attributes": {
                    "friendly_name": "AI Solar — Spare energy that could be sold",
                    "unit_of_measurement": "kWh",
                    "icon": "mdi:battery-arrow-up",
                    "device_class": "energy",
                },
            },
            "sensor.ai_solar_post_export_target_pct": {
                "state": (
                    b.get("arbitrage_keep_soc_pct")
                    if b.get("arbitrage_mode")
                    else b.get("post_export_target_soc_pct", 0)
                ),
                "attributes": {
                    "friendly_name": "AI Solar — Keep at least this % after any sale",
                    "unit_of_measurement": "%",
                    "icon": "mdi:battery-heart",
                    "effective_target_kwh": b.get("effective_target_kwh"),
                    "nominal_keep_pct": b.get("post_export_target_soc_pct"),
                    "arbitrage_mode": b.get("arbitrage_mode"),
                    "arbitrage_keep_soc_pct": b.get("arbitrage_keep_soc_pct"),
                },
            },
            "sensor.ai_solar_min_export_rate": {
                "state": g.get("min_export_rate_to_sell", 0),
                "attributes": {
                    "friendly_name": "AI Solar — Min sell price to beat self-use",
                    "unit_of_measurement": "GBP/kWh",
                    "icon": "mdi:cash",
                    "opportunity_cost": g.get("opportunity_cost_per_kwh"),
                    "any_slot_clears": g.get("any_remaining_slot_clears_gate"),
                    "min_export_rate_surplus": g.get("min_export_rate_surplus"),
                },
            },
            "sensor.ai_solar_refill_strength": {
                "state": tr.get("refill_strength", 0),
                "attributes": {
                    "friendly_name": "AI Solar — Next-day cheap grid refill score",
                    "icon": "mdi:battery-charging-100",
                    "refill_hours": tr.get("refill_hours"),
                    "refill_kwh": tr.get("refill_kwh_capped"),
                    "selfuse_weight_eff": tr.get("selfuse_weight_eff"),
                    "includes_negative": tr.get("includes_negative"),
                    "negative_hours": tr.get("negative_hours"),
                    "avg_negative_rate": tr.get("avg_negative_rate"),
                    "prefer_negative_arbitrage": sur.get("prefer_negative_arbitrage"),
                },
            },
            "sensor.ai_solar_sellable_surplus_kwh": {
                "state": pb.get("sellable_surplus_kwh", 0),
                "attributes": {
                    "friendly_name": "AI Solar — Sellable surplus (load-aware)",
                    "unit_of_measurement": "kWh",
                    "icon": "mdi:solar-power",
                    "true_surplus_kwh": pb.get("true_surplus_kwh"),
                    "sunny_tomorrow": pb.get("sunny_tomorrow"),
                    "horizon_ok": pb.get("horizon_ok"),
                    "horizon_reason": pb.get("horizon_reason"),
                    "horizon_days_available": pb.get("horizon_days_available"),
                    "horizon_weak_days": pb.get("horizon_weak_days"),
                    "horizon_deficit_kwh": pb.get("horizon_deficit_kwh"),
                    "pv_forward_kwh": pb.get("pv_forward_kwh"),
                    "spill_tomorrow_kwh": pb.get("spill_tomorrow_kwh"),
                    "headroom_morning_kwh": pb.get("headroom_morning_kwh"),
                    "spill_risk": pb.get("spill_risk"),
                    "surplus_mode": pb.get("surplus_mode"),
                    "prefer_export_surplus": sur.get("prefer_export_surplus"),
                    "prefer_negative_arbitrage": sur.get("prefer_negative_arbitrage"),
                    "prefer_hold_for_better_export": sur.get(
                        "prefer_hold_for_better_export"
                    ),
                    "prefer_hold_for_horizon_deficit": sur.get(
                        "prefer_hold_for_horizon_deficit"
                    ),
                    "horizon_reserve_active": sur.get("horizon_reserve_active")
                    or pb.get("horizon_reserve_active"),
                    "prefer_charge_horizon_hole": sur.get(
                        "prefer_charge_horizon_hole"
                    ),
                    "prefer_split_sell": sur.get("prefer_split_sell"),
                    "sell_tonight_kwh": sur.get("sell_tonight_kwh")
                    or (sur.get("split_sell") or {}).get("sell_tonight_kwh"),
                    "peak_pipe_kwh": (sur.get("split_sell") or {}).get("peak_pipe_kwh"),
                    "arbitrage_mode": sur.get("arbitrage_mode"),
                    "sellable_arbitrage_kwh": sur.get("sellable_arbitrage_kwh")
                    or pb.get("sellable_arbitrage_kwh"),
                    "weather_bridge_active": sur.get("weather_bridge_active")
                    or pb.get("weather_bridge_active"),
                    "p10_horizon_ok": pb.get("p10_horizon_ok"),
                    "p10_horizon_reason": pb.get("p10_horizon_reason"),
                    "p10_deficit_kwh": pb.get("p10_deficit_kwh"),
                    "p10_weak_days": pb.get("p10_weak_days"),
                    "p10_after_refill_ok": pb.get("p10_after_refill_ok"),
                    "battery_need_kwh": pb.get("battery_need_kwh"),
                    "load_source": lf.get("source"),
                    "load_tomorrow_kwh": lf.get("tomorrow_kwh"),
                },
            },
            "sensor.ai_solar_load_forecast_daily": {
                "state": lf.get("assumed_daily_load_kwh", 0),
                "attributes": {
                    "friendly_name": "AI Solar — House load forecast (daily)",
                    "unit_of_measurement": "kWh",
                    "icon": "mdi:home-lightning-bolt",
                    "source": lf.get("source"),
                    "load_method": lf.get("load_method"),
                    "confidence": lf.get("confidence"),
                    "remaining_today_kwh": lf.get("remaining_today_kwh"),
                    "tomorrow_kwh": lf.get("tomorrow_kwh"),
                    "tomorrow_label": lf.get("tomorrow_label"),
                    "today_used_kwh": lf.get("today_used_kwh"),
                    "comparable_days_n": lf.get("comparable_days_n"),
                    "history_days_sampled": lf.get("history_days_sampled"),
                    "profile_days_n": lf.get("profile_days_n"),
                    "lts_days_n": lf.get("lts_days_n"),
                    "raw_daily_days_n": lf.get("raw_daily_days_n"),
                    "daily_history_days_n": lf.get("daily_history_days_n"),
                    "history_source": lf.get("history_source"),
                    "history_daily_mean_kwh": lf.get("history_daily_mean_kwh"),
                    "season_filtered": lf.get("season_filtered"),
                    "history_samples": lf.get("history_samples"),
                    "overnight_kwh_est": lf.get("overnight_kwh_est"),
                    "inday_scale": lf.get("inday_scale"),
                    "profile_slots_n": lf.get("profile_slots_n"),
                    "profile_sample_days": lf.get("profile_sample_days"),
                    "now_slot": lf.get("now_slot"),
                    "accuracy_scale": lf.get("accuracy_scale"),
                    "accuracy_scale_applied": lf.get("accuracy_scale_applied"),
                    "holiday_enabled": lf.get("holiday_enabled"),
                    "holiday_applied": lf.get("holiday_applied"),
                    "holiday_daily_kwh": lf.get("holiday_daily_kwh"),
                    "holiday_from": lf.get("holiday_from"),
                    "holiday_to": lf.get("holiday_to"),
                    "holiday_reason": lf.get("holiday_reason"),
                },
            },
            "sensor.ai_solar_forecast_accuracy": _acc_sensor,
            "sensor.ai_solar_min_export_surplus": {
                "state": trn.get("min_export_rate_surplus", 0),
                "attributes": {
                    "friendly_name": "AI Solar — Min sell price (surplus tranche)",
                    "unit_of_measurement": "GBP/kWh",
                    "icon": "mdi:cash-plus",
                    "min_export_rate_reserve": trn.get("min_export_rate_reserve"),
                    "hint": sur.get("recommended_mode_hint"),
                },
            },
            "sensor.ai_solar_history_plans": {
                "state": rev.get("plans_sampled") or 0,
                "attributes": {
                    "friendly_name": "AI Solar — History plans sampled",
                    "icon": "mdi:chart-timeline-variant",
                    "export_plans": counts.get("export") or 0,
                    "hold_plans": counts.get("hold") or 0,
                    "charge_plans": counts.get("charge") or 0,
                    "surplus_hints": counts.get("surplus_hints") or 0,
                    "held_while_surplus": counts.get("held_while_surplus") or 0,
                    "path_grok": counts.get("path_grok") or 0,
                    "path_fallback": counts.get("path_fallback") or 0,
                    "path_pre_gate": counts.get("path_pre_gate") or 0,
                    "fallback_rate": counts.get("fallback_rate"),
                    "grok_rate": counts.get("grok_rate"),
                },
            },
            "sensor.ai_solar_roi_brief": {
                "state": (rev.get("brief") or "No plan history yet")[:255],
                "attributes": {
                    "friendly_name": "AI Solar — How am I doing?",
                    "icon": "mdi:chart-line",
                    "planned_export_revenue_gbp": (rev.get("roi") or {}).get(
                        "planned_export_revenue_gbp"
                    ),
                    "planned_buy_cost_gbp": (rev.get("roi") or {}).get(
                        "planned_buy_cost_gbp"
                    ),
                    "planned_export_kwh": (rev.get("roi") or {}).get(
                        "planned_export_kwh"
                    ),
                    "net_planned_cash_gbp": (rev.get("roi") or {}).get(
                        "net_planned_cash_gbp"
                    ),
                    "prompt_tokens_avg": (rev.get("tokens") or {}).get(
                        "prompt_tokens_avg"
                    ),
                    "completion_tokens_avg": (rev.get("tokens") or {}).get(
                        "completion_tokens_avg"
                    ),
                    "grok_calls_with_usage": (rev.get("tokens") or {}).get(
                        "grok_calls_with_usage"
                    ),
                    "note": (rev.get("roi") or {}).get("note") or "",
                },
            },
            "sensor.ai_solar_recommendation": {
                "state": (rec0.get("rationale_plain") or "No recommendations yet")[:255],
                "attributes": {
                    "friendly_name": "AI Solar — Setting recommendation",
                    "icon": "mdi:lightbulb-on",
                    "count": len(recs),
                    "priority": rec0.get("priority") or "",
                    "helper_entity_id": rec0.get("helper_entity_id") or "",
                    "suggested_value": rec0.get("suggested_value")
                    if rec0.get("suggested_value") is not None
                    else "",
                    "current_value": rec0.get("current_value")
                    if rec0.get("current_value") is not None
                    else "",
                    "auto_apply_allowed": False,
                },
            },
        }

        # HA rejects reserved attribute keys (last_changed/context/…) if merged in.
        # Always replace attributes; force state to str for HA REST.
        _forbidden = {
            "last_changed",
            "last_updated",
            "last_reported",
            "context",
            "entity_id",
        }
        for entity_id, payload in sensors.items():
            state = payload["state"]
            if state is None:
                state = "unknown"
            elif not isinstance(state, str):
                state = str(state)
            attrs = {}
            for k, v in (payload.get("attributes") or {}).items():
                if v is None or k in _forbidden:
                    continue
                if isinstance(v, (str, int, float, bool)):
                    attrs[k] = v
                else:
                    attrs[k] = str(v)
            try:
                # replace=True: do not merge old HA attrs (avoids 400 Bad Request)
                self.set_state(
                    entity_id, state=state, attributes=attrs, replace=True
                )
            except TypeError:
                # Older AppDaemon without replace=
                try:
                    self.set_state(entity_id, state=state, attributes=attrs)
                except Exception as e:
                    self.log(f"set_state failed {entity_id}: {e}", level="WARNING")
            except Exception as e:
                self.log(f"set_state failed {entity_id}: {e}", level="WARNING")
        self.log(f"published {len(sensors)} plan sensors")


    def _archive_history(self, ctx: dict, plan: dict, ok: bool, errors: list) -> None:
        """Append plan+context snapshot for self-learning (rev 18 / PR4c)."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import json

        TZ = ZoneInfo("Europe/London")
        now = datetime.now(TZ)
        hist_dir = Path("/config/ai_solar/history")
        try:
            hist_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.log(f"history mkdir failed: {e}", level="WARNING")
            return

        stamp = now.strftime("%Y-%m-%d_%H%M%S")
        path = hist_dir / f"plan_{stamp}.json"
        # Slim context for storage (drop huge rate arrays if huge)
        rates = dict(ctx.get("rates") or {})
        exp = rates.get("export_remaining_today") or []
        if len(exp) > 48:
            rates["export_remaining_today"] = exp[:48]
            rates["export_remaining_truncated"] = True

        record = {
            "saved_at": now.isoformat(),
            "ok": ok,
            "errors": errors,
            "plan": plan,
            "surplus": ctx.get("surplus"),
            "battery": ctx.get("battery"),
            "power": ctx.get("power"),
            "export_gate": (ctx.get("derived") or {}).get("export_gate"),
            "pv": ctx.get("pv"),
            "rates_summary": {
                "import_now": rates.get("import_now_gbp_per_kwh"),
                "export_now": rates.get("export_now_gbp_per_kwh"),
                "export_stats": rates.get("export_stats_remaining"),
                "tomorrow_refill": rates.get("tomorrow_refill"),
            },
            "helpers_snapshot": {
                "soc_floor": self.get_state("input_number.ai_solar_soc_floor"),
                "overnight_use": self.get_state("input_number.ai_solar_overnight_use_soc"),
                "buffer": self.get_state("input_number.ai_solar_post_export_buffer_soc"),
                "peak_import": self.get_state("input_number.ai_solar_assumed_peak_import"),
                "selfuse_weight": self.get_state("input_number.ai_solar_selfuse_weight"),
                "min_export_spread": self.get_state("input_number.ai_solar_min_export_spread"),
                "min_benefit": self.get_state("input_number.ai_solar_min_benefit_gbp"),
                "phase": self.get_state("input_select.ai_solar_control_phase"),
                "kill": self.get_state("input_boolean.ai_solar_inverter_control_enabled"),
            },
            "facts_summary": {
                "soc": (ctx.get("battery") or {}).get("soc_pct"),
                "rates": {
                    "tomorrow_import": (ctx.get("rates") or {}).get("tomorrow_import") or [],
                    "export_tomorrow": (ctx.get("rates") or {}).get("export_tomorrow") or [],
                },
                "pv": {
                    "tomorrow_kwh": (ctx.get("pv") or {}).get("tomorrow_kwh"),
                    "horizon": (ctx.get("pv") or {}).get("horizon"),
                },
                "load": ((ctx.get("surplus") or {}).get("load_forecast") or {}),
            },
        }
        try:
            path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
            self.log(f"history: wrote {path.name}")
            # Keep plan JSON archives for ~30 calendar days (by filename date)
            cutoff = (now.date() - timedelta(days=self.DECISION_HISTORY_DAYS)).isoformat()
            for old in hist_dir.glob("plan_*.json"):
                # plan_YYYY-MM-DD_HHMMSS.json
                name = old.name
                day = name[5:15] if len(name) >= 15 else ""
                if day and day < cutoff:
                    try:
                        old.unlink()
                    except OSError:
                        pass
        except OSError as e:
            self.log(f"history write failed: {e}", level="WARNING")

    def _arm_pending_charge_cb(self, kwargs=None):
        """00:05. Replan so a tomorrow-dated v2 charge can arm after midnight."""
        try:
            self.run_plan(trigger="midnight_arm")
        except Exception as e:
            self.log(f"midnight_arm plan failed: {e}", level="WARNING")

    def _write_json(self, path: str, data: dict) -> None:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, default=str)
            self.log(f"wrote {path}")
        except OSError as e:
            self.log(f"write failed {path}: {e}", level="WARNING")

    def build_context(self) -> dict:
        cap_default = float(self.args.get("battery_capacity_kwh_default", 32.0))
        resolved = resolve_battery_reading(
            soc_raw=self.get_state(self.ENTITY_SOC),
            energy_raw=self.get_state(self.ENTITY_ENERGY),
            last_good_soc=self._last_good_soc,
            last_good_energy=self._last_good_energy,
            last_good_mono=self._last_good_soc_mono,
            capacity_default=cap_default,
        )
        if resolved.get("deferred") or not resolved.get("soc_valid"):
            self.log(
                f"soc resolve deferred reason={resolved.get('deferred_reason')} "
                f"raw_soc={resolved.get('raw_soc')} raw_energy={resolved.get('raw_energy')} "
                f"last_good={self._last_good_soc}",
                level="WARNING",
            )
            ah = _f(self.get_state(self.ENTITY_AH), 0.0)
            return {
                "battery": {
                    "soc_pct": None,
                    "energy_kwh": resolved.get("energy_kwh"),
                    "capacity_kwh": cap_default,
                    "capacity_ah": ah if ah > 0 else None,
                    "soc_valid": False,
                    "soc_deferred": True,
                    "soc_deferred_reason": resolved.get("deferred_reason"),
                    "soc_source": resolved.get("soc_source"),
                    "energy_source": resolved.get("energy_source"),
                    "raw_soc": resolved.get("raw_soc"),
                    "raw_energy": resolved.get("raw_energy"),
                    "spare_exportable_kwh": 0.0,
                },
                "meta": {
                    "generated_at": datetime.now(TZ).isoformat(),
                    "soc_deferred": True,
                },
                "power": {"ok": False},
                "rates": {},
                "pv": {},
                "surplus": {},
                "constraints": {},
                "derived": {},
            }
        if resolved.get("last_good_used") or resolved.get("deferred_reason"):
            self.log(
                f"soc resolve source={resolved.get('soc_source')} "
                f"energy_source={resolved.get('energy_source')} "
                f"soc={resolved.get('soc_pct')} energy={resolved.get('energy_kwh')} "
                f"note={resolved.get('deferred_reason')}"
            )
        soc = float(resolved["soc_pct"])
        energy = float(resolved["energy_kwh"] if resolved["energy_kwh"] is not None else 0.0)
        ah = _f(self.get_state(self.ENTITY_AH), 0.0)

        value_use = _f(self.get_state("input_number.ai_solar_assumed_peak_import"), 0.40)
        min_spread = _f(self.get_state("input_number.ai_solar_min_charge_spread"), 0.15)
        min_export_spread = _f(
            self.get_state("input_number.ai_solar_min_export_spread"), 0.02
        )
        selfuse_weight = _f(self.get_state("input_number.ai_solar_selfuse_weight"), 0.85)
        low_solar = _f(self.get_state("input_number.ai_solar_low_solar_threshold_kwh"), 12.0)
        extra_hold_cfg = _f(self.get_state("input_number.ai_solar_extra_hold_kwh"), 3.0)

        def opt_f(entity: str):
            st = self.get_state(entity)
            if st in (None, "unknown", "unavailable"):
                return None
            return _f(st)

        solcast_tomorrow = opt_f(self.ENTITY_SOLCAST_TOMORROW)

        # Core Spec §4.1 — power from live SolarSynk (fail closed if missing)
        power = derive_inverter_power(
            battery_voltage_v=opt_f(self.ENTITY_BATT_V),
            max_charge_current_a=opt_f(self.ENTITY_I_CHG),
            max_discharge_current_a=opt_f(self.ENTITY_I_DIS),
            pv_max_limit_w=opt_f(self.ENTITY_PV_MAX),
            solar_max_sell_power_w=opt_f(self.ENTITY_SELL_MAX),
        )
        if power.get("ok"):
            self.log(
                f"power: P_chg={power.get('p_charge_kw')} kW "
                f"P_exp={power.get('p_export_kw')} kW "
                f"V={power.get('battery_voltage_v')} "
                f"I_chg={power.get('max_charge_current_a')} "
                f"I_dis={power.get('max_discharge_current_a')} "
                f"pvMax={power.get('ac_inverter_kw')} sellMax={power.get('ac_sell_kw')}"
            )
        else:
            self.log(
                f"power: UNAVAILABLE missing={power.get('missing')} — "
                f"fail closed for power-capped kWh (no fixed 5 kW invent)",
                level="WARNING",
            )

        cap = build_battery_context(
            soc_pct=soc,
            energy_kwh=energy,
            capacity_ah=ah if ah > 0 else None,
            hard_min_soc_pct=clamp_hard_min_soc_pct(self.get_state("input_number.ai_solar_soc_floor")),
            overnight_use_soc_pct=_f(
                self.get_state("input_number.ai_solar_overnight_use_soc"), 20.0
            ),
            post_export_buffer_soc_pct=_f(
                self.get_state("input_number.ai_solar_post_export_buffer_soc"), 3.0
            ),
            extra_hold_kwh=0.0,
            capacity_default=float(self.args.get("battery_capacity_kwh_default", 32.0)),
        )
        headroom = max(0.0, cap["capacity_kwh"] - energy)

        tomorrow_import_slots = parse_octopus_rates(
            self.get_state(self.ENTITY_IMPORT_TOMORROW, attribute="rates")
        )
        today_import_all = parse_octopus_rates(
            self.get_state(self.ENTITY_IMPORT_TODAY, attribute="rates")
        )
        today_import_slots = remaining_today(today_import_all)
        self._today_import_all = today_import_all
        live_peak = live_agile_peak_import_gbp(
            today_import_slots,
            tomorrow_import_slots,
            now=datetime.now(TZ),
            fallback=value_use,
        )
        if live_peak and live_peak > 0:
            value_use = live_peak
        refill = compute_tomorrow_refill(
            tomorrow_import_slots,
            value_use_gbp=value_use,
            min_charge_spread_gbp=min_spread,
            max_charge_power_kw=power.get("p_charge_kw"),
            headroom_kwh=headroom,
        )

        extra_hold = 0.0
        if solcast_tomorrow is not None and solcast_tomorrow < low_solar:
            if refill.get("refill_strength", 0) < 0.5:
                extra_hold = extra_hold_cfg

        battery = build_battery_context(
            soc_pct=soc,
            energy_kwh=energy,
            capacity_ah=ah if ah > 0 else None,
            hard_min_soc_pct=clamp_hard_min_soc_pct(self.get_state("input_number.ai_solar_soc_floor")),
            overnight_use_soc_pct=_f(
                self.get_state("input_number.ai_solar_overnight_use_soc"), 20.0
            ),
            post_export_buffer_soc_pct=_f(
                self.get_state("input_number.ai_solar_post_export_buffer_soc"), 3.0
            ),
            extra_hold_kwh=extra_hold,
            capacity_default=float(self.args.get("battery_capacity_kwh_default", 32.0)),
            tomorrow_refill_kwh=refill.get("refill_kwh_capped", 0.0),
        )
        battery["soc_valid"] = True
        battery["soc_deferred"] = False
        battery["soc_source"] = resolved.get("soc_source") or "live"
        battery["energy_source"] = resolved.get("energy_source") or "live"
        battery["raw_soc"] = resolved.get("raw_soc")
        battery["raw_energy"] = resolved.get("raw_energy")
        if resolved.get("deferred_reason"):
            battery["soc_note"] = resolved.get("deferred_reason")

        export_today_all = parse_octopus_rates(
            self.get_state(self.ENTITY_EXPORT_RATES, attribute="rates")
        )
        export_rem = remaining_today(export_today_all)
        export_past = elapsed_today(export_today_all)
        export_tom = parse_octopus_rates(
            self.get_state(self.ENTITY_EXPORT_TOMORROW, attribute="rates")
        )

        peak_start = self.get_state("input_datetime.ai_solar_import_peak_start") or "16:00:00"
        peak_end = self.get_state("input_datetime.ai_solar_import_peak_end") or "19:00:00"

        # --- Core Spec 1c: dampened PV + live Energy-style signals ---
        solcast_today = opt_f(self.ENTITY_SOLCAST_TODAY)
        solcast_remaining = opt_f(self.ENTITY_SOLCAST_REMAINING)
        try:
            hours_left_pv = max(
                0.0, 24.0 - (datetime.now(TZ).hour + datetime.now(TZ).minute / 60.0)
            )
        except Exception:
            hours_left_pv = 8.0
        dampen_f = solcast_mean_dampen_factor(
            self.get_state(self.ENTITY_SOLCAST_TODAY, attribute="detailedForecast")
        )
        if dampen_f is None:
            dampen_f = solcast_mean_dampen_factor(
                self.get_state(self.ENTITY_SOLCAST_TOMORROW, attribute="detailedForecast")
            )
        pv_etoday = opt_f(self.ENTITY_PV_ETODAY)
        bias_meta = site_pv_bias(
            pv_etoday_kwh=pv_etoday,
            forecast_today_kwh=solcast_today,
            forecast_remaining_kwh=solcast_remaining,
            hours_left_today=hours_left_pv,
        )
        e10_today = None
        e10_tom = None
        e10_rem = None
        try:
            e10_today = _f(
                self.get_state(self.ENTITY_SOLCAST_TODAY, attribute="estimate10"),
                None,
            )
        except Exception:
            pass
        try:
            e10_tom = _f(
                self.get_state(self.ENTITY_SOLCAST_TOMORROW, attribute="estimate10"),
                None,
            )
        except Exception:
            pass
        try:
            e10_rem = _f(
                self.get_state(self.ENTITY_SOLCAST_REMAINING, attribute="estimate10"),
                None,
            )
        except Exception:
            pass
        tom_label = None
        try:
            tom_label = (datetime.now(TZ).date() + timedelta(days=1)).strftime(
                "%A %d %b %Y"
            )
        except Exception:
            pass

        # Multi-day Solcast (day 3..7 when enabled). offset_days = calendar days ahead.
        # Forecast Day 3 = day+2 (day after tomorrow) per Solcast HA integration.
        daily_load_early = None
        st_load_early = self.get_state("input_number.ai_solar_assumed_daily_load_kwh")
        if st_load_early not in (None, "unknown", "unavailable"):
            daily_load_early = _f(st_load_early)
        forward_days: list = []
        for offset, entity_id in self.ENTITY_SOLCAST_DAYS.items():
            raw = opt_f(entity_id)
            if raw is None:
                continue
            e10_fwd = None
            try:
                e10_fwd = _f(self.get_state(entity_id, attribute="estimate10"), None)
            except Exception:
                e10_fwd = None
            try:
                label = (datetime.now(TZ).date() + timedelta(days=offset)).strftime(
                    "%A %d %b"
                )
            except Exception:
                label = f"day+{offset}"
            forward_days.append(
                {
                    "offset_days": offset,
                    "label": label,
                    "raw_kwh": raw,
                    "estimate10_kwh": e10_fwd if e10_fwd not in (None,) else None,
                    "load_kwh": daily_load_early,
                }
            )

        try:
            _now_early = datetime.now(TZ)
            hours_left_early = max(
                0.0, 24.0 - (_now_early.hour + _now_early.minute / 60.0)
            )
        except Exception:
            hours_left_early = 8.0
        rem_load_early = None
        if daily_load_early is not None:
            rem_load_early = float(daily_load_early) * min(
                1.0, hours_left_early / 24.0
            )
        pv_pack = build_pv_pack(
            solcast_today=solcast_today,
            solcast_tomorrow=solcast_tomorrow,
            solcast_remaining=solcast_remaining,
            estimate10_today=e10_today if e10_today not in (None,) else None,
            estimate10_tomorrow=e10_tom if e10_tom not in (None,) else None,
            estimate10_remaining=e10_rem if e10_rem not in (None,) else None,
            dampen_factor=dampen_f,
            site_bias=1.0,
            site_bias_meta=bias_meta,
            pv_etoday_kwh=pv_etoday,
            tomorrow_label=tom_label,
            forward_days=forward_days or None,
            daily_load_kwh=daily_load_early,
            remaining_today_load_kwh=rem_load_early,
        )
        hz0 = pv_pack.get("horizon") or {}
        self.log(
            f"pv_pack: rem_raw={pv_pack.get('solcast_remaining_today_kwh_raw')} "
            f"rem_damp={pv_pack.get('solcast_remaining_today_kwh_dampened')} "
            f"tom_raw={pv_pack.get('solcast_tomorrow_kwh_raw')} "
            f"tom_damp={pv_pack.get('solcast_tomorrow_kwh_dampened')} "
            f"dampen_f={pv_pack.get('dampen_factor')} bias={pv_pack.get('site_bias')} "
            f"etoday={pv_etoday} "
            f"horizon_days={hz0.get('days_available')} "
            f"horizon_ok={hz0.get('horizon_ok')} "
            f"horizon_reason={hz0.get('horizon_reason')} "
            f"p10_ok={hz0.get('p10_horizon_ok')} "
            f"p10_def={hz0.get('p10_deficit_kwh')} "
            f"includes_today={hz0.get('includes_today_remaining')} "
            f"forward_enabled={len(forward_days)}"
        )

        try:
            from ai_solar.agile_forecast import fetch_region
            ctx_forecast = fetch_region()
        except Exception as exc:
            self.log(f"agile forecast fetch failed: {exc}", level="WARNING")
            ctx_forecast = {"ok": False, "reason": type(exc).__name__}

        ctx = build_context_v1(
            battery=battery,
            import_now=opt_f(self.ENTITY_IMPORT_NOW),
            export_now=opt_f(self.ENTITY_EXPORT_NOW),
            export_remaining=export_rem,
            tomorrow_refill=refill,
            solcast_today=solcast_today,
            solcast_tomorrow=solcast_tomorrow,
            solcast_remaining=solcast_remaining,
            load_w=opt_f(self.ENTITY_LOAD),
            import_peak_start=str(peak_start)[:5],
            import_peak_end=str(peak_end)[:5],
            power=power,
            pv=pv_pack,
            tomorrow_import=tomorrow_import_slots,
            import_remaining_today=today_import_slots,
            tomorrow_export=export_tom,
            export_past=export_past,
            export_today_all=export_today_all,
        )

        ctx["agile_forecast"] = ctx_forecast
        if ctx_forecast.get("ok"):
            self.log(
                f"agile forecast: region J created {ctx_forecast.get('created_at')} "
                f"slots {len(ctx_forecast.get('prices') or [])}"
            )
        else:
            self.log(
                f"agile forecast unused: {ctx_forecast.get('reason') or 'not ok'}",
                level="WARNING",
            )

        gate = export_opportunity_gate(
            assumed_peak_import_gbp=value_use,
            selfuse_weight=selfuse_weight,
            min_export_spread_gbp=min_export_spread,
            selfuse_weight_eff=refill.get("selfuse_weight_eff"),
        )
        export_max = ctx["rates"]["export_stats_remaining"]["max"]
        gate["any_remaining_slot_clears_gate"] = (
            export_max is not None and export_max >= gate["min_export_rate_to_sell"]
        )
        ctx["derived"]["export_gate"] = gate
        # Constraints: inverter-derived P only (None = fail closed; no fixed 5 kW)
        ctx.setdefault("constraints", {})
        ctx["constraints"]["max_export_power_kw"] = power.get("p_export_kw")
        ctx["constraints"]["max_charge_power_kw"] = power.get("p_charge_kw")
        ctx["constraints"]["power_source"] = power.get("source")
        ctx["constraints"]["aggression_factor"] = float(
            self.args.get("aggression_factor", 1.0)
        )
        ctx["constraints"]["min_benefit_gbp"] = _f(
            self.get_state("input_number.ai_solar_min_benefit_gbp"), 0.20
        )
        ctx["constraints"]["min_confidence"] = float(
            self.args.get("min_confidence", 0.45)
        )
        ctx["constraints"]["control_phase"] = self.get_state(
            "input_select.ai_solar_control_phase"
        )
        ctx["constraints"]["inverter_control_enabled"] = (
            self.get_state("input_boolean.ai_solar_inverter_control_enabled") == "on"
        )
        ctx["constraints"]["min_charge_spread_gbp"] = min_spread
        ctx["constraints"]["assumed_peak_import_gbp"] = value_use
        ctx["constraints"]["charge_soc_ceiling"] = 90

        # Ensure gate carries peak + weights for V10
        gate["assumed_peak_import_gbp"] = _f(
            self.get_state("input_number.ai_solar_assumed_peak_import"), 0.40
        )
        gate["selfuse_weight_used"] = (
            (ctx.get("rates") or {}).get("tomorrow_refill") or {}
        ).get("selfuse_weight_eff") or _f(
            self.get_state("input_number.ai_solar_selfuse_weight"), 0.85
        )
        ctx["derived"]["export_gate"] = gate
        
        # --- Revision 18: load/PV surplus dual-tranche ---
        try:
            now = datetime.now(TZ)
            hours_left = max(0.0, 24.0 - (now.hour + now.minute / 60.0))
            today_local = now.date().isoformat()
        except Exception:
            hours_left = 8.0
            today_local = None
        tr = (ctx.get("rates") or {}).get("tomorrow_refill") or {}
        selfuse_eff = float(tr.get("selfuse_weight_eff") or selfuse_weight)
        daily_load = None
        st_load = self.get_state("input_number.ai_solar_assumed_daily_load_kwh")
        if st_load not in (None, "unknown", "unavailable"):
            daily_load = _f(st_load)
        surplus_export_gbp = _f(
            self.get_state("input_number.ai_solar_assumed_surplus_export_gbp"), 0.12
        )
        if surplus_export_gbp is None:
            surplus_export_gbp = 0.12
        surplus_en = self.get_state("input_boolean.ai_solar_surplus_sell_enabled")
        surplus_enabled = surplus_en != "off"  # default on if helper missing

        # House load history (hybrid):
        # - Daily peaks: LTS statistics up to 400d (forever retention) + raw overlay
        # - Power rows: raw recorder ~28d for HH profile (keep_days ~35)
        hist_days: dict = {}
        hist_mean = None
        hist_n = 0
        hist_samples: list = []
        lts_days_n = 0
        raw_daily_days_n = 0
        hist_source: str | None = None
        power_hist: list = []
        today_used = opt_f(self.ENTITY_LOAD_DAILY)
        ref_d = None
        now_slot = None
        try:
            now = datetime.now(TZ)
            ref_d = now.date()
            now_slot = min(47, max(0, now.hour * 2 + (1 if now.minute >= 30 else 0)))
            raw_hist = self._fetch_load_daily_history(days=40)
            raw_peaks = daily_peaks_from_history(raw_hist, today_local=today_local)
            lts_rows = self._fetch_load_statistics_daily(days=400)
            # Prefer total_used change; fall back handled inside if rows empty
            lts_peaks = daily_peaks_from_statistics(
                lts_rows, today_local=today_local, prefer="change"
            )
            if int(lts_peaks.get("n") or 0) < 3:
                # Daily-reset sensor LTS as second try
                alt = self._fetch_statistics_daily(
                    self.ENTITY_LOAD_DAILY, days=400, types=["state", "change"]
                )
                alt_peaks = daily_peaks_from_statistics(
                    alt, today_local=today_local, prefer="state"
                )
                if int(alt_peaks.get("n") or 0) > int(lts_peaks.get("n") or 0):
                    lts_peaks = alt_peaks
            # LTS first (depth), raw overlays recent days
            peaks = merge_daily_peaks(
                lts_peaks, raw_peaks, today_local=today_local
            )
            hist_days = dict(peaks.get("days") or {})
            hist_mean = peaks.get("mean")
            hist_n = int(peaks.get("n") or 0)
            hist_samples = list(peaks.get("samples") or [])
            lts_days_n = int(lts_peaks.get("n") or 0)
            raw_daily_days_n = int(raw_peaks.get("n") or 0)
            hist_source = str(peaks.get("source") or "") or None
            self.log(
                f"load_history: days={hist_n} mean={hist_mean} "
                f"dated={len(hist_days)} source={peaks.get('source')} "
                f"raw_days={raw_daily_days_n} "
                f"lts_days={lts_days_n} "
                f"samples={hist_samples[-7:]} today_used={today_used}"
            )
        except Exception as e:
            self.log(f"load_history failed: {e}", level="WARNING")
        try:
            power_hist = self._fetch_entity_history(
                self.ENTITY_LOAD, days=28
            )
            self.log(
                f"load_power_history: rows={len(power_hist)} "
                f"(for weighted_hh_profile)"
            )
        except Exception as e:
            self.log(f"load_power_history failed: {e}", level="WARNING")
            power_hist = []

        # Full meter days for D22 settle; holiday strip is training-only (D11/HH).
        hist_days_for_settle = dict(hist_days)
        hol_on, hol_start, hol_end = self._holiday_window()
        skip_holiday: set[str] = set()
        try:
            led_hol = load_ledger()
            skip_holiday = known_holiday_days(led_hol)
            if hol_on and hol_start is not None and hol_end is not None:
                skip_holiday |= set(holiday_days_in_window(hol_start, hol_end))
                mark_holiday_days(led_hol, sorted(skip_holiday))
                save_ledger(led_hol)
        except Exception as e:
            self.log(f"holiday ledger mark failed: {e}", level="WARNING")
        if skip_holiday:
            if hist_days:
                hist_days = {
                    k: v
                    for k, v in hist_days.items()
                    if str(k)[:10] not in skip_holiday
                }
                hist_n = len(hist_days)
                hist_samples = list(hist_days.values())[-14:] if hist_days else []
                if hist_samples:
                    hist_mean = round(sum(hist_samples) / len(hist_samples), 2)
            if power_hist:
                kept_pwr = []
                for row in power_hist:
                    ts = str(row.get("last_changed") or row.get("last_updated") or "")
                    day_k = ts[:10]
                    if day_k and day_k in skip_holiday:
                        continue
                    kept_pwr.append(row)
                power_hist = kept_pwr
            self.log(
                f"holiday_exclude: days={sorted(skip_holiday)[-14:]} "
                f"hist_left={hist_n} power_rows={len(power_hist)} "
                f"settle_days={len(hist_days_for_settle)}"
            )

        pv_horizon = (ctx.get("pv") or {}).get("horizon")
        import_rates_by_day: dict = {}
        try:
            rate_hist = self._fetch_entity_history(self.ENTITY_IMPORT_NOW, days=28)
            import_rates_by_day = import_rates_by_day_from_history(rate_hist, tz=TZ)
            self.log(f"import_rate_history: days={len(import_rates_by_day)}")
        except Exception as e:
            self.log(f"import_rate_history failed: {e}", level="WARNING")
        outdoor_fc: dict = {}
        load_context = None
        try:
            outdoor_fc = self._outdoor_forecast_c() or {}
            load_context = self._build_load_context(
                today=ref_d or datetime.now(TZ).date(), outdoor=outdoor_fc
            )
        except Exception as e:
            self.log(f"load_context failed: {e}", level="WARNING")
            load_context = None
        surplus = build_surplus_economics(
            energy_now_kwh=energy,
            capacity_kwh=float(battery.get("capacity_kwh") or 32.0),
            hard_min_soc_pct=clamp_hard_min_soc_pct(self.get_state("input_number.ai_solar_soc_floor")),
            overnight_use_soc_pct=_f(
                self.get_state("input_number.ai_solar_overnight_use_soc"), 20.0
            ) or 20.0,
            post_export_buffer_soc_pct=_f(
                self.get_state("input_number.ai_solar_post_export_buffer_soc"), 3.0
            ) or 3.0,
            soc_spare_kwh=float(battery.get("spare_exportable_kwh") or 0.0),
            # Prefer dampened PV for surplus / sunny-tomorrow decisions
            pv_remaining_today_kwh=(
                (ctx.get("pv") or {}).get("solcast_remaining_today_kwh_dampened")
                if (ctx.get("pv") or {}).get("solcast_remaining_today_kwh_dampened")
                is not None
                else solcast_remaining
            ),
            pv_tomorrow_kwh=(
                (ctx.get("pv") or {}).get("solcast_tomorrow_kwh_dampened")
                if (ctx.get("pv") or {}).get("solcast_tomorrow_kwh_dampened") is not None
                else solcast_tomorrow
            ),
            assumed_daily_load_kwh=daily_load,
            load_power_w_now=opt_f(self.ENTITY_LOAD),
            hours_left_today=hours_left,
            assumed_peak_import_gbp=value_use,
            selfuse_weight_eff=selfuse_eff,
            min_export_spread_gbp=min_export_spread,
            assumed_tomorrow_surplus_export_gbp=float(surplus_export_gbp),
            surplus_sell_enabled=surplus_enabled,
            export_remaining=export_rem,
            export_tomorrow=export_tom,
            export_past=export_past,
            export_today_all=export_today_all,
            history_days=hist_days,
            ref_date=ref_d,
            history_daily_mean_kwh=hist_mean,
            history_days_sampled=hist_n,
            history_samples=hist_samples,
            today_used_kwh=today_used,
            pv_horizon=pv_horizon,
            tomorrow_refill=tr,
            p_export_kw=power.get("p_export_kw"),
            power_history_rows=power_hist or None,
            now_slot=now_slot,
            local_tz=TZ,
            import_now_gbp=opt_f(self.ENTITY_IMPORT_NOW),
            import_tomorrow=tomorrow_import_slots,
            import_remaining_today=today_import_slots,
            planned_pv_remaining_kwh=(
                (ctx.get("pv") or {}).get(
                    "solcast_remaining_today_kwh_planned_cover"
                )
                if (ctx.get("pv") or {}).get(
                    "solcast_remaining_today_kwh_planned_cover"
                )
                is not None
                else (ctx.get("pv") or {}).get(
                    "solcast_remaining_today_kwh_planned"
                )
            ),
            p_charge_kw=power.get("p_charge_kw"),
            now=datetime.now(TZ),
            min_charge_spread_gbp=min_spread,
            peak_start=str(peak_start)[:5],
            peak_end=str(peak_end)[:5],
            live_soc_drop_pct=(
                (float(self._last_plan_soc) - float(soc))
                if self._last_plan_soc is not None
                else None
            ),
            live_elapsed_h=(
                ((_time.monotonic() - float(self._last_plan_mono)) / 3600.0)
                if self._last_plan_mono
                else None
            ),
            import_rates_by_day=import_rates_by_day or None,
            load_context=load_context,
        )
        # Attach hybrid history depth so §7 / sensors show HH vs LTS clearly
        lf = surplus.get("load_forecast") or {}
        lf["lts_days_n"] = int(lts_days_n)
        lf["raw_daily_days_n"] = int(raw_daily_days_n)
        lf["daily_history_days_n"] = int(hist_n)
        if hist_source:
            lf["history_source"] = hist_source
        # Profile day count: primary comparable_n under weighted_hh; keep alias
        if lf.get("load_method") == "weighted_hh_profile":
            lf["profile_days_n"] = int(
                lf.get("comparable_days_n") or lf.get("history_days_sampled") or 0
            )
        surplus["load_forecast"] = lf
        # D22/D24: settle accuracy, apply load 5d scale + PV 14d site scale
        try:
            acc = self._refresh_forecast_accuracy(
                load_by_day=hist_days_for_settle,
                today=ref_d or datetime.now(TZ).date(),
                today_local=today_local,
            )
            lf = apply_load_accuracy_scale(lf, float(acc.get("load_scale") or 1.0))
            surplus["load_forecast"] = lf
            ctx.setdefault("pv", {})
            ctx["pv"] = apply_pv_accuracy_scale(
                ctx.get("pv") or {},
                float(acc.get("pv_scale") or 1.0),
            )
            ctx["forecast_accuracy"] = {
                "line": acc.get("line"),
                "days": acc.get("days"),
                "history": acc.get("history"),
                "history_table_html": acc.get("history_table_html"),
                "rolling": acc.get("rolling"),
                "load_scale": acc.get("load_scale"),
                "pv_scale": acc.get("pv_scale"),
                "mean_pct": acc.get("mean_pct"),
            }
            self._last_forecast_accuracy = ctx["forecast_accuracy"]
            acc["ledger"] = acc.get("ledger")
            self._accuracy_ledger = acc.get("ledger")
            self.log(
                f"forecast_accuracy: {acc.get('line')} "
                f"load_scale={acc.get('load_scale')} pv_scale={acc.get('pv_scale')}"
            )
        except Exception as e:
            self.log(f"forecast_accuracy refresh failed: {e}", level="WARNING")
        lf = apply_holiday_load(
            surplus.get("load_forecast") or lf,
            enabled=hol_on,
            start=hol_start,
            end=hol_end,
            ref_date=ref_d,
            now=datetime.now(TZ),
            hours_left_today=hours_left,
        )
        surplus["load_forecast"] = lf
        try:
            outdoor = outdoor_fc or self._outdoor_forecast_c()
            if outdoor:
                lf["outdoor_c"] = outdoor
            ufh = self._learn_ufh_kwh_per_hh(lf.get("daily_slot_profiles"))
            if ufh is not None:
                lf["ufh_kwh_per_hh"] = ufh
            self.log(
                f"load_adjust: ufh_kwh_per_hh={lf.get('ufh_kwh_per_hh')} "
                f"outdoor_days={len(outdoor or {})} "
                f"rate_days={len(import_rates_by_day)}"
            )
        except Exception as e:
            self.log(f"load_adjust failed: {e}", level="WARNING")
        surplus["load_forecast"] = lf
        # Rebuild horizon with season load forecast (better than helper-only pack pass)
        daily_eff = (
            lf.get("full_day_today_kwh")
            or lf.get("assumed_daily_load_kwh")
            or lf.get("tomorrow_kwh")
            or daily_load
        )
        forward_loads = dict(lf.get("forward_day_loads") or {})
        hz_in = (ctx.get("pv") or {}).get("horizon") or {}
        hz_days = list(hz_in.get("days") or [])
        if hz_days and daily_eff is not None:
            try:
                rows = []
                for d in hz_days:
                    # Prefer original raw if present; else already-dampened
                    raw_v = d.get("raw_kwh")
                    if raw_v is None:
                        raw_v = d.get("dampened_kwh")
                    if raw_v is None:
                        continue
                    # Per-forward-day load when profile/season map available
                    day_load = float(daily_eff)
                    off = d.get("offset_days")
                    try:
                        off_i = int(off) if off is not None else None
                    except (TypeError, ValueError):
                        off_i = None
                    if off_i is not None and ref_d is not None:
                        key = (ref_d + timedelta(days=off_i)).isoformat()
                        if key in forward_loads:
                            day_load = float(forward_loads[key])
                    elif d.get("load_kwh") is not None:
                        try:
                            day_load = float(d.get("load_kwh"))
                        except (TypeError, ValueError):
                            pass
                    rows.append(
                        {
                            "offset_days": d.get("offset_days"),
                            "label": d.get("label"),
                            "raw_kwh": raw_v,
                            "estimate10_kwh": d.get("estimate10_kwh"),
                            "load_kwh": day_load,
                        }
                    )
                rem_pv_raw = (ctx.get("pv") or {}).get("solcast_remaining_today_kwh_raw")
                rem_pv_e10 = (ctx.get("pv") or {}).get("estimate10_remaining_kwh")
                rem_load = lf.get("remaining_today_kwh")
                has_today = any(int(r.get("offset_days") or -1) == 0 for r in rows)
                if (
                    not has_today
                    and rem_pv_raw is not None
                    and rem_load is not None
                ):
                    rows.insert(
                        0,
                        {
                            "offset_days": 0,
                            "label": "today remaining",
                            "raw_kwh": rem_pv_raw,
                            "estimate10_kwh": rem_pv_e10,
                            "load_kwh": rem_load,
                        },
                    )
                elif has_today and rem_load is not None:
                    for r in rows:
                        if int(r.get("offset_days") or -1) == 0:
                            r["load_kwh"] = rem_load
                            break
                if rows:
                    # Values may already be dampened when raw missing; scale=1 keeps them
                    scale = float((ctx.get("pv") or {}).get("scale_applied") or 1.0)
                    # If we still have raw_kwh from pack (pre-dampen), re-apply scale
                    has_raw = any(
                        (d.get("raw_kwh") is not None and d.get("dampened_kwh") is not None)
                        for d in hz_days
                    )
                    rem_scale = float(
                        (ctx.get("pv") or {}).get("remaining_scale_applied") or scale
                    )
                    new_hz = build_pv_horizon(
                        day_forecasts=rows,
                        daily_load_kwh=float(daily_eff),
                        dampen_scale=scale if has_raw else 1.0,
                        remaining_scale=rem_scale if has_raw else 1.0,
                    )
                    ctx.setdefault("pv", {})["horizon"] = new_hz
                    # Recompute balance + surplus path with refined horizon
                    hard_min = clamp_hard_min_soc_pct(self.get_state("input_number.ai_solar_soc_floor"))
                    overnight = (
                        _f(self.get_state("input_number.ai_solar_overnight_use_soc"), 20.0)
                        or 20.0
                    )
                    post_buf = (
                        _f(
                            self.get_state("input_number.ai_solar_post_export_buffer_soc"),
                            3.0,
                        )
                        or 3.0
                    )
                    rem_pv = (
                        (ctx.get("pv") or {}).get("solcast_remaining_today_kwh_dampened")
                        if (ctx.get("pv") or {}).get("solcast_remaining_today_kwh_dampened")
                        is not None
                        else solcast_remaining
                    )
                    tom_pv = (
                        (ctx.get("pv") or {}).get("solcast_tomorrow_kwh_dampened")
                        if (ctx.get("pv") or {}).get("solcast_tomorrow_kwh_dampened")
                        is not None
                        else solcast_tomorrow
                    )
                    pb2 = compute_pv_balance(
                        energy_now_kwh=energy,
                        capacity_kwh=float(battery.get("capacity_kwh") or 32.0),
                        hard_min_soc_pct=hard_min,
                        overnight_use_soc_pct=overnight,
                        post_export_buffer_soc_pct=post_buf,
                        pv_remaining_today_kwh=rem_pv,
                        pv_tomorrow_kwh=tom_pv,
                        load_forecast=lf,
                        soc_spare_kwh=float(battery.get("spare_exportable_kwh") or 0.0),
                        pv_horizon=new_hz,
                    )
                    surplus["pv_balance"] = pb2
                    n_b = int(surplus.get("export_slots_clear_surplus_gate") or 0)
                    any_surplus = bool(
                        surplus_enabled
                        and pb2.get("surplus_mode")
                        and n_b > 0
                        and float(pb2.get("sellable_surplus_kwh") or 0) >= 0.5
                    )
                    surplus["any_surplus_clears"] = any_surplus
                    surplus["spill_risk"] = bool(pb2.get("spill_risk"))
                    surplus["prefer_export_surplus"] = bool(any_surplus)
                    # Re-evaluate D18 with refined horizon
                    d26b = evaluate_horizon_deficit_hold(
                        horizon_ok=bool(pb2.get("horizon_ok", True)),
                        horizon_reason=pb2.get("horizon_reason"),
                        horizon_deficit_kwh=float(pb2.get("horizon_deficit_kwh") or 0.0),
                        horizon_weak_days=pb2.get("horizon_weak_days"),
                        horizon_days_available=pb2.get("horizon_days_available"),
                    )
                    surplus["horizon_reserve_active"] = bool(
                        d26b.get("horizon_reserve_active")
                        or pb2.get("weather_bridge_active")
                    )
                    surplus["horizon_deficit_hold"] = d26b
                    surplus["weather_bridge_active"] = bool(
                        pb2.get("weather_bridge_active")
                    )
                    arb2 = evaluate_negative_arbitrage(
                        energy_now_kwh=energy,
                        capacity_kwh=float(battery.get("capacity_kwh") or 32.0),
                        hard_min_soc_pct=hard_min,
                        post_export_buffer_soc_pct=post_buf,
                        tomorrow_refill=tr,
                        horizon_ok=bool(pb2.get("horizon_ok", True)),
                        prefer_hold_for_horizon_deficit=False,
                        weather_bridge_active=bool(pb2.get("weather_bridge_active")),
                        p10_after_refill_ok=bool(pb2.get("p10_after_refill_ok") or False),
                        export_remaining=export_rem,
                        p_export_kw=power.get("p_export_kw"),
                        drain_until_refill_kwh=drain_until_refill_starts_kwh(
                            remaining_today_kwh=float(rem_load or 0.0),
                            overnight_after_midnight_kwh=lf.get(
                                "overnight_after_midnight_kwh"
                            ),
                            overnight_use_kwh=float(lf.get("overnight_kwh_est") or 0.0),
                            first_refill_start_m=tr.get("first_negative_start_m"),
                            profile_kwh=lf.get("profile_kwh"),
                            planned_pv_remaining_kwh=float(rem_pv or 0.0),
                            live_drain_kw=surplus.get("live_house_drain_kw"),
                            now_m=datetime.now(TZ).hour * 60 + datetime.now(TZ).minute,
                        ),
                    )
                    surplus["arbitrage"] = arb2
                    surplus["prefer_negative_arbitrage"] = bool(
                        arb2.get("prefer_negative_arbitrage")
                    )
                    surplus["arbitrage_mode"] = bool(arb2.get("arbitrage_mode"))
                    surplus["sellable_arbitrage_kwh"] = arb2.get(
                        "sellable_arbitrage_kwh"
                    )
                    if surplus["prefer_negative_arbitrage"]:
                        sell_a = float(arb2.get("sellable_arbitrage_kwh") or 0)
                        pb2["sellable_arbitrage_kwh"] = sell_a
                        if sell_a > float(pb2.get("sellable_surplus_kwh") or 0):
                            pb2["sellable_surplus_kwh"] = round(sell_a, 2)
                    apply_d19_d25_to_surplus(
                        surplus,
                        export_past=export_past,
                        export_today_all=export_today_all,
                        export_tomorrow=export_tom,
                        export_remaining=export_rem,
                        p_export_kw=power.get("p_export_kw"),
                        peak_start=str(peak_start)[:5],
                        peak_end=str(peak_end)[:5],
                        local_tz=TZ,
                        import_remaining_today=today_import_slots,
                        import_tomorrow=tomorrow_import_slots,
                        planned_pv_remaining_kwh=(
                            (ctx.get("pv") or {}).get(
                                "solcast_remaining_today_kwh_planned_cover"
                            )
                            if (ctx.get("pv") or {}).get(
                                "solcast_remaining_today_kwh_planned_cover"
                            )
                            is not None
                            else (ctx.get("pv") or {}).get(
                                "solcast_remaining_today_kwh_planned"
                            )
                        ),
                        p_charge_kw=power.get("p_charge_kw"),
                        now=datetime.now(TZ),
                        assumed_peak_import_gbp=value_use,
                        min_charge_spread_gbp=min_spread,
                        energy_now_kwh=energy,
                        capacity_kwh=float(battery.get("capacity_kwh") or 32.0),
                        hard_min_soc_pct=hard_min,
                        post_export_buffer_soc_pct=post_buf,
                        live_drain_kw=surplus.get("live_drain_kw"),
                    )
            except Exception as e:
                self.log(f"horizon refine failed: {e}", level="WARNING")

        # D18: deepen battery spare/keep when arbitrage is active (for V4/spare sensors)
        bts = surplus.get("buy_to_sell") or {}
        self.log(
            f"D23 buy_to_sell: eligible={bts.get('eligible')} "
            f"gap={bts.get('gap_gbp')} min={bts.get('min_gap_gbp')} "
            f"export={bts.get('best_export_gbp')} import={bts.get('cheapest_import_gbp')}"
        )

        if surplus.get("prefer_negative_arbitrage") or surplus.get("arbitrage_mode"):
            try:
                battery = build_battery_context(
                    soc_pct=soc,
                    energy_kwh=energy,
                    capacity_ah=ah if ah > 0 else None,
                    hard_min_soc_pct=clamp_hard_min_soc_pct(
                        self.get_state("input_number.ai_solar_soc_floor")
                    ),
                    overnight_use_soc_pct=_f(
                        self.get_state("input_number.ai_solar_overnight_use_soc"), 20.0
                    ),
                    post_export_buffer_soc_pct=_f(
                        self.get_state("input_number.ai_solar_post_export_buffer_soc"),
                        3.0,
                    ),
                    extra_hold_kwh=0.0,
                    capacity_default=float(
                        self.args.get("battery_capacity_kwh_default", 32.0)
                    ),
                    tomorrow_refill_kwh=refill.get("refill_kwh_capped", 0.0),
                    arbitrage_mode=True,
                )
                arb_keep = surplus.get("arbitrage") or {}
                if arb_keep.get("arbitrage_keep_soc_pct") is not None:
                    battery["arbitrage_keep_soc_pct"] = arb_keep["arbitrage_keep_soc_pct"]
                    if arb_keep.get("arbitrage_keep_kwh") is not None:
                        battery["arbitrage_keep_kwh"] = arb_keep["arbitrage_keep_kwh"]
                ctx["battery"] = battery
                pb_a = surplus.get("pv_balance") or {}
                sell_a = float(
                    surplus.get("sellable_arbitrage_kwh")
                    or pb_a.get("sellable_arbitrage_kwh")
                    or battery.get("spare_exportable_kwh")
                    or 0
                )
                pb_a["soc_spare_kwh"] = round(
                    float(battery.get("spare_exportable_kwh") or 0), 2
                )
                if sell_a > float(pb_a.get("sellable_surplus_kwh") or 0):
                    pb_a["sellable_surplus_kwh"] = round(sell_a, 2)
                surplus["pv_balance"] = pb_a
            except Exception as e:
                self.log(f"arbitrage battery rebuild failed: {e}", level="WARNING")

        ctx["surplus"] = surplus
        if (surplus.get("agile_buy") or {}).get("fill_bridge"):
            ctx["constraints"]["charge_soc_ceiling"] = 100
        else:
            ctx["constraints"]["charge_soc_ceiling"] = 90
        # Dual-tranche rates on the export gate, for the sensors and the log.
        gate["min_export_rate_reserve"] = surplus["tranches"]["min_export_rate_reserve"]
        gate["min_export_rate_surplus"] = surplus["tranches"]["min_export_rate_surplus"]
        gate["min_export_rate_arbitrage"] = surplus["tranches"].get(
            "min_export_rate_arbitrage", 0.0
        )
        gate["any_surplus_clears"] = surplus["any_surplus_clears"]
        gate["prefer_negative_arbitrage"] = surplus.get("prefer_negative_arbitrage")
        gate["recommended_mode_hint"] = surplus["recommended_mode_hint"]
        # If surplus/arbitrage path open, allow "clears" for coarse pre-gate
        if surplus["any_surplus_clears"] or surplus.get("prefer_negative_arbitrage"):
            gate["any_remaining_slot_clears_gate"] = True
            if surplus.get("prefer_negative_arbitrage"):
                gate["min_export_rate_to_sell"] = surplus["tranches"].get(
                    "min_export_rate_arbitrage", 0.0
                )
            else:
                gate["min_export_rate_to_sell"] = surplus["tranches"][
                    "min_export_rate_surplus"
                ]
        ctx["derived"]["export_gate"] = gate
        lf = surplus.get("load_forecast") or {}
        ctx["history_signals"] = build_history_signals(
            pv_etoday_kwh=pv_etoday,
            grid_etotal_from_kwh=opt_f(self.ENTITY_GRID_FROM),
            grid_etotal_to_kwh=opt_f(self.ENTITY_GRID_TO),
            battery_etoday_charge_kwh=opt_f(self.ENTITY_BATT_ETODAY_CHG),
            battery_etoday_discharge_kwh=opt_f(self.ENTITY_BATT_ETODAY_DIS),
            load_comparable_n=int(lf.get("comparable_days_n") or 0),
            load_method=lf.get("load_method"),
            load_confidence=lf.get("confidence"),
            pv_pack=ctx.get("pv"),
        )
        self.log(
            f"history_signals: sources={ctx['history_signals'].get('sources')} "
            f"conf={ctx['history_signals'].get('confidence')} "
            f"pv_etoday={pv_etoday}"
        )
        self.log(
            f"load_forecast: method={lf.get('load_method')} source={lf.get('source')} "
            f"daily={lf.get('assumed_daily_load_kwh')} remain={lf.get('remaining_today_kwh')} "
            f"tom={lf.get('tomorrow_kwh')} conf={lf.get('confidence')} "
            f"comparable_n={lf.get('comparable_days_n')} "
            f"lts_days={lf.get('lts_days_n')} daily_hist={lf.get('daily_history_days_n')} "
            f"season={lf.get('season_filtered')} "
            f"inday={lf.get('inday_scale')} overnight={lf.get('overnight_kwh_est')} "
            f"profile_slots={lf.get('profile_slots_n')} "
            f"acc_scale={lf.get('accuracy_scale')} "
            f"holiday={lf.get('holiday_applied')} "
            f"holiday_daily={lf.get('holiday_daily_kwh')}"
        )
        pb = surplus.get("pv_balance") or {}
        arb = surplus.get("arbitrage") or {}
        self.log(
            f"surplus: hint={surplus['recommended_mode_hint']} "
            f"sellable={pb.get('sellable_surplus_kwh')} "
            f"true_surplus={pb.get('true_surplus_kwh')} "
            f"sunny_tom={pb.get('sunny_tomorrow')} "
            f"horizon_ok={pb.get('horizon_ok')} "
            f"horizon_reason={pb.get('horizon_reason')} "
            f"horizon_days={pb.get('horizon_days_available')} "
            f"horizon_deficit={pb.get('horizon_deficit_kwh')} "
            f"pv_forward={pb.get('pv_forward_kwh')} "
            f"weather_bridge={surplus.get('weather_bridge_active') or pb.get('weather_bridge_active')} "
            f"p10_ok={pb.get('p10_horizon_ok')} "
            f"p10_def={pb.get('p10_deficit_kwh')} "
            f"p10_after={pb.get('p10_after_refill_ok')} "
            f"spill_tom={pb.get('spill_tomorrow_kwh')} "
            f"headroom_am={pb.get('headroom_morning_kwh')} "
            f"spill_risk={pb.get('spill_risk')} "
            f"prefer_export={surplus.get('prefer_export_surplus')} "
            f"prefer_arb={surplus.get('prefer_negative_arbitrage')} "
            f"prefer_d26={surplus.get('prefer_hold_for_horizon_deficit')} "
            f"reserve_d26={surplus.get('horizon_reserve_active')} "
            f"hole_d26={surplus.get('prefer_charge_horizon_hole')} "
            f"d29={((surplus.get('agile_buy') or {}).get('reason'))} "
            f"d29_kwh={((surplus.get('agile_buy') or {}).get('charge_kwh'))} "
            f"live_hold={((surplus.get('agile_buy') or {}).get('live_hold'))} "
            f"live_drain={surplus.get('live_drain_kw')} "
            f"cover_ok={((surplus.get('agile_buy') or {}).get('cover_ok'))} "
            f"prefer_d19={surplus.get('prefer_hold_for_better_export')} "
            f"prefer_d25={surplus.get('prefer_split_sell')} "
            f"sell_tonight={(surplus.get('split_sell') or {}).get('sell_tonight_kwh')} "
            f"pipe={(surplus.get('split_sell') or {}).get('peak_pipe_kwh')} "
            f"must_sell={(surplus.get('split_sell') or {}).get('must_sell_kwh')} "
            f"d19_src={(surplus.get('forward_export') or {}).get('baseline_source')} "
            f"d19_band={(surplus.get('forward_export') or {}).get('peak_band_start')}-"
            f"{(surplus.get('forward_export') or {}).get('peak_band_end')} "
            f"tom_exp_max={surplus.get('export_max_tomorrow_gbp')} "
            f"past_exp_avg={surplus.get('export_avg_past_gbp')} "
            f"sellable_arb={surplus.get('sellable_arbitrage_kwh')} "
            f"arb_keep={arb.get('arbitrage_keep_soc_pct')} "
            f"neg_h={tr.get('negative_hours')} "
            f"min_A={surplus['tranches']['min_export_rate_reserve']} "
            f"min_B={surplus['tranches']['min_export_rate_surplus']} "
            f"slots_B={surplus['export_slots_clear_surplus_gate']} "
            f"max_export={surplus['export_max_gbp']}"
        )

        return ctx

    def _invalidate_history_cache(self, reason: str = "") -> None:
        cache = getattr(self, "_history_cache", None)
        n = len(cache) if isinstance(cache, dict) else 0
        self._history_cache = {}
        if n:
            self.log(f"history_cache invalidate n={n} reason={reason or 'manual'}")

    def _fetch_entity_history(self, entity_id: str, days: int = 14) -> list:
        """Pull recorder history for any entity (AppDaemon get_history).

        Returns flat list of {state, last_changed, ...} or [] on failure.
        Cached in-process for HISTORY_CACHE_TTL_S (flushed on primary/midnight).
        """
        key = _hist_cache_key_entity(entity_id, days)
        cache = getattr(self, "_history_cache", None)
        if not isinstance(cache, dict):
            self._history_cache = {}
            cache = self._history_cache
        now_mono = _time.monotonic()
        hit = _hist_cache_lookup_v2(cache, key, now_mono)
        if hit is not None:
            self.log(
                f"history_cache hit kind=hist entity={entity_id} days={int(days)} "
                f"rows={len(hit)}"
            )
            return hit

        end = datetime.now(TZ)
        start = end - timedelta(days=days)
        try:
            hist = self.get_history(
                entity_id=entity_id,
                start_time=start,
                end_time=end,
            )
        except TypeError:
            try:
                hist = self.get_history(
                    entity_id=entity_id,
                    days=days,
                )
            except Exception:
                hist = None
        except Exception:
            hist = None

        if not hist:
            rows: list = []
        elif isinstance(hist, list) and hist and isinstance(hist[0], list):
            rows = hist[0]
        elif isinstance(hist, list):
            rows = hist
        else:
            rows = []
        if not isinstance(rows, list):
            rows = []
        # Empty recorder results cache for 5 min (F-24).
        _hist_cache_store_v2(cache, key, rows, now_mono)
        return list(rows)

    def _build_load_context(self, *, today, outdoor: dict) -> dict | None:
        """Guest + outside-temperature inputs for the load forecast.

        Read-only. None (current behaviour) when neither signal is usable.
        Guest days come from input_text.annexe_guest_stays, else the manual
        input_boolean.annexe_guests_in history. Temperature is the Outside
        sensor's daily LTS mean for history and the weather forecast mean for
        today to +2 days.
        """
        stays_raw = self.get_state(self.ENTITY_GUEST_STAYS)
        stays = parse_guest_stays(stays_raw)
        now = datetime.now(TZ)
        hist_on: dict = {}
        try:
            hist_on = on_fraction_by_day(
                self._fetch_entity_history(self.ENTITY_GUESTS_IN, days=30),
                tz=TZ,
                now=now,
            )
        except Exception as e:
            self.log(f"guest_history failed: {e}", level="WARNING")
        helper_now = None
        gi = str(self.get_state(self.ENTITY_GUESTS_IN) or "").lower()
        if gi in ("on", "off"):
            helper_now = gi == "on"
        if not stays and not hist_on and helper_now is None:
            return None
        hist_days = [today - timedelta(days=n) for n in range(0, 36)]
        fut_days = [today + timedelta(days=n) for n in range(0, 8)]
        gmap = guest_day_map(
            sorted(set(hist_days + fut_days)),
            stays=stays,
            hist_on=hist_on,
            helper_on_now=helper_now,
            today=today,
        )
        # Annexe schedule (annexe_control app): on at check-in 11:00, off at check-out
        # 11:00, floors set back 22:30-05:00. Only used while the app is active.
        target_vec: dict = {}
        auto_share = None
        try:
            ac = self.get_state(self.ENTITY_ANNEXE_CONTROL, attribute="all") or {}
            ac_attrs = ac.get("attributes") or {}
            if (
                stays
                and str(ac.get("state") or "") in ("no_guest", "guest_day", "guest_night", "checkout")
                and str(ac_attrs.get("enabled")).lower() == "true"
            ):
                # share of the heat loads (boiler + 3 floors) the app drives; devices in
                # manual mode keep the old whole-day guest fraction. Derived from the
                # skipped_manual list (a 0.0 auto_share attribute is not reliably published).
                sm = ac_attrs.get("skipped_manual")
                if isinstance(sm, list):
                    heat = {"boiler", "floor_living", "floor_bedroom", "floor_bathroom"}
                    auto_share = 1.0 - len(heat.intersection(str(x) for x in sm)) / 4.0
                else:
                    try:
                        auto_share = float(ac_attrs.get("auto_share"))
                    except (TypeError, ValueError):
                        auto_share = 1.0
                for d in fut_days:
                    target_vec[d.isoformat()] = schedule_guest_vector(d, stays, auto_share)
        except Exception as e:
            self.log(f"annexe_schedule failed: {e}", level="WARNING")
            target_vec = {}
        temp_by_day: dict = {}
        try:
            temp_by_day = daily_mean_from_statistics(
                self._fetch_statistics_daily(
                    self.ENTITY_OUTDOOR, days=36, types=["mean"]
                ),
                tz=TZ,
            )
        except Exception as e:
            self.log(f"temp_history failed: {e}", level="WARNING")
        target_temp: dict = {}
        for n in range(0, 3):
            d = today + timedelta(days=n)
            t = forecast_day_mean_c(outdoor, d)
            if t is not None:
                target_temp[d.isoformat()] = round(t, 2)
        source = (
            "stays_helper" if stays else ("guests_in_toggle" if hist_on or helper_now is not None else "none")
        )
        ctx = {
            "guest_by_day": gmap,
            "target_guest_by_day": {k: v for k, v in gmap.items() if k >= today.isoformat()},
            "target_guest_vec_by_day": target_vec,
            "temp_by_day": temp_by_day,
            "target_temp_by_day": target_temp,
            "source": source,
        }
        self.log(
            f"load_context: source={source} stays={len(stays)} "
            f"guest_today={gmap.get(today.isoformat())} "
            f"guest_tomorrow={gmap.get((today + timedelta(days=1)).isoformat())} "
            f"temp_hist_days={len(temp_by_day)} target_temp={target_temp} "
            f"schedule={'on auto_share=' + str(auto_share) if target_vec else 'off'}"
        )
        return ctx

    def _outdoor_forecast_c(self) -> dict:
        """Hourly local forecast as {YYYY-MM-DD: {HH:MM: celsius}}.

        Empty when no hourly series exists. The current temperature is not
        stretched across the day, so heating stays off until a real forecast
        arrives.
        """
        entity = self.ENTITY_WEATHER
        rows: list = []
        try:
            result = self.call_service(
                "weather/get_forecasts",
                entity_id=entity,
                type="hourly",
                return_response=True,
            )
            rows = self._hourly_forecast_rows(result, entity)
        except Exception as e:
            self.log(f"outdoor_forecast service failed: {e}", level="WARNING")
            rows = []
        if not rows:
            try:
                result = self.call_service(
                    "weather.get_forecasts",
                    {"entity_id": entity, "type": "hourly"},
                    return_response=True,
                )
                rows = self._hourly_forecast_rows(result, entity)
            except Exception as e:
                self.log(f"outdoor_forecast retry failed: {e}", level="WARNING")
                rows = []
        if not rows:
            try:
                raw = self.get_state(entity, attribute="all")
            except Exception:
                raw = None
            attrs = raw.get("attributes") if isinstance(raw, dict) else {}
            forecast = attrs.get("forecast") if isinstance(attrs, dict) else None
            if isinstance(forecast, list):
                rows = [
                    row
                    for row in forecast
                    if isinstance(row, dict)
                    and (row.get("datetime") or row.get("start") or row.get("time"))
                ]
        out = outdoor_c_from_forecast(rows, tz=TZ)
        self.log(
            f"outdoor_forecast: hours={sum(len(v) for v in out.values())} days={len(out)}"
        )
        return out

    @staticmethod
    def _hourly_forecast_rows(result: object, entity_id: str) -> list:
        found: list = []

        def walk(node: object) -> None:
            if isinstance(node, list):
                hourly = [
                    row
                    for row in node
                    if isinstance(row, dict)
                    and (row.get("datetime") or row.get("start") or row.get("time"))
                    and (row.get("temperature") is not None or row.get("temp") is not None)
                ]
                if len(hourly) >= 2:
                    found.extend(hourly)
                    return
                for item in node:
                    walk(item)
                return
            if not isinstance(node, dict):
                return
            if entity_id in node:
                walk(node[entity_id])
                return
            forecast = node.get("forecast")
            if isinstance(forecast, list):
                walk(forecast)
                return
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)

        walk(result)
        return found

    def _learn_ufh_kwh_per_hh(self, load_profiles: object) -> float | None:
        """Extra kWh per half-hour when the floor heating was actually on.

        None when the recorder sample is thinner than four on-slots and four
        off-slots. No kilowatt constant is substituted.
        """
        if not isinstance(load_profiles, dict) or not load_profiles:
            self.log("ufh_learn: no daily slot profiles")
            return None
        soc = slot_series_from_history(
            self._fetch_entity_history(self.ENTITY_SOC, days=14), tz=TZ, kind="number"
        )
        outdoor = slot_series_from_history(
            self._fetch_entity_history(self.ENTITY_OUTDOOR, days=14),
            tz=TZ,
            kind="number",
        )
        heat = slot_series_from_history(
            self._fetch_entity_history(self.ENTITY_UFH_CLIMATE, days=14),
            tz=TZ,
            kind="heat",
        )
        kwh = ufh_kwh_per_hh(
            load_kwh_by_day=load_profiles,
            soc_by_day=soc,
            outdoor_by_day=outdoor,
            heating_on_by_day=heat,
        )
        self.log(
            f"ufh_learn: kwh_per_hh={kwh} soc_days={len(soc)} "
            f"outdoor_days={len(outdoor)} heat_days={len(heat)} "
            f"load_days={len(load_profiles)}"
        )
        return kwh

    def _refresh_forecast_accuracy(
        self,
        *,
        load_by_day: dict,
        today,
        today_local: str | None,
    ) -> dict:
        """Settle last-N-day actuals from LTS and compute rolling scales."""
        pv_by_day: dict = {}
        try:
            pv_rows = self._fetch_statistics_daily(
                self.ENTITY_PV_ETOTAL, days=21, types=["change", "state"]
            )
            pv_peaks = daily_peaks_from_statistics(
                pv_rows, today_local=today_local, prefer="change", min_day_kwh=0.5
            )
            pv_by_day = dict(pv_peaks.get("days") or {})
            if len(pv_by_day) < 3:
                raw_pv = self._fetch_entity_history(self.ENTITY_PV_ETODAY, days=14)
                raw_peaks = daily_peaks_from_history(
                    raw_pv, today_local=today_local, min_day_kwh=0.5
                )
                if int(raw_peaks.get("n") or 0) > len(pv_by_day):
                    pv_by_day = dict(raw_peaks.get("days") or {})
            self.log(
                f"pv_history: days={len(pv_by_day)} "
                f"samples={list(pv_by_day.items())[-5:]}"
            )
        except Exception as e:
            self.log(f"pv_history failed: {e}", level="WARNING")
        pv_hourly_by_day: dict = {}
        try:
            hour_rows = self._fetch_statistics_daily(
                self.ENTITY_PV_ETOTAL,
                days=16,
                types=["change", "state"],
                period="hour",
            )
            pv_hourly_by_day = hourly_kwh_by_day(hour_rows, today=today)
            self.log(f"pv_hourly: days={len(pv_hourly_by_day)}")
        except Exception as e:
            self.log(f"pv_hourly failed: {e}", level="WARNING")
        sold_by_day = self._energy_days_from_lts(
            self.ENTITY_GRID_TO, today_local=today_local, label="sold"
        )
        bought_by_day = self._energy_days_from_lts(
            self.ENTITY_GRID_FROM, today_local=today_local, label="bought"
        )
        batt_chg_by_day = self._energy_days_from_lts(
            self.ENTITY_BATT_ETOTAL_CHG, today_local=today_local, label="batt_chg"
        )
        batt_dis_by_day = self._energy_days_from_lts(
            self.ENTITY_BATT_ETOTAL_DIS, today_local=today_local, label="batt_dis"
        )
        return refresh_accuracy(
            load_by_day=load_by_day or {},
            pv_by_day=pv_by_day,
            today=today,
            sold_by_day=sold_by_day,
            bought_by_day=bought_by_day,
            batt_charge_by_day=batt_chg_by_day,
            batt_discharge_by_day=batt_dis_by_day,
            pv_hourly_by_day=pv_hourly_by_day,
        )

    def _energy_days_from_lts(
        self,
        entity_id: str,
        *,
        today_local: str | None,
        label: str,
        days: int = 60,
    ) -> dict:
        """Daily kWh from a lifetime total (LTS change). Missing days stay empty."""
        out: dict = {}
        try:
            rows = self._fetch_statistics_daily(
                entity_id, days=days, types=["change", "state"]
            )
            peaks = daily_peaks_from_statistics(
                rows, today_local=today_local, prefer="change", min_day_kwh=0.05
            )
            out = dict(peaks.get("days") or {})
            self.log(f"{label}_history: days={len(out)}")
        except Exception as e:
            self.log(f"{label}_history failed: {e}", level="WARNING")
        return out

    def _record_forecast_accuracy(self, ctx: dict) -> None:
        """Persist today's / tomorrow's used+raw forecasts into the accuracy ledger."""
        acc = ctx.get("forecast_accuracy") or {}
        ledger = getattr(self, "_accuracy_ledger", None)
        if ledger is None:
            ledger = (acc.get("ledger") if isinstance(acc, dict) else None)
        if not isinstance(ledger, dict):
            return
        lf = ((ctx.get("surplus") or {}).get("load_forecast")) or {}
        pv = ctx.get("pv") or {}
        today = datetime.now(TZ).date()
        record_forecasts(
            ledger,
            plan_date=today,
            load_today_kwh=lf.get("full_day_today_kwh") or lf.get("assumed_daily_load_kwh"),
            load_today_raw_kwh=lf.get("accuracy_raw_full_day_today_kwh")
            or lf.get("full_day_today_kwh"),
            load_tomorrow_kwh=lf.get("tomorrow_kwh"),
            load_tomorrow_raw_kwh=lf.get("accuracy_raw_tomorrow_kwh")
            or lf.get("tomorrow_kwh"),
            pv_today_raw_kwh=pv.get("solcast_today_kwh_raw") or pv.get("solcast_today_kwh"),
            pv_today_dampened_kwh=pv.get("solcast_today_kwh_dampened"),
            pv_tomorrow_raw_kwh=pv.get("solcast_tomorrow_kwh_raw")
            or pv.get("solcast_tomorrow_kwh"),
            pv_tomorrow_dampened_kwh=pv.get("solcast_tomorrow_kwh_dampened"),
        )
        try:
            save_ledger(ledger)
        except OSError as e:
            self.log(f"forecast_accuracy save failed: {e}", level="WARNING")

    def _fetch_load_daily_history(self, days: int = 14) -> list:
        """Pull raw recorder history for Sunsynk daily load sensor."""
        return self._fetch_entity_history(self.ENTITY_LOAD_DAILY, days=days)

    def _fetch_load_statistics_daily(self, days: int = 400) -> list:
        """LTS daily series for lifetime load total (change = house kWh/day)."""
        return self._fetch_statistics_daily(
            self.ENTITY_LOAD_TOTAL,
            days=days,
            types=["change", "state"],
        )

    def _fetch_statistics_daily(
        self,
        statistic_id: str,
        days: int = 400,
        types: list | None = None,
        period: str = "day",
    ) -> list:
        """Pull HA long-term statistics (period=day) via recorder.get_statistics.

        Returns list of stat dicts for the entity, or [] on failure.
        Never raises — LTS is best-effort under hybrid history.
        Cached in-process for HISTORY_CACHE_TTL_S (flushed on primary/midnight).
        """
        types = list(types) if types else ["change", "state"]
        key = _hist_cache_key_lts(statistic_id, days, types)
        if str(period or "day") != "day":
            key = key + (str(period),)
        cache = getattr(self, "_history_cache", None)
        if not isinstance(cache, dict):
            self._history_cache = {}
            cache = self._history_cache
        now_mono = _time.monotonic()
        hit = _hist_cache_lookup_v2(cache, key, now_mono)
        if hit is not None:
            self.log(
                f"history_cache hit kind=lts id={statistic_id} days={int(days)} "
                f"rows={len(hit)}"
            )
            return hit

        end = datetime.now(TZ)
        start = end - timedelta(days=int(days))
        # ISO without micros; HA accepts with/without tz
        start_s = start.replace(microsecond=0).isoformat()
        end_s = end.replace(microsecond=0).isoformat()
        result = None
        # AppDaemon must use return_response= (not return_result in service_data)
        try:
            result = self.call_service(
                "recorder/get_statistics",
                statistic_ids=[statistic_id],
                start_time=start_s,
                end_time=end_s,
                period=str(period or "day"),
                types=types,
                return_response=True,
            )
        except TypeError:
            try:
                # Older AD: positional-ish namespace
                result = self.call_service(
                    "recorder.get_statistics",
                    {
                        "statistic_ids": [statistic_id],
                        "start_time": start_s,
                        "end_time": end_s,
                        "period": str(period or "day"),
                        "types": types,
                    },
                    return_response=True,
                )
            except Exception as e:
                self.log(
                    f"load_statistics call failed for {statistic_id}: {e}",
                    level="WARNING",
                )
                result = None
        except Exception as e:
            self.log(
                f"load_statistics call failed for {statistic_id}: {e}",
                level="WARNING",
            )
            result = None

        rows = self._parse_statistics_response(result, statistic_id)
        if rows:
            self.log(
                f"load_statistics: id={statistic_id} rows={len(rows)} "
                f"days_req={days}"
            )
        else:
            self.log(
                f"load_statistics: id={statistic_id} empty "
                f"(type={type(result).__name__})",
                level="WARNING",
            )
        if not isinstance(rows, list):
            rows = []
        _hist_cache_store_v2(cache, key, rows, now_mono)
        return list(rows)

    @staticmethod
    def _parse_statistics_response(result: object, statistic_id: str) -> list:
        """Normalize recorder.get_statistics / service response to a row list.

        HA service body: {\"statistics\": {\"sensor.x\": [{\"start\": iso, \"change\": n}]}}
        AppDaemon wraps: {\"success\": True, \"result\": {\"response\": {\"statistics\": ...}}}
        """
        if result is None:
            return []
        if isinstance(result, list):
            return [r for r in result if isinstance(r, dict)]
        if not isinstance(result, dict):
            return []

        def _rows_from_map(blob: dict) -> list | None:
            if statistic_id in blob and isinstance(blob[statistic_id], list):
                return [r for r in blob[statistic_id] if isinstance(r, dict)]
            if len(blob) == 1:
                only = next(iter(blob.values()))
                if isinstance(only, list):
                    return [r for r in only if isinstance(r, dict)]
            return None

        # Walk nested AD/HA wrappers until we find statistics or entity rows
        stack = [result]
        seen: set[int] = set()
        while stack:
            cur = stack.pop()
            if not isinstance(cur, dict):
                continue
            oid = id(cur)
            if oid in seen:
                continue
            seen.add(oid)
            for key in ("statistics", "stats"):
                blob = cur.get(key)
                if isinstance(blob, dict):
                    rows = _rows_from_map(blob)
                    if rows is not None:
                        return rows
                if isinstance(blob, list):
                    return [r for r in blob if isinstance(r, dict)]
            rows = _rows_from_map(cur)
            if rows is not None:
                return rows
            for wrap in (
                "service_response",
                "result",
                "response",
                "data",
                "value",
            ):
                inner = cur.get(wrap)
                if isinstance(inner, dict):
                    stack.append(inner)
                elif isinstance(inner, list) and inner and isinstance(inner[0], dict):
                    return [r for r in inner if isinstance(r, dict)]
        return []
