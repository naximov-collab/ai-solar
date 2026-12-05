# AI Solar v2 — delivery roadmap

**Status:** P7 / C16 **code landed and deployed 2026-09-08 13:28** (selector still v1). This file remains the build-against contract.  
**Next work (2026-09-14):** P9 **landed** (`V2-P9-OPTIMISER-GUIDE.md` §7). Chooser default ON. Closed-loop `--chooser` G1′ v2 −£0.47 vs v1 +£1.53 (Δ −£2.01), G2 5≤7, G13/G14 pass, suite 241, writer 880. Selector still **v1**. P8-12 / P9-06 soak+flip is owner-only. Remaining size-only: P9-07 / P8-13-12 adapters → `test_v2_helpers.py` (harness must stay byte-identical). Gate = `ha-deploy/tools/replay_v2.py --chooser`.  
**Design pointer:** `Daily-Grok-Energy-Arbitrage-Planner-Design.md` §17–§18 (rev **64**, doc-only).  
**Architecture:** `topics/architecture.md` (**trajectory** — C16).  
**Canvas:** `ai-solar-v2-delivery-roadmap.canvas.tsx`.  
**Date:** 2026-09-08 (C16 trajectory). **Site:** Surrey UK · Europe/London.

This is the file a later agent builds against. Do not re-discover policy from chat. Do not invent a calendar of dates. Gates are **done / next / later**. Every phase says how to prove it and how to roll back. **Do not deploy, write to `Z:`, restart AppDaemon, or edit HA automations / helpers / dashboards unless the owner asks in that session.**

Production stays on **v1** until P5 (supervised soak) and is retired only in P6.

**the owner (2026-09-07):** Q1–Q5 locked (unchanged). **the owner (2026-09-08):** go with the trajectory architecture — leftover energy is SOC; need is the slot-path trough; leftover helper clocks are overwritten; two-timescale load; 5 min sync is re-apply, not empty HOLD. That is **C16 / P7**. It is **not** a licence to implement until he asks. Selector stays v1.

---

## 0. Standing rules for implementers

1. **Default architecture remains v1** (`input_select.ai_solar_architecture`). Unknown / unavailable → v1.
2. **Do not change v1 product code** except (a) P1 assertion-only test updates (F-06, done) and (b) a v1 *side path* that cannot actuate (P4 shadow, done). No v1 money, rails, or actuator edits to “match” v2.
3. **HA YAML** may change only if the owner asks, and then only if the edit is **v2-gated** (`is_state('input_select.ai_solar_architecture','v2')`) **or** a proven no-op for v1 templates (the model is Force Grid `mode: queued`).
4. **Money semantics do not change.** D-order, D18 until-cheap, D29 whole-window ≤0 fill, D30 20 % drain floor, D28 p10 cover, D19/D25/D17/D23/D26 stay as Core Spec. **How** need is computed changes in P7 (slot trough, not blob). The £ tests stay.
5. **Never write** `sellTime*` / `pav` / `energyMode` / `Pac` / `solarSell`. Sell = existing Export `swm` 0/2. Charge = existing Force Grid caps with **`c5` = 10**. Settings helper max 100.
6. **No Predbat product.** No Load ML. No Grok on the plan path. Samba + MCP deploy when (and only when) the owner asks.
7. **v2 suite stays green.** Do not Samba-deploy on a red suite.
8. If a new product fork appears, add an Open question with a recommended default — do not silently invent policy.
9. **A phase is done when its acceptance table is green.** “No remaining bugs / no remaining edge cases” is **not** a gate. Do not keep a session open to hunt the next clock corner.
10. **Calendar gates are not coding.** P4 soak (10 live days + D18 / ≤0 / bridge / BMS-slice) waits on the house. Missing live D18 is not a ticket. Log the soak day and stop.
11. **Leftover wrap is closed (C15).** Do not add a 13th cell. Do not change `_same_or_tighten` / `_today_piece` / `_live_session_same` to chase leftover wrap.
12. **Energy / leftover work is C16 / P7** (trajectory + dumb apply) **when the owner asks**. After P7 deploys once (selector still v1): stop. Do not flip the selector (P5 is owner-only).
13. **P4 95 % vs v1 is not a P7 veto.** Trajectory will diverge from v1 blob math on purpose. After P7, shadow scores trajectory self-consistency, not leftover-wrap parity.

---

## 1. North star / end state

Retire v1. Only trajectory-v2 runs.

```text
facts.py  → World (SOC, last known prices, slot PV, two-timescale load, live start)
policy.py → Intent     (one slot SOC walk; need = trough lift; D-rules = constraints)
rails.py  → Intent'    (invariants only; never scores money; no rebuild loop)
writer.py → helpers    (dumb apply; overwrite leftover clocks;
                        SELL{idle,armed,live} × CHARGE{idle,reserved,live})
present.py→ §7 card, sensors, JSONL
v2.py     → full decide on events; 5 min sync re-applies last Intent
HA        → one-sentence contract (below)
```

**HA payload contract:** helper ON ∧ `valid_date` = today ∧ in window ∧ SOC test → payload; else idle. That is **necessary, not sufficient**. After midnight HA restamps `valid_date` to today, leftover wrap clocks satisfy the sentence. **C16:** the extra gate is live-session ownership **or** this apply just wrote tonight’s Intent — not a leftover-vs-tonight table (**C15** residual).

**Mailbox story (resolved — see C2):** two HA physical writers remain through P6 and after P5 (Export writes `swm`, Force Grid writes caps). AppDaemon writes the 100-char `input_text` **only** from the 5-minute idle-cap watchdog — it does **not** write the inverter mailbox. `solarSell` stays a third writer on a **different** key (Q3 locked: leave ON). `export_schedule_midnight_expiry` is retired or staggered to 00:00:30 in P3 (done). **Q2 locked No:** do not take §17.8. HA stays the physical writer.

**Charge states (one machine):** idle (helper OFF, caps 10) · reserved (times + target + today date, helper OFF, start−2 timer) · live (helper ON, HA writes `c1–c4/c6=target;c5:10`). High caps exist only in `charge=live`.

**Four SOC numbers (never merge):** 15 = hardware BMS trip (never a helper) · 20 = D30 drain floor = `input_number.ai_solar_soc_floor` · 10 = idle caps / `c5` · plan target = `Intent.charge.soc_end` (ceiling 90, 100 on `fill_bridge` / D18 refill). Live sell keep = `export_schedule_min_soc` (D18 keep, often 23).

**What “leftover” means**

| Thing | Leftover? | Remember? |
| --- | --- | --- |
| kWh still in the battery | Yes — leftover electricity | No. Read SOC. Walk the path. |
| Last night’s `17:30–00:30` on the helper | No — leftover program | No. Tonight’s Intent overwrites it. |
| A charge/sell already ON, still in window | No — live session | Yes — **start** only. |

---

## 2. Non-negotiable conditions inventory

Every live rule an implementer must honour. Conflicts are named here and **resolved in §3** — do not keep both answers.

### 2.1 Money (D-order)

| # | Rule | Source |
| --- | --- | --- |
| M1 | Priority: **D30** drain floor (always-on) > **D28** weather-bridge attach → mode winner **D18 > D25 > D19 > D17** → **D26** mean reserve / hole-charge + **D29** agile buy attach. D23 gates buy-to-sell. D27 is load insight only. | Core Spec §0, §4 |
| M2 | **D18** until-cheap: tomorrow import ≤0 that can restore sold kWh → sell tonight to until-cheap keep (20 % + remaining-today + midnight→refill − remaining PV, **via the slot path in P7**). Later-day p10 is **not** a veto. Evening remaining load still counts. Weak/missing ≤0 refill still blocks on a D28 peri-bridge. | D18 rev 57; E6 |
| M3 | **D29:** a later-today ≤0 cluster is a real recharge — fill the **whole** paid window toward 100 % (never trimmed, never one HH). Pre-cluster dip = lead into adjacent 15p-eligible HH. Deeper trip → D30 slice + pending today-fill. Else cover-first; 15p-vs-peak is cover-slice only. Ceiling 100 % on `fill_bridge` only. Dummy unpublished-Agile 00:00 is **not** a recharge. | D29 rev 58; E5, E11 |
| M4 | **D30:** never plan a trough below **20 %**. Hardware still force-charges ~15→30 % at the live tariff. Buy just enough to hold 20 %+buffer until the next **real** recharge (a today ≤0 fill counts). Slice rounds up to whole HH; too-late slice at/before the trip HH. Do not fill to 30 %. | D30 rev 55/58; E12 |
| M5 | **D28:** cover test at **p10 including today remaining**. Cloudy stretch: fill toward 100 %; sell only sellable p10 clip (min_soc = clip-end, floored at overnight keep). One-night 38 % keep is not a weather reserve. Missing / unknown horizon **fails closed**. | D28 rev 50; E10, E27 |
| M6 | **D26:** raise `battery_need` by the **mean** hole when D28 is **off**. Remainder may still sell. Hole-charge if tomorrow import ≤0 and D18 is off. No latch. | D26 rev 44 |
| M7 | **D19:** hold when tomorrow 16:00–19:00 expected £/kWh beats remaining tonight eligible slots by ≥ 1.5p. D18 still wins. | D19 rev 44 |
| M8 | **D25:** sized split-sell when D19 would hold and some spare cannot wait. On D28, clip-only. | D25 rev 42 |
| M9 | **D23:** buy-to-sell only when export − import ≥ 15p. House-need and D18 refill are not buy-to-sell. | D23 |
| M10 | **D24:** site scale replace-not-stack, clip 0.50–1.10, ≥7 days or 1.0. Intra-day bias is today’s remaining only — do not stack. Do not smear remaining PV with `hours_left`. | D24; C5; C16 |
| M11 | **D11 + D22 + D31:** classical HH weighted profile + 5-day slow scale + **short residual on the next 2–4 h only**. Not LLM. Not Predbat ML. Do not scale overnight by a morning spike. | D11; C16 |
| M12 | North star is house **£**, not export kWh. 16:05 is the Agile-complete run. | §1, §10 |

### 2.2 Invariants (shape)

| # | Rule | Source |
| --- | --- | --- |
| I1 | Never write `sellTime*` / `pav` / `energyMode` / `Pac` / `solarSell`. Overlay only. | E15 |
| I2 | `c5` stays 10. High caps (`c1–c4/c6`) only inside a **live** charge window and ≤ plan target. Helper-off / watchdog / HA turn-off → idle **10**. Never blanket 90 %. | E1 |
| I3 | Charge is idle / reserved / live. Reserved keeps the helper **OFF**. | E1, E2 |
| I4 | Live window is **safety-monotone** (C13): never move `start`; `keep_soc` may rise; `target` may fall; `end` may move. Keep a started sell HH; charge picker keeps a started HH (≥10 min left). | E4, F-25, rev 48/59 |
| I5 | Skip a **full decide** only while WriterState **owns** a live window, or owns an armed **tonight** sell that this Intent still owns and is approaching. Never skip the 5 min **sync apply**. Leftover helper ON is **not** a skip (C16). | C14; C16 |
| I6 | Cancel reserved only on a **positive** remove (C3). Hold extras must not cancel **owned** reserved. | F-04, E2 |
| I7 | Kill ON + `inverter_live` + `actuator_writes_enabled` + rails + export/charge gates. Kill OFF → plan still written, no inverter commands. | Safety table |
| I8 | Helpers are today-only. Tomorrow lives in Intent / WriterState (v2) or `pending_charge.json` (v1 only). 00:05 day-flip. 00:00:30 restamp. | E3, E17 |
| I9 | Competing writers off: Predbat, Octopus-robust-v2, 14:30 top-up. Export + Force Grid stay on. `solarSell` stays ON (different key; Q3 locked 2026-09-07). | E14 |
| I10 | Settings helper ≤ 100 chars; refuse forbidden keys / slot drift / `pav` ≠ 1. | E15 |
| I11 | Last-good SOC TTL 30 min after HA restart; never publish Battery ~0 % from unavailable/false-zero. Real 5–15 % still plans. | E8 |
| I12 | Single-flight `run_plan`. Defer extras within 10 min of 16:05. Extra Agile only after **both** tomorrow sides ≥12 HH, only if 16:05 was incomplete, only after 16:05. | E9, E20 |
| I13 | Grok is off the plan path. `grok_client.py` leftover (export £ only). Do not re-add tips. | rev 60 |
| I14 | D27 holiday is load insight (Overview toggle). Not a vacation scene. Not the kill switch. | E13 |
| I15 | DST: Facts grid is UTC-epoch (94/96/98). Rails forbid windows that touch the repeated/missing local hour. Next transition 25 Oct 2026. | F-19, E24, C9 |
| I16 | Midnight-crossing windows: split at 00:00:30 into two today-only helper programs; card shows one window. **I16 restamp** is non-wrap `00:00–end` ≤ noon. HA date-flip does **not** make leftover wrap into energy or into tonight — apply overwrites (C16). | F-18, E25, C2, C16 |
| I17 | SELL and CHARGE machines are independent. Charge timer from `Intent.charge.start` even while a sell is live. Live sell does **not** force Force Grid OFF. Rails forbid overlapping **live** sell+charge. Same-night wrap pair may overlap at midnight on the card; charge stays pending (C10, C16). | F-17, E26, C10 |
| I18 | Exception in policy/rails → `Intent(hold)`, `ok=False`, persistent notification. Writer keeps live windows only. Never actuate the previous plan. | F-10, E30 |
| I19 | Default selector **v1** until P6. Production left on v1 unless the owner is soaking. | rev 61 |
| I20 | Deploy = Samba `ha-deploy/live_*.py` → `Z:\…\apps\ai_solar` runtime names → SHA256 → MCP restart. MCP does not write app files. | operations |
| I21 | Need is the slot-path trough. Windows are outputs. Empty HOLD extras that skip apply are forbidden (C16). | C16 |

### 2.3 Conditions that conflict (index → resolution)

| Clash | IDs | Resolution |
| --- | --- | --- |
| Validator veto vs policy re-attach after rails | F-01, E6 | **C1** |
| Four writers on one mailbox + restart-drop + rewrite loop | F-02, F-03, F-11, E29, E31, E32 | **C2** |
| HOLD extras cancel reserved vs “HOLD may disarm reserved” (core-spec) | F-04, E2 | **C3** |
| `retry_rates` unbounded vs one retry chain | F-05, E21 | **C4** |
| p10 double-conservative + clip vs D26/D30 hold | F-12, F-13, E27, E28 | **C5** |
| Pack `horizon_ok` fail-open vs surplus fail-closed | F-14 | **C6** |
| Shared HA YAML vs “do not change v1” | F-03, F-20 | **C7** |
| Non-atomic JSON vs 00:05 fill | F-09, E23 | **C8** |
| Local-clock slots vs DST 25 Oct 2026 | F-19, E24 | **C9** |
| Live sell forces Force Grid OFF vs same-day charge | F-17, E26 | **C10** |
| Leftover wrap vs tonight wrap after HA date-flip | I16, E25, E3 | **C15** closed residual → **C16** |
| Extra skip vs leftover wrap helper ON / armed | I5, C14 | **C16** |
| Wrap pair overlap vs “rails forbid overlap” | I17, C10 | **C16** (pending charge, not a taxonomy) |
| Blob drain / one in-day scale vs correct kWh need | M2, M4, M11 | **C16** |
| Empty HOLD extra vs leftover programs | I5, I21 | **C16** |
| P4 95 % vs v1 vs trajectory divergence | Q5, Q6 | **C16** |
| `pending_charge.json` cleared when D28 flips | F-23 | **C11** |
| When v1 may diverge from v2 | F-01 by construction | **C12** |
| “Live window immutable” vs mid-slot tighten | F-25 | **C13** |
| HA Export `min_soc` default 0 vs D30 floor 20 | F-20 | **C7** |
| Plan target 90/100 vs HA `float(95)` | F-03 | **C2**, **C7** |
| D19 hold narrative vs surviving hole-charge | F-16 | v2 `Intent.reasons[]` only (P0) |

---

## 3. Conflict and gap resolutions

Each item is a **decision**, not TBD. Cite these IDs in tickets and PRs.

### C1 — Validator vs post-rail re-attach (F-01 / E6)

**Chosen:** v2 composes the plan **once**, rails **once**, and **refuses to actuate** if rails mutated the Intent (`refuse_actuate`). No rebuild / D18-restore / D26 re-attach / D23-strip loop. Rails never score money (no V7/V8/V10/V14b).

**Already shipped (P0).** v1 keeps the override loop until P6.

**Allowed divergence (C12):** a D18 plan that v1 restored after V10 FORCE_HOLD / V16 FORCE_OFF will **HOLD + refuse** on today’s v2. That is not a licence to loosen rails. P2/P4/P7 must make policy-on-one-trajectory emit the same D18 **without** an override. If shadow shows v2 holding a correct D18 **for a rails reason**, that is a **fail** — fix `policy.py`, not `rails.py`. After P7, “v2 ≠ v1 blob keep” is **not** a fail.

### C2 — Four writers / 00:00 mailbox (F-02) + HA restart drop (F-03) + rewrite loop (F-11)

**Chosen through P6 (primary §17.1, not §17.8):**

| Writer | Role |
| --- | --- |
| Force Grid enforce (`ef6967d4`) | Caps. Already `mode: queued` (shared hygiene). v2-aware `in_window` + target default 10. |
| Export enforce (`9416a381`) | `swm` 0/2. v2-aware `min_soc \| float(20)`. |
| AD writer watchdog | Idle-cap revert only, every 5 min. **No** early caps at start−2 (helper-flip only). |
| `export_schedule_midnight_expiry` | P3: **retire** (Export date≠today already yields `swm:2`) or stagger to **00:00:30**. Done. |
| `solarSell` automation | Stays ON, different key (Q3 locked). |

Midnight order: 00:00:00 HA date flip → 00:00:30 writer restamp → 00:05 plan.

**F-03 leftover `battery_soc` trigger:** **do not drop** it. v1 Target SOC uses it. `mode: queued` already contains the restart-drop of the idle write. Residual Target-SOC/`in_window` is already v2-gated.

**F-11 `last_payload`:** P3, **v2-gated** HA compare against a helper HA itself writes — not against lagging `cap1`/`sysworkmode`. Retry at most once per 5 min.

**§17.8** (AD writes `swm`/caps; HA revert-only) is **out** — **Q2 locked No (2026-09-07)**. Keep two HA writers. AppDaemon does not write the inverter mailbox. HA stays the physical writer.

### C3 — Reserved-arm cancel vs HOLD extras (F-04 / E2)

**Chosen:** cancel reserved **only** when the new Intent **positively removes** the charge with a named reason: valid rates + forecast and no charge; or kill / phase / `charge_enabled` off.

Do **not** cancel on: incomplete Agile / export count 0; fingerprint-identical HOLD; `extra_cover`; missing-rates hold extras.

Timers are **re-derived** from persisted `WriterState` on every apply and on startup.

This **supersedes** the core-spec sentence “HOLD may disarm an unstarted reserved charge” for v2. That sentence remains true for **v1** until P6.

**Already shipped (P0)** in `live_writer.py`. P7 keeps C3.

### C4 — `retry_rates` storms (F-05 / E21)

**Chosen:** v2 owns one `_retry_timer`, cancel-before-schedule, 15 → 30 → 60 min, stop 18:00. Do not key retries on today’s export count at 00:05.

**Already shipped (P0)** in `live_v2.py`. v1 `retry_rates` unchanged until P6. Do not port the fix into v1.

### C5 — Forecast / p10 / `pv_scale` contract (F-12 / F-13 / E27 / E28)

**Chosen — one contract, implemented in `facts.py` only (P2). Q1 locked 2026-09-07: No.** Do not edit `packager.py`, `surplus.py`, or `forecast_accuracy.py` to match. v2-only until soak.

1. **Expected PV** = D24: `site_scale × Solcast raw` (× `dampen_factor` only if &lt; 1). Intra-day bias = today remaining vs already-calibrated expected. Do not stack.
2. **p10 PV** = Solcast p10 × **the same** `site_scale` **once**. No 75/25 dampened blend. No second `_blend_p10`. No extra conservatism layer.
3. **`pv_scale`** (read in facts, not rewritten in `forecast_accuracy.py`): prefer **ratio of sums** over last 14 completed days (≥7 else 1.0), clip 0.50–1.10. If the live ledger value sits on a clip bound for ≥3 days, `present.py` raises a persistent notification. Solcast site ~1.8× actual is **operational homework** (Q4 locked 2026-09-07) — not a planner ticket or code gate.
4. **Horizon** is one object on Facts: `{state: ok \| unknown \| bad, p10_deficit_kwh, mean_deficit_kwh, days}`. Missing load or missing p10 → `unknown`. Policy **fails closed** on `unknown` (D28 holds). `bad` = `solcast_ok` false.
5. **D28 on** iff `state == ok` **and** p10 (today remaining + horizon) does not cover house need. When on: fill toward 100 %; sell only sellable p10 clip. D18 until-cheap still wins if ≤0 refill can restore sold kWh.
6. **D26** uses **mean** deficit, **only when D28 is off**.
7. **D30** drain floor is **independent** of p10 conservatism.
8. **P7:** remaining PV is a **per-slot** series. Do not smear with `hours_left`.

This may release the permanent `hold_for_horizon_reserve` seen since 6 Sep 20:55. That is intended on v2. v1 stays conservative until P5/P6 (Q1 locked No — no v1 backport).

### C6 — Pack vs surplus `horizon_ok` (F-14)

**Chosen:** `Facts.data_quality.horizon` is the **only** authority (C5 §4). Policy never reads packager `_band` and surplus reserve as two flags. Today’s `live_facts._horizon_tristate` still maps `surplus.pv_balance.horizon_ok` — P2 replaces that mapping with the owned object (done shape). P7 owns the slot series on Facts.

### C7 — Shared HA YAML vs “do not change v1” (F-03 / F-20)

**Chosen:**

| Change | Status | Rule |
| --- | --- | --- |
| Force Grid `mode: queued` | Landed (shared) | Proven no-op for v1 payloads. Allowed. |
| Force Grid `in_window` + target default 10 | Landed, **v2-only** branch | Keep the branch. |
| Export `min_soc \| float(20)` | Landed, **v2-only** | v1 stays `float(0)` until P6. Residual v1 risk: HA could sell toward BMS 15 if the helper is unavailable; AD `_keep_soc` already clamps ≥20 so the v1 **AD** path is safe. |
| Drop `battery_soc` trigger | **Do not** | v1 Target SOC uses it. Contained by `queued` + watchdog. Revisit in P6. |

Any new YAML: v2-gated or proven no-op, and only when the owner asks.

### C8 — Atomic state (F-09 / E23)

**Chosen:** all v2 state files use tmp + `os.replace` (already in `live_writer.atomic_write_json`). Intent + WriterState mirrored on `sensor.ai_solar_intent` (`live_present.py`). History is JSONL append. v1 `pending_charge.json` / `decision_history.json` rewrite is **untouched** until P6. P3 verifies the sensor mirror is complete and that a truncated file cannot lose a fill on v2 (startup re-derives from sensor + helpers).

### C9 — DST (F-19 / E24)

**Chosen:** Facts grid is built on **UTC-epoch** HH slots (94 / 96 / 98 on transition days). Helper windows stay local-clock, so a **rail** forbids a window that touches the repeated or missing local hour on a transition night (a window may start after it). HA Jinja `strptime` is out of scope (guarded by the rail). Unit tests in P2; harness case in P4. Next clock change: **25 Oct 2026**.

### C10 — Sell then charge the same day (F-17 / E26)

**Chosen:** SELL and CHARGE are independent. The charge start−2 timer derives from `Intent.charge.start` even while a sell is live. Live sell does **not** force Force Grid OFF. Rails forbid overlapping **live** windows.

**Wrap-pair:** same-night wrap sell `17:30–00:30` and wrap charge `23:30–06:00` overlap at midnight on the card. Writer keeps wrap charge **pending** while wrap sell is armed/live (both must not go live). P7 keeps this as a rail, not a leftover taxonomy.

Writer already derives the charge timer independently — P3 added the explicit same-day test.

### C11 — `pending_charge.json` vs weather-bridge (F-23)

**Chosen:** v2 has **no** `pending_charge.json`. The Intent persists the charge. `fill_bridge` / `d18_refill` windows survive D28 on→off. v1 may still clear the file when the bridge flips — allowed until P6 (C12).

### C12 — When v1 is allowed to diverge from v2

**Allow-list until P6** (v1 may keep these; v2 must not copy them):

| Divergence | Why allowed |
| --- | --- |
| Post-rail re-attach / V10–V16 override (F-01) | Production money currently relies on the override. v2 refuses instead. |
| Unconditional `_cancel_reserved_arm` | v1 core-spec. v2 uses C3. |
| `retry_rates` storms | v1 unchanged (C4). |
| ROI review every run | v1 unchanged. v2 once/day (F-07, P0). |
| Double-conservative p10 / clipped scale | v1 unchanged (Q1 locked No). |
| HA Export `float(0)` | v1 YAML frozen (C7). |
| `battery_soc` trigger | v1 Target SOC (C7). |
| `pending_charge.json` + 30-min cache + input-gated extras | v1 machinery. |
| Blob drain + one in-day scale | v1 until P6. P7 v2 uses the slot path (C16). |
| “Grok note:” / `path_fallback` strings | Leftovers. |

**Forbidden:** changing v1 money semantics to mimic v2; loosening v2 rails to mimic v1 overrides; editing shared `forecast_accuracy.py` / `packager.py` / `surplus.py` (Q1 locked No — those stay v1 until P6).

### C13 — Live window “immutable” vs F-25

**Chosen:** **safety-monotone** (I4). “Immutable” meant “do not move start / do not drop the in-progress HH”. Tightening keep mid-slot is allowed.

### C14 — Extra skip vs reserved

**Chosen (amended by C16):** skip a **full decide** only while WriterState **owns** a live window, or owns an armed tonight sell that this Intent still owns and is approaching. Reserved extras still run, but they cannot cancel **owned** reserved (C3) and cannot move a live start (C13).

The 5 min **sync apply** always runs. Leftover helper ON must **not** skip apply. Fingerprint skip must not preserve ghost Export/Force Grid.

### C15 — Leftover wrap vs tonight wrap after HA date-flip (E3 / E25 / I16) — **closed residual**

**Gap (7–8 Sep 2026):** I16 was “split at 00:00:30.” HA restamps `valid_date` to today. Leftover last-night wrap clocks look like tonight. The writer locked one clock corner at a time. Twelve fixtures shipped 2026-09-08 11:11. **Do not extend.**

**Superseded by C16.** Ownership + time-band classifier is not the architecture. Keep the twelve tests as a regression pack until P7 replaces apply; then rewrite them as overwrite / wrap-pair / monotone cases. Do not copy the 7–8 Sep hunt log into new tests.

### C16 — Trajectory: leftover energy, need, and apply (2026-09-08)

**Chosen — replace, do not iterate leftover wrap.**

1. **World snapshot** → **slot SOC walk** → **need = trough lift** → **windows = kWh / kW** → **dumb apply**.
2. **D31** short load residual: last 1–3 h vs D11×D22; applies next 2–4 h only; then zero. Do not scale overnight by a morning spike.
3. Remaining PV and load are **per-slot**. Delete `hours_left` smear and `remaining_today + after_midnight − planned_PV` as the need formula (P7).
4. Leftover **programs** on helpers are not state. Apply overwrites them. Never skip because a helper looks armed.
5. Full decide at 00:05, 16:05, Solcast, SOC-off-path, D31 band, window end. Every 5 min if the world is unchanged: **re-apply last Intent** (sync). Empty HOLD extras are deleted.
6. Three rails only: monotone live start; no tomorrow clocks on today’s helper; live sell and live charge must not both go live.
7. D-rules stay as **constraints on the same path**. They are not separate leftover programs.
8. Not Predbat: no MLP, no 5 min cost DP, no inverter mailbox from AppDaemon.
9. **P4 95 % vs v1** (Q5) remains a calendar observation of **shipped** C15 v2. It does **not** block P7. After P7 deploys, retire T-P4-04 match-vs-v1; score trajectory fixtures + “apply overwrites leftover clocks.”
10. Implement P7 **only when the owner asks**. Selector stays v1. After one green P7 deploy: stop.

Definitions, cadence, load layers, and stop rules: `topics/architecture.md`.

---

## 4. Phased delivery

No dates. Each phase: goal, in, out, deps, acceptance, rollback. **Does not deploy unless the owner asks.**

### P0 — Done (dual-run)

**Goal:** v2 selectable; production on v1; Stage 1 subset live in v2 only.

**Already shipped (2026-09-07 16:15, rev 61):**

- Parallel stack: `facts.py` / `policy.py` / `rails.py` / `writer.py` / `present.py` / `v2.py` + dispatcher in `planner.py`.
- Helper `input_select.ai_solar_architecture` (`v1` \| `v2`), default **v1**.
- Dashboard switch on `/ai-solar`.
- F-01 compose-once / refuse-actuate; F-04 reserved survives hold extras; F-05 single retry; F-07 ROI on `primary_daily` / `midnight_arm` only.
- F-03 / F-20 YAML v2-aware; Force Grid `mode: queued` shared.
- F-10 exception → hold + notification; fingerprint skip; writer atomic JSON; present JSONL; `sensor.ai_solar_intent`.
- HOLD soak flipped v2 then back; **left on v1**.

**Out of scope then / still out:** Predbat; §17.8; retiring v1; P7 trajectory (not started).

**Rollback:** already the live state — selector = v1.

---

### P1 — Done (2026-09-07). Close Stage 1 leftovers

**Goal:** a green v1 test suite and an honest residual list. No shared YAML that changes v1.

Landed: six stale assertions (F-06); deploy-gate note. Selector stayed v1.

---

### P2 — Done in v2 code + deployed 2026-09-07 17:10 (selector stayed v1). Forecast / horizon contract

**Goal:** v2 is not stuck in a permanent weather-bridge HOLD because p10 is double-counted. One Facts contract (C5, C6, C9).

Landed: single p10 series; owned horizon tri-state; ratio-of-sums `pv_scale` in facts (do not edit `forecast_accuracy.py`); clip-bound notification; UTC-epoch grid; DST rail.

**P7 extends C5:** slot PV series; no `hours_left` smear.

---

### P3 — Code + HA hygiene done 2026-09-07. Writer / mailbox unification

**Goal:** one mailbox story (C2) without breaking v1 day-to-day.

Landed: midnight expiry helper-off at 00:00:30; `last_payload` debounce v2-gated; intent sensor on shadow; same-day sell→charge test; I16 split; 5-min negative cache; publish-on-change; **T-P3-09 C15 twelve fixtures** (2026-09-08 11:11).

**C15 is closed.** Do not add T-P3-10 leftover-wrap locks. Further writer energy work is **P7**.

---

### P4 — Hook live 2026-09-07 17:11; 10-day soak open. Shadow parity

**Goal:** v2 **compute** on every v1 run; compare Intent vs v1 plan; **no actuator from shadow**.

**In (already landed except calendar)**

- **T-P4-01…04** shadow hook, Facts-summary archive, replay harness, `windows_close` metric.
- **T-P4-05** Live shadow soak checklist (selector stays v1): one D18 evening, one ≤0 fill day, one bridge night, one BMS-slice night, plus any 25 Oct-class fixture. 10 live days **or** until all four day-types have occurred — whichever is later (**Q5 locked 2026-09-07**).

**Classifier (shipped C15 v2, until P7):** F-01-class “v1 restored after V10/V16, v2 held” counts as a **fail** (C1). Fix policy. Do not exclude them from the 95 %.

**After P7:** T-P4-04 match-vs-v1 is **retired**. Divergence on overnight need / leftover clocks is expected. New shadow: trajectory fixtures + apply overwrite.

**Out**

- Flipping the selector to v2.
- Writer applying shadow Intent.
- Changing v1 decisions because shadow disagrees.
- Using leftover-wrap hunting to “finish” P4. Missing live D18 is wait, not writer work.

**Acceptance (calendar, shipped stack)**

| Check | Pass |
| --- | --- |
| Safety | shadow path never imports writer apply; v1 actuator still the only writer when selector is v1 |
| Live | ≥95 % over 10 live days including D18 / ≤0 fill / bridge / BMS-slice **on shipped C15 v2**, or the owner waives. **Not a P7 gate.** |
| Sensors | `architecture=v1`; shadow sensor updates; helpers unchanged by shadow |

**Rollback:** remove the shadow hook (selector already v1). No inverter effect.

---

### P7 — Next code (when the owner asks). Trajectory + dumb apply

**Goal:** v2 modules implement C16. Selector stays **v1**. Production money stays v1.

**In**

- **T-P7-01** `live_facts.py`: per-slot planned PV and p10 (C5 scale once). No `hours_left` smear of remaining PV.
- **T-P7-02** `live_facts.py` / load path: D31 short residual (last 1–3 h vs D11×D22; next 2–4 h only). D11 shape and D22 slow scale stay. Holiday / meter floor stay. **Do not edit** `forecast_accuracy.py` / `surplus.py` except a v2-only facts wrapper if required — prefer facts-owned math. Q1 still No on v1 pack.
- **T-P7-03** `live_policy.py`: walk SOC half-hour by half-hour. Need = trough lift to 20 % until next real cheap recharge. Sellable = p10-safe surplus. Windows = kWh / P / η. Delete blob `drain_until_refill` / `project_energy_until_cheap` **as the v2 authority** (v1 surplus may keep them until P6).
- **T-P7-04** D-rules as constraints on that path (same M1–M9 semantics). No second drain formula per mode.
- **T-P7-05** `live_writer.py`: dumb apply. Overwrite leftover helper clocks. Never skip apply because Export/Force Grid looks armed. Keep I4 monotone, I8 tomorrow-in-state, I17 no dual-live. Delete leftover-vs-tonight classifier as the decision path. Rewrite C15 tests to overwrite / wrap-pair / monotone.
- **T-P7-06** `live_v2.py`: full decide on 00:05, 16:05, Solcast, SOC-off-path, D31 band, window end. 5 min sync re-applies last Intent. Delete empty HOLD extras.
- **T-P7-07** Tests: (a) 10:00 1.45× morning does **not** raise overnight buy by the old 1.38 scale; (b) leftover wrap clocks overwritten on next apply; (c) unpublished Agile → fail-closed / no invented 4–7pm fill; (d) trough ≥ 20 %; (e) wrap pair: sell armed/live, charge pending, Force Grid OFF; (f) sync apply does not skip on leftover helper ON.
- **T-P7-08** Day-cache recorder/LTS; `last_payload` compare stays (F-11).

**Out**

- Flipping the selector.
- Predbat / Load ML / minute DP / §17.8.
- Changing v1 money or editing `packager.py` / `surplus.py` / `forecast_accuracy.py` as the v1 path (Q1).
- A 13th leftover-wrap cell.
- 288 full money plans/day.

**Deps:** the owner asks to implement. P0–P3 landed. P4 soak may still be open — that is fine.

**Acceptance**

| Check | Pass |
| --- | --- |
| Unit | T-P7-07 green; existing v2 suite green or rewritten as C16 |
| Need | overnight not scaled by morning residual |
| Leftover | helper clocks from last night do not survive one apply |
| Cadence | no empty HOLD extra path; 5 min sync exists |
| Selector | still default v1 |
| v1 files | packager / surplus / forecast_accuracy / planner money untouched |
| Deploy (only if the owner asks) | v2 modules only; SHA match; AppDaemon restart; shadow compute-only |

**Rollback:** revert v2 facts/policy/rails/writer/v2 files. Selector already v1.

---

### P5 — Supervised soak

**Goal:** the owner flips to v2 for real windows. Agent does **not** flip unless the owner asks.

**Soak the P7 stack** (or shipped C15 only if P7 has not landed — say which). Observation, logs, bugfix **on v2 modules only**. No v1 edits. A leftover-clock miss is a **P7 apply-overwrite** bug, not a new C15 cell.

**Soak procedure (owner):**

1. Confirm P7 acceptance (or waive in writing and soak shipped C15). Selector is v1. Kill ON. Caps 10. `swm` 2.
2. **HOLD afternoon:** flip to v2. Expect `architecture=v2`, same HOLD, caps stay 10, no mailbox write except watchdog idle. Watch 2–4 hours. Flip back if anything unexpected.
3. **Reserved-today:** on a day with a later-today charge, flip to v2 ≥15 min before start. Confirm helper OFF, times/target/date written, start−2 arms, HA writes caps only `in_window`, `c5=10`. End+15 s → idle 10.
4. **Live sell:** flip before an armed sell. Confirm start pinned, `swm` 0 in window while SOC > keep, `swm` 2 after, extras do not move start.
5. **Midnight rollover:** a tomorrow charge must restamp at 00:00:30 and arm at 00:05 / start−2. HA date≠today must not raise caps. Leftover last-night wrap must **not** re-arm.
6. Leave on v2 only if the owner says so. Otherwise flip back to v1 after each window.

**Out:** retiring v1; §17.8; dropping YAML v1 branches.

**Deps:** P7 green (recommended) or the owner waives to soak shipped C15.

**Acceptance**

| Check | Pass |
| --- | --- |
| HOLD | caps 10, no unexpected `swm` 0 |
| Reserved | arms at start−2; grid charges in window; idle after |
| Sell | in-progress HH kept; no mid-sell rewrite |
| Midnight | no 90→10 race; leftover wrap does not re-arm; tomorrow fill survives |
| Need | overnight buy tracks SOC + two-timescale load, not last night’s clocks |
| Failsafe | kill OFF still blocks writes |

**Rollback:** flip `input_select.ai_solar_architecture` to **v1**. Mid-window: v1 dispatcher adopts helpers (idle 10 if reserved/off; pin a live sell/charge).

---

### P6 — Retire v1

**Goal:** only trajectory-v2. Dead code gone.

**In** (only after the owner asks, after P5 soak)

- **T-P6-01** Remove dispatcher branch; `planner.py` becomes a thin AppDaemon app (or rename `v2.py` → app). Delete v1 `_run_plan_body` / surplus flag soup / validator economics / actuator overlay paths that v2 replaced.
- **T-P6-02** Delete `grok_client.py` (move export-£ into policy if still needed), `apps.yaml` `grok_*` / `xai_api_key`, `live_*_lf.py` pile, host `*.bak_*` pile.
- **T-P6-03** Remove or default-to-v2 `input_select.ai_solar_architecture`. Dashboard copy update.
- **T-P6-04** Drop v1-only YAML branches. Then (and only then) drop `battery_soc` if still desired; Export `min_soc` default 20 universally; Force Grid target default 10 universally.
- **T-P6-05** Delete `pending_charge.json` path; v1 `reserved_arm` / `midnight_arm` arm step.
- **T-P6-07** `forecast_accuracy.py` ratio-of-sums if still on arithmetic mean (safe now: no v1 consumer). Move blob drain helpers out of `surplus.py` if anything still imports them.

**Out:** Predbat; writing `sellTime*`; changing money **semantics**; collapsing to AD-only with no HA backstop; **§17.8 / T-P6-06** (Q2 locked No).

**Deps:** P5 soak signed off by the owner.

**Acceptance**

| Check | Pass |
| --- | --- |
| Import | no `run_v1` / `_run_plan_body` / `prefer_*` decision path; no leftover-vs-tonight classifier |
| Host | no grok keys used; bak pile gone or archived off-box |
| Selector | v2-only or removed |
| Suite | trajectory + remaining tests green; v1-only tests deleted or rewritten |
| Inverter | one soak day on the retired tree with kill ON |

**Rollback:** restore v1 modules from git + last `*.bak_<ts>` on `Z:`; put the helper back; selector v1. Keep the bak from the P6 deploy.

---

## 5. Traceability matrix

Status: **done** = landed in selectable v2 (or explicitly closed). **open** = a later phase still owns it. **superseded** = C16 / P7 owns the new answer.

### 5.1 Edge cases E1–E32

| ID | Phase | Status | Resolution |
| --- | --- | --- | --- |
| E1 high caps outside window | P0 | done (v2) | I2; v1 residual until P6 |
| E2 reserved never armed | P0 | done (v2) | C3 |
| E3 midnight rollover | P3 / P5 / P7 | done shape; open soak | C2 restamp; C16 overwrite leftover |
| E4 mid-sell HH dropped | P0 | done (v2) | C13 |
| E5 ≤0 cluster trimmed | P0 | done | M3 |
| E6 D18 + V10/V16 override | P0 / P7 | done shape; open path | C1 — P7 must emit D18 on the trajectory |
| E7 run storm | P0 / P7 | done fingerprint; open sync | C4/C14/C16; 5 min sync ≠ empty HOLD |
| E8 restart mid-window | P0 | done | I11; startup re-derive |
| E9 Agile late / one side | P0 | done (v2 retry) | C4 |
| E10 Solcast missing | P2 | done shape | C5 fail closed |
| E11 negative prices | P0 | done | M3 |
| E12 BMS 15→30 | P0 / P7 | done rule; open trough | M4; slot trough in P7 |
| E13 holiday | P0 | done | I14 |
| E14 competing writers | P0 | done | I9; Q3 locked leave ON |
| E15 forbidden keys / 100 chars | P0 | done | I10 |
| E16 day-boundary flip-flop | P2 / P7 | open | one slot grid; no smear |
| E17 `valid_date` = tomorrow | P3 | done shape | date in Intent only |
| E18 cache TTL | P3 / P6 | open | day-key + F-24; v1 30 min until P6 |
| E19 target vs ceiling 95 | P0 | done (v2) | `Intent.charge.soc_end` |
| E20 overlapping triggers | P0 | done | single-flight |
| E21 retry storm | P0 | done (v2) | C4 |
| E22 recorder outage pulls | P3 | done (v2) | F-24 |
| E23 crash truncates JSON | P0 / P3 | done write; open prove | C8 |
| E24 DST 25 Oct 2026 | P2 | done (v2) | C9 |
| E25 midnight-crossing / leftover wrap | P3 / P7 | C15 shipped; **C16** owns leftover | I16 split = helper program. Overwrite = architecture |
| E26 sell then charge | P3 | done (test) | C10 |
| E27 p10 permanent hold | P2 | done shape | C5 |
| E28 `pv_scale` clip | P2 | done shape | C5 / Q4 locked |
| E29 00:00 mailbox collision | P3 | done | expiry helper-off only at 00:00:30 |
| E30 exception → stale actuate | P0 | done (v2) | I18 |
| E31 `mode: restart` drop idle | P0 | done contained | C2 / C7 |
| E32 rewrite loop / lead clash | P3 | done (v2-gated) | last_payload + helper-flip |

### 5.2 Findings F-01–F-26

| ID | Phase | Status | Notes |
| --- | --- | --- | --- |
| F-01 | P0 | done | C1 |
| F-02 | P3 | contained | two HA writers remain (Q2) |
| F-03 | P0 / P6 | done contained | queued + v2-aware; drop `battery_soc` at P6 |
| F-04 | P0 | done | C3 |
| F-05 | P0 | done (v2) | C4 |
| F-06 | P1 | done | assertions only |
| F-07 | P0 | done | ROI once/day |
| F-08 | P6 | open | delete recompute with grok_client |
| F-09 | P0 / P3 | done write; open prove | C8 |
| F-10 | P0 | done | I18 |
| F-11 | P3 | done (v2-gated) | last_payload |
| F-12 | P2 | done (v2) | C5; P7 adds slot PV |
| F-13 | P2 | done (v2) | C5 / Q4 |
| F-14 | P2 | done (v2) | C6 |
| F-15 | P3 | done | publish-on-change |
| F-16 | P0 | done | `Intent.reasons[]` |
| F-17 | P3 | done (test) | C10 |
| F-18 | P3 / P7 | I16 split done; leftover **C16** | helper program vs overwrite |
| F-19 | P2 | done (v2) | C9 |
| F-20 | P0 / P6 | done v2-aware | C7 |
| F-21 | P6 | open | dedupe stamp_valid_date_* |
| F-22 | P6 | open | grok leftovers, `_lf.py`, bak |
| F-23 | P0 | done (v2) | C11 |
| F-24 | P3 | done (v2) | 5-min negative cache |
| F-25 | P0 | done | C13 |
| F-26 | P1 | open (optional) | present status length |

---

## 6. Build sequence (ordered tickets)

P1–P4 code tickets are **done**. Do not restart them. Next code is **P7** when the owner asks.

| ID | Work | Files (hints) | Tests to add | Do not touch v1 except… |
| --- | --- | --- | --- | --- |
| T-P7-01 | Slot PV series | `live_facts.py` | no hours_left smear | do not edit packager |
| T-P7-02 | D31 short residual | `live_facts.py` (load) | morning spike ≠ overnight scale | do not edit surplus as v1 path |
| T-P7-03 | SOC walk + trough need | `live_policy.py` | trough ≥ 20 %; ≤0 = real recharge | do not copy blob drain into v1 |
| T-P7-04 | D-rules on one path | `live_policy.py` | D18/D29/D30 on trajectory | — |
| T-P7-05 | Dumb apply | `live_writer.py` | leftover overwrite; wrap pair; monotone | do not add a C15 cell |
| T-P7-06 | Event decide + 5 min sync | `live_v2.py` | no empty HOLD; sync applies | — |
| T-P7-07 | Trajectory suite | `ha-deploy/test_v2_*.py` | T-P7-07 list | — |
| T-P7-08 | Day-cache + last_payload | facts / present | — | — |
| T-P4-05 | Live shadow checklist | this doc (ops log) | — | selector stays v1; **not a P7 gate** |
| T-P5-01 | Supervised soak | — | soak table §4 P5 | the owner flips selector |
| T-P6-01 | Remove v1 path | planner, surplus, validator, actuator | rewrite/delete v1 tests | **this is the retire** |
| T-P6-02 | Dead Grok / bak / `_lf.py` | `apps.yaml`, host bak | — | — |
| T-P6-03 | Helper / dashboard | HA + Lovelace (owner must ask) | — | after soak |
| T-P6-04 | Drop v1 YAML branches | Force Grid / Export | — | after v1 gone |
| T-P6-05 | Delete pending/v1 timers | planner leftovers | — | — |
| T-P6-06 | §17.8 AD mailbox write | — | — | **cancelled** (Q2 locked No) |
| T-P6-07 | Accuracy ratio-of-sums | `forecast_accuracy.py` | D24 tests | safe after v1 gone |

---

## 7. Questions for the owner

### Q1 — Backport the P2 forecast contract to v1? — **NO** (locked 2026-09-07)

**Locked: No.** v2-only until soak. Do not edit `packager.py` / `surplus.py` / `forecast_accuracy.py` to match. v1 stays conservative until P5.

### Q2 — After P5, take §17.8 (AppDaemon writes the mailbox / demote HA)? — **NO** (locked 2026-09-07)

**Locked: No.** Keep the two HA writers. AppDaemon does not write the inverter mailbox. T-P6-06 is cancelled.

### Q3 — Retire the `solarSell` automation? — **LEAVE ON** (locked 2026-09-07)

**Locked: Leave ON.** Not a planner ticket.

### Q4 — Fix the Solcast site factor (~1.8× actual) now? — **YES, operational homework** (locked 2026-09-07)

**Locked: Yes as operational homework, not a code gate.** Site calibration is the owner / Solcast config.

### Q5 — Shadow gate shape? — **LOCKED** (2026-09-07), **scope narrowed 2026-09-08**

**Locked:** replay first, then ≥95 % over 10 live days including D18 / ≤0 / bridge / BMS-slice **on the shipped C15 v2 stack**. Calendar. Does **not** authorise leftover-wrap hunting.

**Narrowed (C16):** this gate observes shipped dual-run. It is **not** a veto on P7. After P7, match-vs-v1 is retired.

### Q6 — Implement the trajectory architecture (C16 / P7) on v2 modules? — **YES as architecture** (locked 2026-09-08)

the owner chose the first-principles plan: world → slot path → trough need → dumb apply; two-timescale load; 5 min sync re-apply; not Predbat.

**Locked: Yes as the target architecture.** Implement **only when the owner asks**. Selector stays v1. Do not start leftover-wrap cells. Do not flip to v2.

---

## 8. What this document is not

- Not a licence to deploy or to start P7 coding.
- Not a change to v1 production behaviour.
- Not a calendar — and not a licence to **code** until the owner asks or a calendar gate arrives.
- Not a second Core Spec — money **semantics** stay in the design doc §0–§15. Need **math** is C16 / architecture.
- Not Predbat. Same physics; different product.
- Not an unbounded leftover-wrap hunt. That family is **C15 closed**. The 7–8 Sep lock log is residual, not a backlog.

## 9. Lesson (2026-09-08) — do not repeat the 15-hour loop

P1–P4 **code** landed 7 Sep. The session then stayed open because (1) Q5 soak cannot finish in one sitting and (2) the goal text said “iterate until no remaining bugs.” Almost every extra issue was leftover wrap vs tonight wrap after HA date-flip — one underspecified machine, not 100 money bugs. C15 closed the hunt. **C16 replaces the machine.**

A later agent: do not invent leftover cells from chat. If the owner asks to code, implement P7 against `topics/architecture.md`. Deploy v2 modules only; leave the selector on v1; then **stop**.

---

*Rev 64 companion (C16 trajectory). If this file and design §0–§15 disagree on money **semantics**, Core Spec wins. If they disagree on need **math**, leftover programs, cadence, or delivery order, this file + `topics/architecture.md` win.*
