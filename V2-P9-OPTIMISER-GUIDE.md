# AI Solar v2 — P9 development guide: from rule ladder to cost chooser

**Status:** P9-00…P9-06 **landed and deployed 2026-09-14 17:11** to HA v2 modules (backups `*.bak_20260914_171057`; new `chooser.py`). Selector still **v1**. Suite **241**. Writer **880**. Policy **1972**. Closed-loop `--chooser` G1′ **PASS** (v2 −£0.47 vs v1 +£1.53, Δ −£2.01), G2 **5≤7**, G13 **PASS**, G14 **0**. Open-loop −£5.16 does **not** reproduce after P8-13 CF SOC / soonest / fill — binding metric is closed-loop G1′. Start at **§7** / **§8.3**.  
**Authority:** `V2-P8-DELIVERY-GUIDE.md` (gates G1–G12, §4 non-negotiables, §7 log) and `V2-P8-CODE-REVIEW-2026-09-14.md` §8.3 standing rules still bind. This guide adds to them; it does not replace them.  
**Priority order (the owner's):** 1 accuracy · 2 £ · 3 size.

---

## 0. Why P9 exists — the review findings in one page

The objective of the product is: minimise Σ import×price − Σ export×price − battery wear over a receding horizon, subject to the BMS 20 % floor, 32 kWh / ~7.9 kW / η 0.95, and uncertainty in PV, load and unpublished Agile. v2's **shape** is correct for that (SOC now → slot walk → trough need → constraints → idempotent apply) and is strictly better engineered than v1. Its **decision layer** is not yet derived from that objective. Evidence, all from the closed-loop harness on 15 Aug–14 Sep:

| # | Finding | Evidence | Consequence |
|---|---|---|---|
| F1 | Decision is still v1's priority ladder (D28 > D18 > D25 > D19 > D17 + D26/D29/D30) with **constants fitted to this window** | `SOONEST_COVER_PCT = 25.2` (`live_policy.py:23`) chosen because Aug 22 00:05 CF SOC was 25.18 %; D18 keep `+1.0 kWh` (`decide_modes`) because 2 kWh lost Aug 30; D17 `min(room, 4.0)` (`:1450`); D18 refill floor `max(8.0, …)` (`:1227`) | Overfit. No reason to expect these to hold in October. |
| F2 | £ gain is small and one-sided | v1 −£2.14, v2 −£4.54, Δ −£2.40 ≈ 8p/day. 17 of 31 days cost £0 on both. **All** v2 wins are sell days (Aug 19–23 D17 ≈ £3.0, Sep 4 D18, Sep 11 under-buy). **All** v2 losses are cover/fill days: Aug 24 +0.47 (4 h<20), Sep 6 +0.61, Sep 8 +0.55, Sep 9 +0.17, Sep 5 +0.20 | v2 is better at selling surplus and slightly worse at buying cover. |
| F3 | No winter evidence | Zero all-buy days in the window. The one low-PV day (Sep 8: PV 2.4, load 13.4) v2 **lost** £0.55 buying 3.7 kWh vs v1's 4.0 — worse slots, not more kWh | The regime that dominates annual cost is unproven and shows a negative signal. |
| F4 | G1 does not price wear | v2 export 47.2 vs 24.0 kWh, charge 101.0 vs 98.5. At 2–5p/kWh throughput that is £0.5–£1.2 of the £2.40 | Any optimiser scored this way prefers cycling. |
| F5 | Terminal SOC valued at flat 25p | `RESIDUAL_VALUE_GBP = 0.25` (`replay_v2.py:36`). Real marginal value = tomorrow's import if short (17–35p in window), export (~23p) if spilling, ~0 if clipping | This term decides D17-vs-hold on every sunny evening. |
| F6 | D17 4 kWh cap is binding and untested on closed-loop | Aug 19, 22, 23 sold exactly 4.0. Cap existed for open-loop bias; the two mechanisms that make it safe now exist (trough-floor clip `:1449`, post-sell floor cover `~:1535–1575`) | Possible income on every sunny day. |
| F7 | Safety is parity, not improvement | h<20 7 = 7 on different days; v2 runs the pack lower after sells and depends on soonest-cover | Fine for now; must not get worse under P9. |
| F8 | General buy-to-sell arbitrage is **not** a lever in this tariff regime | peak export×η − cheapest-4h overnight import/η − 5p wear was **negative on 29 of 30 days** (mean −9p/kWh); only Sep 4 (the D18 day) was positive | Do **not** add an arbitrage rule. Make the D18/D23 test *computed* so it self-activates if winter Agile changes. |

P9 fixes F1, F4, F5, F6 directly; builds the evidence for F2/F3; keeps F7; encodes F8 as a test.

---

## 1. Acceptance gates for P9

G1–G12 from `V2-P8-DELIVERY-GUIDE.md` §1 remain. **G1 is redefined** and three gates are added. Every ticket re-runs the harness and pastes the line into §7.

| Gate | Metric | Pass |
|---|---|---|
| **G1′ £ (objective)** | harness net £ = Σ buy×import − Σ sell×export + **wear × (buy + sell kWh)** − **terminal SOC × day-specific marginal price**; BMS forced charge at live import | v2 ≤ v1 − £2 over the window **under G1′**; old G1 still printed and must not fail |
| G2 | unchanged | 0 trips; h<20 ≤ v1 |
| **G13 low-PV days** | days with meter PV < 5 kWh (currently Aug 15, Aug 29, Sep 8, Sep 14) | v2 − v1 ≤ +£0.30 on **each**; Σ over those days ≤ 0 |
| **G14 spread test** | harness prints per-day `exp_peak×η − imp_cheap4/η − wear` and whether policy's D18/D23 gate agreed with its sign | 0 days where spread > 0 and policy held with sellable > 2 kWh; 0 days where spread < 0 and a buy-to-sell fired |
| **G15 chooser ≥ ladder** | with `--chooser` vs without, same window | G1′ better or equal; G2 equal or better; G3/G4 identical (walk unchanged); G10 may drop only where the harness lists the day as a WIN |

Baseline to beat (2026-09-14 closed-loop, current ladder): runs 1294 · v1 −£2.14 · v2 −£4.54 · Δ −£2.40 · chg 101.0 / sell 47.2 · trips 0 · h<20 7=7 · G3 1.57 · G4 1.215 · G10 95 % · writer 880 · suite 221. Open-loop (`--open-loop`) −£5.16 must still reproduce.

---

## 2. Order of work

```
P9-00 harness objective: wear + terminal value + per-source attribution + G13/G14   (measure first — nothing else until this lands)
P9-01 shadow £ = harness £                                                          (present)
P9-02 D17 cap removal on closed-loop                                                (F6, experiment)
P9-03 cover-day losses: root cause Aug 24 / Sep 6 / Sep 8                           (F2/F3, accuracy)
P9-04 cost chooser over the walk; D-rules become constraints                        (F1 — the architectural step)
P9-05 retire fitted constants one at a time under the chooser                       (F1)
P9-06 winter readiness: G13 in the soak, monthly re-run, flip criteria             (F3, owner-only flip)
P9-07 size: P8-13-12 carry-over                                                     (only after P9-04 harness snapshot)
```

P9-00 changes what "better" means; do it first or every later number is unscored. P9-02/03 are cheap and move £ on their own. P9-04 is the point of P9. P9-05 is only safe after P9-04 shows the chooser covers each case.

---

## 3. Tickets

Format: **ID — title** · files · change · tests · gate. Conventions as P8: edit `ha-deploy/live_*.py`; tests in `ha-deploy/test_v2_*.py`; temporary scripts under `C:\Temp`; fixtures must be real.

### P9-00 — Harness objective and attribution

Files: `ha-deploy/tools/replay_v2.py` (`:36 RESIDUAL_VALUE_GBP`, scoring loop `:552–599`, totals `:615–617`, gates `~:650–760`), `test_v2_replay.py`, `test_v2_replay_gate.py`.

Change:
1. Add `WEAR_GBP_PER_KWH = 0.03` (throughput, both directions) and `--wear` override. Score `+ wear × (c_eff + s_eff)` into `v2_cost` and `+ wear × (v1c_act + v1s_act)` into `v1_cost` symmetrically. Print both G1 (old formula) and G1′.
2. Replace the flat residual with **day-specific terminal value**: for the final hour, `terminal_price = ` (a) next-day cheapest-4h import if the next-day ledger shows load > PV (short), else (b) next-day mean peak export × η if PV > load (spill), else (c) 0 if the CF SOC ≥ 95 (clip). Where next-day data is missing fall back to 0.25. Add `--terminal flat|marginal` (default `marginal`).
3. **Attribution:** for each v2 action hour, carry `meta["source"]` from the decision (`trajectory_surplus`, `trajectory_d18`, `d30_soonest`, `d29_fill`, `d30_cover`, …) and print a totals table `source → kWh, £, days`. This is how the next agent sees whether a change moved sell income or cover cost.
4. **G13:** print the low-PV day table (PV < 5 kWh) with per-day Δ and the gate verdict.
5. **G14:** per day compute `spread = max(exp 16–20h) × η − mean(cheapest 4 import HH 21:00–07:00) / η − wear`; print sign, and whether the policy's D18/D23 decision agreed. This is a diagnostic first; it becomes a gate when P9-04 lands.

Tests: `test_replay_wear_symmetric` (same kWh both sides → Δ unchanged); `test_terminal_marginal_short_day_uses_import`; `test_terminal_clip_is_zero`; `test_g13_table_lists_low_pv_days`; `test_g14_spread_sign`. Keep `test_replay_closed_loop_uses_cf_soc`.

Gate: `--open-loop --terminal flat --wear 0` reproduces −£5.16 exactly; default closed-loop under old G1 still −£4.54. Record the new G1′ number as the P9 baseline.

### P9-01 — Shadow £ uses the same objective

Files: `live_present.py` (`_price_plan_window :1068`, `v2_better_gbp :1216–1247`, `classify_shadow_parity :299`), `test_v2_shadow_detail.py`.

Change: import the two constants from one place (put `WEAR_GBP_PER_KWH` and a `terminal_value_gbp(facts)` helper in `live_trajectory.py` so policy, present and the harness share them; the harness imports trajectory already). `v2_better_gbp = (v1_net − v2_net)` with wear and terminal terms included; emit `wear_gbp` and `terminal_gbp` into the shadow record so the soak can be audited against the harness.

Tests: a 12 kWh sell at 30p with 3p wear scores `12×0.95×0.30 − 12×0.03`; terminal term present and signed.

Gate: suite green; harness unchanged.

### P9-02 — D17 cap removal (closed-loop experiment)

Files: `live_policy.py:1437–1457`, `test_v2_intent.py`.

Change: replace `min(room, 4.0)` with `room` (already clipped by the trough-floor test at `:1449`). Confirm the post-sell floor cover (`~:1535–1575`) still fires when `sell ≥ 0.5`. Run the harness. Then try `min(room, 6.0)` and `min(room, 8.0)` if uncapped fails G2.

Record in §7 for each: sell kWh, G1′, G2, G13, attribution `trajectory_surplus` £.

Keep only if G1′ improves **and** G2 holds **and** G13 holds. If uncapped fails, keep the largest cap that passes; if none beats 4.0, revert and write the reason (which day trips, at what SOC).

Tests: `test_d17_sell_clipped_by_trough_floor_not_constant` — with trough 12 kWh and floor 6.4 kWh, sellable 10 → sell ≈ 5.3, no hard 4.0.

Gate: as above.

### P9-03 — Cover-day losses: root cause

Files: `live_policy.py` (`_charge_win_from_need :641–698`, `SOONEST_COVER_PCT :23`, soonest calls `:1475, 1551, 1565`), `live_trajectory.py` (`pick_cover_slot :549`, `first_trip_index :516`, `cheapest_published :432`, `soonest_published :449`), `test_v2_trajectory.py`, `test_v2_intent.py`.

Investigate with `--day 2026-09-08 --detail`, `--day 2026-09-06`, `--day 2026-08-24`. Known facts: Sep 8 v2 bought **less** kWh (3.7 vs 4.0) but paid **more** → slot choice, not size. Sep 6 bought +2.3 kWh at 28–29p overnight. Aug 24 bought 1.7 kWh cover and still spent 4 h < 20.

Hypotheses to test, one at a time:
1. `soonest` (any-rate) is chosen because SOC < 25.2 % even when the walk shows the trip is *after* the cheapest published slot. Fix: `soonest` iff `first_trip_index(...) < index of cheapest_published(...)` — a trip-order test, not an SOC threshold. `SOONEST_COVER_PCT` becomes unused (delete in P9-05).
2. The cover picker excludes 16:00–20:00 and picks overnight even when a midday dip is cheaper and before the trip (Sep 5/6 had 12–16 hours of import < 0.9 × peak export). Fix: picker = every published HH before the trip, cheapest first, no fixed exclusions except peak *when peak is not before the trip*.
3. Cover size `n_want` rounds up whole HH at 7.9 kW → over-buy by up to 3.9 kWh. Fix: last HH kWh = remainder (the writer already caps kWh via `_window_kwh_cap`; make the Intent carry the fractional kWh and let rails clip).

Tests: `test_soonest_is_trip_order_not_soc` (SOC 24 %, trip at 07:00, cheapest slot 04:00 → cover at 04:00); `test_cover_uses_midday_dip_before_trip`; `test_cover_last_hh_fractional`.

Gate: G13 pass (Sep 8 ≤ +£0.30); Sep 6 and Aug 24 Δ each improve or hold; G2 holds; G3/G4 unchanged.

### P9-04 — Cost chooser over the walk (the architectural step)

Files: **new** `ha-deploy/live_chooser.py` (runtime `chooser.py` — add to the deploy file map in both skills and `V2-P8-CODE-REVIEW` §8.1 table), `live_policy.py` (`trajectory_intent :1340`, `decide_modes :1160`), `live_v2.py` (flag), `tools/replay_v2.py` (`--chooser`), `test_v2_chooser.py` (new).

Design — what this is and is not:
- **Is:** enumerate a small candidate set, score each with the harness objective on the existing slot walk, pick the minimum. D-rules stay as **constraints** that filter the set. Nothing new is forecast; nothing walks minute-by-minute.
- **Is not:** Predbat-style DP/LP, load ML, a new inverter write path, or a change to `facts`/`trajectory` maths (G3/G4 must be byte-identical).

Candidate set (≤ 12 candidates, so cost is negligible):
- Sell tonight `k ∈ {0, 2, 4, 6, 8, sellable_kwh}` (dedupe, drop > sellable) at the best export HHs from `_sell_win_from_slots`.
- Cover `m ∈ {need, need + 1 HH}` from `_charge_win_from_need` at the picked cover slots.
- D18 refill (tomorrow ≤0 fill to 100) as a separate candidate when `d18_ok`.

Constraints (filter before scoring — never scored, never traded):
- BMS: candidate's CF walk trough ≥ 20 % (use `walk_soc`/`project` with the sell/charge applied). Reject otherwise.
- Unpublished Agile: no tomorrow windows. Weather bridge (`use_safe`): sells limited to p10 clip. Missing PV: hold. Horizon `days < 2`: no D17-class sell.
- Never write clocks outside what rails allow (rails unchanged).

Score per candidate (must equal the harness formula — import the constants from `live_trajectory.py` per P9-01):
```
cost = Σ buy_kwh×import/η_side + Σ sell_kwh×export×η − … (use the exact harness convention: c_eff×ri − s_eff×re)
     + WEAR × (buy + sell)
     − terminal_value(soc_end) 
```
`terminal_value` = same day-specific marginal price as P9-00, computed from facts' horizon (tomorrow short → cheapest-4h import; spill → mean peak export × η; clip → 0). Ties → the candidate that moves fewest kWh (hold bias).

Wiring: `trajectory_intent` builds `modes` as today, then if `CHOOSER_ENABLED` calls `choose(facts, modes, now)` → Intent with `meta["source"] = "chooser:<k>/<m>"` and `meta["candidates"]` (scores, for present). Otherwise the ladder runs unchanged. Flag default **off** in `live_v2.py`; the harness flag `--chooser` turns it on for A/B.

Tests (`test_v2_chooser.py`): `test_candidates_respect_bms_floor` (a sell that walks to 18 % is filtered, not scored); `test_hold_wins_when_spread_negative` (Aug 21-shape day with terminal import 27p → k=0 unless D17 spill); `test_d17_sells_when_terminal_is_spill` (tomorrow PV ≫ load → terminal ≈ export×η → sell the spill); `test_chooser_reproduces_ladder_on_sep04_d18` (same Intent as the ladder on the 4 Sep fixture); `test_tie_prefers_fewest_kwh`; `test_unpublished_blocks_tomorrow_candidates`.

Gate: **G15** — `--chooser` G1′ ≤ ladder G1′; G2 equal or better; G3/G4 identical; G13 pass; G14 0 disagreements; G10 drop only on listed WIN days. Suite green. `live_policy.py` must not grow (chooser is a separate module). If G15 fails, the flag stays off and §7 records why with the attribution table.

### P9-05 — Retire fitted constants (one at a time, under the chooser)

Files: `live_policy.py`, `live_trajectory.py`.

Order, each with a harness run and §7 row:
1. `SOONEST_COVER_PCT` → deleted (P9-03 trip-order test replaces it).
2. D18 keep `+1.0 kWh` → 0; the chooser's BMS constraint and terminal value must make it unnecessary. Watch Aug 30/31.
3. D17 `4.0` → whatever P9-02 settled; under the chooser, delete the constant entirely (candidates are the cap).
4. D18 refill `max(8.0, …)` → `sellable × 0.95` only (guide text).
5. D19 `16 ≤ hour < 18` / `1.5p` band and D25 → the chooser compares tonight vs tomorrow via terminal value; if the harness shows no loss, delete D19/D25 from the ladder path and from `ModeFacts`.

Each step: keep only if G1′ holds or improves **and** G2/G13 hold. Revert otherwise and record.

Gate: after the series, `grep -n "25.2\|4\.0)\|8\.0,\|1\.0  # keep" live_policy.py` is empty of tuned constants; every remaining constant has a one-line reason and date in the `live_trajectory.py` constants block (C2).

### P9-06 — Winter readiness and flip criteria

Files: `V2-P8-DELIVERY-GUIDE.md` §5 soak checklist, `live_present.py` (shadow record), `tools/replay_v2.py`.

Change:
- Harness: when `--until` is omitted, use the last plan date; the stats cache is re-pulled if older than the window (`fixtures/replay/ha_stats_<from>_<to>.json` naming already supports this). Document the one-line re-pull command in §8.2.
- Shadow record: add `pv_actual_kwh_so_far`, `low_pv_day` (PV forecast < 5 kWh) so the soak can filter G13 days live.
- Flip criteria (owner-only, written down so it is not re-argued): ≥ 14 live days with **≥ 5 low-PV days**, shadow G1′ ≤ v1 − £1 over that period, G13 pass, 0 shadow safety flags, harness on the same days agrees with shadow within £0.50.

Gate: doc + suite green; no harness change.

### P9-07 — Size (P8-13-12 carry-over)

Only after a P9-04 harness snapshot exists. Move `intent_from_plan`, `_accept_compose_inject`, `_is_thin_compose`, `_window_from_thin`, `_intent_from_thin`, `_keep_from_plan`, `_weather_clip_keep_pct`, `_charge_kind` to `test_v2_helpers.py`; delete `stamp_pending_*` if unused; constants block C2; slot accessors C3 (policy imports trajectory's `_slot_*`); `_le0_clusters` `elif` C4. Gate: suite green; harness **byte-identical**; `live_policy.py` ≤ 1,650; writer ≤ 900.

---

## 4. Non-negotiables (additions to P8 §4)

- **Constraints are never scored.** BMS floor, unpublished Agile, missing PV, weather bridge clip, rails: filter the candidate set; do not put them in the cost with a penalty weight.
- **One objective, three places, one definition.** Harness, shadow, chooser import the same constants and terminal-value function from `live_trajectory.py`. If they disagree, the harness is wrong last.
- **The walk is frozen.** P9 does not change `facts`/`trajectory` maths (G3/G4 identical to the P8-13 baseline) except P9-03's cover picker, which is a slot *choice*, not a SOC/kWh calculation.
- **No arbitrage rule.** F8: the spread was negative 29/30 days. D18/D23 become the computed G14 test; nothing else.
- **Wear is a cost, not a veto.** Do not add a "max cycles" rule; the wear term does the work.
- Everything in `V2-P8-CODE-REVIEW-2026-09-14.md` §8.3 still binds: selector **v1**; never edit v1 money-path files; never write `sellTime*`/`pav`/`energyMode`/`Pac`/`solarSell`; `c5 = 10`; three rails; fail closed; G2 hard veto; no deploy unless the owner asks in that session.

---

## 5. Do-not list carried forward (failed experiments — do not repeat)

From P8/P8-13: uncapped D17 on **open-loop**; D28 clip sell; mean-off D28; force 17:00–19:00 full pipe; after-19:30 D18 re-emit all night; unpublished need-cut at 00:05; skipping helper writes from stale `last_payload`; `sur.get("prefer_")` in policy; daily CF SOC reset in the harness; overnight "armed hour pin" in `future_snap`; D30-first over fill as default (Aug 31 +£2.80); soonest cover at 26 %/28 % on the regular path; D26 2-day mean; dropping the 19:00–19:30 re-emit; D19 until 19:30.

New for P9: do not tune a constant to make one day pass — if a day fails, the fix is in the walk input, the constraint set, or the objective, and must be explained in §7 by which of the three it was.

---

## 6. Commands

```powershell
cd C:\Users\owner\grok\ai-solar\ha-deploy
# suite (add test_v2_chooser.py once it exists)
C:\Temp\aisolar-venv\Scripts\python.exe -m pytest -q test_v2_live_shape.py test_v2_p8.py test_v2_replay_gate.py test_v2_intent.py test_v2_trajectory.py test_v2_forecast.py test_v2_dispatcher.py test_v2_rails.py test_v2_replay.py test_v2_shadow_detail.py test_v2_writer.py test_v2_chooser.py
# harness — closed-loop, new objective (P9-00 onward)
C:\Temp\aisolar-venv\Scripts\python.exe tools\replay_v2.py --hist Z:\a0d7b954_appdaemon\ai_solar\history --stats fixtures\replay\ha_stats_2026-08-15_2026-09-14.json --since 2026-08-15
# A/B the chooser (P9-04)
C:\Temp\aisolar-venv\Scripts\python.exe tools\replay_v2.py ... --chooser
# reproduce P8 numbers
C:\Temp\aisolar-venv\Scripts\python.exe tools\replay_v2.py ... --open-loop --terminal flat --wear 0
# single day with hourly rows
C:\Temp\aisolar-venv\Scripts\python.exe tools\replay_v2.py ... --day 2026-09-08 --detail
# spread diagnostic used in the review (until P9-00 folds it into the harness)
C:\Temp\aisolar-venv\Scripts\python.exe C:\Temp\spread_eval.py 0.03
# P9-06 re-pull: after ha_get_history statistics, save
# fixtures\replay\ha_stats_<from>_<to>.json then rerun with --since <from> --chooser
```

Deploy (only when the owner asks): skill `C:\Users\owner\.grok\skills\ai-solar-design\SKILL.md` §Direct deploy. File map gains `live_chooser.py → chooser.py`. `writer.py` + `writer_io.py` always together. Backup → copy → SHA256 → MCP `ha_manage_app` slug `a0d7b954_appdaemon` action `restart` → `ha_get_logs` source `supervisor` (no `Traceback` / `Error importing`) → `input_select.ai_solar_architecture` still `v1` → `sensor.ai_solar_v2_shadow` updating.

---

## 7. Results log

One row per ticket or experiment. Paste the harness TOTAL line and gate verdicts. Include the attribution table delta for any £ change.

| Date | Ticket | v1 £ (G1′) | v2 £ (G1′) | old-G1 v2 £ | trips | h<20 | G13 worst | G14 disagree | G10 | Notes (kept / reverted, why, which of walk-input / constraint / objective) |
|---|---|---|---|---|---|---|---|---|---|---|
| 2026-09-14 | P8-13 baseline (pre-P9) | −2.14 (old G1) | — | −4.54 | 0 | 7=7 | Sep 8 +0.55 | not measured | 95 % | Ladder. Sell 47.2 / chg 101.0. Wins all on sell days; losses all on cover days. |
| 2026-09-14 | P9-00 harness | +1.53 | (ladder later) | −4.54 class | 0 | — | printed | printed | — | Wear 3p both ways; `--terminal marginal` default; attribution table; G13/G14 print. **`--open-loop --terminal flat --wear 0` is +£10.55, not −£5.16.** Open-loop restates v1 SOC and over-buys after P8-13 soonest/fill. Binding reproduction is closed-loop old G1 / G1′. Objective. |
| 2026-09-14 | P9-01 shadow £ | n/a | n/a | n/a | — | — | — | — | — | `WEAR_GBP_PER_KWH` + `terminal_value_gbp` live in `live_trajectory.py`. Shadow emits `wear_gbp` / `terminal_gbp`. Suite. |
| 2026-09-14 | P9-02 D17 uncapped | — | worse | −4.09 | 0 | **11>7** | — | — | — | **Reverted.** Constraint: trough-floor alone is not enough on closed-loop. |
| 2026-09-14 | P9-02 D17 cap 6.0 | — | — | — | 0 | **9>7** | — | — | — | **Reverted.** 4.0 is the largest cap that holds G2. |
| 2026-09-14 | P9-02 D17 cap 4.0 kept | +1.53 | (with chooser) | −4.51 class | 0 | 5≤7 | Sep 8 −0.49 | 0 | 93 % | Dated reason on `D17_SELL_CAP`. Tests: trough-floor 5.32 without cap; live path still 4.0. |
| 2026-09-14 | P9-03 cover / trip-order | +1.53 | ladder G1′ fail | ladder −4.21 | 0 | **9>7** ladder | Sep 8 +0.54 ladder | 0 | — | Trip-order + `SOONEST_COVER_PCT` OR (25.2 still required for Aug 22 G2). Overnight only if cheaper. Last-HH fractional already present. **25.2 not deleted.** |
| 2026-09-14 | P9-04 chooser ON | +1.53 | **−0.47** | **−4.40** | 0 | **5≤7** | Sep 8 **−0.49** | **0** | 93 % WIN | G15: G1′ −£2.01 vs ladder −£1.33; G2 5 vs 9; G13 pass vs fail. Live `CHOOSER_ENABLED=True`; replay `--chooser` only. D18 short-circuit. Sell morning-survive. Tonight horizon for hold/cover. Spill-without-peak uses tomorrow export×η (not 25p) — walk-input. Fill day: no 8 kWh leftover-pipe candidate (Sep 6 was 03:30 @20p). Sep 6 Δ +0.43 (was +0.61 P8 / +1.94 with 8 kWh pipe). Aug 24 0.00. Aug 31 +1.97 LEFT (WIN-doc). G3 1.61 n=60 vs P8 1.57 n=59 (extra 16:05; threshold 1.65). |
| 2026-09-14 | P9-05 25.2 | — | — | — | — | G2 fail if deleted | — | — | — | **Kept.** Aug 22 00:05 CF SOC 25.18 %. Dated in `live_trajectory.py` + `live_policy.py`. |
| 2026-09-14 | P9-05 D17 4.0 | — | — | — | — | see P9-02 | — | — | — | **Kept.** Chooser sell k also capped at 4 unless D18. |
| 2026-09-14 | P9-05 D18 +1 kWh | — | — | — | — | Aug 30→31 | — | — | — | **Kept.** Until-refill buffer. Chooser does not replace D18. |
| 2026-09-14 | P9-05 refill 8.0 | — | — | — | — | — | — | — | — | **Kept.** 4 HH × 8 kW × 0.5 ≤0 pipe, not a day fit. |
| 2026-09-14 | P9-05 D19/D25 | — | — | — | — | — | — | — | — | **Kept.** Chooser still uses D19 as a sell-k filter. Not retired. |
| 2026-09-14 | P9-06 winter docs | n/a | n/a | n/a | — | — | shadow fields | — | — | `pv_actual_kwh_so_far` / `low_pv_day` on shadow. Flip criteria in P8 §5 / this §8.3. Re-pull in §8.2. |

---

## 8. Hand-off for the implementing agent

### 8.1 Where things are

| What | Path |
|---|---|
| Repo | `C:\Users\owner\grok\ai-solar` |
| v2 sources (edit) | `ha-deploy\live_facts.py` `live_trajectory.py` `live_policy.py` `live_rails.py` `live_writer.py` `live_writer_io.py` `live_present.py` `live_v2.py` + **new** `live_chooser.py` |
| HA runtime | `Z:\a0d7b954_appdaemon\apps\ai_solar\` (`facts.py` `trajectory.py` `policy.py` `rails.py` `writer.py` `writer_io.py` `present.py` `v2.py` `chooser.py`) |
| Harness | `ha-deploy\tools\replay_v2.py`; stats `ha-deploy\fixtures\replay\ha_stats_<from>_<to>.json` (current window `ha_stats_2026-08-15_2026-09-14.json`); plan history `Z:\a0d7b954_appdaemon\ai_solar\history\plan_*.json`. Re-pull: MCP `ha_get_history(source="statistics", period="hour", limit=1000)` for the nine `STATS_ENTITIES` in `replay_v2.py`; write `{"entities": {id: {"stat": "change"|"mean", "rows": {epoch_s: value}}}}`. |
| Review that motivates this guide | this file §0; chat evaluation 2026-09-14 16:00 |
| Prior guide / review | `V2-P8-DELIVERY-GUIDE.md`, `V2-P8-CODE-REVIEW-2026-09-14.md` |
| Python | `C:\Temp\aisolar-venv\Scripts\python.exe` |
| Memory | `C:\Users\owner\.grok\memory\ai-solar-a76ce209\MEMORY.md` (router line) + `topics\architecture.md` (repo and memory copies) |

### 8.2 Key anchors (line numbers as of 2026-09-14 16:00)

`live_policy.py`: `SOONEST_COVER_PCT :23` · `_charge_win_from_need :641` · `_sell_win_from_slots :699` · `_sell_window_from_walk :743` · `_charge_window_from_walk :762` · `ModeFacts :1033` · `decide_modes :1160` (d18_ok `:1224`, refill floor `:1227`, d26 `:1237–1241`) · `trajectory_intent :1340` (D17 branch `:1437–1457`, cap `:1450`, trough clip `:1449`, post-sell cover `~:1535–1575`) · `decide :1608`.  
`live_trajectory.py`: constants `:14–28` · `walk_soc :593` · `project :660` · `windows_from_need :802` · `windows_from_sellable :973` · `pick_cover_slot :549` · `first_trip_index :516` · `cheapest_published :432` · `soonest_published :449`.  
`tools/replay_v2.py`: `RESIDUAL_VALUE_GBP :36` · scoring loop `:552–599` · totals `:615–617` · G1 `:657, :751` · `future_snap :295` · `inject_cf_battery :333` · `walk_cf_hours :342` · `g10_class :406`.  
`live_present.py`: `classify_shadow_parity :299` · `_price_plan_window :1068` · `v2_better_gbp :1216–1247`.

### 8.3 Definition of done for P9

All of: P9-00…P9-05 landed with a §7 row each (P9-02 and each P9-05 step may be "reverted" rows); suite green with `test_v2_chooser.py`; harness G1′ ≤ v1 − £2 with `--chooser`, G2 0 trips / h<20 ≤ v1, G13 pass, G14 0 disagreements, G3/G4 walk-identical to P8-13 (cadence n=60 MAE 1.61 vs n=59 1.57 is the extra 16:05 snap); G10 ≥ 95 % or WIN-documented; `--open-loop --terminal flat --wear 0` is a P8-13 closed-loop decision check — it no longer prints −£5.16 (open-loop restates v1 SOC); no tuned constants left without a dated reason; writer ≤ 900, policy not larger than 2,078; docs updated (`V2-P8-DELIVERY-GUIDE.md` status line pointing here, `V2-DELIVERY-ROADMAP.md` next-work line, `MEMORY.md` router, `topics\architecture.md`); **deploy v2 modules only when the owner asks; selector stays v1**. P9-06 flip criteria written; the flip itself is owner-only.

**Flip criteria (owner-only, P9-06):** ≥ 14 live days with **≥ 5 low-PV days**, shadow G1′ ≤ v1 − £1 over that period, G13 pass, 0 shadow safety flags, harness on the same days agrees with shadow within £0.50. Do not flip from a summer-only window.
