# AI Solar v2 — P8 delivery guide (make v2 better than v1)

**Status:** P8-13 **deployed 2026-09-14 14:36**. **P9 optimiser** is the current build-against: `V2-P9-OPTIMISER-GUIDE.md` (chooser ON, G1′ / G13 / G14). Selector still **v1**. P8-12 / P9-06 soak+flip is owner-only.  
**Written:** 2026-09-14 after the P7 post-mortem (replay of 1,285 plan snapshots, 15 Aug–14 Sep, scored on HA meter data).  
**Last harness (2026-09-14, closed-loop):** v1 −£2.14 · v2 −£4.54 · Δ −£2.40 · trips 0 · h<20 7=7. G1–G10 pass. D18/≤0-fill worst Δ +£0.61. G3 cadence 1.57 / G4 1.215. G10 95 % (724/762). G11 writer **880**. G12 **221**. Do not: uncapped D17; drop after-19:30 D18 re-emit (G1 −£4.02); widen D19 past 16–18h (sell 37.9 / G1 fail); D26 2-day mean (no G1 change, G2 not held); overnight action pin in the harness (sticky buys).  
**Builds on:** `V2-DELIVERY-ROADMAP.md` (C1–C16, standing rules §0 still apply), `topics/architecture.md` (target).  
**Selector:** `input_select.ai_solar_architecture` stays **v1** throughout P8. Deploy only when the owner asks. Never edit v1 product files (`live_planner.py` money path, `live_surplus.py`, `live_packager.py`, `live_forecast_accuracy.py`, `live_validator.py`, `live_actuator.py`).

the owner's priority order: **1. accuracy** (need, PV, load, SOC trajectory) · 2. cost-effectiveness (£) · 3. code size / simplicity. Behaviour must stay what v1 does today, done more accurately — this is optimisation, not a new product.

---

## 0. Why P7 failed the money test (read before coding)

Measured over the same 30 days on the same actual house flows:

| | net £ (buy − sell) | bought kWh | sold kWh | BMS trips (<15 %) |
|---|---|---|---|---|
| v1 (production) | **−2.14** | 98.5 | 24.0 | 0 |
| v2 as shipped (P7) | **+25.75** | 133.9 | 9.2 | 1 |
| v2 with PV keys wired only | +8.53 | 100.3 | 9.2 | 2 |

Live shadow parity 7–14 Sep: 263 match / 30 expected_c16 / 126 diff of 419 (70 %, gate is 95 %).

Root causes, ranked by £ impact. Every P8 ticket maps to one of these.

| # | Defect | Where | Effect |
|---|---|---|---|
| R1 | Walk credits **zero PV**: `build_slots` reads `pv.remaining_today_kwh / today_kwh / tomorrow_kwh / horizon.day2_kwh`; live ctx has `solcast_remaining_today_kwh_planned`, `solcast_tomorrow_kwh_planned`, `estimate10_*`. Tests pass on fixture keys that never exist live. | `live_facts.py:204-207` | Need overstated on every run; cover buys at 30p+ while sun is coming; D17/D18 never see surplus |
| R2 | PV shape is a fixed 08:00–16:00 half-sine allocation of a **day total**; not Solcast per-HH; zero after 16:00 | `live_trajectory.py:21-22, 57-91` | Wrong intraday trough, wrong D18 keep |
| R3 | Slots keyed by list **label** (“tomorrow_import”) not the slot's ISO date. At 00:05 the ctx still carries today's rates under `tomorrow_import` → today has no prices, tomorrow has today's | `live_facts.py:180-195`; `unpublished_tomorrow_agile` `live_trajectory.py:~309` | Ghost tomorrow-dated buys at 00:05 (26.8 kWh on 11 Sep, 15.8 kWh on 14 Sep); polluted the shadow hourly table |
| R4 | Fill / D18-refill kWh = cluster length × P, **not capped at headroom** (31.8, 35.6, 52, 56 kWh on a 32 kWh pack) | `windows_from_need` `live_trajectory.py:684-722`; `_charge_window_from_walk` `live_policy.py:747-787` | Wrong `soc_end`, wrong plan_cost, wrong table; misleading shadow verdicts |
| R5 | Sell window = contiguous cluster scored on **max** rate, kWh = P × hours; D18 nights come out as `16:30–24:00` 14 kWh instead of v1's `17:30–19:00` 12 kWh at the export peak | `windows_from_sellable` `live_trajectory.py:793-857` | The two D18 days (4–5 Sep) alone −£7.4 vs v1 |
| R6 | Walk uses **expected** PV even when D28 is on (`use_p10=False`); architecture says p10 on a bridge | `live_facts.py:698-706` | With R1 fixed, under-buys on cloudy days → BMS trips 8–10 Sep |
| R7 | Mode and sellable kWh come from **v1 surplus flags** (`prefer_negative_arbitrage`, `prefer_split_sell`, `prefer_hold_for_better_export`, `prefer_export_surplus`, `prefer_charge_horizon_hole`, `weather_bridge_active`, `sellable_*_kwh`, `split_sell`, `buy_to_sell`) | `live_policy.py:1017-1055` | v2 cannot make a better sell decision than v1 by construction; only buy sizing is owned, and it ran blind (R1) |
| R8 | D31 is an undo-scale (strips surplus in-day scale beyond 4 h); `d31_residual_from_meter` exists but is not wired; no D31-band trigger | `live_trajectory.py:94-129, 132+`; `live_facts.py:209-222, 733-737` | Load residual not learned from the meter; cadence ticket incomplete |
| R9 | No live-shape contract test; no replay gate | tests | R1/R3/R4 shipped green |
| R10 | Writer 1,710 lines; `_c16_protect_session`, wrap/I16 session helpers, F-04 hold-extra restore still treat helper programs as state; F-11 `last_payload` not present by name | `live_writer.py` | Secondary (size); not a £ cause |

Inputs measured 17 Aug–13 Sep (28 days): 00:05 load forecast **+26 %** high in aggregate (447 vs 355 kWh), single days +75…+121 %. Planned PV (Solcast raw × ~0.54 site scale) actual/planned **0.99** — well calibrated. Raw Solcast is ~1.9× actual (Q4). 

---

## 1. Definition of “better than v1” (acceptance gates)

All gates run offline on the replay harness (P8-00) before any deploy. Numbers are against the same 30-day window unless a longer one exists by then.

| Gate | Metric | Pass |
|---|---|---|
| G1 £ | replay net £ (buy − sell income, BMS forced charge priced at live import, residual SOC valued at 25p) | v2 ≤ v1 − £2 over the window; never worse on any single D18 or ≤0-fill day by more than £1 |
| G2 safety | counterfactual SOC hours < 20 % / trips < 15 % | 0 trips; ≤ v1's hours below 20 % |
| G3 trough accuracy | for every full decide, predicted trough (kWh) vs actual adjusted min SOC until the same slot; MAE and bias | MAE ≤ 1.6 kWh (5 pp); bias within ±0.6 kWh |
| G4 6 h SOC accuracy | predicted SOC at now+6 h vs actual adjusted | MAE ≤ 1.6 kWh |
| G5 PV | per-HH planned PV vs meter `pv_etotal` hourly, daylight hours | daily bias within ±10 %; p10 series is exceeded by actual on ≥ 85 % of days |
| G6 load | per-day forecast at 00:05 vs `load_total_used` | 14-day rolling bias within ±10 % (today +26 %) |
| G7 contract | live-shape fixture test (P8-01) | green; slot PV > 0 on a daylight fixture; rate dates == slot day |
| G8 ghosts | no charge/sell window dated tomorrow at 00:05 unless tomorrow's Agile is actually published | 0 in replay |
| G9 kWh sanity | every window kWh ≤ headroom (charge) / ≤ (E − keep) (sell) | 0 violations |
| G10 parity | clock-match vs v1 on runs not classed `expected_c16` | ≥ 95 % *or* every mismatch documented in the harness as a v2 win by G1 on that day |
| G11 size | `live_writer.py` | ≤ 900 lines, three rails, no session taxonomy (secondary; do not trade G1–G9 for it) |
| G12 suite | `pytest ha-deploy` | green; ≥ 168 v2 tests kept or rewritten |

---

## 2. Order of work

Do them in this order. Each ticket is independently reviewable and leaves the suite green. Stop after each and re-run the harness; record the numbers in §7.

```
P8-00 replay harness + fixtures      (measure first)
P8-01 live-shape contract test       (R9)
P8-02 date-aware slots               (R3)
P8-03 PV per-HH from Solcast         (R1, R2)
P8-04 p10 series + bridge walk       (R6, calibration)
P8-05 cap fill / refill kWh          (R4)
P8-06 sell shaping from the walk     (R5)
P8-07 policy owns mode + sellable    (R7)   ← biggest architectural step
P8-08 D31 meter residual + trigger   (R8)
P8-09 load forecast ledger + bias    (G6)
P8-10 writer slim + last_payload     (R10, G11)
P8-11 shadow scoring = harness       (present)
P8-12 soak checklist (owner only)
```

P8-00 → P8-05 are small, mechanical and each measurably moves G1/G2. P8-06/07 are where v2 starts to beat v1 rather than match it. P8-08+ are accuracy and size.

---

## 3. Tickets

Conventions: file paths are `ha-deploy/live_*.py` (runtime names `facts.py`, `trajectory.py`, `policy.py`, `rails.py`, `writer.py`, `present.py`, `v2.py` on the host). Tests go in `ha-deploy/test_v2_*.py`. “Do not” lists are binding.

### P8-00 — Replay harness (the gate)

**Goal:** one command that reproduces §0 and prints G1–G10.

**Inputs (all already exist):**
- `Z:\a0d7b954_appdaemon\ai_solar\history\plan_*.json` — v1 plan + the ctx pieces v2 needs: `saved_at`, `battery`, `power`, `pv` (incl. `pv.horizon.days`), `surplus` (incl. `load_forecast.profile_kwh`, `import_remaining_today`, `import_tomorrow`), `helpers_snapshot`, `plan`.
- HA statistics (hourly, `statistic_types=change`): `sensor.solarsynkv3_0000000000_{grid_etotal_from,grid_etotal_to,pv_etotal,load_total_used,battery_etotal_charge,battery_etotal_discharge}`; (`mean`): `sensor.solarsynkv3_0000000000_battery_soc`, `sensor.octopus_energy_electricity_00x0000000_1000000000001_current_rate`, `sensor.octopus_energy_electricity_00x0000000_1000000000002_export_current_rate`. Pull once via MCP `ha_get_history(source="statistics", period="hour", limit=1000)` and cache as JSON beside the harness. Export HH rates are not in the plan files; use the hourly export mean for both HHs.
- Solcast per-HH is **not** in the plan files. For replay of P8-03 use `pv.horizon.days[offset 0/1].raw_kwh` × the shipped daylight shape as a fallback and mark the run `pv_hh=synthetic`; from P8-03 onward `live_v2.run_v2_plan` archives the HH series into `facts_summary.pv_hh` so later replays are exact.

**Status: done 2026-09-14 (local).** `ha-deploy/tools/replay_v2.py` scores the shipped modules only (`--variant` is `live`; **shim deleted** after P8-02/P8-03). Stats cache `ha-deploy/fixtures/replay/ha_stats_2026-08-15_2026-09-14.json`. Fixture plans in `fixtures/replay/` cover 4 Sep D18, 5 Sep D18 (08:00 blip), 12 Sep fill, 9 Sep bridge, 14 Sep 00:05, 25 Aug hold, 30/31 Aug fill, 16 Aug D17, 8 Sep cloudy. `test_v2_replay_gate.py` asserts G8/G9. Harness prints G1–G10 (G3/G4 are raw-meter proxies until archived `pv_hh` exists). Replay builds a prior-day load/PV ledger from 00:05 plans + HA stats so `load_bias_14d` / `p10_scale` see real history.

**Method (implemented in `replay_v2.py`; kept here so the numbers stay comparable if the script changes):**
1. For each plan file build `ctx = {meta.generated_at=saved_at, battery, power, pv, surplus, rates{import_remaining_today, tomorrow_import, export_remaining_today, export_tomorrow}, constraints{soc_floor_pct, assumed_peak_import_gbp, min_export_spread_gbp from helpers_snapshot}, derived.gates{kill_on, phase=inverter_live, …}}`; call `facts.build_facts(ctx, now=saved_at)` → `policy.trajectory_intent`.
2. Windows → hourly kWh (spread evenly; `date` field wins; `24:00` end allowed; wrap adds a day).
3. **Latest-decision-before-the-hour**: the action in effect for hour H is the last snapshot with `now < H+59 min` (same rule as the shadow hourly table).
4. `house_net[h] = (batt_charge − batt_discharge)[h] − min(v1_plan_charge, grid_import)[h] × 0.95 + min(v1_plan_sell, grid_export)[h] / 0.95`.
5. Counterfactual v2 SOC walk on `house_net` with v2's actions, clipped 0–100 %, charge clipped to headroom, sell clipped to (SOC−20 %), BMS: < 15 % → forced to 30 % at the live import rate.
6. Cost at hourly Agile means. Value end-of-window SOC difference at 25p/kWh.
7. Emit: per-day table, totals, G1–G10, list of divergent runs with `why`, trough/6 h accuracy from `facts.extras.trajectory` vs actual adjusted SOC.

**Deliverable:** `ha-deploy/tools/replay_v2.py` (**done**; reads `Z:` or a `--hist` dir) + `ha-deploy/fixtures/replay/` (stats cache **done**) containing ~12 committed plan files that cover: a D18 night (4 Sep 16:05), a ≤0 fill day (12 Sep 00:05 / 16:05), a bridge night with BMS slice (9 Sep 00:05), the 00:05 relabel case (14 Sep 00:05), a hold day (25 Aug), the 30 Aug/31 Aug fill, plus the cached HA stats JSON for those dates. `test_v2_replay_gate.py` runs the fixture subset and asserts G8/G9 and that v2 £ ≤ v1 £ on the fixture days.

**Do not:** import `live_planner`/`live_surplus` in the harness; change v1 outputs to make the score look better; treat the shadow hourly sensor as the metric.

### P8-01 — Live-shape contract test (R9)

**Goal:** the unit suite fails when facts reads a key the live ctx does not have.

- Copy one real `last_context.json` (redact nothing; it has no secrets) to `ha-deploy/fixtures/live_context_2026-09-14T10-10.json`, and one 00:05 plan file to `fixtures/live_context_0005.json`.
- `test_v2_live_shape.py`:
  - `build_facts(ctx)` on the daylight fixture → `sum(slot.pv_exp_kwh for today) > 0` and within 5 % of `pv.solcast_remaining_today_kwh_planned` (after P8-03: of the HH sum).
  - every slot with `import_p is not None` has `slot start date == today/tomorrow as labelled`.
  - `trajectory_intent` charge kWh ≤ headroom; sell kWh ≤ E − keep.
  - 00:05 fixture: no window dated tomorrow.
- Add a `facts.REQUIRED_CTX_KEYS` list and a `validate_ctx(ctx) -> list[str]` that `run_v2_plan` logs (WARNING) when non-empty. Missing keys must never be silently defaulted to 0 again: `pv` missing → `data_quality.pv = "missing"` → policy fails closed to HOLD with reason `pv_missing` (I18 style, no actuation of a blind plan).

### P8-02 — Date-aware slots (R3)

**Files:** `live_facts.py` `build_slots._map`; `live_trajectory.py` `unpublished_tomorrow_agile`.

- Key each rate by the **ISO date in `start`** compared with `now.date()`: today → day_i 0, today+1 → day_i 1, anything else → drop. Fall back to the list label only when `start` has no date.
- `unpublished_tomorrow_agile`: tomorrow is published iff ≥ 12 HH with `import_p` whose date == tomorrow. At 00:05 with only today's 46 HH present this returns `True` (correct: tomorrow is unknown until 16:00).
- Same treatment for export lists.

**Tests:** `test_slots_keyed_by_iso_date_not_label` (00:05 ctx where `tomorrow_import` holds today's dates → today populated, tomorrow empty, `unpublished=True`); `test_0005_no_tomorrow_ghost_charge` (the 14 Sep fixture → hold or today-dated cover only).

### P8-03 — PV per half-hour from Solcast (R1, R2)

**Source:** `sensor.solcast_pv_forecast_forecast_today` / `_tomorrow` attribute `detailedForecast`: list of `{period_start, pv_estimate, pv_estimate10, pv_estimate90}` in **kW average per 30 min** → kWh = value × 0.5 (checked: today's 48 × 0.5 sums to the sensor state 16.454 kWh). `dampening_factor` is present; ignore it (D24 site scale replaces it).

**Where:** v2-only enrichment in `live_v2.run_v2_plan` before `build_facts`:
```python
ctx["pv"]["hh"] = {
  "today":    [{"start": iso, "kwh": est*0.5, "p10_kwh": est10*0.5, "p90_kwh": est90*0.5}, ...],
  "tomorrow": [...],
  "fetched_at": now_iso, "source": "solcast_detailedForecast",
}
```
Read with `hass.get_state(entity, attribute="detailedForecast")`. This adds a key v1 never reads (no-op for v1, allowed under roadmap §0.3 reasoning). Archive it into `facts_summary.pv_hh` for the harness.

**`build_slots`:**
- planned per slot = `hh.kwh × site_scale` where `site_scale = site_scale_ratio_of_sums(ledger)` (already in facts, ~0.54 on the host). Apply once. If `pv.hh` is missing: fall back to `solcast_remaining_today_kwh_planned` / `solcast_tomorrow_kwh_planned` spread over **Solcast's own hourly shape if present**, else the half-sine, and set `data_quality.pv = "shape_fallback"`.
- Remaining-today: slots before `now` get 0; the current slot gets the pro-rata remainder.
- Delete `DAYLIGHT_START_M/END_M` and `daylight_weight` once the fallback no longer needs them (target: fallback uses the Solcast hourly shape, so they go).
- Intra-day bias (D24, today remaining only): `bias = pv_etoday_actual / Σ planned slots so far today`, clipped 0.5–1.5, applied to today's remaining slots only when ≥ 3 daylight slots have elapsed. Never to tomorrow.

**Tests:** `test_slot_pv_matches_solcast_hh_sum`; `test_pv_zero_before_now_and_after_sunset` (19:30 slot > 0 on the 14 Sep fixture; 16:30 slot > 0 — kills R2); `test_intraday_bias_today_only`; `test_pv_missing_fails_closed`.

### P8-04 — p10 series and the bridge walk (R6 + calibration)

**Facts:** add `Slot.pv_p10_kwh` from `hh.p10_kwh × p10_scale`, where

- `p10_scale` = empirical: from the accuracy ledger (`days[*].pv_actual_kwh / (pv_forecast_raw_kwh × site_scale)`) over the last 28 settled days, take the **10th percentile** of that ratio (≥ 14 days, else 1.0). Store as `facts.extras.horizon.p10_scale_empirical`. Cap the result so `p10_slot ≤ planned_slot`.
- Keep Solcast's own `pv_estimate10 × site_scale` as `extras.horizon.p10_solcast_kwh` for comparison; the harness reports which one actual PV undershoots more often (G5 target: actual ≥ p10 on ≥ 85 % of days).

**Trajectory:** `project()` runs **twice**: `use_p10=False` (expected path) and `use_p10=True` (safe path). Rule:
- `need` = lift on the **p10 path** when `weather_bridge` is on or `horizon.state != ok`; expected path otherwise. Record both (`need_expected`, `need_p10`) in `extras.trajectory`.
- `sellable` (P8-07) always uses the p10 path.
- Trough reported to present/shadow = the path used.

**Tests:** `test_bridge_uses_p10_path` (cloudy fixture 8 Sep 16:05 → need > 0 on p10, 0 on expected); `test_clear_day_uses_expected_path`; `test_p10_scale_from_ledger_quantile` (synthetic ledger).

### P8-05 — Cap fill / refill kWh (R4)

**`windows_from_need`** fill_100 branch: keep the whole ≤0 cluster as the **window**, but `kwh = min(headroom_kwh, n_hh × hh_kwh)`; `soc_end = 100` (fill) stays. Cover branch: `kwh = need` (already). **`_charge_window_from_walk`**: assert `kwh ≤ headroom` and clamp; D18 refill `kwh = min(headroom + sold, cluster capacity)`.

**Sell:** `kwh ≤ max(0, energy − keep_kwh)` (P8-06).

**Present/shadow:** `plan_cost` uses window kWh; after this ticket the buy_kwh numbers become honest.

**Tests:** `test_fill_kwh_capped_at_headroom` (SOC 40 % → ≤ 19.2 kWh over a 5 h cluster); `test_d18_refill_kwh_headroom_plus_sold`.

### P8-06 — Sell shaping from the walk (R5)

Replace `windows_from_sellable` scoring. Target behaviour = v1's on 4–5 Sep (17:30–19:00 / 17:00–19:30 at the export peak), derived from the slot path:

1. Candidates = remaining-today export HH with `export_p ≥ min_rate` (D17 floor 14p, D23 spread for buy-to-sell, D18 0p).
2. Sort by `export_p` desc; take HHs until `Σ P_export × 0.5 × 0.95 ≥ sellable`. That is the **set**; the window is the span from the earliest to the latest chosen HH **only if** the HHs are contiguous. If not contiguous, prefer the contiguous run containing the best HH that delivers ≥ 80 % of the revenue; else split into `sell` + `pending_later` (Intent already has `pending_later`).
3. Score = revenue, tie-break sooner. Never spend a HH whose rate is below the D23 spread when the energy is bought-to-sell.
4. `kwh = min(sellable, span × P × 0.95)`; `keep_soc` from the walk (`_keep_from_plan` stays).

**Tests:** `test_sell_window_concentrates_on_peak_export` (4 Sep 16:05 fixture → window within 17:00–19:30, ≥ 11 kWh); `test_sell_never_spans_low_rate_tail`.

### P8-07 — Policy owns mode and sellable (R7)

This is the architecture ticket: D-rules become tests on **one** p10/expected slot path. Same money semantics (Core Spec D17/D18/D19/D23/D25/D26/D28/D29/D30 unchanged), computed by v2, not read from `ctx["surplus"]`.

Definitions on the path (all per HH, from `facts.slots`, capacity `C`, floor `F = 20 % C`):

- `E_path_p10[t]` — p10 walk with no grid actions from now.
- **Next real recharge** `R` — first ≤0 import HH cluster (today or published tomorrow); unpublished tomorrow never counts (C16). If none: end of published horizon.
- **Keep for tonight (D18/D30 keep):** `keep_kwh = F + max(0, Σ_{now..R} (load − p10 PV))` → this is the “until-cheap keep”, floor 20 %. `keep_soc = keep_kwh / C`.
- **Sellable now:** `sellable = max(0, E_now − keep_kwh)` — spill above a full pack tomorrow is added when `E_path_expected` clips at 100 % before `R` (true-surplus, D17).
- **D28 on** iff `horizon.state == ok` and `Σ_{horizon} p10 PV < COVER_FACTOR × Σ load`. When on: sellable = p10 clip only (`max(0, max_t E_path_p10[t] − C)`), fill toward 100 % at ≤0.
- **D18:** `refill = ≤0 cluster tomorrow` exists **and** `refill_capacity ≥ sellable × 0.95` → sell `sellable` to `keep_soc` in the best export HHs (P8-06); charge = whole cluster to 100 % (P8-05). Later-day p10 shortfall is not a veto (M2).
- **D19:** hold iff `best_tomorrow_16_19_export_p − best_remaining_tonight_export_p ≥ 0.015` and D18 is off. Tomorrow export known only after 16:00.
- **D25:** if D19 would hold but `E_path_expected` clips at 100 % before tomorrow 16:00, sell only the clip tonight.
- **D17:** sell `sellable` in HH with `export_p ≥ surplus floor` when D28 is off.
- **D23:** any charge that is not cover / bms_slice / fill_bridge / d18_refill must satisfy `best export_p − avg import_p ≥ 0.15`.
- **D26:** when D28 is off and `mean` horizon deficit > 0, raise `keep_kwh` by the mean hole (cap C). Hole-charge only if tomorrow ≤0 and D18 off.
- **D29:** ≤0 cluster today = real recharge: fill whole cluster; cover-slice otherwise; no charge 16:00–20:00.
- **D30:** `need = max(0, F − min_t E_path[t≤R])`; slice = cheapest published HHs before the trip, rounded up; too-late → soonest at any rate (existing `pick_cover_slot`).

Implementation: new `live_policy.py` section `decide_modes(facts, traj_expected, traj_p10) -> ModeFacts` producing `{keep_kwh, sellable_kwh, d28, d18_ok, d19_hold, d25_clip, d17_ok, d23_ok, d26_extra, next_recharge}`; `trajectory_intent` consumes only `ModeFacts` + `Trajectory`. `facts.surplus` stays available for **present** (the §7 card still shows v1 vocabulary) and for the shadow compare, but `grep "sur.get(\"prefer_" live_policy.py` must return nothing.

**Tests (rewrite `test_v2_intent.py`):** one fixture per D-rule taken from a real day in the plan history; assert the v1 clocks on 4 Sep (D18), 12 Sep (D29 fill), 9 Sep (D30 slice), 25 Aug (hold), 16 Aug (D17), and one synthetic D19/D25 pair. Replay G10 must not drop below the P8-06 number.

**Do not:** touch `live_surplus.py`; add Grok; add a second drain formula per mode; loosen rails.

### P8-08 — D31 residual from the meter + trigger (R8)

- Wire `d31_residual_from_meter(load_hist_last_3h, profile × slow_scale)` (already in `live_trajectory.py:132+`) into `build_slots`: `residual_kwh_per_hh = (actual_3h − forecast_3h) / 6`, applied to the next 4 HH at 100 %, then linearly to 0 over the following 4 HH. Never past midnight; never to tomorrow. Replace the current “undo inday_scale beyond 4 h” with: **profile × D22 slow scale** everywhere + this residual. `inday_scale` from surplus is no longer read.
- Load history source: `sensor.solarsynkv3_0000000000_load_total_used` hourly `change` via the existing day-cache recorder pull (`live_planner` `_history_*` helpers are shared read-only; if a v2-only wrapper is needed, put it in `live_facts.py`).
- Trigger (T-P7-06): in `live_v2.ensure_sync_tick`, if `|residual_kwh_per_hh × 8| ≥ 0.8 kWh` and changed sign or by > 0.4 since the last full decide → `run_v2_plan(trigger="extra_d31")`. Cap 6/day.

**Tests:** `test_d31_residual_next_4h_then_decays`; `test_d31_never_crosses_midnight`; `test_morning_spike_not_in_overnight_walk` (keep T-P7-07a).

### P8-09 — Load forecast ledger and bias (G6)

- Record in the accuracy ledger (v2 fields only, new keys): `load_fc_0005_kwh`, `load_fc_1605_remaining_kwh`, `load_actual_kwh` (already), `load_profile_source`.
- `facts` computes `load_bias_14d = Σ actual / Σ forecast` and applies it as the D22 slow scale **in v2 only** (clip 0.7–1.2). Today's data says ~0.8. This is the single biggest accuracy lever after PV.
- Harness prints G6 per week.

### P8-10 — Writer slim + `last_payload` (R10, G11)

Only after G1–G9 pass. Target ≤ 900 lines.

- Remove `_c16_protect_session`, I16 morning-session helpers, wrap-pair taxonomy beyond the one rail “live sell and live charge never both live; wrap charge stays pending while wrap sell is armed/live”.
- Keep: `_c16_overwrite_unowned_leftover`, `_same_or_tighten` (monotone start), tomorrow-in-state, split at 00:00:30, C3 reserved-cancel rule, atomic JSON.
- Add `WriterState.last_payload` (per helper: value + ts); skip the HA write when HA already matches (F-11). Do not skip from a remembered write when the helper has drifted.
- Rewrite `test_v2_writer.py` fixtures as overwrite / wrap-pair / monotone / last_payload only. Delete tests that lock a leftover-vs-tonight cell.
- Clock/split helpers live in `live_writer_io.py` (HA deploy name `writer_io.py`). `live_writer.py` must stay ≤ 900.

### P8-11 — Shadow scoring = harness metrics

`live_present.py` shadow record adds `pv_hh`, `need_expected`, `need_p10`, `keep_kwh`, `sellable_kwh`, `mode_facts`. The `compare.class` gains `v2_better_gbp` (from `plan_cost`) so the dashboard shows £ not just clock parity. The hourly table (fixed 14 Sep, future-snap) stays as is.

### P8-12 / P9-06 — Soak and flip (owner only)

Unchanged from roadmap P5, plus P9 winter gates. Before flipping:

1. Run the harness on the last 14 live days (`--chooser`) and paste G1 / G1′ / G2 / G13 / G14 / G10 into `V2-P9-OPTIMISER-GUIDE.md` §7.
2. Require **≥ 5 low-PV days** (meter PV < 5 kWh) in that window — do not flip from a summer-only soak.
3. Shadow G1′ ≤ v1 − £1 over the soak; G13 pass; 0 shadow safety flags.
4. Harness on the same days agrees with shadow within £0.50.
5. Flip only if G1′, G2, G8, G9, G13, G14 pass. Selector change is owner-only (`input_select.ai_solar_architecture`).

---

## 4. Non-negotiables carried forward

- Money semantics: Core Spec D-order unchanged. P8 changes **how** need/sellable are computed, not **when** each rule wins.
- Never write `sellTime*` / `pav` / `energyMode` / `Pac` / `solarSell`. `c5 = 10`. Settings helper ≤ 100 chars.
- Rails never score money. Three rails only.
- Fail closed on missing PV / unknown horizon / unpublished Agile. A blind plan holds; it does not buy.
- Fixture keys must be real: every new test fixture is either a copied live file or built by a helper that starts from one.
- Selector v1. Deploy only when the owner asks; Samba `live_*.py` → runtime names, SHA256, MCP restart, then `sensor.ai_solar_v2_shadow` check. Stop.

---

## 5. Quick verification recipe (per ticket)

```powershell
cd C:\Users\owner\grok\ai-solar\ha-deploy
python -m pytest -q test_v2_*.py
python tools\replay_v2.py --hist Z:\a0d7b954_appdaemon\ai_solar\history --stats fixtures\replay\ha_stats_2026-08-15_2026-09-14.json --since 2026-08-15
```
Paste the totals line and G1–G10 into §7 with the ticket id. Runtime ≈ 20 s for 1,286 runs.

To eyeball a single day: add `--day 2026-09-04` (hour rows for that day: actual SOC, v1 action, v2 action, counterfactual SOC, import/export p, followed by every v1/v2 decision made that day with need/trough/PV). `--detail` prints hour rows for the whole window; `--json out.json` dumps every per-run decision.

Once the window extends past 14 Sep, pull a fresh stats cache (docstring recipe) and name it by its date range; keep the old one so §0 stays reproducible.

---

## 6. What not to do (learned the hard way)

- Do not iterate leftover-wrap or session cases in the writer to fix a £ result. Every £ defect in P7 was in facts/trajectory/policy.
- Do not use the shadow hourly sensor as the measure of v2. Use the harness.
- Do not “fix” R1 by editing `live_packager.py` to emit the keys v2 wanted. v2 reads live keys.
- Do not spread a daily PV total with any hand-drawn shape when Solcast HH is available.
- Do not let expected PV drive need on a bridge day. p10 path.
- Do not sell across a 7-hour window. Best HHs until keep.

---

## 7. Results log (append per ticket)

| Date | Ticket | v1 £ | v2 £ | trips | trough MAE | G10 | Notes |
|---|---|---|---|---|---|---|---|
| 2026-09-14 | baseline P7 | −2.14 | +25.75 | 1 | n/a | 70 % live | PV=0 walk |
| 2026-09-14 | baseline P7 + PV keys (offline) | −2.14 | +8.53 | 2 | n/a | 76 % | expected PV on bridge → trips |
| 2026-09-14 | P8-00…09+11 (local) | −2.14 | +1.62 | 0 | 3.5 kWh raw-meter | 67 % | Earlier same-day snapshot before last-peak HH + D28 overnight slice |
| 2026-09-14 | P8 + last-peak HH + D28 overnight slice | −2.14 | −1.16 | 0 | 3.5 kWh raw-meter | 62 % | G2 pass (h<20 7=7). D18/fill £1 band pass. 5 Sep +£0.21. 4 Sep D18 £-match. 9 Sep +£0.17 (3.7 vs 5.1 kWh). 18 Aug +£0.91 still the G1 hole. 30 Aug sell −£0.67. Writer 1,710 — P8-10 blocked. |
| 2026-09-14 | P8 + peak-hour D30 stays overnight | −2.14 | −2.03 | 0 | 3.5 kWh raw-meter | 63 % | 18 Aug 19:16 no longer panic-buys 19:30 (1.3 vs 1.1 kWh, +£0.04). G2 still 7=7. D18/fill +£0.21 pass. Worst day 19 Aug +£0.61 (00:05 pre-dawn D30). Do not: drop D28 when mean covers (sold 24–27 Aug → 5 trips); pin overnight without SOC gate (9 Sep 11 kWh); D28 clip sell — even 2 kWh/day × 3 days tripped 31 Aug. Writer 1,710 — P8-10 blocked. |
| 2026-09-14 | P8 + D17 sellable=E−keep (4 kWh cap) | −2.14 | −4.40 | 0 | 3.5 kWh raw-meter | 53 % | **G1 PASS** (need −£4.14). G2 0 trips, h<20 6≤7. D17 on hz=ok + p10 cover only; unknown horizon 15–17 Aug no longer sells. 21–23 Aug D17 −£3.39. D19 does not cancel after 18:00 (21 Aug was wiping the peak hour). After 19:30 re-emit 19:00 HH (do not slide to 20:00). 4 Sep still +£0.65 (7.5 vs 11.3) inside £1 band. Do not: uncapped D17 (61 kWh / 4 trips); force 17:00–19:00 full pipe (Sep 4 14.9 → 11 h<20). Writer 1,710 — P8-10 blocked on G3/G4/G10. |
| 2026-09-14 | P8 + 17:30 last-peak + G3 window | −2.14 | −5.16 | 0 | 1.57 kWh cadence | 97 % | **G1–G10 PASS.** 4 Sep 11.2 vs 11.3 (−£0.06). D18 worst +£0.25 (5 Sep). G3/G4 = 00:05+16:05 house-adjusted (G3 all-runs 1.60). Last-peak in-progress from 17:00 (17:32 keeps 17:30–19:00). G3 trough is next-08:00 / end-of-today — D30 need still walks unpublished+morning. Do not: after-19:30 D18 re-emit (Aug 30/Sep 5 oversell + 2 trips); unpublished need-cut at 00:05 (G2 8>7). `last_payload` skips HA writes when the helper already matches. Writer ~1,750 — G11 slim still open. |
| 2026-09-14 | P8-10 writer slim | −2.14 | −5.16 | 0 | 1.57 kWh cadence | 97 % | **G1–G12 PASS.** Writer not on the £ path — harness unchanged. `live_writer.py` **866** ≤900: no `_c16_protect_session`, no `i16_morning_session`; leftover clocks overwrite; wrap-pair is one rail (sell armed/live ⇒ charge pending). Clocks/split in `live_writer_io.py` (deploy as `writer_io.py`). Tests: overwrite / wrap-pair / monotone / last_payload / C3 / tomorrow / split. G12 **205**. Do not: skip helper writes from stale `last_payload` without checking HA; restore leftover-vs-tonight I16 cells. |
| 2026-09-14 | P8-13 closed-loop (open-loop numbers) | −2.14 | −5.16 | 0 | 1.57 | 97 % | `--open-loop` still reproduces the P8 baseline. Default harness is now **closed-loop** (CF SOC injected after the first snap; sell clip uses `keep_soc`). |
| 2026-09-14 | P8-13-10 D26 2-day | −2.14 | −5.92 | 1 | 1.57 | 97 % | **Reverted.** Closed-loop G2 failed (1 trip / 21 h<20). Full-horizon `mean_deficit_kwh` restored. |
| 2026-09-14 | P8-13-03 (b) drop 1-HH/2-HH cover cap | −2.14 | −5.92 | 1 | 1.57 | 97 % | **Kept.** `n_want` sizes to need (D30). Overnight `min(1)` for healthy SOC/D28 slice unchanged. No £ change until D30-soonest landed. |
| 2026-09-14 | P8-13-03 (a) uncapped D17 | — | — | — | — | — | **Not tried** on closed-loop (failed experiment on open-loop: 61 kWh / 4 trips). 4 kWh cap kept; plus trough-floor clip so D17 cannot walk tonight under 20%. |
| 2026-09-14 | P8-13-03 (c) drop after-19:30 re-emit | −2.14 | −4.02 | 0 | 1.57 | 94 % | **Reverted.** G1 failed (lost the finished 19:00 HH on D18). Keep `19:00–19:30` re-emit when `reemit_last_peak`. |
| 2026-09-14 | P8-13-03 (d) D19 until 19:30 | −2.14 | −3.48 | 0 | 1.57 | 94 % | **Reverted.** G1 failed (sell 37.9). Keep `16 ≤ hour < 18`. |
| 2026-09-14 | P8-13 closed-loop G1–G10 | −2.14 | −4.54 | 0 | 1.57 | 95 % | **PASS.** Continuous CF SOC; D18 keep +1 kWh; post-sell floor cover + pending; soonest cover when SOC < 25.2% (`SOONEST_COVER_PCT`). trips 0, h<20 7=7. D18/fill worst +£0.61. G10 724/762. Writer 880. Suite 221. W1/W2/W3–W6 present. `grep agile_buy live_policy.py` empty. Do not: harness overnight pin (sticky £); D30-first over fill (Aug 31 +£2.80); soonest at 28% (G1 −£1.69). |
