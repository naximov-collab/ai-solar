# AI Solar v2 — P8 code review (2026-09-14, post-deploy, read-only)

> **For the implementing agent:** start at **§8 (hand-off)**. §0–§7 are the evidence. Every ticket in §8 is independent unless it says otherwise; each leaves the suite green and re-runs the harness. Do not start P8-13 work unless the owner has asked for it.

**Scope:** the eight v2 modules deployed to HA at 13:26 (`facts` `trajectory` `policy` `rails` `writer` `writer_io` `present` `v2`) plus `tools/replay_v2.py`, reviewed against `V2-P8-DELIVERY-GUIDE.md` §1 gates, §3 tickets, §4 non-negotiables and §6.  
**No code was changed.** Selector is v1. Nothing here is a blocker for the P8-12 soak; it is a list of what is not yet optimal and what to do about it, ranked.

Priority order used (the owner's): **1 accuracy · 2 £ · 3 size/simplicity.**

---

## 0. Verdict in one paragraph

P8 does what the guide asked: PV comes from Solcast per-HH (R1/R2 closed), slots are keyed by ISO date (R3 closed), fill kWh is capped at headroom (R4 closed), sell is shaped from the walk (R5 closed), the bridge walks p10 (R6 closed), policy owns mode via `decide_modes` (R7 closed: `grep 'sur.get("prefer_'` is clean), the writer is 866 lines, and G1–G12 pass. It is **not yet "the best it can be"** on two structural points, both about **how it was proven**, not what it does: (A) the replay harness is **open-loop** — every v2 decision is made from v1's *actual* SOC while the £ is scored on v2's *counterfactual* SOC — and at least four live-policy constants exist only to compensate for that (D17 4 kWh cap, 1-HH cover cap at SOC ≥ 28, after-19:30 `19:00–19:30` re-emit, D19 only 16–18h). (B) P8-08 (D31 residual from the meter) is wired to an approximation, not the meter. Everything else below is second-order.

---

## 1. Findings that affect accuracy or £ (fix these first, in this order)

### F1 — Replay is open-loop; live constants are fitted to that bias  **[HIGH value · MEDIUM risk]**

`tools/replay_v2.py:429–436` builds each v2 decision from `rec["battery"]` (v1's real SOC at that snapshot); `:486–504` walks a separate counterfactual `soc` for scoring. So v2 never sees the consequences of its own earlier sell/buy in the same day. Policy comments admit the compensation:

- `live_policy.py:1425–1427` — D17 `min(sellable, 4.0)`: "*replay restates v1 SOC every snap, so an uncapped spare stacks*".
- `live_trajectory.py:917–925` — cover `n_want` capped at **1 HH** when SOC ≥ 28 (2 HH at ≥ 22) regardless of `need`.
- `live_trajectory.py:986–1000` — "*Replay later snaps see v1's drained SOC…*" overnight re-pick.
- `live_trajectory.py:1053–1069` — after 19:30 emit a **finished** `19:00–19:30` HH so the harness does not zero hour 19.
- `live_policy.py:1233–1237` — D19 compare only when `16 ≤ hour < 18` ("*zeros the in-progress peak hour in replay*").

Live, none of that bias exists: after v2 sells 4 kWh at 17:30, the 18:05 run reads the *lower* SOC. The caps therefore under-sell true surplus (D17) and under-buy need (one HH ≈ 3.8 kWh per decide even when `need` is 8) and rely on cadence to catch up. G1/G2 are real on the harness but **the live £ is unknown in the direction of "probably leaving money on the table", not "unsafe"** — which is the right side to err on for a soak, but it is not optimal.

**Suggestion:** make the harness **closed-loop**: feed the counterfactual `soc` (and `energy_kwh = soc/100 × cap`) into `ctx["battery"]` before `build_facts` for every snapshot after the first of each day (`build_ctx` in `replay_v2.py:163`). Re-run. Then, one at a time, relax the four compensations above and keep only those that still pay on the closed-loop numbers. Keep G2 (0 trips, h<20 ≤ v1) as the hard veto. Expect the 1-HH cover cap to be the first to go (D30 spec §3 P8-07: *slice = cheapest HHs before the trip, rounded up*, i.e. sized to `need`, not to one HH). Also honour `keep_soc` in the counterfactual sell clip (`:490` clips at 20 %, not at keep).

### F2 — P8-08 D31 residual is not from the meter  **[HIGH value · LOW risk]**

Guide: `residual_kwh_per_hh = (actual_3h − forecast_3h)/6` from `load_total_used` hourly change. Code (`live_facts.py:472–488`): `last_3h_kwh` is read but **no producer exists** (`grep last_3h_kwh live_surplus/packager/planner` → nothing), so it always falls back to `actual_3h = today_used × min(1, 6/now_slot)` — i.e. *today's average rate*, not the last 3 h. A 07:00–09:00 wash and a quiet 12:00–15:00 give the same "residual" at 15:00. The trigger (`live_v2.py:335–383`) then fires on that same approximation. `d31_residual_from_meter()` in trajectory is unused; `apply_d31_load()` is unused (legacy). Also `inday_scale` is still read (`live_facts.py:438–442`) to *undo* it before re-scaling to `remaining_today_kwh` — which was itself produced with `inday`, so the smear is effectively kept, against the P8-08 text.

**Suggestion:** add a v2-only `last_3h_kwh` producer in `live_v2.run_v2_plan` from the recorder (`load_total_used` hourly `change`, 3 rows, same cache path as facts' history cache), stamp it on `ctx["surplus"]["load_forecast"]["last_3h_kwh"]` (new key, v1 never reads it, roadmap §0.3), and make facts use profile × D22 slow scale × `load_bias_14d` with **no** `inday`. Delete `apply_d31_load` and the legacy branch of `d31_residual_from_meter`. Tests: `test_d31_residual_next_4h_then_decays` still applies; add one that a 3 h spike at 07–10 does not change the 02:00 slot (T-P7-07a already exists — keep).

### F3 — Horizon with zero day rows is fail-**open**  **[MEDIUM value · LOW risk]**

`live_facts.py:731–734`: `days == []` but Solcast tomorrow present → `state="ok", p10_covers=True`. That unlocks **D17** (`live_policy.py:1277–1283` requires `hz_state == "ok" and p10_covers`) on a pack that has no horizon evidence. The comment says it avoids vetoing D18 (M2); D18 does not need `p10_covers` (it only needs `hz_state` for D26), so the fail-open is wider than its reason.

**Suggestion:** return `state="ok", p10_covers=False, mean_covers=False, days=0, note="no_day_rows"` and make D17 additionally require `days ≥ 2`. D18/D29/D30 are unaffected. One test on the 4 Sep fixture with `pv.horizon.days` stripped.

### F4 — Load bias could double-apply after a flip  **[MEDIUM value · LOW risk]**

`load_bias_14d` (`live_facts.py:213–231`) takes `actual / load_fc_0005_kwh`, falling back to v1's `load_forecast_kwh`. Today (selector v1) `record_v2_load_forecast` never runs (it is inside `run_v2_plan`, not the shadow), so the ratio is measured against **v1's** already-D22-scaled forecast and applied on top of v1's profile — correct residual correction. **After the flip**, `run_v2_plan` writes `load_fc_0005_kwh = lf.full_day_today_kwh` (`live_v2.py:552–559`) which is still the v1/surplus number, so no feedback loop — but that is by accident of which key is stored. If anyone later stores the *v2-biased* daily total, the estimator converges to √bias (under-corrects by half in log space).

**Suggestion:** store the **un-biased** forecast explicitly (`load_fc_0005_unbiased_kwh`) and document in the function that the ratio must always be actual ÷ unbiased. Also simplify `record_v2_load_forecast:254–260` — the nested `primary_daily`/`midnight_arm` conditions write a key named `_0005` at 16:05 when the 00:05 write is missing; use two keys, one per trigger.

### F5 — `_rate` pence/pound heuristic  **[LOW value · LOW risk]**

`live_facts.py:104–111`: for `value_inc_vat`, `abs(v) > 2 → /100`. Any Agile slot in (−2p, +2p) is read as £ (−0.9p → −£0.90). Production ctx uses `gbp_per_kwh` (packager converts) so this is latent, but `_parse_slot_start_m:81` also treats `value_inc_vat` as a candidate start-minute. Both are footguns for fixture authors. **Suggestion:** drop `value_inc_vat` handling from facts; require `gbp_per_kwh` (contract test P8-01 can assert it).

---

## 2. Findings against the guide text (spec drift to record, not necessarily to change)

| # | Guide | Code | Note |
|---|---|---|---|
| S1 | P8-04: p10 path when `weather_bridge` **or** `state != ok` | `use_safe = (weather and not mean_covers) or state != ok` (`live_facts.py:1064`, `live_policy.py:1270`) | Deliberate (Aug 18 knife-edge), documented in docstring. Keep, but move to guide §3 P8-04 text so the spec matches. |
| S2 | P8-03: delete `DAYLIGHT_*`/`daylight_weight` once fallback uses Solcast hourly shape | Still half-sine fallback (`live_trajectory.py:51–104`); `DAYLIGHT_START_M` also anchors `g3_horizon_until` / `unpublished_horizon_until` (08:00) | Fallback only fires with `data_quality.pv="shape_fallback"`; live has `pv.hh`. Low priority. The 08:00 anchor is a separate concept and should get its own constant (`MORNING_CUT_M`). |
| S3 | P8-07: `d18_ok` iff refill ≥ 4 HH and `refill_capacity ≥ sellable × 0.95` | Adds `max(8.0, …)` (`live_policy.py:1219–1224`) | Magic 8 kWh floor not in guide. Fine on harness; record it. |
| S4 | P8-07: D19 hold rule | Only evaluated `16 ≤ hour < 18` | See F1. |
| S5 | P8-07: D26 raise keep by mean hole | `d26_extra = hz.mean_deficit_kwh` over the **whole 8-day horizon** | Matches text, but an 8-day mean hole can zero tonight's D17 on a sunny-tomorrow. Consider capping to next 2 days' mean hole. **[MEDIUM value · MEDIUM risk — replay before/after]** |
| S6 | P8-07: `grep prefer_` clean | Clean. But `_attach_walk_side_slots` / `stamp_pending_*` still read `surplus.agile_buy.pending_tomorrow_fill / pending_today_fill / fill_start_m` and `weather_bridge_active` (`live_policy.py:892–915`, `:522–528`, `:566–575`) | D29 dual-slot still keyed off v1 flags. `decide_modes` already knows `real` ≤0 clusters today/tomorrow — derive pending from those instead and the last v1 dependency on the decision path goes. **[MEDIUM value · MEDIUM risk]** |
| S7 | §4: fail closed on missing PV | `validate_ctx` → `dq.pv="missing"` → `hold_intent("pv_missing")` | Implemented. Good. |
| S8 | P8-05 eta | Cover uses `p × 0.5 × 0.95`; fill_100 uses `p × 0.5` (no η) (`live_trajectory.py:875, 915`) | Inconsistent; fill is then capped at headroom so harmless. Use one `hh_kwh`. |

---

## 3. Simplification / size (priority 3)

| # | Item | Value | Risk |
|---|---|---|---|
| C1 | Delete dead code: `apply_d31_load`, legacy branch of `d31_residual_from_meter`, `_energy_at_hours.saw`, `GRID_SLOTS`, `live_policy.apply_trajectory_need:1599–1606` (both branches `return intent`), `intent_from_plan` + `_accept_compose_inject` + `_is_thin_compose` + `_window_from_thin` + `_intent_from_thin` (test-only adapters living in the production module — move to `test_v2_helpers.py`), `_keep_from_plan` / `_weather_clip_keep_pct` / `_charge_kind` (only reachable via those adapters). ~350 lines off `live_policy.py`. | medium | low |
| C2 | One tariff-shape constants block (currently spread across trajectory/policy): peak 16–20, core sell 17:00–19:30, overnight ≥ 21:00, morning cut 08:00, D19 window 16–18, D18 refill min 4 HH / 8 kWh, D17 cap 4 kWh, cover 1-HH cap thresholds 22/28 %. Put them in `live_trajectory.py` top with the *reason and date* for each. Nothing behavioural changes; the next tuning pass sees them in one place. | medium | none |
| C3 | Three slot-accessor families do the same job: `_slot_*` (trajectory), `_s*` (policy `:1049–1102`), `_hh_match`/`_slot_iso_date` (facts). Policy could import trajectory's. | low | low |
| C4 | `_le0_clusters` (`live_policy.py:1105–1129`) re-implements `is_zero_fill_slot` inline as an `elif` fallback for `tm is None` — that path cannot happen on HA. Remove fallback. | low | none |
| C5 | `decide_modes` recomputes `keep_net`, `clip_exp`, `clip_p10` by walking slots three more times after `project()` already walked twice. Fine at 96 slots; not worth touching unless C1 lands. | none | — |
| C6 | `Facts.extras["trajectory"]`, `["trajectory_expected"]`, `["trajectory_p10"]` — three serialised copies of near-identical dicts on every run and in every archived shadow record. Keep `expected` and `p10`; make `trajectory` a `path_used` pointer. | low | low |

---

## 4. Test gaps (things that G12's 205 tests do not lock)

- Closed-loop replay gate (F1) — a fixture day where v2's own 17:30 sell must lower the 18:05 decision SOC.
- `last_3h_kwh` producer + residual from meter (F2).
- Horizon `days == 0` → D17 off (F3).
- `load_bias_14d` denominator is the unbiased forecast (F4).
- A **live-clock** contract: with `now = 20:10`, `trajectory_intent` must not emit a sell whose end is in the past (the `19:00–19:30` re-emit at `live_trajectory.py:1061–1069` does exactly that; writer treats it as ended today, but nothing asserts it).
- DST fold day fixture through `build_slots` (94/98 slots) end-to-end into `windows_from_need` — `iter_local_hh` is correct but no test drives the whole path on 2026-10-25.

---

## 5. Do-not list carried forward (unchanged, from guide §6/§7 and this session)

Do not: uncapped D17 without F1 first · D28 clip sell · mean-off D28 · force 17:00–19:00 full-pipe kWh · after-19:30 D18 re-emit all night · unpublished need-cut at 00:05 · skip helper writes from stale `last_payload` without checking HA · re-introduce `sur.get("prefer_` in policy · touch v1 money-path files · flip the selector (P8-12 owner-only).

---

## 6. Writer / orchestrator / rails / present

Reviewed: `live_writer.py`, `live_writer_io.py`, `live_v2.py`, `live_rails.py`, shadow parts of `live_present.py`, `test_v2_{writer,dispatcher,rails,shadow_detail}.py`. Never-write keys: none emitted anywhere; the only settings write is the 41-char idle-caps string; `c5` fixed at 10. Writer makes no money decision.

### 6.1 Correctness (writer — these matter for the soak, fix before flip)

| # | Finding | Where | Value / risk |
|---|---|---|---|
| W1 | **Live-sell start grafted onto a different sell.** When an owned sell is live and the Intent carries *any* sell, its `start` is replaced by the helper start with no same-session check. Live 17:00–19:00 + new 19:30–21:00 → stamps 17:00–21:00. The charge side has the guard (`:708–711`, parks as pending); the sell side does not. `_same_or_tighten` (`:219`) was written for this and is never called (kept alive only by a source-string test). | `live_writer.py:695–699` | **HIGH / low** — wire `_same_or_tighten` or park the composed sell as pending like charge. Policy's `_reattach_live_windows` intentionally leaves a *different* sell on the Intent for the writer to stash (`live_policy.py:1783–1788`), so today the two halves disagree. |
| W2 | **Demoted charge keeps `force_battery_charge` ON.** Both live → `charge_st="reserved"`, `intent.charge=None`. Then the `reserved/live` block needs `intent.charge` and the `idle` block needs `"idle"`; neither runs, so the helper is never switched off and `state.charge_*` keep the old clocks under `reserved`. Reachable after `adopt_from_helpers` or an owned leftover ON. | `live_writer.py:723–728, 766–801` | **HIGH / low** — call `_idle_helper` for charge in the demotion branch and clear clocks. Add a test. |
| W3 | `apply` result `ok` is hard-coded `True`; every helper-write exception becomes a note. Orchestrator/present never see a failed write. `save_state` failure likewise. | `:744–801, 816–824` | medium / low |
| W4 | `_gate_on` fails **open**: unknown/unavailable AI gate → writes proceed. | `:111–117` | medium / low |
| W5 | `load_state` catches `OSError/JSONDecodeError` only; `from_dict` with a non-dict `last_payload` / non-list `notes` raises uncaught. Corrupt file → blank state → owned live session becomes unowned → `_c16_overwrite` idles it. | `:84–99` | medium / low |
| W6 | Watchdog and 5-min sync both `run_every(now, 300)` — same phase. Watchdog reads disk state; sync writes helpers then saves state. Watchdog in that gap with caps already high writes idle caps against a charge going live. Watchdog also lacks the `is_v2` guard that sync has and ignores `actuator_writes_enabled`. It does not police `c5>10` nor "caps ≤ plan `soc_end` during live" (§4 failsafe half-enforced). | `live_v2.py:236–237, 398`; `live_writer.py:836–838` | medium / low — offset the watchdog by 150 s, add the two guards. |
| W7 | Restart drops in-memory `_v2_last_intent`, `_v2_d31_fires`, `_v2_d31_residual`: no C16 re-apply until the next event trigger; 6/day cap resets; first tick fires on threshold alone. | `live_v2.py:384–386` | low / low |
| W8 | DST: `seconds_until` and the restamp delta use wall-clock subtraction → `midnight_arm` fires at 23:00:30 (Oct) / 01:00:30 (Mar) once, self-heals on next `derive_timers`. | `live_writer.py:507, 545–549` | low / low |
| W9 | `importlib` load of `writer_io`: `StopIteration` if the file is absent (not caught by `_imp`); io module not registered in `sys.modules`, so AppDaemon will **not** reload `writer.py` when only `writer_io.py` changes — deploy both, always. Duplicate `TZ/PREFIX` constants; `writer.PREFIX/SERIAL` unused. | `live_writer.py:33–51` | medium / low — register in `sys.modules`, convert to `ImportError`. |
| W10 | `_ha_already` prefix-compares `input_datetime` state (`"YYYY-MM-DD HH:MM:SS"`): `time=` never dedupes (harmless), `date=` dedupes on the first 10 chars even if time differs (fine). Not a bug; note it so nobody "fixes" it into skipping. | `:138–140` | — |

### 6.2 Rails

- `_charge_avg_import` (`live_rails.py:299–353, 456–461`) averages Agile import over the window and lifts the ceiling 90→100 when `avg ≤ 0`. Not £-scoring, but a price-driven decision inside rails; policy already encodes it as `kind in ("fill_bridge","d18_refill")`. Rails should trust `kind` only (≈55 lines out). **medium / medium** (fixtures pass `avg_import`).
- `_span_pairs` duplicated in rails and writer; `_mins` exists in three modules with different `24:00` handling (rails → 1440, writer_io → 23:59). Pick one.
- `last_sunday` (`:91–100`) has a dead first line.

### 6.3 P8-08 trigger (`live_v2.py:317–383`)

Threshold `|r×8| ≥ 0.8` ✓, sign flip ✓, `> 0.4` delta ✓, cap 6/day ✓. Deviations: baseline `_v2_d31_residual` is updated **every tick** (`:383`), not at the last full decide, so slow drift never trips and a non-D31 decide leaves a stale baseline; the fire counter increments even when `run_v2_plan` I5-skips; `extra_d31` is an "extra" trigger so `fingerprint_skip` can reduce it to archive-only; `_d31_residual_from_ctx` re-implements the residual with the unscaled profile — a second definition (see F2). Also: sync calls `hass.build_context()` every 5 min just to compute this residual — check recorder cost.

### 6.4 P8-11 shadow record (`live_present.py`)

- `pv_hh, need_expected, need_p10, keep_kwh, sellable_kwh, mode_facts` present (`:2741–2746`). `SHADOW_DETAIL_KEYS` (`:24–36`) not extended; docstring "no Solcast" (`:2688`) now false (~96 rows per record — archive size).
- `v2_better_gbp` exists only as a **class** promotion when class was `diff` (`:2716–2727`); never for `fail_c1` / mode-mismatch; no numeric field — the £ is `plan_cost.net_gbp_delta`. The `plan_cost` branches in `classify_shadow_parity` (`:314–323, 349–358`) are dead (`_v1_plan_slim` / `_v2_intent_slim` never set `plan_cost`).
- `plan_cost` (`_price_plan_window` `:1066–1118`): kWh × time-weighted avg rate, **no 0.95 sell efficiency**, no import η, no residual-SOC value (G1 uses 25p). `net = buy − sell` so any extra export lowers net → the dashboard number structurally favours selling. It is not the harness metric. **HIGH (dashboard honesty) / medium** — apply η, value residual SOC, emit a numeric `compare.v2_better_gbp`.

### 6.5 Dead code / remnants (writer & v2)

`_same_or_tighten` (unused — or use it, W1); `pending_sell_*` fields + `_stash_pending_sell` (written in `preserve_pending_on_refuse`, read only as flush/restamp flags, never promoted — taxonomy remnant); `split_midnight_crossing` alias; `_expire_stale_today_date` unused params; `_ = trigger, snap` stubs (`:382, :386, :452, :481`); `_stash_pending_charge(..., now)` unused `now`; `live_v2.py:563` re-imports `present_m`. Candidates to move to `writer_io`: `_span_pairs`, `_sell_overlaps_charge`, `seconds_until`, `_window_end_delay`, `_keep_wrap_start_date`, `expected_mailbox_payload`, `_st/_bool_on/_hhmm` readers (~90 lines). `last_payload` could become read-only telemetry — dedupe already decides from HA alone.

### 6.6 Test gaps (writer / v2 / present)

W1 graft; W2 helper-off on demotion; `_ha_already` per-service semantics (set_datetime prefix, set_value float vs str, unavailable); `load_state` malformed `last_payload`/`notes`; D31 cap / sign-change / "since last full decide" / fire counted on I5 skip; watchdog with writes disabled and `c5>10`; `_gate_on` unavailable; import-path fallback (`writer_io.py`) and `StopIteration`; shadow record asserts for `pv_hh/need_*/keep_kwh/sellable_kwh/mode_facts` and `v2_better_gbp` (`test_v2_shadow_detail.py:81–160` checks only old keys).

---

## 7. Recommended order if the owner wants a P8-13

1. **W1, W2** (writer safety, two small patches + two tests) — before any flip.
2. **F1** closed-loop harness → re-measure → relax fitted caps one at a time under G2 veto.
3. **F2** meter residual + single D31 definition (also fixes 6.3).
4. **6.4** honest `plan_cost` / numeric `v2_better_gbp`.
5. **F3, F4, W3–W6, W9.**
6. **C1–C6, 6.2, 6.5** size work last (G11 is already met).

---

## 8. Hand-off for the implementing agent (P8-13)

### 8.1 Where things are

| What | Path |
|---|---|
| Repo | `C:\Users\owner\grok\ai-solar` |
| Local v2 sources (edit these) | `ha-deploy\live_facts.py` `live_trajectory.py` `live_policy.py` `live_chooser.py` `live_rails.py` `live_writer.py` `live_writer_io.py` `live_present.py` `live_v2.py` |
| HA runtime names (Samba `Z:\a0d7b954_appdaemon\apps\ai_solar\`) | `facts.py` `trajectory.py` `policy.py` `chooser.py` `rails.py` `writer.py` `writer_io.py` `present.py` `v2.py` — **`writer.py` and `writer_io.py` must always be copied together** (W9) |
| Guide / gates | `V2-P8-DELIVERY-GUIDE.md` §1 (G1–G12), §4 non-negotiables, §7 results log (append a row per ticket) |
| Harness | `ha-deploy\tools\replay_v2.py`; stats cache `ha-deploy\fixtures\replay\ha_stats_2026-08-15_2026-09-14.json`; fixture plans `ha-deploy\fixtures\replay\` |
| Python | `C:\Temp\aisolar-venv\Scripts\python.exe` |
| Memory | `C:\Users\owner\.grok\memory\ai-solar-a76ce209\MEMORY.md` (router) + `topics\architecture.md` |
| Deploy skill | `C:\Users\owner\.grok\skills\ai-solar-design\SKILL.md` §Direct deploy (backup `*.bak_<ts>` → copy → SHA256 → MCP restart `a0d7b954_appdaemon` → logs → `sensor.ai_solar_v2_shadow`) |

### 8.2 Commands

```powershell
cd C:\Users\owner\grok\ai-solar\ha-deploy
# suite (must stay green; G12 ≥ 168 v2 tests)
C:\Temp\aisolar-venv\Scripts\python.exe -m pytest -q test_v2_live_shape.py test_v2_p8.py test_v2_replay_gate.py test_v2_intent.py test_v2_trajectory.py test_v2_forecast.py test_v2_dispatcher.py test_v2_rails.py test_v2_replay.py test_v2_shadow_detail.py test_v2_writer.py
# harness (G1–G10; paste totals + gates into guide §7)
C:\Temp\aisolar-venv\Scripts\python.exe tools\replay_v2.py --hist Z:\a0d7b954_appdaemon\ai_solar\history --stats fixtures\replay\ha_stats_2026-08-15_2026-09-14.json --since 2026-08-15
# single day:  add --day 2026-09-04
```

Baseline to beat / not regress (2026-09-14, open-loop harness): runs 1290 · v1 −£2.14 · v2 −£5.16 · Δ −£3.02 · trips 0 · h<20 v1 7 / v2 6 · G3 1.57 · G4 1.22 · G10 97 % · writer 866 lines · 205 tests.

### 8.3 Standing rules (binding)

- Selector `input_select.ai_solar_architecture` stays **v1**. Never flip it. P8-12 soak is owner-only.
- Do not deploy, write `Z:`, or restart AppDaemon unless the owner asks in that session. When asked: backup, copy, SHA256, restart, check logs for `Traceback` / `Error importing`, check `sensor.ai_solar_v2_shadow`.
- Never edit v1 money-path files: `live_planner.py` (money path), `live_surplus.py`, `live_packager.py`, `live_forecast_accuracy.py`, `live_validator.py`, `live_actuator.py`. `live_planner.py` dispatcher/shadow hook edits only if a ticket says so.
- Never write `sellTime*` / `pav` / `energyMode` / `Pac` / `solarSell`. `c5 = 10`. Settings helper ≤ 100 chars. Rails never score money. Three rails only.
- Fail closed on missing PV / unknown horizon / unpublished Agile.
- G2 (0 trips, h<20 ≤ v1) is a hard veto on every ticket. Do not trade G1–G9 for size.
- Do not repeat the failed experiments listed in guide §6/§7 and §5 above.
- Fixtures must be real (copied live file or built from one). Temporary scripts go under `C:\Temp`, not the repo. Delete `ha-deploy\_tmp_*.json` you create.
- Update guide §7, `MEMORY.md` (router line only) and `topics\architecture.md` after each ticket lands.

### 8.4 Tickets

Format: **ID — title** · files · change · tests · gate. Order = §7 above.

**P8-13-01 — W1 sell-start graft** · `live_writer.py:693–701`, `test_v2_writer.py`
Change: when `pin_s` and `intent.sell` is a *different* session (start not inside the live helper piece and no overlap — reuse policy's `_live_session_same` logic or `_same_or_tighten`), do **not** overwrite `intent.sell.start`; keep the live window on the Intent and stash the composed sell as `pending_sell_*` (the fields exist), mirroring the charge branch at `:708–711`. Same-session: allow end to tighten only (`_same_or_tighten`).
Tests: live 17:00–19:00 owned + Intent sell 19:30–21:00 → helpers stay 17:00–19:00, note contains "parked"; live 17:30–19:00 + Intent 17:00–19:30 (overlap) → start stays 17:30, end 19:00 (tighten only).
Gate: suite green; harness unchanged (writer not on £ path).

**P8-13-02 — W2 demoted charge left ON** · `live_writer.py:723–728`, `test_v2_writer.py`
Change: in the both-live branch, after stashing, call `_idle_helper(hass, CHARGE_ENABLED, CHARGE_DATE, …, "charge", …)` when `writes_enabled` and not `dry_run`, and clear `state.charge_start/end/date/target/kind` (keep `charge_state="reserved"` only if a pending charge was stashed, else `"idle"`).
Tests: snapshot `charge_on=True`, owned live charge, Intent sell live → `turn_off force_battery_charge` was called; state clocks cleared; pending holds the charge.
Gate: suite green.

**P8-13-03 — F1 closed-loop harness** · `tools\replay_v2.py:163 build_ctx, :429–436, :486–504`, `test_v2_replay.py`
Change: keep a per-day counterfactual `soc`; for every snapshot after the first of the day set `ctx["battery"]["soc_pct"] = cf_soc` and `energy_kwh = cf_soc/100 × cap` before `build_facts`. Add `--open-loop` flag to reproduce the old numbers. In the counterfactual sell clip (`:490`) use the decision's `keep_soc` instead of 20. Print both totals lines.
Then, **one at a time**, on the closed-loop numbers only, test removing: (a) D17 `min(sellable, 4.0)` `live_policy.py:1427`; (b) 1-HH / 2-HH cover cap `live_trajectory.py:917–925` (size `n_want` to `need`, per guide D30); (c) after-19:30 `19:00–19:30` re-emit `live_trajectory.py:1053–1069` (return `None`); (d) D19 `16 ≤ hour < 18` `live_policy.py:1237` (evaluate whenever tomorrow export is known and now < 19:30). Keep a relaxation only if closed-loop G1 improves or holds **and** G2 holds. Record each attempt in guide §7 (kept or reverted, with numbers).
Tests: `test_replay_closed_loop_uses_cf_soc` (second snapshot of a fixture day sees the lowered SOC after a sell); existing G8/G9 gate tests unchanged.
Gate: closed-loop G1 ≤ v1 − £2, G2 0 trips / h<20 ≤ v1, G8/G9 0, G10 ≥ 95 % or documented wins.

**P8-13-04 — F2 D31 residual from the meter** · `live_v2.py` (new producer + `_d31_residual_from_ctx`), `live_facts.py:436–488`, `live_trajectory.py` (delete `apply_d31_load`, legacy branch of `d31_residual_from_meter`), `test_v2_trajectory.py`, `test_v2_dispatcher.py`
Change: in `run_v2_plan` (before `build_facts`) and in `ensure_sync_tick`, pull `sensor.solarsynkv3_0000000000_load_total_used` hourly `change` for the last 3 h via the existing history cache (30 min TTL; `cache_lookup_hist`/`cache_store_hist` in facts) and stamp `ctx["surplus"]["load_forecast"]["last_3h_kwh"]` (new key, v1 never reads it). Facts: profile = D22-slow-scaled shape × `load_bias_14d` + `apply_d31_residual`; stop reading `inday_scale`. One residual function (`trajectory.d31_residual_from_meter`, simple form only) used by both facts and the trigger. Trigger baseline `_v2_d31_residual` updated only inside `run_v2_plan` (full decide), not every tick; fire counter increments only when the plan actually ran (not I5-skipped).
Tests: `test_last_3h_producer_from_hourly_change`; `test_residual_uses_meter_not_average` (07–10 spike, quiet noon → residual at 15:00 ≈ 0); keep `test_d31_residual_next_4h_then_decays`, `test_d31_never_crosses_midnight`, T-P7-07a; dispatcher: cap 6/day, sign-flip, "since last full decide", no count on skip.
Gate: G3/G4 (cadence) not worse than 1.57 / 1.22; G6 14-day load bias within ±10 %; G1/G2 hold.

**P8-13-05 — 6.4 honest shadow £** · `live_present.py:1066–1128, 2716–2727, 314–358`, `test_v2_shadow_detail.py`
Change: `_price_plan_window` sell income × 0.95 (η), buy cost unchanged; add residual-SOC term `(soc_end_v2 − soc_end_v1)/100 × cap × 0.25`; emit numeric `compare.v2_better_gbp = v1_net − v2_net`; set the class promotion for any class (not only `diff`); delete the dead `plan_cost` branches in `classify_shadow_parity` or wire them. Extend `SHADOW_DETAIL_KEYS`; fix the "no Solcast" docstring; consider storing `pv_hh` as a compact `[kwh…]` list keyed by first slot rather than 96 dicts.
Tests: shadow record has `pv_hh, need_expected, need_p10, keep_kwh, sellable_kwh, mode_facts, v2_better_gbp` (numeric); a 12 kWh sell at 30p scores 12×0.95×0.30.
Gate: suite green; no harness change.

**P8-13-06 — F3 horizon zero-rows fail-open** · `live_facts.py:731–734`, `live_policy.py:1277–1283`, `test_v2_intent.py`
Change: `days == []` → `state="ok", p10_covers=False, mean_covers=False, days=0, reason="no_day_rows"`; D17 additionally requires `hz.days ≥ 2`. D18/D29/D30 unchanged.
Tests: 4 Sep fixture with `pv.horizon.days` stripped → D18 still fires; 16 Aug D17 fixture with days stripped → hold.
Gate: harness G1/G2/G10 unchanged (±£0.10).

**P8-13-07 — F4 load-bias denominator** · `live_facts.py:213–271`, `live_v2.py:552–559`, `test_v2_forecast.py`
Change: record `load_fc_0005_unbiased_kwh` (v1/surplus full-day) at `midnight_arm` and `load_fc_1605_remaining_kwh` at `primary_daily`; two clear branches, no shared `_0005` key. `load_bias_14d` divides by the unbiased key (fallback v1 `load_forecast_kwh`). Docstring: ratio is always actual ÷ **unbiased**.
Tests: synthetic ledger where the stored forecast already carries bias 0.8 → estimator returns 0.8 not 0.894.
Gate: G6 unchanged or better.

**P8-13-08 — W3–W6, W9 writer/orchestrator hardening** · `live_writer.py`, `live_v2.py`, `test_v2_writer.py`, `test_v2_dispatcher.py`
Change: (W3) `apply` returns `ok=False` and `errors=[…]` when any helper write or `save_state` raised; `run_v2_plan` logs WARNING and present shows `writer_ok`. (W4) `_gate_on` returns **False** on unknown/unavailable/None. (W5) `load_state` wraps `from_dict` in `try/except (TypeError, ValueError, AttributeError)` → blank state **plus** a `notes` entry and WARNING; never silently. (W6) watchdog `run_every` offset +150 s from sync; add `is_v2` guard and `writes_enabled` respect; police `c5 != 10` and any live cap > plan `soc_end`. (W9) register the io module in `sys.modules["live_writer_io"]`, convert `StopIteration` to `ImportError` with a clear message; delete duplicate `PREFIX/SERIAL`.
Tests: one per letter.
Gate: suite green; writer ≤ 900 lines (move helpers to `writer_io` if needed — see 6.5).

**P8-13-09 — S6 D29 pending from the walk, not v1 flags** · `live_policy.py:331–390, 510–616, 885–931`, `test_v2_intent.py`
Change: derive `pending_tomorrow_fill` / `pending_today_fill` from `decide_modes.real` ≤0 clusters (today cluster later than the chosen charge → pending_today; tomorrow ≥4 HH cluster when published → pending_tomorrow). Stop reading `surplus.agile_buy.*` and `weather_bridge_active` on the decision path. Keep `_place_side_slots`. Delete `stamp_pending_*` if nothing else calls them.
Tests: 12 Sep fill fixture and 9 Sep bridge fixture produce the same pending slots as today; `grep 'agile_buy' live_policy.py` returns nothing outside presentation.
Gate: G10 not below 97 %; G1/G2 hold.

**P8-13-10 — S5 D26 keep horizon** · `live_policy.py:1226–1231`
Change (experiment, may be reverted): cap `d26_extra` to the mean hole over the next **2** horizon days instead of 8. Replay closed-loop before/after.
Gate: keep only if G1 improves and G2 holds; record either way in §7.

**P8-13-11 — 6.2 rails trust `kind`** · `live_rails.py:299–353, 456–461`, `test_v2_rails.py`
Change: ceiling 100 iff `kind in ("fill_bridge","d18_refill")`; delete `_charge_avg_import`. Update fixtures that passed `avg_import` to pass `kind`.
Gate: suite green; harness unchanged.

**P8-13-12 — C1–C6, 6.5 size** · `live_policy.py`, `live_trajectory.py`, `live_writer.py`, `live_writer_io.py`
Change: move test-only adapters (`intent_from_plan`, `_accept_compose_inject`, `_is_thin_compose`, `_window_from_thin`, `_intent_from_thin`, `_keep_from_plan`, `_weather_clip_keep_pct`, `_charge_kind`) to `ha-deploy\test_v2_helpers.py`; delete dead code listed in C1 and 6.5; one tariff-shape constants block at the top of `live_trajectory.py` with reason+date per constant (C2); policy imports trajectory's slot accessors (C3); drop `_le0_clusters` `elif` fallback (C4); `extras["trajectory"]` becomes a `path_used` pointer (C6). Move the ~90 lines of writer clock helpers to `writer_io` (6.5).
Gate: suite green; harness byte-identical output; `live_writer.py` ≤ 900; `live_policy.py` target ≤ 1,650.

**P8-13-13 — F5 / S8 hygiene** · `live_facts.py:81, 104–111`, `live_trajectory.py:875, 915`, `test_v2_live_shape.py`
Change: facts requires `gbp_per_kwh` (drop `value_inc_vat` from `_rate` and `_parse_slot_start_m`); contract test asserts it. One `hh_kwh = p × 0.5 × 0.95` for cover and fill.
Gate: suite green; harness unchanged.

### 8.5 Definition of done for P8-13

All of: suite green with ≥ 205 v2 tests; closed-loop harness G1–G10 pass with the line pasted into guide §7; `live_writer.py` ≤ 900; W1/W2 tests present; no new `sur.get("prefer_` or `agile_buy` reads on the policy decision path; docs (`V2-P8-DELIVERY-GUIDE.md` status line, `V2-DELIVERY-ROADMAP.md` next-work line, `MEMORY.md` router, `topics\architecture.md`) updated; **not deployed and selector v1** unless the owner asked in that session.
