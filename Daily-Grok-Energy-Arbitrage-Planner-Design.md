# Design Document: Daily Grok-Powered Energy Arbitrage Planner (AI Solar)

| Field | Value |
| --- | --- |
| **Title** | Daily Grok-Powered Energy Arbitrage Planner |
| **Date** | 2026-09-27 |
| **Status** | **Core Spec (revision 80).** Usage estimate (2026-10-16 12:47): the price path is the per-slot weighted mean; the 20% path is the higher of that mean and the per-slot 75th percentile; a quiet spell and a negative recent residual do not shrink that path; the old 0.881 correction stays off until seven midnight samples of the new v2 day sum exist; horizon load is that v2 day. No new SOC percentage. c5 stays 10. Rev 80: the 20% check uses a two-hour ceiling from the live house load, then fades back to the usual half-hour. The expected profile still prices the day. A quiet reading does not shrink it. **Core Spec (revision 79).** Rev 61 dual-run is unchanged. the owner set `input_select.ai_solar_architecture` to **v2** on 2026-09-26; leave it. Rev 66 price rules for ≤0 are unchanged. Rev 67 is the v2 load fix: ordinary-day baseline, survival need stops at the next ≤0 window, learned underfloor-heating adder. Rev 69: v2 no longer pack-fills a strictly-under-5p cluster. A positive price fills the pack only as today's best-price valley. A price at or below 0p still fills headroom. Rev 70: a 20% floor top-up uses a published slot before 16:00 when one still lands before the trip. Rev 79: a charge does not start at 16:00–20:00. The buy sits on today's cheap published valley when that valley is the cheap opportunity, sized so the trough reaches the next cheap published valley at 20%, or at 25% or 30% when the Rev 78 rung passes. The forecast says whether a cheaper cluster is coming. It is not a charge clock. If tomorrow's published price is cheaper, today's valley before 16:00 still buys the 20% bridge, and the same window starts earlier when the pack would cross 20% before that valley. A later tonight slot does not recover a valley that has already passed. If the cheap slots are already gone, hold. Rev 71: the house card names a buy only when that buy is the charge on the checked plan. A surplus flag does not describe a purchase the writer is not starting. Rev 72: a midnight wrap is tested on each piece's own calendar day, so Saturday 23:30–05:00 that runs through Sunday's repeated 01:00 is a fold window, and the same clocks dated Sunday night are not. The kept piece is 02:00–end on the fold day. Rev 73: an unreadable SunSynk cap is not treated as 10%. The watchdog logs that and retries on its next tick. A cap it can still read above 10% still reverts. Rev 74: a failed helper write does not save that window as live or reserved. Clocks are written date, then end, then start, and the enable switch is last. Rev 75: a failed SOC-waiting card still schedules the 30-second retry. A publish failure and a retry-schedule failure are each logged. The plan stays a hold. Rev 76: the house card adds one line, after Sun, for the usage the v2 walk steps: half-hours still ahead today, and all of tomorrow. The House totals above that line stay. Rev 77: the app always runs the v2 plan. The v1 decision path, its pending-charge arm, and the switch that idled caps when the architecture helper moved are gone. That helper is ignored. Context, surplus, and the load forecast stay, because the v2 walk reads them. Rev 78: when the next price is at least 3p dearer than today's cheapest valley, and no published ≤0 or forecast plunge is ahead, that valley buys enough for the trough to land on 25%, or 30% when the following day stays dearer too. The 20% floor slice is unchanged. §17 is the **trajectory** target (C16). **§18** points at `V2-DELIVERY-ROADMAP.md`. Architecture: `topics/architecture.md`. Never rewrite the six SunSynk times. |
| **Site** | Surrey, UK — Europe/London |
| **Phase** | **Phase 2:** overlay on the live timer table. Kill + `inverter_live` + `actuator_writes_enabled` + rails. Competing cap writers disabled. |
| **LLM** | **None on the plan path** (rev 60 doc sync). Grok tips were removed from `_decide_plan` on 2026-08-21; `grok_client.py` is not imported. The plan path does not call Grok. `apps.yaml` `grok_model` / `xai_api_key` / `grok_*` are unused leftovers. §4.1–4.2 token wire is **retired history**. |
| **Authority** | This Markdown file only (older `.docx` is not source of truth) |
| **Runtime** | AppDaemon `a0d7b954_appdaemon` → `/addon_configs/…/apps/ai_solar/` |
| **Deploy** | Agent Samba `\\192.0.2.10\app_configs\…` from `ha-deploy/live_*.py`; MCP restart + verify |

---

## 0. Live on this Home Assistant (verified 2026-09-07 08:17)

This section is the **deployed** picture. Numbers are a snapshot; the rules below are the contract.

| Area | Live |
| --- | --- |
| **Pipeline** | `build_context` → surplus flags → `_decide_plan` = `_policy_plan` (**policy only — no Grok call anywhere on the plan path**) → post-policy re-apply (D25 / D19 / D26 / D23) → `validate_plan` V1–V16 (+ rebuild / D18-restore loop) → `reconcile_why` → `plain_summary` → archive + ROI review + sensors → `run_actuator` overlay → HA enforce automations → SolarSynk settings entity. Path **Policy** on every plan (`grok_rate` 0.0 for 30/30) |
| **Code on `Z:`** | `planner.py` 2026-09-04 11:48 `68105CF3…` · `packager.py` 11:50 `74A0DF67…` · `surplus.py` 07:15 `21DDE444…` · `actuator.py` 08-30 `D505F37A…` · `validator.py` 08-19 `D3759B88…` · `plain_english.py` 08-30 `4FAFFF10…` · `forecast_accuracy.py` 08-29 · `grok_client.py` 08-18 (dead) · `performance.py` 07-30 (+1 byte vs local). All match `ha-deploy/live_*.py` except that byte. 141 `*.bak_*` files (10 MB) still on the share |
| **Phase lock** | `input_select.ai_solar_control_phase` = `inverter_live`. Writes gated by kill ON + apps `actuator_writes_enabled` + rails + `ai_solar_export_enabled` / `ai_solar_charge_enabled` |
| **Four SOC numbers** | **15** = hardware BMS trip (never a helper). **20** = D30 drain floor = `input_number.ai_solar_soc_floor` (live **20**, clamped ≥20 in `clamp_hard_min_soc_pct`) = `_keep_soc` lower bound. **10** = idle Force-Grid caps (`IDLE_CAP_PCT`, `c5` always 10). **Plan target** = `charge.soc_end_pct` → `force_grid_charge_target_soc` (ceiling 90, or 100 on `fill_bridge` / D18 refill; `ai_solar_charge_soc_ceiling` helper 95 is only the fallback). Live sell keep is `export_schedule_min_soc` (23 = D18 keep) |
| **Charge states** | idle (helper OFF, caps 10) · **reserved** (times + target + `valid_date` written, helper OFF; `pending_charge.json` for tomorrow; one-shot `reserved_arm` timer at start−2 min for later-today) · **live** (helper ON, date today, clock in window → HA writes `c1–c4/c6=target;c5:10`). Failsafe `high_cap_payload_blocked`: high caps only inside the live window; helper-off / watchdog / HA turn-off always write idle 10 |
| **Cadence** | `primary_daily` 16:05 · `midnight_arm` 00:05 · `reserved_arm` start−2 · `extra_tail` end+15 s · `retry_rates` +15 min · listeners: SOC (5 pp; **2 pp on weather-bridge = `extra_cover`**; 1 pp ≤23 %), Solcast tomorrow ≥2 kWh / remaining ≥1 kWh, Agile both-sides, holiday, run-now. Debounce 600 s, coalesce 20 s, single-flight. **Observed:** 34 / 27 / 17 plans on 4 / 5 / 6 Sep; 11 by 08:17 on 7 Sep (8 of them identical `extra_cover` holds ≈ every 60–85 min overnight). Recorder/LTS cache `HISTORY_CACHE_TTL_S` = 1800 s, flushed on primary / midnight — shorter than the overnight run gap, so it mostly misses |
| **Decision (07 Sep 08:17)** | Hold — weather-bridge (p10 hole ~108 kWh / 8 d), `cover_ok` true (`wait_planned_pv_covers`), battery ~69 %. 6 Sep: ≤0 fill 08:30–16:00 reached 100 %. 5 Sep: D18 sell 17:00–19:00 then 20:30–21:00 (V10 FORCE_HOLD overridden by the rebuild loop), fill 09:00–16:00 next day. Export off, Force Grid off, caps 10, `swm` 2, `solarSell` 0 |
| **D11 load** | `weighted_hh_profile`. Daily 12.1 kWh. Comparable HH days **12**. LTS daily **72**. Overnight est 2.2 kWh. In-day scale ~1.01 (sensors only) |
| **D16 horizon** | Solcast Day 3–7 **enabled**. Horizon 6 days, `horizon_ok`, `horizon_covers_load` |
| **D19** | Expected £: fill spare through tomorrow 16:00–19:00 *pipe* vs remaining tonight slots that clear min_sell_B. Hold only if tomorrow £/kWh beats tonight by ≥ **1.5p**. Not max-vs-average; not 24h average |
| **D22 / D24** | Card last **5** days (one row/day; PV shows actual / damp / raw kWh). Load learn stays 5d ×clip 0.85–1.15. PV learn is **14d replace-not-stack** ×clip 0.50–1.10 (≥7 days or scale=1). Tomorrow + Day 3–7 = site scale × Solcast raw (× dampen_factor only if &lt;1). Intra-day bias is **today remaining only**, vs already-calibrated expected — not stacked with the 14-day scale |
| **D23** | `eligible=False` gap **8.7p** (export 23.3p − import 14.6p) vs min **15p** |
| **§7 card** | **Option B house card:** date · time; mode (+ sell/charge window + £ when live); battery %; 1–2 soft why lines; compact House + Sun blocks (used/left/tomorrow/overnight). No Path/Policy, dampen/learn, p10 flags, accuracy rows, lifetime meters, £0.00 on hold, keep-floor on no-sell days, or Safety essay when kill ON. Holiday line when D27 is live. |
| **D27 holiday** | Overview toggle + Away from/until. Empty-house = 40% of typical + 1.5 kWh occasional (clip 30–62%). Partial days blend by hours. Holiday days excluded from D11/D22 load learn |
| **Recorder** | `purge_keep_days: 35` + SolarSynk glob exclude / ~40 energy-power re-include. LTS forever for `state_class` |
| **Dashboard** | Plan url `ai-solar`. Decision-history picker **removed**. Accuracy sensor + ledger `/config/ai_solar/forecast_accuracy.json` |

**Priority (live):** **D30 BMS 20% drain floor** (always-on planner) &gt; **D28 weather peri-bridge** (regime) &gt; D18 negative-import arb (≤0 refill that can restore sold kWh; later-day p10 is not a veto) &gt; **D25 sized split** &gt; D19 hold-for-better-£ &gt; D17 true-surplus sell-today. **D26** still raises the mean-forecast reserve. **D29** is the D28 *buy* path (not a mode winner). **On a D28 cloudy stretch, remainder is not for sale** except D18 until-cheap surplus — otherwise only expected/actual **p10** clip (including today’s overfill). House-need charge ≠ buy-to-sell ≠ D18 refill ≠ D26/D28 hole-charge. `spill_force` no longer sells the whole pack.

**Not live:** Predbat; D26 freeze-all; D19 max-vs-average; §7 method/comparable/LTS lines; rewriting SunSynk `sellTime1–6`.

---

## 1. First principles

### North Star — maximise house ROI (£)

Everything in AI Solar serves **maximise ROI** for the house. Two drivers are **equal**:

1. **Minimise electricity buying** — cover load from solar + battery whenever that is cheaper than import (self-use first for house-needed energy).
2. **When buying is needed, buy at the cheapest possible rate** — charge on the cheapest (or negative) import half-hours; do not fill at peak when a later cheap window is available and horizon allows.

**Anything spare** (above house reserve / floors, **and** the multi-day horizon still covers at **p10** including today) should be **sold for maximum arbitrage** — best export windows, not forced midday dump — so export revenue raises ROI. Do **not** sell “spare above one-night 38%” into a cloudy stretch. On that stretch, **aim to fill toward 100%**; only kWh that will **clip** (expected or actual spill above a full pack) may be sold. Do **not** optimise for max export kWh alone when that would increase buy cost or drain the peri-bridge.

| # | Principle | Meaning |
| --- | --- | --- |
| **P1** | **Max house ROI (£)** | North Star above. Avoided peak import + cheap-charge value + export revenue − losses. House first; spare → best arbitrage sell. |
| **P2** | **Battery protection** | Hard SOC floor; user planning reserve; charge ceiling leaves room for solar. On a p10 cloudy stretch, hold a **peri-bridge** toward 100% so SOC does not dwindle to 20–25% and force peak import. |
| **P3** | **AI automation** | **Code policy = economic brain** (one winner, one plan). No LLM on the plan path since 2026-08-21. Never inverter keys from anything but the overlay. |
| **P4** | **Data-driven** | Octopus + HA Energy + Sunsynk + Solcast (multi-day when enabled) + plan history. |
| **P5** | **Self-optimising** | Suggest tips; user applies. Never auto-change floor/kill/phase. |
| **P6** | **Easy to use** | Few knobs; Plan text a layperson can verify. Decision line must never contradict free-text `why`. |

**Non-goals:** Predbat product / dual control. Minute-by-minute cost DP. Expert V-rule engines. **Neural** half-hourly load models (Predbat Load ML). Shipping full HA context / long prose to Grok every run. Leftover-vs-tonight writer taxonomies (C15 is closed residual).  
**Allowed (rev 33+):** classical half-hour **statistical** load profile (weighted history + slow 5-day scale + **short residual on the next 2–4 h only**, D31 / C16) produced by **code**, not by Grok and not by Predbat Load ML.  
**Target planning physics (rev 64 / C16, not live):** leftover energy is **SOC**; need is the trough of a half-hour SOC walk; leftover helper clocks are overwritten; full decide on events; 5 min tick **re-applies** last Intent. Same receding-horizon idea as Predbat; not their optimiser, MLP, or inverter writes.

---

## 2. Architecture

**Live today (v1, selector default):**

```text
Pack (full facts, 30-min recorder/LTS cache)
  → Surplus flags (prefer_* + recommended_mode_hint; D11 load, D22/D24/D27, D28/D29/D30 numbers)
  → Policy  (D30 drain floor + D28 weather-bridge attach; mode winner D18 > D25 > D19 > D17; then D26 + D29/D30 hole-charge attach)
  → Rails V1–V16 (clamp / force-hold; planner rebuilds or re-attaches D18 / D26 after rails)
  → plain_english (§7) → Publish (sensors, archive, ROI review)
  → Actuator overlay (helpers + in-window failsafe + pending_charge.json + reserved_arm timer)
  → HA enforce automations (Export swm 0/2, Force Grid caps c5=10) → SolarSynk settings entity
```

**Target (rev 64 / C16 — not live; P7 on v2 modules when the owner asks):**

```text
facts  → World (SOC, last known prices, slot PV, D11×D22×D31 load, live start)
policy → Intent (one slot SOC walk; need = trough lift; D-rules = constraints)
rails  → Intent' (invariants only; no money re-score)
writer → helpers (dumb apply; overwrite leftover clocks)
v2     → full decide on events; 5 min sync re-applies last Intent
HA     → Export swm 0/2 + Force Grid caps (c5 = 10)
```

Blueprint: [`topics/architecture.md`](topics/architecture.md). Build order: [`V2-DELIVERY-ROADMAP.md`](V2-DELIVERY-ROADMAP.md). §17 is this target. Shipped selectable v2 still uses v1 builders + C15 writer until P7.

1. **Pack** — full facts for policy, rails, history, sensors. Includes multi-day PV horizon + surplus facts. Recorder / LTS windows cached 30 min (`HISTORY_CACHE_TTL_S`); empty results are not cached; `primary_daily` and `midnight_arm` flush the cache.  
2. **Policy** — one deterministic winner: mode, windows, kWh. `_decide_plan` **is** `_policy_plan`; **no LLM call on the plan path** (removed 2026-08-21). Path **Policy**.  
3. **Rails** — floor 20, reserve, ceiling, P×t×η, windows, phase/kill, money recompute. **V4** honours D18 `arbitrage_keep`. **V3** allows tomorrow-tagged charge. V15/V16 know `fill_bridge` / `d18_refill`. Where a rail force-holds a D18 / surplus plan the planner rebuilds from remaining HH and re-attaches the D18 / D26 charge (**live behaviour:** V10 / V16 fired against D18 plans on 4–5 Sep and were overridden — see §16).  
4. **plain_english** — §7 from **pack + rails-checked plan**; **reconcile_why**.  
5. **Publish / learn** — sensors, notification, `history/plan_*.json`, `decision_history.json`, `build_performance_review` on every run.  
6. **Actuator overlay** — maps the plan to the existing Export / Force Grid helpers. Charge is three states (idle / reserved / live). Caps above 10 are written only while the clock is inside the planned window (`high_cap_payload_blocked`); helper-off and the watchdog revert to idle 10. Tomorrow charge → `pending_charge.json`, armed by `midnight_arm` 00:05; later-today reserved charge → one-shot `reserved_arm` at start−2 min (rev 59). Live sell / live charge windows are pinned; extras skip while a window is live.  
7. **HA writers** — `automation.force_grid_charge_enforce_schedule` (mode restart, minute tick + helper/SOC/cap1 triggers: `should_charge` = helper ON ∧ `valid_date` = today ∧ in window ∧ SOC < target → `v2#c1..c4,c6:target;c5:10`, else idle 10; turn-off always idle) and `automation.export_schedule_start_selling_first` (mode queued: helper ON ∧ today ∧ in window ∧ SOC > min → `v2#swm:0`, else `v2#swm:2`). Both turn their helper OFF when `valid_date` ≠ today. `automation.sunsynk_solar_export_control_soc_time_window` stays ON and writes only `solarSell` (a different key — documented third writer). Predbat / Octopus-robust-v2 / 14:30 top-up are OFF.

**Runtime:** `/addon_configs/a0d7b954_appdaemon/apps/ai_solar/`.  
**Local mirrors (deploy source):** `C:\Users\owner\grok\ai-solar\ha-deploy\live_*.py`.  
**Deploy:** agent copies via Samba `app_configs` then MCP-restarts AppDaemon. HA MCP does **not** write `apps/*.py`. SSH paste is fallback only.  
**Writes (Phase 2 only):** SolarSynk settings — `INVERTER_SETTINGS.md`.

```text
may_write = phase inverter_live AND kill on AND rails pass AND apps.actuator_writes_enabled
```

Phase 2: kill **ON**, product phase **`inverter_live`**, `actuator_writes_enabled` **true**. Still fail-closed if rails fail, live slots drift, or Use Timer is off.

---

## 3. Data pack (full context — HA / rails / history)

### 3.1 Plant and power

SOC, energy kWh, capacity; load/PV/grid/battery meters as available.  
**P from inverter (no fixed 5 kW):**

```text
P_charge = min(I_chg×V/1000, pvMaxLimit/1000, …)
P_export = min(I_dis×V/1000, pvMaxLimit/1000, sell cap)
E = P × hours × η   # η_chg≈0.95, η_dis≈0.97
```

Missing sensors → fail closed (do not invent kW).

### 3.2 Prices (Octopus)

- Current import/export  
- Remaining **export** HH → export income £  
- Remaining/overnight **import** HH → buy cost £  
- Next-day import when published (~16:00)

Keep full slot lists in **pack** for G9 money recompute; Grok gets **compact** rates (§4.1).

### 3.3 Solar (Solcast)

#### Day sensors

| Role | Typical entity | Notes |
| --- | --- | --- |
| Today | `sensor.solcast_pv_forecast_forecast_today` | Always used |
| Remaining today | `sensor.solcast_pv_forecast_forecast_remaining_today` | Residual for rest of day |
| Tomorrow | `sensor.solcast_pv_forecast_forecast_tomorrow` | Day +1 |
| Day 3…7 | `sensor.solcast_pv_forecast_forecast_day_3` … `_day_7` | Day +2 … day +6. Integration ships them **disabled**; **this site enabled them 2026-07-31** (horizon_days=6) |

**Enable Day 3–7 (already done here):** not an Options checkbox. Settings → Devices & services → Solcast → show disabled → enable **Forecast Day 3**…**Day 7**. Restart AppDaemon or re-run plan. No extra Solcast API call.

Pack **raw + planned + dampened**. Forward days (tomorrow + Day 3–7): **14-day site scale × Solcast raw** (× Solcast `dampen_factor` only if &lt;1). **Planned** is that number (plus today’s intra-day bias on remaining) — D29 wait/cover uses it. **Dampened** adds the optional 75/25 p10 blend (D26 / card). Intra-day site bias adjusts **today’s remaining only**, versus already-calibrated expected so-far — do **not** stack intra-day bias × 14-day learn (D24).

#### Multi-day horizon (`pv.horizon`)

Built by `packager.build_pv_horizon` / `build_pv_pack`:

```text
horizon days = today remaining + tomorrow + day_3..day_7 when each sensor is available
per day: dampened_kwh (site scale × raw, 75/25 p10 blend) vs expected house load
covers_load if dampened >= load × 0.95          # mean path (D26, sensors)
covers_p10 if (site_scale × estimate10) >= load × 0.95   # D28 cover test
weak_days / p10_weak_days = count of days short
total_deficit_kwh / p10_deficit_kwh = sum of daily holes (surplus days do not cancel)
```

Today remaining uses **remaining load vs remaining PV** (not the full-day load). `pv_forward` / `load_forward` used in `battery_need` still exclude today so remaining is not double-counted.

**`horizon_ok` rules (summary, mean path):**

| Condition | Result |
| --- | --- |
| No forward days | `horizon_ok=false`, reason `no_forward_days` |
| No load estimate | `horizon_ok=true`, reason `no_load_estimate` (refined after load forecast) |
| Cumulative deficit ≤ 0.5 kWh and ≤1 weak day | `horizon_ok=true`, `horizon_covers_load` |
| ≥2 weak days **or** large cumulative deficit | `horizon_ok=false`, `cloudy_or_deficit_ahead` |
| Else marginal cover test | `horizon_marginal` or cloudy |

**Planner refine:** first pack may use helper daily load (or none); after season load forecast, rebuild horizon with effective daily load and recompute `pv_balance` / surplus hint.

**Logs / sensors to expect when Day 3–7 enabled:**

```text
forward_enabled=5
horizon_days=6
pv_forward ≈ sum of dampened forward days
surplus … horizon_ok=… horizon_reason=… horizon_deficit=…
sensor.ai_solar_sellable_surplus_kwh attributes: horizon_ok, horizon_days_available, pv_forward_kwh, …
```

With only today/tomorrow: `forward_enabled=0`, `horizon_days=1` (tomorrow-only guard still active).

### 3.3b True surplus economics (`surplus.py`)

Deterministic facts for sensors, pre-gate, Grok view, and **fallback**.

**Two energy classes (P1 ROI):**

| Class | Definition | Opportunity cost of selling |
| --- | --- | --- |
| **House reserve** | Energy needed for load + multi-day horizon + floors | Peak self-use / avoid import (tranche A) |
| **True surplus** | Above reserve; house covered; sunny + `horizon_ok` | Expected **spill/export dump** if pack stays full (tranche B) — **not** peak import |

**`surplus_mode` (true surplus candidate):**

- **Sunny / p10-covered:** `sellable >= 0.5` **and** sunny tomorrow **and** `p10_horizon_ok` (D14 restored). Sell at best export that clears min_sell_B — do not sit at 100% into a dump.
- **D28 weather-bridge (cloudy / p10 hole):** `surplus_mode` only if **expected clip** `spill_tomorrow >= 0.5`. Spare above the 38% one-night keep is **not** surplus.

**Spill / headroom (make room for solar):**

```text
morning_energy ≈ max(hard_min, energy_now − overnight_use_kwh)
headroom_morning = capacity − morning_energy
net_pv_tomorrow = max(0, pv_tom − load_tom)
spill_tomorrow_kwh = max(0, net_pv_tomorrow − headroom_morning)
```

High SOC + strong tomorrow PV → holding surplus risks dumping at a **lower** export rate than today’s best window.

**Tranche prices:**

- **A (reserve):** `min_sell_A = peak_import × selfuse_weight_eff + spread`  
- **B (true surplus):** `min_sell_B = expected_spill_export + small_spread`  
- Do **not** apply peak-import self-use gate to true surplus once `surplus_mode` is true  

**`prefer_export_surplus`:** surplus_mode **and** export HH clears min_sell_B **and** (spill_tomorrow ≥ 0.5 **or** tight headroom with large net PV). Hint `export_surplus_today`.

**Battery need** includes rest of today + multi-day load net of PV + overnight floor; cloudy horizon raises need.

**Principle (rev 31 / D17):** House first; definite surplus → sell at the **best available export price**, not hold until forced midday dump.

**Surplus export window (V3-safe, all remaining HH):** Build the sell window from **every** remaining same-day export half-hour with rate ≥ min_sell_B and end still in the future. **Keep an in-progress half-hour** (do not clamp start to the next HH — that cancelled 18:30–19:00 at 26p on 17 Aug 18:40 and rewrote 20:00–20:30 at 18p). **V3 must keep that same in-progress start** — the 5-minute “already past” clamp is for not-yet-started windows only; applying it mid-slot FORCE_HOLDs the remainder and the overlay turns Limited to Home. Score **all contiguous sub-windows** of those slots. **All extra plans** (SOC, Solcast, holiday, Agile) are skipped at **fire time** while an armed export window is live, **or** a today-valid charge is reserved (helper on, end still in the future — includes 00:05–start wait). Overlay must **not** disable or move helpers while `now` is still inside the armed sell window, or while today’s charge is reserved and not finished. D19 HOLD / a worse later slot cannot cancel a live better HH. Mid-sell, **do not raise** `export_schedule_min_soc` (a D18→surplus flip must not stop Selling First). While a sell is live, Force Grid helper is **off** so cap-reset payloads cannot replace `v2#swm:0` on the shared settings entity. Overlay clocks use **Europe/London**. `charge.day=tomorrow` from last evening becomes **today** after midnight when the window starts before noon and has not ended (stamp an explicit `charge.date` at plan time). After a pinned in-progress sell ends, run one tail extra to arm any later leftover window. Default surplus scoring: peak rate, then average rate, then deliverable kWh. **Arbitrage scoring (D18):** maximise **export revenue** (`kWh × avg_rate`) so sellable volume is not left on a single peak half-hour. Do **not** only use the next half-hour or the first contiguous block after “now”. If Grok returns export with missing/past start–end, **repair** from this picker before rails; if rails still FORCE_HOLD on surplus path, **rebuild** deterministic surplus from the same picker.

### 3.3c Negative-import arbitrage (D18) — **live**

When **tomorrow import** includes **negative** (or paid-to-take) half-hours that can meaningfully refill the pack, the plan may enter a distinct mode: **sell deep tonight + schedule recharge tomorrow**.

**Eligibility (`prefer_negative_arbitrage` / `arbitrage_mode`):**

| Gate | Rule |
| --- | --- |
| Negative import | `tomorrow_refill.includes_negative` and negative (or ≤0) hours ≥ **1.0 h** |
| Charge power known | `P_charge` from inverter (fail closed if unknown) |
| Horizon | Later-day p10 is **not** a veto when tomorrow ≤0 hours can restore the sold kWh (rev 57). Weather-bridge still blocks only if the ≤0 refill is missing or too small to replace what would be sold. |
| Energy | Energy now − until-cheap keep ≥ **0.5 kWh**. Keep = max(hard_min+buffer, 20% + remaining-today + midnight→refill − remaining planned PV). Evening load still counts — overnight kWh alone is not the reserve. |
| Export | At least one remaining today export HH with rate ≥ **min_sell_arb** (default **0** — buy-back ≤0 makes any non-negative export ROI-positive after η) |

**Keep floor under arbitrage (still absolute safety):**

```text
arbitrage_keep_pct = hard_min_soc + post_export_buffer   # e.g. 20% + 3%
# Skips overnight_use_soc helper (the ~43% card floor) for this mode.
# D30 raises keep so drain until the refill *starts* stays ≥ 20%.
# Drain = remaining-today + midnight→refill − remaining planned PV.
# Never sell through the BMS trip, then refill tomorrow on ≤0.
```

Nominal “keep 33%” remains the **non-arbitrage** target. Arbitrage publishes `arbitrage_keep_pct` and uses it for spare / sellable / V4-style end-SOC checks via packer spare.

**Sizing:**

```text
sellable_arb = energy_now − capacity × arbitrage_keep_pct/100
# Cap by power window and by uncapped refill potential (η):
#   do not sell more than can be re-bought on tomorrow cheap/negative slots
#   after export (headroom_after_export = capacity − (energy − sell) − solar headroom ignore)
max_sell ≈ min(sellable_arb, refill_potential_kwh, P_export × export_hours)
```

**Charge (tomorrow):** Pick the ≤0 cluster that **meets refill need** (volume first, then cheaper avg — do not pick a single most-negative HH). Size `charge_kwh = min(P_charge × hours × η, headroom_after_export)`. If the ≤0 cluster is short of need, grow into adjacent 15p-eligible slots (exclude 16:00–20:00). Mode **`export_and_charge`**. Windows: export = **today** (V3 same-day); charge = **tomorrow** local times (advice + Phase 2 timer map when live; pack `charge.day=tomorrow` / meta so rails that insist on “today only” still leave the charge intent on the plan summary).

**ROI idea:** `export_income + (−import_price × charge_kWh)` with round-trip η. When import ≤ 0, selling spare above hard floor dominates holding for self-use.

**Priority vs true surplus (D17):** If both fire, **arbitrage wins** (deeper sell + recharge). True surplus remains when negative refill is absent.

**Not arbitrage:** No/weak ≤0 refill; unknown P_charge; energy already at until-cheap keep (evening load + overnight until the window still come from the pack — do not treat the overnight line alone as sellable). A cloudy later horizon is **not** a block when the refill can restore tonight’s sale.

### 3.3d Forward export arbitrage / hold-for-better-export (D19) — **live (rev 44)**

**Status:** Implemented. Complements D17 with the inverse ROI case: **expected £** from banking spare through tomorrow’s 16:00–19:00 pipe beats **expected £** from selling that same kWh on remaining tonight slots. **D25:** if some spare **cannot wait**, sell only that slice tonight (§3.3g).

**Threshold (locked, rev 44):** fill `kwh = min(spare, tomorrow 4–7pm pipe)` into the highest-rate slots of each side. Hold if tomorrow effective £/kWh &gt; tonight effective £/kWh + **1.5p**. Do **not** compare tomorrow *max* to today’s *average*. Do **not** average the 24h curve.

```text
kwh_cmp        = min(spare, P_export × 3h peak pipe)
tonight_£      = expected revenue filling kwh_cmp on remaining today slots ≥ min_sell_B
tomorrow_£     = expected revenue filling kwh_cmp on tomorrow 16:00–19:00 slots
d19_candidate  iff
  kwh_cmp ≥ 0.5
  AND tomorrow_eff > tonight_eff + 0.015
  AND NOT prefer_negative_arbitrage (D18)

prefer_hold_for_better_export  iff
  d19_candidate AND NOT prefer_split_sell (D25)
```

| Term | Definition |
| --- | --- |
| **Peak band** | 16:00–19:00 Europe/London (slot **start** in `[start, end)`). Same helpers as import peak |
| **Tomorrow pipe** | `P_export × peak_band_hours` (default 3.0 h) |
| **Tonight slots** | Remaining *today* export HH that clear `min_sell_B` (what D17 would actually get) |
| **spill_force** | Logged fact only. Spill sizes the D25 tonight slice |

**Eligibility:**

| Gate | Rule |
| --- | --- |
| Inputs known | `P_export` known; ≥1 tonight eligible slot **or** tonight £ = 0; ≥2 tomorrow peak-band HH |
| Better tomorrow | tomorrow effective pence &gt; tonight effective pence + 1.5p |
| Not D18 | Negative-import arb wins if both eligible |
| Not D25 | If `prefer_split_sell`, do **not** force hold-all |

**Behaviour:**

1. **Today, no overflow:** prefer `mode=hold`. Suppress `prefer_export_surplus`. Hint `hold_for_tomorrow_export`.
2. **Today, overflow (D25):** sized export of `sell_tonight_kwh` only — see §3.3g.
3. **Tomorrow plan run:** high export is same-day remaining → D17 sells at best window.
4. **V3:** export window remains same calendar day — D19/D25 are multi-run coordination.

**Priority:** D18 > D25 sized split > D19 hold-for-better-£ > D17 true-surplus sell-today.

### 3.3e Buy-to-sell gap (D23) — **live (rev 37)**

**Locked:** charge extra kWh **in order to export later** only when the price gap is **≥ 15p** (`input_number.ai_solar_min_charge_spread`, default £0.15/kWh).

```text
buy_to_sell_eligible  iff
  (best_target_export − cheapest_import)  ≥  min_charge_spread   # default 15p
```

| Term | Definition |
| --- | --- |
| **best_target_export** | `max(remaining today export, tomorrow export)` when those curves exist |
| **cheapest_import** | `min(import_now, tomorrow import HH)` (today import HH when packed) |
| **gap** | export − import (not peak-self-use − import) |

**Three charge intents — do not mix gates:**

| Intent | When | Gate |
| --- | --- | --- |
| **House-need** | Horizon deficit / `horizon_ok` false / remaining load not covered by battery+PV | Existing: import ≤ 0 **or** `(value_use − import) ≥ 15p`. (The old “Grok may override ~15p” allowance is retired — the code applies the 15p spread and ≤0 rules directly.) |
| **D18 refill** | Negative-import arb: sell energy already held, recharge tomorrow on import ≤ 0 | **Not** buy-to-sell. Keep D18 (import ≤ 0, any non-negative export after η). Replacing sold kWh for the house |
| **Buy-to-sell** | Charge spare to sell later (Grok `charge` / extra kWh on `export_and_charge` that is not D18 refill; D19 optional charge-then-export) | **Hard rail:** `(target_export − import) ≥ 15p`. Fail closed if export unknown |

**Why the existing 15p helper is not enough:** `min_charge_spread` vs **peak self-use** (~40p) lets a 25p charge pass even when later export is 15p (gap −10p). That is buying to sell at a loss. D23 uses the **same helper value** but subtracts from **export**, not peak import.

**Rails:** V15 splits on intent. Planner `_apply_buy_to_sell_gate` strips leftover buy-to-sell charge after rails. Pack fact `surplus.buy_to_sell` + Grok soft pref. D18 charge restore still bypasses V15 (advice-only tomorrow window).

### 3.3f PV site scale (D24) — **live (rev 41)**

**Locked:** Solcast raw over-forecasts this site (~30–40 kWh typical vs ~19–22 actual). The 5-day stacked product `dampen_factor × clip(site_bias × learn, 0.70, 1.20)` made learn a no-op (0.7 × 0.7 = 0.49 clipped back to 0.70). D24 **replaces** that stack.

```text
pv_scale = clip(mean(actual ÷ raw over last 14 completed days), 0.50, 1.10)
           if paired days ≥ 7 else 1.0

fwd_scale = pv_scale × (dampen_factor if 0 < dampen_factor < 1 else 1)

tomorrow / Day 3–7  = fwd_scale × Solcast raw     # then 75/25 p10 blend
today remaining     = fwd_scale × Solcast raw
                    × clip(etoday / calibrated_expected_so_far, 0.75, 1.15)
                      only when site_bias_meta.applied
                      (calibrated_expected = raw expected so-far × fwd_scale)
```

| Rule | Value |
| --- | --- |
| **Learn window** | Last **14** completed days with PV actual + raw |
| **Min days** | **7** paired days or `pv_scale = 1` |
| **Clip** | 0.50–1.10 |
| **Replace, do not stack** | Do **not** multiply intra-day `site_bias` into tomorrow / Day 3–7 |
| **Solcast dampen** | Keep `dampen_factor` only when it is already &lt; 1 |
| **p10** | Unchanged 75% dampened + 25% estimate10 when p10 &lt; dampened |
| **Intra-day** | Today’s **remaining** only; ratio vs **already-calibrated** expected so-far, clip 0.75–1.15 |
| **Horizon** | Same `fwd_scale` (`scale_applied`) on Day 3–7 |
| **Load** | Unchanged D22: 5 days, clip 0.85–1.15, ≥2 days |
| **Store** | Ledger still 60 days |
| **Card** | Still last **5** rows; each PV row shows `actual / damp / raw` kWh |
| **Target** | Typical days ≥94%; 14-day mean ≥90%. Weather-miss days may stay ~75–79% |

**Unsafe (do not):** unclip a stacked 0.49 product; switch to weather-split / p10-heavy as the first change.

### 3.3g Sized split-sell (D25) — **live (rev 42)**

**Locked:** “Sell a little tonight, hold the rest for tomorrow.” When `d19_candidate` (tomorrow 4–7pm is better) **and** some spare is time-limited, sell **only** that overflow tonight at remaining **peak-quality** rates. Bank the rest for tomorrow’s better evening. Do **not** re-open the thin-sell bug D19 fixed.

```text
peak_pipe_kwh      = P_export × peak_band_hours      # default 16:00–19:00 = 3.0 h
undeliverable_kwh  = max(0, spare − peak_pipe)       # 0 if P unknown (fail closed)
must_sell_kwh      = min(spare, max(spill_tomorrow, undeliverable))

good_floor_gbp     = max(today 16–19 avg, min_sell_B)
good slot          = remaining today export HH with rate ≥ good_floor
good_capacity_kwh  = Σ (slot_hours × P_export)

sell_tonight_kwh   = min(good_capacity, must_sell)   if ≥ 0.5 else 0

prefer_split_sell  iff  d19_candidate AND sell_tonight ≥ 0.5
```

| Term | Definition |
| --- | --- |
| **spare** | `sellable_surplus_kwh` (already above keep / true-surplus cap) |
| **peak_pipe** | How many kWh tomorrow’s 4–7pm window can actually export (`P_export × hours`) |
| **spill_tomorrow** | Existing `spill_tomorrow_kwh` — PV that will not fit if we stay full |
| **good_floor** | Today’s 4–7pm **average** (and never below tranche-B `min_sell_B`). Leftover 15–17p evening slots are **not** good |
| **Fail closed** | P unknown, today peak avg unknown, or no good remaining slots → `sell_tonight = 0` → D19 hold-all |

**Worked cases:**

| Case | Result |
| --- | --- |
| Spare fits in tomorrow’s pipe, no spill | Hold-all (D19). Selling a little would leak better-evening kWh |
| 2 kWh would spill; rest fits tomorrow 4–7pm | Sell **2 kWh** tonight at ≥ today’s peak avg; hold the rest |
| Spare 15 kWh, pipe ~10.8 kWh, no spill | Sell **~4.2 kWh** tonight (the undeliverable tail); hold ~10.8 |
| After 19:00, only 15–17p slots left, even if spill ≥ 1 | Sell **0** — that is the thin-sell D19 forbids. Accept some spill rather than dump the pack |

**Behaviour:**

1. **D18 still wins** entirely (deep sell + refill). No split.
2. If `prefer_split_sell`: `mode=export`, kWh **capped** at `sell_tonight_kwh`, window from remaining good slots only (existing best-rate picker with `min_b = good_floor`). Hint `split_sell_tonight`. Rails `_apply_split_sell` + surplus rebuild honour the cap. Tomorrow’s 16:05 (or run-now) plan sells the banked rest at the better peak.
3. Else if `d19_candidate`: hold-all (current D19 rail).
4. Else D17 sell-all when surplus clears.

**`spill_force` does not sell the whole pack.** It is only a logged headroom fact; the kWh that must move is `must_sell`, not `sellable`.

**§7 why (export):** “Sell ~X kWh tonight at remaining rates at or above today’s 4–7pm average; hold the rest for tomorrow’s better 4–7pm peak.”

**Priority:** D26 horizon-deficit hold > D18 > D25 sized split > D19 hold-all > D17 sell-today.

### 3.3h Horizon reserve and hole-charge (D26) — **live (rev 44)**

**Locked (mean path only):** If the **mean** forecast has a material hole / marginal cover **and D28 is off**, raise the house reserve by that hole. Remainder may still follow D18 / D25 / D19 / D17. If tomorrow import includes ≤ 0p hours and D18 is off, charge the hole.

**D28 overrides remainder-sell** whenever the **p10** horizon (including today) is weak — see §3.3i. A 2 kWh mean hole on a 32 kWh pack is not a peri-bridge.

```text
horizon_reserve_active  iff
  horizon_ok is false
  OR horizon_reason == horizon_marginal
  OR horizon_deficit_kwh > 0.5

battery_need  = max(usual net need, deficit + overnight_floor)
                when reserve is active and deficit > 0

prefer_charge_horizon_hole  iff
  reserve active AND deficit > 0.5
  AND tomorrow includes import ≤ 0
  AND NOT prefer_negative_arbitrage (D18 already refills)
  AND charge_kwh = min(deficit, headroom, negative_potential) ≥ 0.5
```

D18 may still deep-sell to `arbitrage_keep` when negative refill exists — the refill replaces the reserve. D17/D25/D19 use the reduced `sellable` after reserve.

| Term | Definition |
| --- | --- |
| **Window** | Live Solcast + load horizon on **this** run (tomorrow + Day 3–7). Not a stored state |
| **Material** | Same 0.5 kWh as `horizon_covers_load` |
| **Reserve** | Raise `battery_need` so `sellable` shrinks by at least the deficit. Remainder may still sell |
| **Hole charge** | Tomorrow-tagged charge window on ≤0p slots, sized to the deficit. Intent = house-need (V15) |
| **Passes** | Next plan rebuilds the horizon. `horizon_covers_load` and deficit ≤ 0.5 → reserve off |
| **Not a latch** | No memory of yesterday’s reserve |

**§7:** If selling with a reserve: “Kept ~2.4 kWh for the forward weather hole … Sold the rest under the usual rules.” If nothing remains sellable: hold wording names the hole. If charging the hole: include the tomorrow charge window.

**Priority:** D28 > D18 > D25 > D19 > D17. D26 is mean-path reserve + optional hole-charge, not a mode winner.

### 3.3i Weather peri-bridge (D28) — **live (rev 50)**

**Locked 2026-08-18.** One-night keep (hard floor + overnight use + buffer, live **38%**) is **not** a multi-day weather reserve. Selling spare above it on a cloudy run is selling the kWh that would have stopped a later 25–40p import.

| Regime | Target | What may be sold |
| --- | --- | --- |
| Horizon **covers at p10** (including today remaining), tomorrow sunny, spill risk | Do not sit full | Expected spill / true surplus at a good export slot (D17 / D25) |
| **Weather-bridge:** p10 cover fails, p10 deficit > 0.5, ≥2 p10-weak days, mean cloudy/marginal, **or** today remaining is p10-weak | **Fill toward 100%** from PV first; import ≤ 0 may fill the pack. **Rev 69 (v2):** a positive price fills the pack only as today's best-price valley (two of the next three days short of sun). A strictly-under-5p price is not its own fill. A 15p-vs-peak slot covers the shortage only | **Only** expected or actual clip (`spill_tomorrow`). Not “spare above 38%”. Not D25 undeliverable-pipe tail |
| Tomorrow import ≤ 0 **and** the ≤0 cluster can restore sold kWh | D18 deep-sell + refill | Down to until-cheap keep (20% + net drain until refill starts) |

```text
p10_kwh(day)          = site_scale × Solcast estimate10   (same D24 scale as the mean)
covers_p10            iff p10_kwh >= load × 0.95
p10_deficit           = sum of daily max(0, load − p10_kwh)   # today remaining uses remaining load
p10_horizon_ok        = same bands as horizon_ok, scored on p10
weather_bridge_active iff
    not p10_horizon_ok
    OR p10 reason == horizon_marginal
    OR p10_deficit > 0.5
    OR not horizon_ok OR mean reason == horizon_marginal OR mean deficit > 0.5

if weather_bridge:
    spill_clip = p10_spill_tomorrow + max(0, p10_remaining_today − load_remaining − headroom_now)
    sellable   = min(energy above overnight floor, spill_clip)
    surplus_mode iff sellable >= 0.5
    D18 iff tomorrow ≤0 can restore sold kWh
            (later-day p10 failure is not a veto)
    charge_kwh = D29 agile buy (today ≤0 cluster fills headroom first;
                 else today's best-price valley when two of the next three
                 days are short of sun (rev 69);
                 else cover-first). A 15p-vs-peak slot may cover the shortage only.
                 A strictly-under-5p price is not its own fill.
                 Cover-slice window is 15p-eligible or ≤0
                 — not merely cheaper-than-peak (a 30p vs 41p slot is not a buy).
                 Picker: whole ≤0 cluster (never trimmed); lead earlier for a
                 pre-cluster dip; cheap-surround if short.
    if sellable >= 0.5: sell the clip (D25/D17) — do not Hold-for-tomorrow-export
    export min_soc on the clip = sellable-clip end, floored at overnight keep
```

No latch — next run rebuilds p10. Missing estimate10 falls back to dampened mean for that day (not fail-open to “covered”). Missing `p10_horizon_ok` fails **closed** (bridge on).

**§7:** Horizon line also prints `p10_ok` / `p10 deficit`. Hold: “cloudy stretch at p10 — filling toward 100% for a weather bridge; only expected spill would be sold.” Selling with clip: name the clip kWh. Charging the bridge: name the cheap window.

**Not D28:** fat sunny day with p10 cover (keep D17). Paid ≤0 refill that can restore tonight’s sale (keep D18 even if later days fail p10). Holiday load overlay (D27) still lowers those days’ load before the p10 test.

### 3.3j Agile buy-bridge (D29) — **live (rev 59)**

**Locked 2026-08-18; cover-first + fill ceiling; rev 56 paid-to-import always fills; rev 58 today ≤0 is a real recharge; rev 65 material-hole fill below 5p.** D28 stops the unplanned *sell*. D29 is how the peri-bridge *buys* so a PV miss or a higher load does not become a 16:00–20:00 grid buy. **Import ≤ 0 always force-charges toward 100%** (need = pack headroom; also when D28 is off). A slot that is merely ≥15p below peak may cover the shortage — it must not fill the pack. **Rev 65–66** added a strictly-below-5p headroom fill on a material p10 hole when no ≤0 price was published. **Rev 69 (v2):** that fill is removed. A positive price fills the pack only as today's best-price valley (two of the next three days short of sun, sized to those gaps minus sun still to come). A price under 5p is ordinary. **If any ≤0 price is known, that cluster still fills headroom and still wins.** The charge is the cheapest ≤0 (any amount cheaper; a tie keeps the sooner slot). On a long-term PV shortfall that ≤0 charge always applies: it is the cheapest way to fill, and a negative price is income. A 20% trip before that window still takes a floor slice and leaves the ≤0 fill pending. This is not buy-to-sell. **A later-today ≤0 cluster wins over a cover-slice** (rev 58): the fill is the plan; the gap *before* the cluster is a lead of the same window, not a reason to drop the fill for a 21.8p slice (the Fri 04 Sep 06:57 bug: 8 × ≤0 HH 11:30–15:30 ignored, one 3.7 kWh HH bought at 12:00). **Picker:** the **whole ≤0 cluster** — paid windows are never trimmed to need (the inverter stops at 100%, the house stays on paid grid) and never a single cheapest HH. If the cluster is short of need, grow into adjacent 15p-eligible slots; stop when need is met. Never pad with 15p-vs-peak when ≤0 already covers. Exclude 16:00–20:00.

| Question | Number used |
| --- | --- |
| Is this a weather-bridge / how much do we eventually want? | **p10** (unchanged D28) |
| Will I last until the next cheap slot / how many kWh to buy now? | **Planned expected PV** = D24 `fwd_scale × raw` (+ today’s intra-day bias). **No 75/25 p10 haircut.** Never raw Solcast (best-case). |
| Mean-path D26 reserve | Still **dampened** (75/25) |

Card word **dampened** stays the working mean/75-25 number. **Planned** is the automation-adjusted expected figure without the extra gloom blend.

```text
slots = remaining today Agile import + tomorrow Agile import
        (exclude 16:00–20:00 — matches actuator c5:10)
zero        = rate <= 0                         # always a 100% fill
sub5        = 0 < rate < 5p                     # 100% fill only on a material p10 hole, and only when nothing is ≤0
spread_ok   = (peak_import − rate) >= 15p       # cover-slice eligible, not a 100% fill
next_cheap  = first remaining zero or spread_ok slot
tomorrow_known = tomorrow import has >= 12 HH
peak_import = max remaining-today + tomorrow 16:00–20:00 Agile import
              (fallback: assumed_peak_import helper)

cover_gap first (never skip this because a later-today ≤0 exists)
  day_floor = hard_min + buffer                         # ~18%, not the 38% sell keep
  overnight drain = remaining-today + post-midnight HH
                    (holiday-blended overnight_kwh_est if no profile)
                    NEVER the 20% SOC helper
  later today: HH load now→cheap if profile else hours-frac
  through overnight: energy + planned_pv − remaining_today
                     − midnight→cheap (or overnight_after_midnight)
  planned_pv = D24 + intra clipped 0.50–1.00 for cover; no 75/25; no dampened fallback
  cover_gap = max(0, day_floor + 0.5 − projected_at_next_cheap)

if any ≤0 price is known:                              # rev 66: cheapest wins
    pick the cheapest ≤0 (tie → sooner slot)
    charge_kwh   = headroom
    fill_bridge  = True
    if that window is tomorrow and today still needs a floor slice:
        cover-slice today; keep the ≤0 fill pending
    # a positive sub-5p price is not the fill while any ≤0 exists
    # picker: whole ≤0 cluster + lead earlier by pre_fill_gap
    #         into adjacent ≤0 / 15p-eligible HH
else if cover_gap >= 0.5:
    if material hole, no ≤0, and today has a strictly-below-5p cluster
       (tomorrow not strictly cheaper):                # v1 only; v2 rev 69 does not
        charge_kwh = headroom; fill_bridge = True
        reason = fill_shortfall_below_5p
    else if a today 15p-eligible slot exists:
        charge_kwh = cover_gap                         # shortage only
        fill_bridge = False
        keep tomorrow ≤0 pending; a material-hole below-5p tomorrow fill stays pending too
    else if tomorrow ≤0:
        fill headroom tomorrow
    else if material hole and tomorrow is strictly below 5p:
        fill headroom tomorrow (pending)
    else:
        cover-slice on tomorrow, or cover_needed_no_slot
else if tomorrow has a ≤0 window:
    charge_kwh = headroom
    window_day = tomorrow                              # pending; 00:05 replans then arms
    fill_bridge = True
else if material p10 hole (>0.5 kWh) and no ≤0 cluster
     and a contiguous run is strictly below 5p:        # v1 only; v2 rev 69 does not
    charge_kwh = headroom                              # whole cluster; 5.0p excluded
    window_day = today unless tomorrow is strictly cheaper
    fill_bridge = True; reason = fill_shortfall_below_5p
    # tomorrow's window stays pending and arms at 00:05
    # a D30 floor slice tonight keeps that pending fill
else:
    wait
```

**One armed charge window per plan** (helpers are today-only). A today cover-slice **keeps** tomorrow ≤0 pending; charge-tail extra after `force_grid_charge_end` restamps; 00:05 runs a real plan then arms leftover pending. A D30 slice before a today ≤0 cluster stamps `pending_today_fill`; the tail / SOC replan then arms the fill (cover is OK by then, so the ≤0 branch wins). **A reserved-today window (helper OFF until start−2 min) must arm itself** (rev 59): every actuator run that leaves a charge reserved schedules a one-shot `reserved_arm` at start−2 min — a replan whose in-window actuator arms Force Grid and clears `pending_charge.json`; if that plan cannot run (SOC deferred, planner off, exception) the file is applied directly. The 00:05 arm schedules the same timer when the stored window is later today. No plan may rely on “some extra will happen to run inside the window”. **Picker keeps a started half-hour** (rev 59): a today slot that has begun but has ≥10 min left is still buyable — the window starts at its HH boundary (so it is live now and arms at once) and only the minutes left count toward kWh; a trimmed end stays on the HH grid. Under 10 min left → start at the next HH and let the timer arm it.

**Do not:** buy just because SOC is 23%; fill 36 kWh at a mediocre 23p when a cheaper slot is coming or we can last; charge 16:00–20:00; interrupt a **live** sell or **live** charge. Unstarted (future) reserved charge **is** disarmed when the plan is HOLD. Unstarted export **is** disarmed when extra Solcast flips p10 onto the weather-bridge.

**Extras:** SOC ±5 pp still. On a live weather-bridge, SOC ±2 pp, remaining-today Solcast ±1 kWh, or `cover_ok` True→False also replan. Skip only **live** sell/charge (not reserved-future charge). Charge-tail after force-grid end. 10 min debounce unchanged.

**Ceiling:** 100% on `fill_bridge` only (V16 + overlay target). Else 90. `c5` stays 10. Settings helper already max 100.

**§7:** Waiting: “planned PV covers us until the next cheap slot — not buying now.” Cover-slice: name the kWh and window. Fill (≤0, or today's best-price valley): name the cheap window — house-need toward full, not “not buying now”. Horizon line still prints p10.

**Not D29:** D18 refill (still tomorrow-only negative cluster). D26 mean hole-charge when D28 is off (still tomorrow ≤0).

### 3.3k BMS 20% drain floor (D30) — **live (rev 55)**

**Locked 2026-08-18; drain floor raised to 20% 2026-08-19.** The Sunsynk BMS force-charges **~15% → 30%** if SOC drops below 15%. That buy is uncontrolled and can land on a 16:00–20:00 (or other expensive) slot. The helper `input_number.ai_solar_soc_floor` is live **20** (rev 60 doc sync — it was 15 until the drain floor was raised; HA verified 2026-09-07). It is the planning hard-min for sell keep math and is clamped ≥ 20 for drain math (`clamp_hard_min_soc_pct`); **15 is only the hardware BMS trip** and is not a helper value anywhere. D30 is the *drain* floor — planner never plans a trough below **20%**.

| Must | Must not |
| --- | --- |
| Never plan a trough below **20%** | Treat 20% as a target to sit on |
| Clamp the helper to ≥ 20 for planning (setting 5–19 is ignored) | Honour a helper below 20 for drain math |
| Buy just enough that the low point until the next real recharge stays at **20% + buffer** (~23%) | Fill to 30% (that is the BMS dump we are avoiding) |
| If the next cheap slot is **after** we would hit 20%, buy sooner. A 21:00-or-later preference yields to the cheapest published slot before 16:00 when that slot still lands at or before the trip. 16:00–20:00 only when no such slot remains | Wait for a 15p/≤0 window while the pack is sliding through 20%. Invent a peak price cap |
| If tonight’s cheap window cannot cover the overnight trough (no later recharge), **enlarge** that window | Size only to SOC at 22:30 and then let 02:00 hit 12% |
| Run even when D28 is off | Hide behind `no_weather_bridge` / `cover_needed_no_slot` |
| D18 keep = max(hard_min+buffer, 20% + drain until refill starts) | Sell to 18% and accept an overnight BMS trip |
| Export `min_soc` / V4 end SOC ≥ 20 (`_keep_soc` lower bound 20) | Actuator/validator default 10 |

```text
trip = 15% × capacity                         # BMS trigger
safe = max(trip, (hard_min + buffer) × cap)   # ~18% planning floor

if today ≤0 fill chosen (rev 58):
    trough = project until the fill start          # the next real recharge
else if next cheap is later today AND a later recharge exists (tomorrow 15p/≤0):
    trough = project until that later start (through overnight)
else if next cheap is later today AND no later recharge:
    trough = project through overnight to morning
else:
    trough = existing D29 project (already to next cheap / morning)

too_late iff energy ≤ trip OR project-to-next-cheap < trip
need     = max(0, safe + 0.5 − trough)

# rev 58: trip before a today ≤0 cluster
trip_hh = first HH boundary where the pack is below trip (HH profile walk)
if trip is within 2 HH of the cluster start AND those HH are ≤0 / 15p-eligible:
    not too_late — the fill window simply starts at trip_hh (lead)
else:
    too_late; slice must start AT OR BEFORE trip_hh (cheapest such slot);
    if none is left, the soonest remaining slot; fill re-armed on the tail replan

if too_late:
    # rev 70: do not skip a pre-16:00 slot in favour of 21:00+
    if a published today slot before 16:00 still lands at or before trip_hh:
        buy the cheapest of those
    else:
        soonest remaining slot (any rate, including 16:00–20:00)
    size = need          # not 30%, not p10 fill; rounds UP to whole HH
                         # no pence cap on the last-resort peak slice
elif need ≥ 0.5:
    today fill: lead the fill window earlier by need (same window)
    else: enlarge the cover window to need (still not a 100% fill)
else:
    D29 unchanged
```

A 100% fill already bigger than `need` is left alone. `c5` stays 10. Do not interrupt a **live** sell or **live** charge. Extra SOC threshold tightens to **1 pp** when SOC ≤ **23 %** (`BMS_NEAR_SOC_PCT`).

**§7 (rev 71):** when the checked plan’s charge is the floor slice and has a start and an end, the card says “The {start}–{end} window is only a small buy, so the inverter does not start a charge at the price in force now.” A surplus `bms_emergency` flag does not add that sentence when the plan has no charge.

**Not D30:** raising the one-night 38% sell keep; filling to 30% “just in case”; disabling the house 14:30 low-SOC automation (already off while Phase 2 owns the inverter).

### 3.4 House load (profile + season)

**Pack / sensor outputs:** today so far (meter), remaining today, full-day today, tomorrow kWh + weekday/date label, method, comparable_days_n, confidence; **overnight_kwh_est**, **inday_scale**, **profile_slots_n**, `lts_days_n`, `history_source`; per-forward-day load when horizon rebuilt.

**§7 prints (rev 39):** used so far, remaining, full day, tomorrow + label, overnight load est. **Does not print** method, comparable days, LTS, confidence, or in-day scale. **Rev 76:** on v2, one more line after Sun: `Decision expects ~X kWh still today · ~Y kWh tomorrow`. X is the sum of today half-hours the walk still subtracts. A half-hour that has already started is skipped, the same one-second cut the walk uses, so the half-hour in progress is not in X. Y is the sum of tomorrow’s half-hours, including cheap-slot uplift, the 14-day bias, the short residual, and the heating adder when that adder is on the slots. The House totals above stay the published daily forecast.

**History depth:** each plan run pulls HA recorder (request up to ~400d daily peaks; ~28d+ load **power** for profiles). Actual depth = recorder retention. AI Solar does **not** keep a separate multi-year load DB (plan JSON archive is decisions, not training history).

**Primary method (rev 33) — classical HH profile (Predbat-inspired, not Predbat):**

1. Integrate load **power** history into 48 half-hour kWh buckets per past day.  
2. Weighted centre per bucket: same weekday **1.0**, same day-type **0.7**, other **0.5**; **recency** decay (~0.9→0.1 over ~30d); optional ±45 DOY season gate when enough samples.  
3. Drop/ignore sparse buckets; optional drop lowest full-day before profile if n large.  
4. **In-day adjust (live):** if meter so-far vs profile-so-far ratio is sane, scale **remaining** slots (damped, clipped). **Target (D31 / C16, not live):** that ratio is a **short residual** on the next 2–4 h only. Do not scale overnight / tomorrow by a morning spike.  
5. **Daily totals** = sum of profile; **remaining_today** = sum of future slots (live: × one inday_scale; target: shape × D22 × D31 residual where it still applies); **overnight_kwh_est** = evening→morning slots (target: not morning-scaled).  
6. **Horizon load:** each forward day uses that calendar weekday’s profile sum (not one flat daily for all days).

**Fallback chain** when profile thin: season + day-type **daily** median (rev 32 path, plus drop-lowest / light recency) → config override if &gt; 0 → overnight-SOC heuristic. Live power still a soft hint only.

**Method codes:** `weighted_hh_profile` | `comparable_day_seasonal` | `day_type_seasonal` | `config_override` | `heuristic`.

**Not Grok’s job:** invent load kWh. Grok **consumes** packed load facts for economics only.

**Hybrid history depth (display):**

| Series | Source | Typical depth | Used for |
| --- | --- | --- | --- |
| **HH profile days** | Raw load **power** history (~28d request; keep_days ~35) | Complete days that integrate to ≥1 kWh | Primary `weighted_hh_profile`; **`comparable_days_n` when method is HH** |
| **LTS daily** | `recorder.get_statistics` on `load_total_used` (period=day, change) | Forever retention (often 60–400d) | Seasonal daily fallback; depth of daily totals; **shown as `lts_days_n`** |
| **Merged daily** | LTS + raw daily overlay | max of both | `history_days` map for seasonal path |

Sensor attrs still publish both depths (`comparable_days_n`, `lts_days_n`, …) so logs/debug can tell HH vs LTS apart. **§7 house-facing card does not print** method, comparable-days, LTS count, confidence, or in-day scale (too technical). Overnight load est stays.

### 3.4a Holiday mode (D27) — **live (rev 47)**

**Locked:** When the owner is away, day-to-day house load is **much lower** than the occupied HH profile. Fridge, standby, and background heating still run. Someone may pop in and run a dishwasher or washing machine — not a heavy-use week. The planner must **not** keep charging/holding for a normal occupied day.

**Helpers (Overview, first AI Solar column + dates when on):**

| Helper | Role |
| --- | --- |
| `input_boolean.ai_solar_holiday_mode` | Armed. Off = ignore dates |
| `input_datetime.ai_solar_holiday_from` | Away start (date + time) |
| `input_datetime.ai_solar_holiday_to` | Away end (date + time) |

If From > To they swap. Window in the past → no overlay. Window in the future → only overlapping forward days change. Missing/unparseable dates → no overlay (toggle alone is not enough).

**Empty-house daily kWh** (after D11 + D22 occupied scale):

```text
typical          = occupied daily (history mean, else assumed)
holiday_daily    = clip(typical × 0.40 + 1.5, typical × 0.30, typical × 0.62)
                   # 1.5 kWh = one light appliance visit
```

Partial days (leave at 10:00, back at 18:00): blend by hours in the window. Remaining today and overnight use the same hour-blend from *now*. Forward horizon days use the same map (`forward_day_loads`) so D26 hole-reserve sees the lower load.

**Learning:** days with ≥ 8 h of holiday stay flagged on the accuracy ledger. They are **dropped** from HH profile training and from D22 load scale so a fortnight away does not teach “normal is 6 kWh”. PV scale is unchanged.

**§7:** one line under Forecast consumption when the window is live. (`grok_view.load` holiday facts are retired with the Grok wire — no live caller.)

**Not:** a heating/lights vacation scene. Kill switch is still the inverter write gate. Holiday does not turn Phase 2 off.

### 3.5 Energy history and plan archive

Energy stats when available; `history_signals`.  
Archive every plan under `/config/ai_solar/history/` (full pack OK on disk; not in API body). Keep ~30 calendar days of `plan_*.json`.

**Site recorder (live 2026-08-11):** `purge_keep_days: 35`, `commit_interval: 30`. Exclude SolarSynk glob `sensor.solarsynkv3_*` then re-include ~40 energy/power entities; exclude `update`. LTS forever for `state_class`. AI Solar daily load = `recorder.get_statistics` on `load_total_used` (period=day, change) **plus** raw overlay (`history_source=statistics+raw`). Power profile still raw (~28d request, ~35d keep). Do **not** set keep_days 400 unfiltered.

### 3.6 User limits (the planner must not silently change)

Hard floor (helper 20); overnight % + buffer (or combined keep %); charge ceiling; kill; phase. `performance.py` may **recommend** only (`auto_apply_allowed: false`).

---

## 4. Policy (primary — the only decision path)

**Policy** decides: mode; ≤1 export window (same day); ≤1 charge window; kWh using packed P. Path **Policy**.  
**LLM:** none. Grok tips were removed from the plan path on 2026-08-21 (`_decide_plan` docstring: “No Grok API on the plan path”). §4.1–4.2 below are **retired** and kept only so old plans / logs can be read; `build_grok_view`, `call_grok_plan`, `call_grok_tips`, `grok_plan_to_internal` have no live caller.  
**Does not own:** final export £ / buy cost £ (G9), full §7 essay, inventing P or rates.

**Soft prefs (now the ordering inside `_policy_plan` / `build_surplus_economics`):**

- Prefer self-use over thin export **for house-reserve energy** (tranche A).  
- **True surplus** (`surplus_mode` / sellable with sunny + **p10_horizon_ok**): sell at best export rate that clears **min_sell_B / spill price** — do **not** reject solely because export &lt; peak import. Holding full packs forces cheap spill when PV is strong.  
- **Negative-import arbitrage (D18):** if `prefer_negative_arbitrage` / `arbitrage_mode`: prefer **`mode=export_and_charge`** — sell tonight down to until-cheap keep at revenue-max export window; charge tomorrow on the ≤0 cluster. **Not blocked** by later-day p10 when that refill can restore the sold kWh.  
- If `weather_bridge_active` (D28) → **fill toward 100%**; sell **only clip**; **D29** house-need buy = cover-until-next-cheap on today remaining + tomorrow, using **planned expected PV** (no 75/25). Fill the peri-bridge at import ≤ 0. **Rev 69 (v2):** a positive price fills the pack only as today's best-price valley. A strictly-under-5p price is not its own fill. A 15p-vs-peak slot covers the shortage only. Do **not** sell spare above the one-night keep.  
- If `horizon_reserve_active` and D28 is **off** → D26 raise reserve; remainder may still follow D17/D18/D25/D19. If tomorrow import ≤ 0 and D18 is off, **charge the hole**.  
- If `prefer_export_surplus` or spill_tomorrow high and today’s export max clears surplus gate → prefer **mode=export** with best remaining HH (unless arbitrage wins).  
- Cheap charge if battery + PV short of season load (may override ~15p **self-use** spread with reason in `why`).  
- **Forward export (D19):** if `prefer_hold_for_better_export`: **hold today**. Compare **expected £** (tomorrow 4–7pm pipe vs remaining tonight slots) with a **1.5p/kWh** margin. Do **not** use max-vs-average or a 24h export average. Exception: D18 still wins.  
- **Sized split (D25):** if `prefer_split_sell`: **sell only `sell_tonight_kwh`** at remaining slots ≥ today’s 4–7pm average; **hold the rest** for tomorrow’s better peak. Do **not** sell all sellable. Do **not** use leftover slots below that floor. `spill_force` does not sell the whole pack.  
- **Buy-to-sell (D23):** charge extra to export later **only** when `buy_to_sell_eligible` (export − import ≥ 15p). Do **not** charge spare to sell on a thinner gap. D18 refill is not buy-to-sell.  
- **CRITICAL:** structured `mode` / export / charge fields are the decision. The free-text **`why` MUST match them**.

### 4.1 Token rules (RETIRED rev 60 — no live caller since 2026-08-21)

| Rule | Do |
| --- | --- |
| **T1 Slim view** | API user payload = `build_grok_view(ctx)`, **not** full `ctx` / `last_context.json` |
| **T2 Compact rates** | HH as dense text or short keys; local `HHMM-HHMM` + p/kWh (or minified `s,e,p`) — not verbose ISO objects per slot |
| **T3 Structured out** | Tips-only JSON when Grok is called; **no** long `summary_plain` from the model. Policy owns mode/windows |
| **T4 Code summary** | `plain_english.plain_summary(plan, ctx)` builds §7 after rails |
| **T5 Minified JSON** | `json.dumps(..., separators=(",", ":"), ensure_ascii=True)` for request body |
| **T6 Stable system** | Short fixed system prompt (ROI, floor/reserve, soft prefs, output schema only). No design-doc dumps or multi-shot essays |

**`grok_view` must include:** plan_date; battery (soc, kwh, spare, reserve/target %, **arbitrage keep % when D18**); P_charge/P_export; PV raw+dampened + tomorrow label + **horizon_ok / reason / days / deficit / weak_days**; load forecast fields + method/confidence (Grok may see these; §7 does not print them); surplus_facts (sellable, sunny_tomorrow, horizon_ok, spill_tomorrow_kwh, headroom_morning_kwh, prefer_export_surplus, **prefer_negative_arbitrage / arbitrage_mode / sellable_arbitrage_kwh**, **prefer_hold_for_horizon_deficit / horizon_reason / deficit**, **prefer_hold_for_better_export / export_max_tomorrow / export_avg_past**, **prefer_split_sell / sell_tonight_kwh / peak_pipe_kwh / good_floor**, **buy_to_sell_eligible / gap / min_gap**, min_sell_surplus, export_max, hint); compact export HH remaining + **export_tomorrow_hh_pence**; next-day cheap-import hint (**includes_negative**, hours, strength, kWh); soft prefs (`prefer_sell_true_surplus_at_best_export`, `do_not_apply_selfuse_gate_to_true_surplus`, `do_not_sell_if_horizon_cloudy`, **`prefer_hold_spare_through_deficit_window`**, **`prefer_negative_import_arbitrage`**, **`prefer_hold_when_tomorrow_export_better`**, **`prefer_split_sell_when_overflow`**, **`buy_to_sell_only_when_gap_ge_min`**); phase/kill (Phase 1 = plan only).

**Omit from API:** pretty-print, null noise, duplicate gates, full surplus internals, performance essays, raw history rows, full helper dump beyond soft prefs, validator V-lists.

### 4.2 Grok output schema (RETIRED rev 60 — history only)

```text
plan_date, mode, confidence, path="grok"
export: enabled, start, end, kwh, power_kw, soc_start_pct, soc_end_pct
charge: enabled, start, end, kwh, power_kw, soc_start_pct, soc_end_pct
why: ≤2 short sentences matching mode   # feeds §7 block 6; not the full Plan
tips: ≤3 short strings
```

`phase2_settings_proposal` is **rejected**. Actuator never reads Grok keys.

Rails set **revenue_gbp** / **cost_gbp** (G9). Forecasts block on published plan may be copied from **pack**, not re-asked of Grok.

### 4.3 Code responsibilities

| Module | Implement |
| --- | --- |
| **`packager.py`** | Full pack; `build_pv_pack` / `build_pv_horizon`; last-good SOC (TTL 30 min, restart guard); started-HH charge picker (`STARTED_SLOT_MIN_LEFT_MIN` 10). `build_grok_view` / `compact_rates` still present, **no live caller**. |
| **`surplus.py`** | Season + HH load; `compute_pv_balance`; dual-tranche; D18/D19/D23/D25/D26/D28/D29/D30 evaluators; `build_surplus_economics` → `prefer_*` flags + `recommended_mode_hint`. `BMS_TRIP_SOC_PCT` 20. |
| **`grok_client.py`** | **Dead except `recompute_export_revenue_gbp`** (G9 export £). Everything else is retired Grok wire. |
| **`planner.py`** | Orchestrate; schedules + listeners + debounce/single-flight; recorder/LTS cache; `_policy_plan`; post-policy D25/D19/D26/D23 re-apply; rails + rebuild/restore loop; publish; `run_actuator`; `pending_charge.json`; `midnight_arm` / `reserved_arm` / tail timers. |
| **`plain_english.py`** | §7 only; **`reconcile_why`**; house-ROI / D26 reserve / D19 £ / weather hold reasons; Generation accuracy **one row per day**. |
| **`guardrails.py` / validator** | Thin rails + G9. **V4** honours D18 `arbitrage_keep`. **V3** allows tomorrow-tagged charge. **V15** splits house-need / D18 refill / buy-to-sell. |
| **`actuator.py`** | Overlay on the live 00:00/05:00/10:00/14:00/16:00/20:00 table. Programs existing sell/charge helpers. Charge idle / reserved / live; `high_cap_payload_blocked` in-window failsafe; `IDLE_CAP_PCT` 10; `CHARGE_ARM_LEAD_MIN` 2; `FORBIDDEN_SHORT` s1–s6, pav, em, ss…; fail-closed if payload &gt; 100 or slots drift. |

---

## 5. Thin guardrails

Clamp then accept; force hold if unsafe.

| # | Rule |
| --- | --- |
| G1 | Schema / mode / windows consistent |
| G2 | SOC ≥ hard floor |
| G3 | Post-export SOC ≥ user reserve; **when D18 active, floor is `arbitrage_keep` only** (not overnight ~30%) |
| G4 | Post-charge SOC ≤ ceiling |
| G5 | kWh ≤ P×hours×η |
| G6 | HH aligned; export same calendar day; **charge may be `day=tomorrow`** (no overnight wrap on the clock); ≥30 min |
| G7 | Phase 1: no inverter writes |
| G8 | Kill off → no writes |
| G9 | Recompute export £ and buy £ from **full** Octopus HH × kWh; publish recomputed if needed |
| G10 | Low confidence → fallback |

Not rails: dual-tranche economics, house-need ~15p soft override, V-codes on UI. Dual-tranche and surplus_mode are **pack facts for policy**. **D23 buy-to-sell gap (export − import ≥ 15p) is a rail.** (Live validator.py still carries economic re-scoring in V7/V8/V10/V14b — see §16.)

---

## 6. Policy (labelled **Path: Policy**)

This **is** the plan, not a fallback:

1. Hold if no spare / no clear rates.  
2. Else **D18** if `prefer_negative_arbitrage` — deep sell + tomorrow negative refill.  
3. Else **D25 split** if `prefer_split_sell` — export only `sell_tonight_kwh` at good remaining slots.  
4. Else **D19 hold** if `prefer_hold_for_better_export` (expected-£ test).  
5. Else **D17 export** if `prefer_export_surplus`.  
6. Else hold.  
7. Then, if `prefer_charge_horizon_hole`, attach tomorrow hole-charge (hold→charge, export→export_and_charge). D18 already refills.  
8. Still run §7 via `plain_english`.

---

## 7. Plan summary (contract) — built in code

Full text on notification / `full_text`; short state ≈120 chars. Numbers from pack + rails. ASCII.  
**Source:** `plain_english` only. Policy supplies mode / windows / `why`; the essay is code-built.

### 7.1 Why reconciliation (`reconcile_why`)

Runs before rendering (and once per plan path). Guarantees free-text never contradicts structured action:

| Structured mode | Free-text behaviour |
| --- | --- |
| **hold** | Keep the policy hold wording if already hold-like. If text claims export/charge, **code hold reason first**, then the de-actioned note as “Background (not a sell instruction): …”. Soften “export N kWh” → “about N kWh could be sold”. |
| **export** | Keep the policy export wording; if missing, code-built sell line. (Live leftover: the post-rails rebuild path still appends `Grok note: <old why>`, so a rebuilt D18 `why` reads twice — seen 4 Sep 19:00. §16.) |
| **charge** | Same pattern for charge. |

**Code hold reasons (priority sketch):**

1. Pre-gate / no spare.  
2. **Forward deficit reserve (D26)** — only when reserve is active **and** sellable after reserve &lt; 0.5 kWh. Otherwise D19 / ROI reasons win; selling plans mention the reserved kWh.  
3. **Multi-day weather** — `horizon_ok=false` and spare/sellable: do not sell; SOC would dwindle.  
4. **House ROI** — sellable exists but best export p &lt; self-use / gate / live import reference; prefer self-use over thin export.  
5. Generic hold (self-use preferred).  

Idempotent via `meta.why_reconciled`.

### 7.2 Summary blocks (Option B house card)

House-facing `full_text` is a **slim card**, not an engineer dump. Accuracy / dampen / p10 / lifetime meters stay on sensors and the forecast card.

| Block | Must include |
| --- | --- |
| **1 Header** | Weekday + date · HH:MM (Europe/London). Omit routine “Path: Policy”; note only on fallback/error. |
| **2 Decision** | Plain mode label; on hold: “— no sell or charge tonight”. Sell/charge → window, ~kWh, short £ when computed; SOC now (and end % when a window runs). **Keep-at-least % only on sell days.** |
| **3 Why** | 1–2 soft house lines matching mode (weather-bridge / ROI / BMS). No p10 flags, dampen, or sizing formulas. |
| **4 House + Sun** | Compact summarised forecasts (2–4 lines each): used / left today / full day; tomorrow + short label; overnight if useful; PV so far / left / tomorrow (**one** expected figure — dampened/site-scaled, not raw+dampened duplicates). Holiday / away line when D27 applies. |
| **5 Alerts** | Kill OFF or advice-only phase only. Optional tips ≤3. |

**Cut from house message:** dampen/learn scale, horizon `p10_ok` lines, accuracy rows, raw+dampened duplicate PV, lifetime grid totals, £0.00 on hold, Safety essay when kill ON + `inverter_live`, Path: Policy, keep-floor on no-sell days.

**Rev 71:** A why line that names a buy uses the charge window on the checked plan, the same object the writer applies. A hold with no charge does not say a small buy is in progress. The floor-slice words above are used when that charge has a start and an end and its kind is `bms_slice`, or the plan itself stores `meta.bms_floor_d30` or `meta.agile_buy.bms_emergency`. A `fill_bridge` or `d18_refill` charge keeps the pack-fill sentence. The surplus copy of `bms_emergency` is not that charge.

**Rev 76:** After the Sun block, v2 adds `Decision expects ~X kWh still today · ~Y kWh tomorrow`. Those are the half-hour loads the walk subtracts, not the House daily totals. The line is omitted when the plan has no walk slots. It does not reuse the words `left today`, so the explanation card’s first two `left today` figures stay the House total and the Sun total.

**Day labels:** short form on forecast lines (`Sun 30`).  
**Money:** G9-checked only; show £ only when selling/charging.

**Live Option B shape (hold / weather-bridge):**

```text
Saturday 29 Aug · 18:31

Keep for the house — no sell or charge tonight
Battery ~44%

Cloudy stretch ahead: hold and fill toward full.
Only unexpected spill would be sold.

House
  used ~12.3 kWh · left today ~4.1 kWh · full day ~14.2 kWh
  Tomorrow (Sun 30) ~12.1 kWh · overnight ~7.0 kWh
Sun
  so far ~2.8 kWh · left today ~0.2 kWh
  Tomorrow (Sun 30) ~11.8 kWh
```

**Sell-day sketch:** `Sell 16:00–19:00 · ~4.2 kWh · about £1.10` then `Battery 72% → ~45%` (+ keep-at-least when selling).

**Config (primary):** kill, planner on/off, run now, SOC floor, planning reserve, charge ceiling.  
**Optional:** risk slider, phase, assumed daily load (override if &gt; 0). Hide expert knobs.

**D22 card:** holiday / away days still settle load actuals from full meter history; rows labelled `(away)`. Load learn skips `holiday` ratios and may look back up to 14 completed days for eligible ratios.

---

## 8. Learn and ROI

Tips ≤3; user applies; audit `recommendations.jsonl`.  
Metrics: planned export £, planned buy cost £, actuals, peak import, rail interventions. (`performance.py` still labels every policy plan `path_fallback` and reports `grok_rate 0.0` / tokens 0 — naming leftover, see §16.)  
**D22 accuracy (card + load) + D24 PV site scale:** last 5 completed days of load + PV on the card (actual vs forecast; PV % vs dampened, plus actual / damp / raw kWh). Ledger JSON (60d) is source of truth; sensor mean % is recorded in HA LTS. **Load** rolling `actual/raw` over last 5 days, clip 0.85–1.15 (≥2). **PV** rolling `actual/raw` over last **14** days, clip 0.50–1.10 (≥7 or scale=1); apply as **replace-not-stack** (D24 / §3.3f). After load scale: if `full_day_today &lt; today_used`, **floor full-day at the meter**. Dashboard Plan card shows accuracy **one day per row** in §7; no 30-day decision-history picker.  
**v2 (2026-09-15, selector still v1):** card also scores **16:05 remaining** load (`load_fc_1605_remaining_kwh` vs actual − used-so-far) and **clear-sky** PV (☀ when (p90−p10)/p50 ≤ 0.50). v2 money path uses a per-slot weighted **median** load shape and per-bucket PV site scale; v1 D11 mean / 1.0/0.7/0.5 is unchanged. 06:30 `extra_solcast_morning` refreshes remaining-today Solcast.  
One “How am I doing?” card on Plan dashboard (includes 5-day accuracy sensor).

---

## 9. Phase 2 (overlay — live)

Do **not** rewrite the six SunSynk time windows. Live table on this inverter (must stay chronological):

| Slot | Time | Usual role |
| --- | --- | --- |
| 1 | 00:00 | overnight / cheap charge |
| 2 | 05:00 | morning |
| 3 | 10:00 | midday |
| 4 | 14:00 | afternoon |
| 5 | 16:00 | evening peak 16:00–20:00 — cap stays **10%** |
| 6 | 20:00 | evening / night |

Changing `sellTime1–6` is the known portal/inverter limitation. The existing dashboard already controls the plant without touching times.

**Sell** — program the existing Export Schedule helpers (`export_start_time` / `export_end_time` / `export_schedule_min_soc` / valid date / enable). Automation `export_schedule_start_selling_first` writes only `v2#swm:0` (Selling First) inside the window while SOC &gt; min, else `v2#swm:2` (Limited to Home). That is “enable or disable sell”.

**Charge** — program the existing Force Grid Charge helpers. Automation writes `v2#c1:N;c2:N;c3:N;c4:N;c5:10;c6:N` in the window and resets to 10% after. Those helpers are **today-only**; a 16:05 “charge tomorrow 02:00” is stored and armed at 00:05. A **later-today** window is *reserved* (times/target written, helper OFF — never raise caps early) and the planner’s one-shot `reserved_arm` timer fires at start−2 min to arm it (rev 59). The automation evaluates `in_window` every minute from the clock, so a window whose start is already past today arms correctly.

**Hold** — both helpers off. If live `swm` is not already 2, fail-safe `v2#swm:2` only.

**Never write:** `sellTime*` / `s1–s6`, `sellTime*Pac`, `peakAndVallery` (Use Timer stays ON), `energyMode` (Priority Load stays), `pvMaxLimit`, `genTime*`, `solarSell` (separate PV-dump automation).

**Settings helper max is 100** on this site (`input_text.solarsynkv3_0000000000_settings`). Any direct payload &gt; 100 is rejected. The 255-char doc limit does not apply here.

**Live-slot check:** if HA sensors for Time 1–6 are not exactly 00:00/05:00/10:00/14:00/16:00/20:00, or Use Timer (`pav`) is not 1, refuse.

**Competing writers** (disabled while Phase 2 is applying): Predbat cap push, Octopus zero/negative cap reset, 14:30 slot-4 top-up. Leave the Export Schedule and Force Grid Charge automations **on** — they are the writers.

**Gates:** phase `inverter_live` AND kill ON AND rails pass AND apps `actuator_writes_enabled` AND (`ai_solar_export_enabled` for sell / `ai_solar_charge_enabled` for charge). Never apply Grok `phase2_settings_proposal`. No Predbat.

---

## 10. Schedule and naming

| Trigger (live name) | Behaviour |
| --- | --- |
| `primary_daily` ~16:05 | **The Agile-complete run.** Flushes the history cache, cancels pending extras. Pack → policy → rails → plain_english → publish → actuator. Import and export next-day rates often arrive a few minutes apart; 16:05 is timed for that window. |
| `midnight_arm` 00:05 | Full plan (cache flushed), then arm leftover `pending_charge.json` for today if the plan did not; schedules `reserved_arm` for a later-today window. Helpers are today-only, so this is where a “charge tomorrow” becomes live or reserved. |
| `reserved_arm` start−2 min | Rev 59 one-shot: replan; the in-window actuator arms Force Grid and clears the pending file; direct arm from the file only if the plan could not run. |
| `extra_tail` end+15 s | After a pinned live sell / charge ends, one replan so a later leftover window can arm. |
| `extra_agile` | **Not a second 16:05.** Fire only when **both** tomorrow import **and** tomorrow export have ≥12 HH slots **and** the last plan was missing at least one side **and** today's 16:05 clock has already passed. |
| `extra_soc` / `extra_cover` | SOC moves ≥ 5 pp since last plan; **≥ 2 pp while the weather-bridge is active** (`extra_cover`); ≥ 1 pp when SOC ≤ 23 %. Also `extra_cover` when `cover_ok` flips True→False. Observed: the 2 pp rule fires roughly hourly through a bridge night and re-publishes the same hold. |
| `extra_solcast` | Tomorrow forecast moves ≥ 2 kWh, or today-remaining moves ≥ 1 kWh (fires at 00:00 on the day flip and on each Solcast refresh). |
| `extra_holiday` | Holiday toggle / dates change. |
| `retry_rates` +15 min | If **today** remaining export slots are empty, until 18:00 (also fires 00:05 → 00:15/00:20 when the export day-rates sensor has not rolled over yet). |
| `button_state` / `startup` | Run-now button; one plan 2 s after AD load (last-good SOC guard, TTL 30 min, 8 × 30 s retries). |

No trigger calls an LLM. Extras: debounce 600 s after the last plan, coalesce 20 s, deferred to the primary when 16:05 is ≤ 10 min away, skipped at fire time while a sell or charge window is live (`extra_tail` excepted). Observed cadence 4–7 Sep: 34 / 27 / 17 / 11-by-08:17 plans per day.

**Do not stack runs**

- Any extra (Agile / SOC / Solcast) scheduled when 16:05 is **≤10 min away** is dropped — the primary run covers it.
- Pending extras are cancelled when 16:05 starts.
- `run_plan` is single-flight: a second trigger while a plan is running is queued (primary) or stashed (extra), never overlapping.
- After a plan that already had both tomorrow sides, further Agile events are ignored (Octopus often re-touches the same event).

New entities: `ai_solar_*`. Dashboards: url **`ai-solar`** (plan + accuracy). Config view exists. Combined YAML: `ha-deploy/lovelace_ai_solar_dashboard.yaml`. **No** 30-day decision-history picker (removed rev 36).

**Helpers that the live rules read:**

| Helper | Role |
| --- | --- |
| `input_datetime.ai_solar_import_peak_start` / `_end` | Peak band (default 16:00–19:00) for D19 and import peak |
| `input_number.ai_solar_min_charge_spread` | 15p — house-need vs self-use **and** D23 export−import |
| `input_boolean.ai_solar_inverter_control_enabled` | Kill / write enable |
| `input_select.ai_solar_control_phase` | `inverter_live` |
| `input_boolean.ai_solar_export_enabled` | Allow actuator to arm the existing sell schedule |
| `input_boolean.ai_solar_charge_enabled` | Allow actuator to arm the existing force-charge schedule |
| `input_button.ai_solar_run_now` | Same pipeline as 16:05 |

---

## 11. Modules

| Module | Role |
| --- | --- |
| `packager.py` (1,680 lines) | Full pack + PV horizon; last-good SOC / restart guard; started-HH charge picker. `build_grok_view` / `compact_rates` dead. |
| `surplus.py` (3,594) | HH + season load; multi-day PV balance; dual-tranche; **D18 / D19 / D23 / D25 / D26 / D28 / D29 / D30** evaluators → `prefer_*` flags + `recommended_mode_hint` |
| `grok_client.py` (269) | **Dead except `recompute_export_revenue_gbp`** |
| `validator.py` (1,423) | V1–V16 (rails **and** economic re-scoring V7/V8/V10/V14b) + G9. **V15** intent-split; **V16** ceiling (100 on `fill_bridge`) |
| `plain_english.py` (781) | §7 + **reconcile_why**; consumption house wording; accuracy one row/day |
| `performance.py` (305) | ROI review + advisory recommendations, run on **every** plan |
| `planner.py` (4,756, one class, 105 defs) | Orchestrate; schedules / listeners / debounce / single-flight; history cache; `_policy_plan`; post-policy re-apply; rails loop; publish; actuator call; pending charge; `midnight_arm` / `reserved_arm` / tail timers |
| `forecast_accuracy.py` (1,063) | D22 ledger + 5-day card; D24 14-day PV site scale (replace-not-stack); load 5d scale; meter floor |
| `actuator.py` (905) | Phase 2 overlay; idle / reserved / live charge; in-window cap failsafe; programs existing sell/charge helpers; never rewrites times |

(Line counts are non-empty lines on `Z:` 2026-09-07; total ≈ 14,800. There is no `fallback.py` — the policy tree lives in `planner._policy_plan`.)

**Rev 77:** `planner.py` always calls `run_v2_plan`. The v1 decision methods are gone. `packager.py` and `surplus.py` still build the context the walk reads. `grok_client.py`, `validator.py`, and `actuator.py` are not on that path.

No throwaway patch modules. **Deploy:** Samba copy `live_*.py` → runtime names, SHA256, MCP restart AppDaemon. SSH paste only if Samba is down.

---

## 12. Acceptance (Phase 1)

1. Kill off → no inverter writes. Phase 2 writes only via existing sell/charge helpers + tiny `v2#swm`/`c1–c6` payloads. Never `sellTime*` / `pav`.  
2. **Policy primary**; Path labelled Policy. No LLM on any run (since 2026-08-21).  
3. Summary matches §7; built by **code**.  
4. **`why` matches structured mode** after reconcile (no hold plan that reads as “export N kWh”).  
5. Money matches Octopus HH recompute (G9).  
6. kWh respect inverter P.  
7. Load not solely short recent-day mean.  
8. Plans archived; Energy stats when available.  
9. Tips never auto-apply floor/kill.  
10. (Retired) Grok API body was **grok_view** (T1–T6) — no API call exists now.  
11. Layperson can verify without V-codes.  
12. **Multi-day horizon:** Day 3–7 enabled on this site; logs `forward_enabled≥1` and `horizon_days>1`; `surplus_mode` false when cloudy ahead; §7 has **no 7-day PV list**.  
13. **House ROI:** spare + sunny horizon does not force sell when export p is thin vs self-use.  
14. **D22:** §7 accuracy **one completed day per row** (last 5, PV kWh actual / damp / raw); sensor mean % + LTS; ledger JSON; load rolling 5d; full-day floored at meter.  
15. **D19:** hold only when tomorrow 4–7pm **expected £/kWh** beats remaining tonight eligible slots by ≥ 1.5p **and** D25 does not size a tonight slice. Not max-vs-average. Not 24h average.  
16. **D23:** buy-to-sell only when export − import ≥ 15p. House-need and D18 refill use their own gates.  
17. **§7 consumption:** no method / comparable / LTS / confidence / in-day scale. Overnight est stays.  
18. **D24:** tomorrow dampened ≈ `pv_scale × raw` (not `clip(site_bias × learn, 0.70)`). `pv_scale` from last 14 completed actual/raw, clip 0.50–1.10, ≥7 days. Intra-day bias does not change tomorrow / Day 3–7.  
19. **D25:** when D19 would hold **and** spare cannot all wait, sell only `min(good remaining, max(spill_tomorrow, spare − tomorrow 4–7pm pipe))` at slots ≥ today’s 4–7pm average. Do not sell leftover thin slots. `spill_force` does not sell the whole pack.  
20. **D26:** reserve the mean hole (`battery_need ≥ deficit + overnight_floor`) when D28 is off. If tomorrow import ≤ 0 and D18 is off, charge the hole. Next covering run drops the reserve (no latch).  
21. **D28:** p10 cover includes today remaining. Weather-bridge → sell only clip; aim 100%; cheapest house-need charge if the hole is real. D18 still fires when tomorrow ≤0 can restore sold kWh.  
22. **D29:** cover-first. Pack today remaining Agile import; size the buy to the gap until the next cheap slot using **planned expected PV** (D24 + intra 0.50–1.00, no 75/25, no dampened fallback). Overnight drain = remaining-today + post-midnight HH (never 20% SOC helper). Live Agile 16:00–20:00 max is peak. Fill toward 100% at import ≤ 0 (need = headroom). **Rev 69 (v2):** a positive price fills the pack only as today's best-price valley. A strictly-under-5p cluster is not its own fill. ≤0 still wins. A cheaper-than-peak slot covers the shortage only. Ceiling 100% on fill_bridge only (`c5` stays 10). Do not charge 16:00–20:00. Do not interrupt **live** sell/charge. Keep tomorrow ≤0 pending when today is a cover-slice or a D30 floor slice. 00:05 replans then arms leftover. Extra on projected floor-hit, `cover_ok` True→False, charge-tail.  
23. **D30:** never plan a trough below 20%. Hardware BMS force-charges ~15→30% at the live tariff. Buy just enough to hold 20%+buffer until the next real recharge; enlarge tonight if overnight would still trip; buy sooner at any rate if the cheap slot is too late. Helper 15 stays the *sell* floor. Do not fill to 30%.

---

## 13. Decisions locked

| ID | Decision |
| --- | --- |
| **D1** | **Superseded (rev 44 → 2026-08-21):** code policy = brain; pack + rails + lay summary are code. Grok was tips-only from rev 44 and removed from the plan path 2026-08-21 |
| **D2** | **Superseded:** the deterministic tree **is** the plan (Path Policy), not a fallback |
| **D5** | No Predbat |
| **D10** | Summary follows §7; **code-built** |
| **D11** | Load = classical HH weighted profile + in-day adjust when power history exists; else season + day-type daily median (rev 33). **v2 rev 67:** baseline drops opportunistic days (one ≤0 half-hour outside 16:00–20:00, or two consecutive half-hours strictly below 5p). Extra cheap-day use is added only on future half-hours that are themselves ≤0 or strictly below 5p. Tomorrow’s v2 slot shape is not rescaled to the v1 `tomorrow_kwh` card figure. Underfloor heating is a learned kWh/half-hour (no invented constant): add it once on 08:00–22:00 when the no-heat path is already above 40% and the Surrey forecast is below 15°C. Do not pre-buy heat that would start only because of a paid charge. **D31 (live on v2):** a positive residual applies to the next few half-hours and stops at the end of a cheap run; a negative residual still applies. Not LLM-primary; not Predbat ML |
| **D12** | Sell → export income £; charge → buy cost £ (G9) |
| **D13** | **Retired:** Grok wire T1–T6 (no live caller) |
| **D14** | True surplus sell needs sunny tomorrow **and** multi-day **p10** cover (rev 50). Price vs **spill/export dump** (tranche B), not peak import |
| **D15** | Free-text `why` must match structured mode; code reconciles on conflict (prefer clear hold reason + de-actioned Grok note) |
| **D16** | Solcast Day 3–7 optional in the integration; **this site enabled them 2026-07-31** (horizon_days=6). Tomorrow-only only if those sensors are disabled |
| **D17** | House first; definite surplus → sell at best export HH (avoid holding into forced low-price dump). Reserve energy still uses self-use gate (tranche A) |
| **D18** | Negative-import arbitrage: tomorrow import ≤0 for ≥1 h, P known, **and the ≤0 refill can restore sold kWh** → sell tonight down to until-cheap keep + charge tomorrow (`export_and_charge`). Keep = max(hard_min+buffer, 20% + remaining-today + midnight→refill − remaining PV). Later-day p10 failure is not a veto. Weak/missing ≤0 refill still blocks on a D28 peri-bridge |
| **D19** | **Live (rev 38 / 42):** forward export — when `max(tomorrow 16:00–19:00 export) > avg(today 16:00–19:00 export)`, horizon_ok, not D18 → `d19_candidate`. Hold-all unless D25 sizes a tonight slice. Peak vs peak; do **not** use 24h / elapsed-all-day average. `spill_force` no longer turns this off. See §3.3d |
| **D20** | North Star ROI: equal drivers (1) minimise buying (2) buy at cheapest rate; spare → max arbitrage sell. See §1 |
| **D21** | Load depth: HH-profile comparable days **and** LTS daily stay on **sensors/attrs** (not conflate). **§7 card omits** method / comparable / LTS / confidence / in-day scale (rev 39). |
| **D22** | **Live (rev 36/39):** 5-day forecast accuracy **card**. Score = `100 × (1 − \|actual−forecast\| / max(actual, forecast))`. Load vs used daily forecast; PV vs **dampened** forecast. Store pairs in `/config/ai_solar/forecast_accuracy.json` (60d) + `sensor.ai_solar_forecast_accuracy` (`state_class=measurement` → HA LTS). Load learning: `load_scale = clip(mean(actual/raw), 0.85–1.15)` over last 5 completed days (≥2). After scale, **floor full-day today at the meter**. Prefer prior-evening “tomorrow” forecast over same-day revision. §7 **one accuracy row per day**. Dashboard: **no** 30-day decision-history picker. **PV apply path superseded by D24.** |
| **D23** | **Live (rev 37):** buy-to-sell (charge spare to export later) only when `best_export − import ≥ min_charge_spread` (default **15p**). House-need charge still uses 15p vs peak self-use. D18 sell-then-refill on import ≤ 0 is **not** buy-to-sell. See §3.3e |
| **D24** | **Live (rev 41):** PV site scale **replace-not-stack**. `pv_scale = clip(mean(actual÷raw), 0.50–1.10)` over last **14** completed days (≥**7** or scale=1). Tomorrow + Day 3–7 = `fwd_scale × Solcast raw` where `fwd_scale = pv_scale × (dampen_factor if &lt;1 else 1)`. Do **not** stack intra-day `site_bias × learn`. Intra-day bias (0.75–1.15) applies to **today’s remaining only**, vs already-calibrated expected so-far. Keep 75/25 p10 blend. Load stays D22. Ledger still 60d. §7 card still 5 rows; each PV row shows actual / damp / raw kWh. Target: typical days ≥94%, 14-day mean ≥90% (weather-miss days may stay ~75–79%). See §3.3f |
| **D25** | **Live (rev 42):** sized split-sell. When `d19_candidate` and some spare cannot wait: `sell_tonight = min(good remaining capacity, max(spill_tomorrow, spare − tomorrow 4–7pm pipe))` if ≥ 0.5 kWh. Good remaining = today export HH ≥ today’s 4–7pm average (and ≥ min_sell_B). Hold the rest. Thin leftover slots unused. D18 still wins. See §3.3g |
| **D26** | **Live (rev 44 mean path):** raise `battery_need` by the mean hole when D28 is off. Remainder may still sell. Hole-charge on tomorrow import ≤0 if D18 is off. See §3.3h |
| **D27** | **Live (rev 47):** holiday empty-house load. 40% of typical + 1.5 kWh occasional (clip 30–62%). ≥8 h holiday days out of D11/D22 load training |
| **D28** | **Live (rev 57):** weather peri-bridge. Cover test at **p10 including today remaining**. Cloudy stretch: fill toward 100%; sell only **p10** clip via D25/D17 unless D18’s ≤0 refill can restore sold kWh. Export min_soc = **sellable**-clip end, floored at overnight keep. Missing `p10_horizon_ok` fails closed. See §3.3i |
| **D29** | **Live (rev 69 on v2):** agile buy-bridge under D28. **Today ≤0 cluster = real recharge: fill the whole paid window toward 93%**, lead earlier for a pre-cluster dip; else cover-first. **A positive price fills the pack only as today's best-price valley** (two of the next three days short of sun, sized to those gaps minus sun still to come, and only when that valley is today). A strictly-under-5p cluster is not its own fill. A fresh forecast still postpones that valley when four half-hours in the next 24–48h are at or below it on the optimistic band. A missing or stale forecast does not. 15p-vs-peak does not fill the pack. Today remaining + tomorrow cheap windows. Cover window is **15p-eligible or ≤0**, not merely cheaper-than-peak. Cover/wait uses **planned expected PV** (no 75/25, no dampened fallback). Tomorrow’s ≤0 fill stays pending and arms at 00:05. Live Agile 16:00–20:00 max is peak. Ceiling 93% on grid charge. Charge tail + 00:05 replan. See §3.3j |
| **D30** | **Live (rev 70, horizon cut rev 67):** BMS 20% drain floor. Inverter force-charges ~15→30% at the live tariff. Never plan a trough below 20%. Paid survival need stops at the **first half-hour of the next ≤0 cluster** (baseline load and PV only; the free grid charge inside that window is not credited, and is not required). If current SOC already stays at or above 20% until then, buy nothing at a positive price. A later hole after the free fill is recorded separately and is not pulled into tonight’s paid buy. The ≤0 window itself still fills headroom. The slice rounds **up** to whole HH; if the pack would trip 20% before that window, the slice starts **at or before the trip HH**. **Rev 70:** when that trip is earlier than a 21:00-or-later slot, buy the cheapest published slot before 16:00 that still lands before the trip. Do not start a charge at 16:00–20:00 (rev 79). If no slot before 16:00 remains, hold. Runs even when D28 is off. Do not fill to 30%. See §3.3k |

---

## 14. Build order

| Step | Note |
| --- | --- |
| **1a** Power from SolarSynk | **Done** |
| **1b** Season-adjusted load (§3.4) | **Done** (rev 32 daily median) |
| **1b2** HH load profile + in-day + recency (§3.4 rev 33) | **Done** design + code (deploy to HA) |
| **1c** Energy history + dampened PV | **Done** |
| **1d** Hybrid LTS daily + HH depth on **sensors** (§3.4 / D21) | **Done** (rev 34). §7 no longer prints those counts (rev 39) |
| **1e** 5-day forecast accuracy + load scale (D22) | **Done** (rev 36/39) — one row/day; meter floor. PV apply path → D24 |
| **2** Policy primary + rails | **Done** (Grok primary → tips-only rev 44 → removed 2026-08-21) |
| **3** §7 summary in `plain_english` | **Done** (reconcile_why, house wording rev 39, accuracy rows) |
| **4** ROI + tips | **Done** (ongoing soak metrics) |
| **4b** Multi-day Solcast horizon + surplus_mode gates | **Done** (rev 29–30; Day 3–7 enabled on site 2026-07-31) |
| **4c** Spill/headroom true-surplus sell (D17) | **Done** design + code (rev 31) |
| **4d** Negative-import arbitrage (D18) | **Done** design + code (rev 32) |
| **4e** Forward export / hold-for-better-export (D19) | **Done** (rev 38) — peak vs peak: tomorrow 16–19 max > today 16–19 avg |
| **4f** Buy-to-sell 15p gap (D23) | **Done** (rev 37) — charge-to-export only when export−import ≥ 15p |
| **4g** PV site scale 14d replace-not-stack (D24) | **Done** (rev 41) — tomorrow = site × raw; intra-day remaining only |
| **4h** Sized split-sell (D25) | **Done** (rev 42) — sell overflow tonight at peak-quality rates; hold the rest |
| **4i** Hold through forward deficit (D26) | **Done** (rev 43) — hold spare while hole/marginal; auto-resume when window passes |
| **4j** Holiday empty-house load (D27) | **Done** (rev 47) — Overview from/to; 40% + 1.5 kWh occasional; exclude from D11/D22 learn |
| **4k** Weather peri-bridge (D28) | **Done** (rev 57) — p10 + today; sell only clip on cloudy stretch unless D18 ≤0 refill can restore |
| **4l** Agile buy-bridge (D29) | **Done** (rev 58) — today ≤0 cluster fills the whole paid window (lead for pre-cluster dip); cover-first otherwise; 15p-eligible cover window; stamp tomorrow ≤0 fill even if today pick misses; live Agile peak; overnight HH drain; fill ceiling 100% on fill_bridge; pin live sell (no `swm:2`); 00:05 replan |
| **4m** BMS **20%** drain floor (D30) | **Done** (rev 55, floor raised to 20% 2026-08-19) — never plan a trough below 20%; enlarge/sooner buy so overnight cannot trip the 15→30 BMS force-charge |
| **5** Soak → Phase 2 | **Live 2026-08-17 08:50** — overlay armed; first apply HOLD no-op |

Deploy: **agent Samba** `live_*.py` → runtime names, SHA256, MCP restart `a0d7b954_appdaemon`, then logs + `sensor.ai_solar_plan_summary`. SSH paste only if Samba is down (`ha-step-by-step-build`).

### Live verify checklist (horizon)

```text
# Solcast
sensor.solcast_pv_forecast_forecast_day_3 … _day_7  → numeric kWh

# AppDaemon logs (after plan)
forward_enabled=5
horizon_days=6
surplus: … horizon_ok=… horizon_reason=… pv_forward=…

# Sensors
sensor.ai_solar_sellable_surplus_kwh attributes: horizon_days_available, horizon_ok, pv_forward_kwh
sensor.ai_solar_load_forecast_daily  load_method / lts_days_n / overnight_kwh_est
sensor.ai_solar_forecast_accuracy    mean % + accuracy_line
sensor.ai_solar_plan_summary         full_text (house wording, accuracy rows)

# D19 / D23 / D25 logs
surplus: … prefer_d19=… prefer_d25=… sell_tonight=… pipe=… must_sell=… d19_src=today_peak_band d19_band=16:00-19:00 tom_exp_max=… past_exp_avg=…
D23 buy_to_sell: eligible=… gap=… min=0.15
```

---

## 15. Revision history (lean)

| Rev | Date | Notes |
| --- | --- | --- |
| **28** | 2026-07-29 | Lean Core Spec; Grok token wire T1–T6 |
| **29** | 2026-07-31 | Multi-day Solcast horizon intro; soft prefs |
| **30** | 2026-07-31 | Full sync: surplus_mode triple gate; reconcile_why / house ROI hold; Day 3–7 entity IDs + enable path; planner refine; §7 GENERATION horizon; acceptance D14–D16; live site verification |
| **31** | 2026-08-01 | True surplus vs spill: tranche A self-use / tranche B spill price; headroom + spill_tomorrow; prefer sell surplus at best export (D17); stop holding full packs into cheap dump |
| **32** | 2026-08-04 | **D18 negative-import arbitrage:** deep sell to hard_min+buffer when tomorrow import ≤0; revenue-max export window; tomorrow charge cluster; mode `export_and_charge`; arbitrage beats thin 30‑min surplus-only picks when paid refill is available |
| **33** | 2026-08-11 | HH weighted load profile (D11); hybrid recorder + LTS daily load merge; decision history 30d UI |
| **34** | 2026-08-12 | **North Star ROI** (minimise buy + cheapest buy + spare→max arb); §7 comparable days show HH profile **and** LTS daily; **D19** forward export / hold-for-better-export planned (not implemented) |
| **35** | 2026-08-12 | **D19 live:** threshold `max(tomorrow export) > avg(past export)`; pack day-ahead export; suppress D17 sell-today; hold rail + Grok soft pref; spill_force exception; D18 still wins |
| **36** | 2026-08-11 | **D22:** 5-day load/PV accuracy in §7; drop 7-day PV list + decision-history dashboard; persist ledger + LTS sensor; apply rolling scales to next forecast |
| **37** | 2026-08-14 | **D23:** buy-to-sell only when export − import ≥ 15p (`min_charge_spread`). House-need keeps 15p vs self-use; D18 refill unchanged |
| **38** | 2026-08-14 | **D19 peak vs peak:** export average is 16:00–19:00 only (not 24h / elapsed-all-day). Tomorrow max also from the same peak band |
| **39** | 2026-08-14 | **§7 wording:** drop method / comparable days / LTS / confidence / in-day scale from Forecast consumption. Generation accuracy is one completed day per row |
| **40** | 2026-08-14 | **Doc = live HA.** Snapshot §0; D18/D19/D23 numbered 3.3c–e; grok_view/fallback/acceptance/modules/deploy match deployed code; recorder hybrid + D22 meter floor written in; Day 3–7 marked enabled on this site |
| **41** | 2026-08-16 | **D24:** 14-day PV site scale replace-not-stack (clip 0.50–1.10, ≥7). Tomorrow + Day 3–7 = site × raw; do not stack intra-day bias. Remaining today may take intra vs calibrated expected. §7 PV rows show actual / damp / raw kWh. Load stays 5d 0.85–1.15 |
| **42** | 2026-08-16 | **D25:** sized split-sell — when tomorrow 4–7pm is better, sell only `min(good remaining, max(spill, spare − tomorrow pipe))` at slots ≥ today’s 4–7pm average; hold the rest. `spill_force` no longer sells the whole pack. D18 still wins |
| **43** | 2026-08-16 | **D26:** hold spare through a forward deficit / `horizon_marginal` window; reserve ≥ deficit; no latch — next covering run resumes D17/D18/D19/D25 |
| **44** | 2026-08-16 | **Policy-primary.** D26 reserve-and-continue (not freeze-all). D19 expected-£. V4/V3 honour D18. Actuator chronological shadow. Extra plan runs. Phase 2 still off |
| **45** | 2026-08-16 | **Schedule:** 16:05 is the Agile-complete run. Extra Agile only after **both** tomorrow import and export exist, only if 16:05 was incomplete, never before the 16:05 clock. Extras within 10 min of 16:05 drop. Single-flight `run_plan` |
| **46** | 2026-08-17 | **Phase 2 overlay live.** Do not rewrite the six SunSynk times. Sell = existing export-schedule `swm` 0/2. Charge = existing force-grid caps (`c5`=10). Settings helper max 100. Tomorrow charge armed at 00:05. Competing cap writers off. Armed 08:50: first apply HOLD, payload empty, times/caps/swm/pav unchanged. |
| **47** | 2026-08-17 | **D27 holiday mode.** Overview toggle + Away from/until. Empty-house load = 40% of typical + 1.5 kWh occasional (clip 30–62%). Partial-day hour blend. Holiday days excluded from D11 profile + D22 load scale. |
| **48** | 2026-08-17 | Mid-sell pin: keep in-progress HH; V3 keep start; skip extras in live export / reserved charge; overlay pin |
| **49** | 2026-08-17 | Midnight charge rollover; reserved-charge pin; no mid-sell min_soc raise; Force Grid off during live sell; London clocks; tail extra |
| **50** | 2026-08-18 | **D28 weather peri-bridge.** p10 cover including today. Cloudy stretch fills toward 100% and sells only clip. D18 only if days after refill still cover at p10. One-night 38% keep is not a multi-day reserve. |
| **51** | 2026-08-18 | **D29 agile buy-bridge.** Pack today remaining Agile import. House-need picker = today + tomorrow (no 16:00–20:00). Size to the gap until the next cheap slot using planned expected PV (D24 + intra, no 75/25). Fill toward 100% only on a qualifying cheap window. Extra on projected floor-hit. p10 still owns D28 on/off. Ceiling stays 90%. |
| **52** | 2026-08-18 | **D29 fill gate:** fill toward 100% **only at import ≤ 0**. A 15p-vs-peak slot covers the shortage only — it must not fill the pack. |
| **53** | 2026-08-18 | **Cover-first + clip sold + pin live sell.** Cover decided before a later-today ≤0 fill. Overnight drain is remaining-today + post-midnight HH (never 20% SOC). Live Agile 16:00–20:00 max is peak. Fill size `min(headroom, p10_deficit)` only; `prefer_negative` has no cheapest-12 fallback. Clip is p10 tomorrow + today overfill and is actually sold (not Hold-for-tomorrow-export); export min_soc = clip-end SOC. Fill ceiling 100% on fill_bridge only (`c5` stays 10). Pin live export always (no `swm:2`); extras skip only live sell/charge; unstarted reserved charge may disarm on HOLD. Keep tomorrow ≤0 pending when today is a cover-slice; charge-tail + 00:05 replan. First PV pack includes today remaining (`site_bias=1.0`). Missing `p10_horizon_ok` / post-refill `horizon_marginal` fail closed. D29 cover intra clip 0.50–1.00. |
| **54** | 2026-08-18 | **Loop-fix.** Cover `window_day` is 15p-eligible (or ≤0), not merely cheaper-than-peak. Stamp tomorrow ≤0 fill **before** today’s cover pick can early-return. Clip-sell min_soc uses **sellable** clip and is floored at overnight keep. |
| **55** | 2026-08-18 | **D30 BMS 15% floor.** Inverter force-charges 15→30% at the live tariff. Helper clamped ≥15. Cover/wait must keep the trough ≥15%+buffer until the next real recharge; enlarge tonight’s window if overnight would still trip; buy sooner at any rate if the cheap slot is too late. Runs off the weather-bridge. D18 keep raised by drain-until-refill. Actuator/V4 never end below 15%. |
| **56** | 2026-08-30 | **≤0 always fill.** Need = headroom. Picker uses the full ≤0 cluster; cheap-surround if still short. D30 drain floor 20%. |
| **57** | 2026-09-03 | **D18 until-cheap sell.** Tomorrow ≤0 that can restore sold kWh unlocks deep-sell even when later days fail p10. Keep = 20% + remaining-today + midnight→refill − remaining PV (not the overnight-helper 43%). Evening load still counts. Weak/missing ≤0 refill still blocks on a weather-bridge. |
| **58** | 2026-09-04 | **Today ≤0 fills through the whole window.** A later-today ≤0 cluster is a real recharge and beats cover-first (Fri 04 Sep 06:57: 8 × ≤0 HH 11:30–15:30 were dropped for one 3.7 kWh HH). Paid windows are never trimmed; picker ranks need → paid HH → avg. Pre-cluster dip = lead of the same window into adjacent 15p-eligible HH (≤2 HH may also stop a 20% trip); deeper trip → slice at/before the trip HH, `pending_today_fill`, fill re-armed on the tail replan. D30 trough measured to the fill start; BMS slice rounds up to whole HH; too-late picker prefers slots before the trip, then soonest. Today ≤0 fills even if tomorrow’s ≤0 is cheaper (both pending). |
| **59** | 2026-09-04 | **Reserved charge arms itself; started HH still buyable.** Fri 04 Sep 11:41: plan said “Charge 11:30–15:30” (−0.9p) but the grid showed 0 W — the actuator keeps Force Grid OFF until start−2 min (“reserved today”) and nothing was scheduled to run at that moment (only the 00:05 midnight arm existed); a run-now at 11:42 then slid the start to 12:00 because the picker dropped the in-progress half-hour. Now: (1) after every actuator run a reserved-today charge schedules a one-shot **`reserved_arm`** at start−2 min (replan; the in-window actuator arms and clears `pending_charge.json`; direct arm from the file only if the plan could not run); the 00:05 arm schedules the same timer for a later-today window. (2) The charge picker **keeps a started-but-unfinished HH** (≥10 min left) and starts the window at its HH boundary, so the window is live now and arms at once; only the remaining minutes count toward kWh; trimmed ends stay on the HH grid; lead / cheap-surround growth may also use the started HH. Mirrors the rev 48 export rule (“keep an in-progress half-hour”). |
| **60** | 2026-09-07 | **Doc = production (no behaviour change).** Rev 59 code still live (SHA256 vs `Z:` verified). Written in: Grok off the plan path since 2026-08-21 (§0, §2, §4, §10–13 — token wire retired); D30 drain floor 20 % everywhere (§3.3k, §14 4m); `ai_solar_soc_floor` helper live **20**; four SOC numbers named; charge idle / reserved / live + in-window cap failsafe; 30-min history cache; live trigger names and observed cadence; HA writer contract. New **§16 architecture review 7 Sep 2026** (edge-case catalogue, critical assessment) and **§17 proposed target architecture — NOT live**. Precedent for a doc-only rev: rev 40. |
| **61** | 2026-09-07 | **v2 selectable, default v1.** Parallel architecture (`facts`/`policy`/`rails`/`writer`/`present`/`v2` + planner dispatcher). Helper `input_select.ai_solar_architecture`. Stage 1 F-01/F-04/F-05/F-07 in v2 only; F-03/F-20 v2-aware YAML. v1 path unchanged. §17 marked implemented-as-v2. Production left on v1. |
| **62** | 2026-09-07 | **Doc-only.** New `V2-DELIVERY-ROADMAP.md` + §18 pointer. Conflict resolutions C1–C14, phases P0–P6, E/F traceability, tickets, five open questions. Not an implementation. Production stays on v1. Precedent: rev 40, rev 60. |
| **63** | 2026-09-08 | **Doc-only.** C15 leftover-vs-tonight after HA date-flip; I5 / I16 / C10 / C14 amended; implementer stop rules (phase = acceptance table; soak is calendar; twelve leftover-wrap fixtures then stop). `topics/architecture.md` is the leftover-wrap blueprint. Not an implementation. Production stays on v1. |
| **64** | 2026-09-08 | **Doc-only.** C16 trajectory replaces leftover-wrap as the architecture: SOC is leftover energy; need is the slot-path trough; D31 short load residual; dumb apply; 5 min sync re-apply. C15 closed residual. Roadmap adds P7 + Q6. §17 rewritten to that machine. Production stays on v1. Not an implementation. |
| **65** | 2026-09-25 | **Material-hole fill below 5p (v1 and v2).** Weather-bridge and p10 deficit > 0.5 kWh and no published ≤0 cluster → fill headroom on the whole contiguous import run strictly below 5p/kWh (house-need, not buy-to-sell). Exactly 5.0p and a 15p-under-peak slot stay cover-only. ≤0 still wins when both exist. Tomorrow’s window stays pending and arms at 00:05. A D30 floor slice tonight keeps that pending fill. Selector stays v1. |
| **66** | 2026-09-25 | **Cheapest ≤0 before any sub-5p fill.** The 5p rule runs only when no price at or below 0p is published. If one is, charge the cheapest (any amount; a tie keeps the sooner slot). On a long-term PV shortfall that ≤0 charge always applies — cheapest fill, and a negative price is income. A 20% trip before the window still takes a floor slice and leaves the fill pending. |
| **67** | 2026-09-26 | **v2 ordinary load.** Deployed 23:55 (trajectory, facts, surplus, planner, policy). Baseline drops opportunistic days. Cheap-day uplift only on future cheap half-hours. Paid need stops at the next ≤0 window; the post-fill hole is not bought tonight. Underfloor heating adder is learned from history (midnight sample 0.43 kWh/half-hour, 14 days). Tomorrow’s v2 shape is not scaled up to the v1 daily total. A D18/fill-bridge refill is re-clamped to pack room after a sell-floor trim. the owner had already set the selector to v2; it was left there. Price thresholds unchanged. |
| **68** | 2026-10-13 | **Forecast veto covers the under-5p pack fill.** The best-price valley already waits when a fresh region-J forecast has four half-hours in the next 24–48h at or below that valley on the optimistic band. The strictly-under-5p headroom fill now uses that same check, so a valley that is itself under 5p does not fall through into a pack-sized buy. A missing or stale forecast still leaves the published book alone. One cheap forecast half-hour does not postpone the fill. |
| **69** | 2026-10-13 | **v2 drops the under-5p pack fill.** That path bought empty space up to 93% after the best-price valley had already refused, and it pack-filled a tomorrow cluster the valley would only have bridged. A positive price now fills the pack only as today's best-price valley. A price at or below 0p still fills headroom and still wins. The forecast veto still applies to that valley. v1's surplus shortfall fill stays in the tree and does not run while the selector is v2. |
| **70** | 2026-10-13 | **Floor top-up before the peak.** The 16:00–20:00 charge ban stays, with one last-resort exception. A healthy-SOC cover was preferring a 21:00-or-later slot even when the 20% crossing sat inside the peak and a published slot before 16:00 was still ahead. The next plan then bought the live peak half-hour (11 Sep 17:00 at about 60p, 12 Oct 19:30 at 37.5p). That 21:00 preference now yields to the cheapest slot before 16:00 that still lands before the trip. 16:00–20:00 remains only when no such slot is left, because the BMS would otherwise force-charge at the live tariff. Once the clock is already inside the peak and a 21:00+ slot is as cheap, that overnight slot stays (18 Aug 19:16). No peak price cap. |
| **71** | 2026-10-13 | **House card follows the checked plan.** The 09:38 card said “No sell or charge tonight” and also “This is only a small buy, so the inverter does not start a charge at the price in force now.” The second line came from surplus `agile_buy.bms_emergency`, which v2 does not decide from. The small-buy line is now printed only when the charge on the checked plan is that floor slice and has a start and an end. A hold no longer describes a buy. The buy kWh is unchanged. |
| **72** | 2026-10-13 | **DST fold uses each piece's own day.** The guard looked only at the window's start date. A Saturday 24 Oct 23:30–05:00 puts 01:00–02:00 on Sunday 25 Oct, the repeated hour, and was allowed. The same clocks dated Sunday night were clipped to 02:00–05:00, which drops Sunday night. Each piece is now dated the way a midnight wrap already is. A new window that hits the fold keeps 02:00–end on the fold's calendar day. A window that is already live is left. |
| **73** | 2026-10-13 | **Unreadable caps are not idle.** `live_cap_values` turned `unavailable` / `unknown` into 10%. The 5-minute watchdog then saw an idle inverter and did nothing, including while the SunSynk sensors were down and a high cap could still be latched. An unreadable cap now returns no value. The watchdog logs it and reads again on the next tick. It does not write the mailbox from a missing reading. A cap it can still read above 10%, or a readable c5 that is not 10, still reverts. |
| **74** | 2026-10-13 | **A failed helper write does not own the window.** If a clock or enable write raises, the error is kept and WriterState is not saved as live or reserved for that window. Clocks are written date, then end, then start. Enable is the last helper write. The 5-minute sync tries again. |
| **75** | 2026-10-13 | **SOC retry survives a failed waiting card.** The v2 defer path published the waiting card and scheduled the 30-second SOC retry inside one try that discarded every exception. A raise from the card skipped the retry and wrote nothing about that failure. The deferral warning itself was already logged. The two calls are now separate. A failed card is logged and the retry still runs. A failed schedule is logged on its own. The plan stays a hold. v1's sequential calls are unchanged and do not run while the selector is v2. |
| **76** | 2026-10-13 | **House card shows the walk’s usage.** After Sun, v2 prints the kWh the walk still subtracts today and the kWh it expects tomorrow. The House daily totals stay. A plan with no walk slots omits the line. |
| **77** | 2026-10-13 | **v1 decision path retired.** The planner always calls `run_v2_plan`. The v1 window builders, pending-charge file arm, and tail timer are gone. 00:05 still replans (`midnight_arm`) so a tomorrow-dated charge can arm; the writer timers still own that arm. Moving `input_select.ai_solar_architecture` does not cancel timers or idle caps. The watchdog and the 5-minute sync no longer stop when that helper is not v2. Context, surplus, and the load forecast are unchanged, and so are v2 decisions, the walk, and the house card. |
| **78** | 2026-10-15 | **25% and 30% troughs on today's valley.** The 20% floor slice is unchanged and still does not fill to 30%. When today's cheapest off-peak valley is the buy, the next price is at least 3p/kWh dearer, and no published ≤0 or forecast plunge is ahead, that one window buys enough for the unclipped trough until tomorrow's cheapest valley to land on 25%. It lands on 30% when that is already true and the existing 24–48h optimistic band has no four half-hours at or below today's trough. Before tomorrow is published, the 25% test uses the forecast's cheapest optimistic half-hour on tomorrow's date. A missing forecast does not lift the target. If the pack would cross 20% before today's valley, this buy does not run. A result under 0.5 kWh is not a charge. The ≤0 fill toward 93%, and the two-of-three cloudy-stretch fill, still win when they run. The house card names the rung only while that charge is the one on the plan. |

---

## 16. Architecture review — 7 Sep 2026 (production-aligned)

**Scope:** production on `Z:\a0d7b954_appdaemon\apps\ai_solar` (rev 59 code, deployed 4 Sep 11:48/11:50, unchanged since — SHA256 matches `ha-deploy/live_*.py`; `performance.py` +1 byte; `live_grok_client_lf.py` stale), `/config/ai_solar` archive (876 plans; 34 / 27 / 17 / 11 on 4 / 5 / 6 / 7 Sep), AppDaemon log, HA helpers and the two writer automations (`ef6967d4` / `9416a381`). Read-only: no code, HA, or deploy change. Earlier reviews (19 Aug, 4 Sep) defaulted to “keep the shape”; this one was asked to be critical and to propose the lightest design that covers every edge case production has actually exercised.

### 16.1 Edge-case catalogue (the spec any redesign must satisfy)

| # | Condition (evidence) | What the live stack does | Rule(s) | Essential / patch |
| --- | --- | --- | --- | --- |
| E1 | **Blanket high caps outside a live window** (18–19 Aug: `c1–c4/c6:90` overnight while Force Grid armed for a later slot / on helper-off) | `high_cap_payload_blocked`, `IDLE_CAP_PCT` 10, watchdog revert, HA turn-off always idle, reserved charge keeps helper OFF | actuator failsafe + HA `turned_off` branch + HA `should_charge` | Invariant essential; **enforced in 3 places** (patch) |
| E2 | **Reserved-today charge never armed** (4 Sep 11:41, −0.9p window, grid 0 W) | rev 59 `reserved_arm` one-shot at start−2 min; `_arm_pending_now` file fallback | planner timer + actuator + `pending_charge.json` | Need essential; timer is a patch caused by E1’s fix (helper OFF for reserved) |
| E3 | **Midnight rollover** — helpers today-only; HA turns a helper OFF when `valid_date` ≠ today (the 90→10 race at 00:00) | `pending_charge.json` + `midnight_arm` 00:05 + `_charge_day` day-tag arithmetic (`day=tomorrow` morning window becomes today) | planner / actuator / HA | Need essential; file + 00:05 job + tag arithmetic is machinery |
| E4 | **Mid-sell replan dropped the in-progress HH** (17 Aug 18:40, 26.4p → 18p) | `keep_started_export_slot`, V3 keeps start, overlay pins live sell (no `swm:2`), extras skip while a window is live, `extra_tail` after end | surplus + validator + actuator + planner | Invariant essential (“live window is immutable”); **4 copies** |
| E5 | **Today ≤0 cluster trimmed to one HH** (4 Sep 06:57: 8 × ≤0 HH dropped for 3.7 kWh at 12:00) | rev 58 whole-window fill, lead, `pending_today_fill`, D30 trough to fill start | D29 / D30 | Money logic — essential; was a sizing bug + dummy 16:05 horizon |
| E6 | **D18 evening sell + next-day ≤0 fill** (4–5 Sep: sell 17:30–19:00 / 17:00–19:00, fill 09:30–16:00 / 09:00–16:00 → 100 %) | Works. But **V10 FORCE_HOLD** fired on 7 D18 plans (benefit_lb −0.14 < 0.15) and **V16 FORCE_OFF** on the tomorrow charge ×3 (today SOC 100 ≥ ceiling 90); the planner’s rebuild / D18-restore loop overrode both; `why` carried a duplicated `Grok note:` | validator + planner rails loop | **Architectural:** validator scores money the policy already decided, planner overrides → validator not authoritative |
| E7 | **Run storm** — 26–34 plans/day; `extra_cover` every 2 pp SOC on a bridge night (7 Sep: 8 identical holds 00:15–08:17); midnight triple (00:00 `extra_solcast`, 00:05 `midnight_arm`, 00:15 `retry_rates`); cache TTL 30 min &lt; run gap | Debounce 600 s, coalesce, skip-while-live, defer-to-primary; each run still repacks, re-validates, archives ~90 KB, rewrites 1.5 MB `decision_history.json`, runs the ROI review | planner cadence | **Architectural:** replan on any input change, not on decision-relevant change |
| E8 | **AppDaemon / HA restart mid-window** (30 Aug SOC 0 % glitch; HA restart 5 Sep 09:01) | Startup plan +2 s; last-good SOC TTL 30 min, soft-wait, 8 retries; pinned live windows survive HOLD; HA automations re-evaluate on `homeassistant start` | packager + planner + HA | Essential |
| E9 | **Agile tomorrow late / one side** (16:05 with import only; 00:05 export-today count 0) | 16:05 primary, `extra_agile` both-sides ≥12 HH, `retry_rates` every 15 min to 18:00; dummy unpublished-Agile 00:00 is not a recharge (D30) | planner + surplus | Essential; the 00:05 → 00:15 retry is waste |
| E10 | **Solcast missing / Day 3–7 off** | `p10_horizon_ok` missing fails closed (D28); D24 needs ≥7 days or 1.0 | surplus + forecast_accuracy | Essential |
| E11 | **Negative prices** (6 Sep 08:30–16:00) | ≤0 always fills toward 100 (`fill_bridge`, V16 ceiling 100); V6 no export over ≤0 import; D18 sells against it; `c5` stays 10 so no 16–20 fill | D29 / D18 / V6 | Essential money logic |
| E12 | **BMS trip 15→30 at live tariff** (18 Aug 18 % → 22:30 slice 1.94 kWh) | D30 20 % drain floor, slice rounds up, too-late slice at/before trip HH, 1 pp extra ≤23 %, D18 keep includes drain to refill | D30 | Essential; **four SOC numbers** (15 / 20 / 10 / target) + helpers 23 / 95 are tribal |
| E13 | **Holiday** (24–28 Aug) | D27 load model; `extra_holiday`; excluded from D11/D22 learn | surplus / forecast_accuracy | Essential, self-contained |
| E14 | **Competing writers** | Predbat / Octopus-robust-v2 / 14:30 top-up OFF; `solarSell` automation ON (different key) | operations | Essential contract; third writer needs a written contract |
| E15 | **Settings helper 100 chars, forbidden keys, slot drift** | `SETTINGS_MAX` 100, `FORBIDDEN_SHORT`, live-slot / `pav` check → refuse | actuator | Essential |
| E16 | **Day-boundary flip-flop** (5 Sep 23:00 D30 slice 23:00–23:30 → 23:30 fill → 23:46 slice **12:30–13:00 tomorrow** at −4.6p **V15 FORCE_OFF** → 00:05 fill 09:00–16:00) | Card flip-flopped 3× in an hour; inverter unaffected (reserved stays OFF) | D29 / D30 picker today+tomorrow, V15 rates lookup | **Architectural:** today / tomorrow duality in picker and rails |
| E17 | **Helper `valid_date` = tomorrow** | HA turns helper OFF; actuator stamps `date` = today only when arming; tomorrow lives in `pending_charge.json` | actuator + HA | Essential; three stores for one date |
| E18 | **Cache cold / warm** | 30-min TTL; flushed 16:05 / 00:05; empty not cached | planner | Essential idea, wrong TTL for the observed cadence |
| E19 | **Charge target vs ceiling** (plan 24 % vs helper 95 vs default 90 vs HA `float(95)`) | `_charge_target` uses `soc_end_pct`; ceiling helper only a fallback | actuator + HA | Patch: four defaults for one number |
| E20 | **Overlapping triggers** | Single-flight; primary queued; extras stashed; defer within 10 min of 16:05 | planner | Essential |
| E21 | **Octopus outage → retry storm** (F-05): `retry_rates` `run_in(15*60)` with no handle; each failed run spawns another chain until 18:00 | Nothing dedupes; gate only on the clock | planner 988–990 / 1143 | Missing guard (patch needed) |
| E22 | **Recorder outage → 14-day re-pulls every run** (F-24): failure returns `[]`, which is deliberately not cached | 30-min cache skips empties | planner cache | Right idea, no negative cache |
| E23 | **Crash mid-write truncates `pending_charge.json` / `decision_history.json`** (F-09): `_write_json` is not atomic; 00:05 reads a truncated file → tomorrow’s ≤0 fill lost | Nothing | planner 3648 | Missing guard |
| E24 | **DST 25 Oct 2026** (F-19): `_slot_clock_m` uses the slot’s own offset, 01:00–02:00 clock minutes repeat, 48-slot profile under-sizes a 25-h night, HA `strptime` windows true for two real hours, `seconds_until_todays_primary` naive | Untested | planner 2396 / HA Jinja | Latent, no handling |
| E25 | **Midnight-crossing window** (F-18): helpers are today-only; `_charge_day` cannot represent 23:30–00:30 | Unschedulable (latent) | planner 442 / 3604 | Latent |
| E26 | **Sell then charge the same day** (F-17): live sell forces Force Grid OFF; the charge at sell-end is marked `arm=True` so no `reserved_arm` timer; arming relies on `_schedule_tail_replan` | Works only via the tail replan | actuator 765 / planner 3592 | Patch on patch |
| E27 | **p10 double-conservative → permanent hold** (F-12): 75/25 blend for dampened only, `_blend_p10`, p10 also × site scale 0.551; `def=58.6 p10def=109.4` → `hold_for_horizon_reserve` since 6 Sep 20:55 while SOC drifted 89→69 % | Holds; D28 never releases | packager 1129 / 1304 / 1173 | Contract bug (LOCAL) |
| E28 | **`pv_scale` pinned at the 0.50 clip** (F-13): daily ratios 0.46–0.63, arithmetic mean, Solcast site likely ~1.8× actual | Silent clip; no alert | forecast_accuracy 39 / 627 | Data/config, needs alert |
| E29 | **Mailbox collision at 00:00:00** (F-02): AD overlay + watchdog, Force Grid (restart), Export (queued), `export_schedule_midnight_expiry` (`swm:2` 00:00:00) all write one 100-char `input_text` — the 18 Aug 90→10 0.6 ms event; `swm:2` can be lost | No serialisation | 4 writers | **Architectural** |
| E30 | **Policy stage exception → stale plan actuated** (F-10): try/except → WARNING → continue around every stage; previous plan reaches the actuator with `ok=True` | Nothing | planner 812–836 / 900–927 | **Architectural** |
| E31 | **HA `mode: restart` drops the idle write** (F-03): a `battery_soc`/tick trigger restarts the Force Grid automation mid-sequence; `Target SOC` stop mode ignores `in_window`; default target `float(95)` | Nothing; watchdog eventually reverts | HA `ef6967d4` | LOCAL (HA) must-fix |
| E32 | **SolarSynk sensor lag → rewrite loop / lead clash** (F-11): HA rewrites the same payload each minute until `cap1`/`sysworkmode` catch up; endless if the inverter rejects; AD’s 2-min early caps overwritten with 10 by HA (not yet `in_window`) | Nothing | HA + actuator | **Architectural** (two clocks, one mailbox) |

### 16.2 Critical assessment

**Essential (keep the semantics):** the D-rules as *economics* — D18 until-cheap sell, D29 cover-first + ≤0 whole-window fill, D30 20 % drain floor, D28 p10 cover, D19/D25/D17/D23/D26 — and the invariants: never write `sellTime*/pav/energyMode/Pac/solarSell`; sell only via `swm` 0/2; charge only via caps with `c5` 10; idle 10; high caps only inside a live window; never a trough below 20 %; a live window is immutable; kill / phase gates; 16:05 Agile-complete.

**Accidental (machinery that grew around those rules):**

1. **Decision as flag soup.** 230 `prefer_*` references and a `recommended_mode_hint` string across five modules. `surplus.build_surplus_economics` sets flags; `planner._policy_plan` reads eight of them plus the hint; then `_run_plan_body` re-applies D25, D19, D26 and D23 **again** after `_decide_plan`, and `build_context` refines D18/D19/D25 a third time. Nobody can say which application is authoritative.
2. **Validator as second brain.** V7/V8/V10/V14b re-score money; the planner then has “rebuild after rails”, “restore D18 after rails”, “re-attach D26 after rails”, “strip D23 after rails”. Production evidence (E6): V10 FORCE_HOLD ×7 and V16 FORCE_OFF ×3 on correct D18 plans, all overridden, `ok=True` with errors present. The rails that matter (schema, one window, HH grid, same-day, floor 20, ceiling, `c5`, ≤100 chars, forbidden keys, gates) are ~10 % of `validator.py`.
3. **Charge state is implicit.** idle / reserved / live is encoded across helper ON/OFF, `valid_date`, times, `force_grid_charge_target_soc`, `pending_charge.json`, `_reserve_timer`, and `pending_today_fill` meta. E1, E2, E3 and E17 are all this one state machine leaking; each fix added another store or timer.
4. **Three writers, two brains.** AppDaemon computes `in_window` / today / target / idle payload in Python; two HA automations compute the same in Jinja every minute; the failsafe then reads the caps back to referee. The 90 % incident was the two copies disagreeing.
5. **Cadence.** 11 listeners + 4 timers → 17–34 runs/day, ~60 % identical holds; each run repacks, re-validates, archives ~90 KB, rewrites a 1.5 MB JSON and re-runs a 30-plan ROI review (~45 MB/day of disk writes for zero decision change). Cache TTL 30 min misses the 60–85 min bridge-night gap.
6. **Leftovers.** `grok_client.py` (269 lines) + `build_grok_view` + `apps.yaml` Grok keys + `Grok note:` text still reaching `why` + ROI labelling every plan `fallback` (`fallback_rate 1.0`) + `V11V12:MAY_WRITE_TRUE_PHASE1_STILL_STUB` on every plan + 141 `.bak` files.
7. **Size.** `planner.py` 4,756 non-empty lines / 105 methods in one class; `surplus.py` 3,594; ≈14,800 total for a six-slot overlay planner.

**Incidents caused by architecture, not local bugs:** E1, E2, E3, E4, E6, E7, E16, E17. Local bugs: E5 sizing, the 30 Aug SOC-0 glitch.

**What a maintainer gets wrong in six months:** adds a D31 flag in surplus and forgets the planner re-apply and the V-rule → rails strip it → adds another “re-attach after rails”; edits `ai_solar_charge_soc_ceiling` (95) thinking it is the target; sets `ai_solar_soc_floor` to 15 “because the BMS is 15”; changes the HA automation without the actuator (or vice-versa); adds one more listener and doubles the run count.

**Verdict:** the money logic has earned its place; the *shape* has not. A design with one explicit intent, one slot grid, one charge state machine, rails-only validation and decision-gated cadence covers E1–E32 with roughly a third of the code and a third of the runs (§17). “Keep as is” is no longer the recommendation.

### 16.3 Optimisation backlog (merged from the 7 Sep code review — 26 findings)

Ranked by the sibling code review of the live `live_*.py` / HA automations. **ARCH** = the architecture makes the fault possible; **LOCAL** = a contained fix. “Under proposal” cross-checks §17: **impossible** = cannot occur by construction in v2; **contained** = v2 limits blast radius but the fix still matters; **LOCAL fix still needed** = v2 inherits the code path or the data problem. **Rev 61:** Stage 1 F-01/F-03/F-04/F-05/F-07/F-20 landed in selectable v2 (F-03/F-20 YAML is v2-aware). F-06: new v2 suite green; six v1 stale tests left as-is. F-12/F-13 still LOCAL.

| ID | Sev | Tag | Where | Risk | Proposed fix | Under proposal (§17) |
| --- | --- | --- | --- | --- | --- | --- |
| **F-01** | High | ARCH | `planner._run_plan_body` — `validate_plan` at 837/896, then `_ensure_arbitrage_charge(force=True)` 900–915, `_apply_horizon_hole_charge` 917–921, `_apply_buy_to_sell_gate` 923–927 → `run_actuator` 994; comment 898 still says “Phase 1 is advice-only” | Charges re-attached **after** validation reach the live actuator; V15 FORCE_OFF / V16 clamps bypassed; `ok=False` only on V1 | Move post-rail steps before 837, or re-run `validate_plan` after 927 and refuse to actuate on change. Test: V15 FORCE_OFF + `prefer_negative_arbitrage` → final `charge.enabled=False` | **Impossible** — rails are the last step before the writer; no post-rail mutation exists |
| **F-02** | High | ARCH | One 100-char mailbox `input_text.solarsynkv3_0000000000_settings`, four writers: AD `apply_overlay` 889–921 + watchdog 1002–1013; Force Grid (restart); Export (queued); `export_schedule_midnight_expiry` (`swm:2` 00:00:00) | Up to three writes at 00:00:00 (18 Aug 90→10 0.6 ms); `swm:2` can be lost | One writer; at minimum Force Grid `mode: queued`, midnight expiry staggered to 00:00:30 | **Contained** — §17.1 amended: AD never writes the mailbox except the watchdog revert; midnight expiry retired (redundant with Export’s date≠today branch) or staggered; all HA writers `queued`. Alternative §17.8 makes it **impossible** (one writer) |
| **F-03** | High | LOCAL (HA) | Force Grid enforce `ef6967d4`: `mode: restart` can drop the `turned_off` idle write; `Target SOC` stop mode ignores `in_window`; `target_soc | float(95)` | Idle write lost when a SOC/tick trigger restarts the run; charge outside window; 95 % default | `mode: queued`; drop `battery_soc` trigger; require `in_window` in every stop mode; default target 10 | **LOCAL fix still needed** (HA YAML is kept in v2). Contained by the 5-min state watchdog |
| **F-04** | High | LOCAL | `planner` 1096 → `_schedule_reserved_charge_arm`; 3590 `_cancel_reserved_arm()` unconditional; 3592 early return when this run has no reserved/pending charge; `_store_pending_charge` 3467 keeps pending only while `weather_bridge_active`; `_arm_pending_charge_cb` only at 00:05 | Any intervening hold plan cancels the rev 59 timer → E2 again | Cancel only when the new plan positively removes the charge with valid rates/forecast; or re-derive the timer from pending/helpers each run. Test: reserve → hold with export count 0 → timer still set | **Impossible** — timers are re-derived from persisted `WriterState` on every apply; a hold Intent that does not carry the charge must state a positive reason |
| **F-05** | Med | LOCAL | `retry_rates` 988–990 `run_in(15*60)` no handle; gate 1143–1146 | Unbounded parallel retry chains on an Octopus outage (E21) | Single `_retry_timer`, cancel-before-schedule, back-off | **Contained** — one retry chain in `app.py`; still a rule to write |
| **F-06** | Med | LOCAL | Test suite: 233 passed / 6 failed (Python 3.12.0, pytest 9.1.1) — stale pre-D30 / pre-rev 59 assertions in `test_d26_horizon_hold.py:173,285`, `test_rev44_rails.py:50,126,166`, `test_rev49_live_gaps.py:107` | Red suite hides regressions; no gate before Samba deploy | Update assertions; CI gate before deploy | **LOCAL fix still needed** (and the parity harness depends on a green suite) |
| **F-07** | Med | LOCAL | `build_performance_review` every plan 960–972; 30 plan JSONs re-read + rewritten; `performance.py` 100–130 sums 30 plans so a charge counts ~26×; `_plan_path` 70 labels policy “fallback”; stale Grok recommendation | Wrong £ figures, wasted I/O every run | Once on `primary_daily` / `midnight_arm`; aggregate per calendar day | **Impossible** — `present.py` runs ROI at 16:05 only, per day |
| **F-08** | Med | LOCAL | `grok_client.recompute_export_revenue_gbp` overwrites per-slot revenue with mean-rate × kWh | Understates peak sells, biases D19 to hold | Delete the recompute | **Impossible** — `grok_client.py` deleted; export £ from per-slot sum in `policy.py` |
| **F-09** | Med | LOCAL | `_write_json` 3648 non-atomic; 1.56 MB `decision_history.json` per run; `pending_charge.json` read at 00:05 | Truncated file on crash → tomorrow’s ≤0 fill lost (E23) | tmp + `os.replace`; cap history; rotate `recommendations.jsonl` | **Contained** — §17.1 amended: all state writes atomic (tmp + `os.replace`), Intent/WriterState mirrored on a sensor, history JSONL append |
| **F-10** | Med | ARCH | try/except → WARNING → continue around every policy stage 812–836, 900–927 | A failed stage leaves the previous plan, actuated with `ok=True` (E30) | On exception force `mode=hold`, `ok=False`, persistent notification | **Impossible** — `policy.decide` is pure; any exception in `app.py` yields `Intent(hold, reason=exception)` + notification; writer keeps live windows, drops nothing else |
| **F-11** | Med | ARCH | HA enforce rewrites the same payload every minute until `cap1` / `sysworkmode` catch up; endless if the inverter rejects; AD 2-min lead vs HA `in_window` writes 10 over AD’s early caps | Rewrite loop; lead clash (E32) | Debounce via `last_written` helper; drop `battery_soc` trigger; align lead | **Contained** — §17.1 amended: writer only flips the helper at start−2, never writes caps early; HA compares against a `last_payload` helper, not the lagging sensor. Alternative §17.8 makes it **impossible** |
| **F-12** | Med | LOCAL | `packager` 1129 / 1159 (75/25 blend for dampened only), 1304 `_blend_p10`, 1173 p10 × site scale 0.551 | Double-conservative p10 → permanent `hold_for_horizon_reserve` (E27) since 6 Sep 20:55 | One documented p10 contract | **LOCAL fix still needed** — moves into `facts.py` unchanged unless fixed; §17.1 adds an explicit p10 contract line |
| **F-13** | Med | LOCAL | `forecast_accuracy` 39 `PV_SCALE_CLIP=(0.50,1.10)`; 627 arithmetic mean; ledger 0.46–0.63; `pv_scale` 0.551 pinned (E28) | Solcast site likely ~1.8× actual; scale clipped silently | Fix site; ratio of sums; widen clip or alert | **LOCAL fix still needed** — `forecast_accuracy.py` is kept; add a clip alert to `present.py` |
| **F-14** | Med | LOCAL | `packager._band` ~1228 `horizon_ok` fails **open** on missing load; surplus horizon reserve fails **closed** | Two answers to “is the horizon covered?” | Single horizon object with explicit unknown | **Impossible** — `Facts.data_quality` carries one tri-state (`ok` / `unknown` / `bad`); policy fails closed on `unknown` |
| **F-15** | Med | ARCH | `_publish_sensors` 1186–1521 ~30 `set_state` with timestamp attrs every run | ~780 recorder rows/day of no-change | Publish-on-change | **Impossible** — `present.py` publishes on fingerprint change only |
| **F-16** | Low-Med | LOCAL | D19 hold overwrites `why`/summary 2465–2474 even when charge survives; `meta.path` defaults `"grok"`; “Grok note:” 887–889 | Card contradicts action | Compose `why` after the last mutation; default `"policy"` | **Impossible** — single `Intent.reasons[]`; no path string |
| **F-17** | Low-Med | LOCAL | `actuator` 765 sell forces Force Grid OFF; charge at sell-end marked `arm=True` → no reserve timer (3592); arming depends on `_schedule_tail_replan` (E26) | Same-day sell→charge may not arm | Schedule the reserve timer at `export_end` | **Impossible** — writer holds both machines; the charge timer is derived from `Intent.charge.start` regardless of the sell |
| **F-18** | Low | LOCAL | Midnight-crossing windows unschedulable 3604–3606; `_charge_day` 442–451 (E25) | Latent | — | **Contained** — 96-slot grid represents it; writer splits at 00:00 into two today-only helper programs (§17.1 amended) |
| **F-19** | Low | LOCAL | DST 25 Oct 2026 (E24): `_slot_clock_m` 2396–2401; 48-slot profile; HA `strptime` windows; `seconds_until_todays_primary` naive. No test | Wrong slot mapping / double hour | — | **Contained** — §17.1 amended: `Facts` grid is UTC-epoch slots (94/96/98 on transition days); a rail forbids windows touching the repeated/missing local hour on transition nights (helpers are local-clock); test required |
| **F-20** | Low | LOCAL | Export `min_soc` fallback 3537 `or 10`; HA Export enforce `min_soc | float(0)` → sells to the BMS 15 trip; AD `_keep_soc` clamps ≥20, HA does not | Sell below 20 if the helper is unavailable | Default 20 in both | **LOCAL fix still needed** (HA YAML) — rails also refuse `keep_soc < 20` |
| **F-21** | Low | LOCAL | Duplicate automations `export_schedule_stamp_valid_date_today_only` and `_2`; `disable_competing_writers` every run; reserved helpers re-set every run 858–866 | Noise, extra writes | Dedupe; write on diff | **Impossible** for AD side (idempotent diff writes); HA duplicate needs a one-off cleanup |
| **F-22** | Low | ARCH | Dead code/config: grok import, `apps.yaml` Grok keys, `live_*_lf.py` drift, `performance.py` 1 byte, `max_charge_power_kw` unused, “Phase 1” / “Grok note” strings | Maintainer confusion | Delete | **Impossible** — not carried into v2 (stage 5) |
| **F-23** | Info | LOCAL | `pending_charge.json` cleared when the weather bridge flips off 3477–3479, even for a ≤0 fill | Lost fill | Keep ≤0 fills independent of the bridge | **Impossible** — no pending file; Intent persists the charge |
| **F-24** | Info | ARCH | Cache sound; recorder failure returns `[]` uncached → 14-day pulls every run during an outage (E22) | Load on the recorder during outage | Negative-result cache 5 min | **Contained** — `facts.py` negative cache 5 min (§17.1 amended) |
| **F-25** | Info | LOCAL | Live sell pins `min_soc` at the current value 806–816 | Cannot tighten mid-slot | Allow raise | **Impossible** — live windows are *safety-monotone*: `keep_soc` may rise, `target` may fall, `end` may move (§17.1 amended) |
| **F-26** | Low | LOCAL | `_publish_status` 1151 truncates to 80 chars (“Battery ~6”) | Cosmetic | Raise limit / trim words | **LOCAL** (trivial; `present.py`) |

**Top 5 must-fix (code review):** F-01 · F-03/F-02 · F-04 · F-05 + F-07 · F-06. These are stage 1 of §17.7.

**Rule-clash matrix (two rules, two answers):**

| Clash | Finding |
| --- | --- |
| HA Export `min_soc` default `float(0)` vs D30 floor 20 | F-20 |
| Plan target 90 / 100 vs HA default `float(95)` | F-03 |
| Validator veto V15 / V16 vs policy re-attach after rails | F-01 |
| AD 2-min lead vs HA `in_window` on the same mailbox | F-11 |
| Midnight expiry `swm:2` vs Force Grid date flip on the same `input_text` | F-02 |
| Pack `horizon_ok` fails open vs surplus reserve fails closed | F-14 |
| D19 hold narrative vs surviving hole-charge | F-16 |

**Efficiency wins, ranked:** F-07 (ROI once/day) → F-05 (single retry) → F-15 (publish-on-change) → F-11 (HA debounce) → F-09 (atomic + JSONL) → F-24 (negative cache) → F-08 / F-22 (delete dead code).

**Test-suite status (7 Sep 2026, after rev 61):** v2 `pytest ha-deploy/test_v2_*.py` → **24 passed**. v1 `pytest ha-deploy` → **233 passed / 6 failed** on Python 3.12.0 / pytest 9.1.1. Failures are stale assertions from before D30 20 % and rev 59: `test_d26_horizon_hold.py:173,285`, `test_rev44_rails.py:50,126,166`, `test_rev49_live_gaps.py:107`. Do not change v1 product code to green those six (F-06).

**Live state at 08:5x (review time):** `force_battery_charge` off, `valid_date` 2026-09-06, 08:30–16:00 target 100 (stale); export off 20:30–21:00 `min_soc` 23; `soc_floor` 20; `cap1`=`cap5`=10; `sysworkmode` 2; kill ON; `inverter_live`; all-day `hold_for_horizon_reserve` (F-12 / F-13).

---

## 17. Target architecture — trajectory (rev 64 / C16)

> **Selectable v2 exists (rev 61)** and is **not** yet this target. Default remains **v1**. Shipped v2 still binds v1 D-builders and a C15 leftover-wrap writer. **This section is the C16 machine** — implement as **P7** on v2 modules when the owner asks. Live hard constraints in §0–§15 (money **semantics**) still apply. Need **math** and leftover **programs** are C16. Confidence labels: **H** high, **M** medium, **L** low.
>
> Runtime files: `facts.py` `policy.py` `rails.py` `writer.py` `present.py` `v2.py` plus a thin dispatcher in `planner.py`. Production stays on **v1**. Blueprint: `topics/architecture.md`.

### 17.1 Shape

```text
facts.py   → World / Facts  (SOC now; last known Agile slots; PV planned+p10 per HH;
                            load = D11 shape × D22 slow × D31 short residual; holiday;
                            live session + start if helper ON; C5 horizon tri-state)
policy.py  → Intent         (walk SOC per HH; need = trough lift to 20% until next real
                            cheap recharge; sellable = p10-safe surplus; D-rules =
                            constraints on that path; windows = kWh / P / η)
rails.py   → Intent'        (invariants only; never scores money; no rebuild loop)
writer.py  → helpers        (dumb apply; overwrite leftover clocks; SELL × CHARGE
                            machines; timers from Intent; last_payload compare)
present.py → §7 card, sensors, JSONL
v2.py      → full decide on events; 5 min sync re-applies last Intent
HA         → Export / Force Grid = physical writer (Q2: not §17.8); solarSell separate
```

**Components and responsibilities**

| Component | Owns | Does not own |
| --- | --- | --- |
| `facts.py` | Immutable World: last known import/export p per HH; PV planned (D24) and p10 per HH (same site scale once); load = D11 × D22 × **D31 residual (next 2–4 h only)**; D27; SOC / energy / P; live session start; C5 horizon `{ok\|unknown\|bad}`. Day-cached recorder/LTS. Empty recorder cached 5 min. | Any decision. Leftover helper clocks as energy. |
| `policy.py` | `decide(facts) -> Intent`. **Walk SOC slot-by-slot.** Need = lift so trough ≥ 20% until next real cheap recharge. Sellable = surplus that still leaves p10 cover. Windows = kWh / P / η. Same D-order as constraints on **that** path — not separate leftover programs, not `remaining_today + overnight − PV` blobs, not `hours_left` smear. One Intent. | HA access, helpers, timers. |
| `rails.py` (~250–400 lines) | Schema; live sell and live charge must not overlap; HH grid; sell today and in the future; `keep_soc ≥ 20`; `charge.soc_end ≤ 100` only if window avg import ≤ 0 else ≤ 90; no charge slot inside 16:00–20:00; kWh ≤ P×h×η; gates; payload ≤ 100 chars / no forbidden key. Wrap pair: charge stays pending while wrap sell is armed/live. Clamp or reject → `hold`. | Money. Rebuilding plans. Leftover taxonomy. |
| `writer.py` (target ~400–800; shipped C15 is ~4.3k residual) | Dumb apply. Overwrite leftover programs. Persist `{sell_state, charge_state, intent, timers}` on `sensor.ai_solar_intent`. `reserved` = times + target + today, helper OFF; `live` = helper ON; `idle` = helper OFF. Timers from Intent every apply and startup. **Safety-monotone** live start (F-25). Never write the mailbox except the 5 min idle-cap watchdog. Start−2 is helper-flip only. Midnight-crossing split at 00:00:30 (F-18) is a **helper program**, not leftover-vs-tonight. tmp + `os.replace` (F-09). Never skip apply because Export looks armed. | Deciding. A C15 leftover classifier. Writing caps/`swm` directly. |
| `present.py` (~400 lines) | §7 house card + `reconcile_why`, sensors, **append-only** `decision_history.jsonl`, slim plan archive (Facts-summary + Intent ≈ 10 KB), ROI review at 16:05 only. | — |
| `app.py` (~500 lines) | Cadence (§17.3), single-flight, run-now, startup re-derive. | — |

**Data contract:** `Facts` (JSON) → `Intent` (JSON: `mode`, `sell {start,end,date,kwh,soc_end,keep_soc,kind}`, `charge {start,end,date,kwh,soc_end,kind ∈ d18_refill|fill_bridge|cover|bms_slice|hole}`, `reasons[]`, `fingerprint`) → `WriterState` (JSON on sensor). HA automations read only the ten existing helpers; contract: *“helper ON ∧ `valid_date` = today ∧ in window ∧ SOC test → payload; else idle”* — **necessary, not sufficient**. After midnight leftover wrap clocks satisfy that sentence. C16 extra gate: live-session ownership **or** this apply just wrote tonight’s Intent. Not a leftover-vs-tonight table.

**Amendments from the 7 Sep code review (F-xx → what changed in this proposal):**

| Finding | Gap it exposed | Amendment |
| --- | --- | --- |
| F-02 four writers on one mailbox | The first draft said “HA automations unchanged” and left AD writing caps too | AD writes the mailbox **only** from the 5-min watchdog revert. HA writers all `mode: queued`. `export_schedule_midnight_expiry` retired (Export automation’s date≠today branch already yields `swm:2`) or, if kept, staggered to 00:00:30 after the writer’s restamp. Ordering at midnight: 00:00:00 HA date flip → 00:00:30 writer restamp → 00:05 plan. |
| F-03 `mode: restart` drops the idle write; `Target SOC` ignores `in_window`; default 95 | HA hygiene assumed | Stage 1 HA edits (listed in §17.7): `queued`, drop `battery_soc` trigger, `in_window` in every stop mode, default target 10. Writer watchdog is the backstop. |
| F-11 rewrite loop vs SolarSynk sensor lag; AD 2-min lead | HA compared against a lagging sensor; AD wrote early caps | HA compares wanted payload with a **`last_payload` helper** written by HA itself, not with `cap1`/`sysworkmode`; retries at most once per 5 min while the sensor disagrees. Writer never writes caps early — start−2 is helper-flip only. |
| F-09 non-atomic JSON | State durability unaddressed | Every state file tmp + `os.replace`; `Intent` + `WriterState` mirrored on `sensor.ai_solar_intent`; history JSONL append; a truncated file can no longer lose a fill (startup re-derives from the sensor). |
| F-19 DST 25 Oct 2026 | Local-clock slot math | `Facts` grid is built on **UTC epoch** HH slots (94/96/98 on transition days); helper windows are local-clock, so a rail forbids a window that touches the repeated or missing local hour on a transition night (a window may start after it). Rev 72: each piece of a midnight wrap is tested on its own calendar day. Saturday 23:30–05:00 through Sunday 01:00 is a fold window. Sunday night 23:30–05:00 is not. The kept piece is 02:00–end dated on the fold day. Explicit test in the parity harness. Out of scope: HA Jinja `strptime` itself (unchanged, guarded by the rail). |
| F-10 exception → stale plan | Not stated | `policy.decide` is pure; `app.py` maps any exception to `Intent(hold, reasons=[exception])`, `ok=False`, persistent notification; writer keeps live windows only. |
| F-12 / F-14 p10 and horizon contracts | Would have been copied into `facts.py` | `Facts` carries **one** p10 series (single documented blend, site scale applied once) and one tri-state horizon `ok / unknown / bad`; policy fails closed on `unknown`. |
| F-13 `pv_scale` clip | Kept module, silent clip | `present.py` raises a persistent notification when `pv_scale` sits on a clip bound for ≥3 days. Site fix is operational, out of the planner’s scope. |
| F-24 recorder outage | No negative cache | `facts.py` caches an empty recorder result for 5 min. |
| F-05 retry storm | Cadence sketch only | `app.py` owns one retry timer (cancel-before-schedule, 15 → 30 → 60 min back-off, stop 18:00). |
| F-17 sell→charge same day | Implicit in “state machine” | Made explicit: SELL and CHARGE machines are independent; the charge timer derives from `Intent.charge.start` even while a sell is live; live sell no longer forces Force Grid OFF (rails already forbid overlapping windows). |
| F-18 midnight-crossing window | Not stated | Split at the 00:00:30 restamp into two today-only programs; card shows one window. |
| F-25 mid-sell tighten | “immutable” was too strict | Safety-monotone rule above. |

Out of scope for the proposal (operational, not planner architecture): Solcast site configuration (F-13), HA duplicate `stamp_valid_date` automations (F-21, one-off cleanup), the Python 3.12 test environment (F-06 — but green suite is a stage-1 gate).

### 17.2 A normal day

00:05 day-flip run (facts cache refreshed) → Intent for today from tomorrow’s stored charge → writer `charge=reserved` (helper OFF, date today) → `run_at(start−2)` → `live` (helper ON) → HA writes `c1–c4/c6=target;c5:10` → `run_at(end+15s)` → `idle` → HA writes 10. Daylight: events only when SOC crosses the Intent’s trigger band or Solcast moves materially. 16:05 Agile-complete → e.g. D18: `sell 17:30–19:00 keep 23` + `charge tomorrow 09:30–16:00 →100` → writer `sell=armed` (helper ON, date today; HA writes `swm:0` at 17:30 while SOC &gt; 23, `swm:2` after) and `charge=reserved(tomorrow)` stored in state → overnight: no runs unless SOC crosses the trough band → 00:05.

### 17.3 Cadence (event decide + sync apply)

**Full trajectory:** 00:05; 16:05 (+15/30/60 retry until both Agile sides ≥12 HH or 18:00); Solcast remaining/tomorrow moves ≥1/2 kWh; SOC off the last path (1 pp when ≤23 %); D31 residual crosses ~0.8 kWh or ±15 % remaining; live window end+15 s.

**5 min tick:** if the world is unchanged, **re-apply last Intent** (sync). No archive, no ROI, no recorder pull. This kills leftover helper clocks. It is **not** 288 money plans.

**Forbidden:** empty HOLD extras that skip apply because Export looks armed (that is how leftover wrap survived).

Fingerprint skip still avoids disk spam **after** apply has overwritten helpers. `last_payload` stops F-11 rewrite loops. Expected: a handful of full decides/day plus cheap syncs (vs 17–34 empty HOLDs).

### 17.4 Edge-case coverage map

| # | v2 handling |
| --- | --- |
| E1 | **Impossible by construction:** caps &gt; 10 exist only in `charge=live`; every other state programs idle; watchdog compares to state. One place. |
| E2 | **Impossible:** `reserved` always carries its start−2 timer; timers are re-derived from the Intent on every apply and on startup. |
| E3 / E17 | **Contained:** date lives in the Intent; helper `valid_date` is written as today only at `reserved`/`live`; 00:00:30 restamp timer; HA’s “date ≠ today → helper OFF” becomes a no-op backstop. |
| E4 | **By construction:** live window is *safety-monotone* (F-25): policy receives `facts.live_windows` and may raise `keep_soc`, lower `target`, or move `end` — never move `start`. No “keep started slot” logic in four places. |
| E5 / E11 | Policy rule unchanged (whole ≤0 cluster, lead, ceiling 100 only at ≤0) — now checked once by the slot simulation. |
| E6 | **Impossible:** rails do not score money; no rebuild / restore loop; a D18 plan passes rails or is held with a reason. |
| E7 / E18 | 6–10 runs/day; day-keyed cache; fingerprint skip; JSONL append. |
| E8 | Startup re-derives writer state from `sensor.ai_solar_intent` + helpers; `soc_valid` from Facts (last-good TTL kept); live windows untouched. |
| E9 | 16:05 + one retry chain; `retry_rates` no longer keyed on today’s export count at 00:05. |
| E10 | `solcast_ok` false → cover fails closed (same as now). |
| E12 | D30 via the trajectory; **one** floor constant (20) and **one** target (`Intent.charge.soc_end`); 15 documented as hardware only. |
| E13 | D27 load model unchanged inside `facts.py`. |
| E14 | Written writer contract; `solarSell` automation stays separate (different key) or is retired by the owner — not by the planner. |
| E15 | Payload builder + forbidden-key set unchanged in `writer.py`. |
| E16 | **Impossible:** one 96-slot grid — no today/tomorrow picker duality; rails check a slot’s own price. |
| E19 | One number: `Intent.charge.soc_end`; ceiling is a rails constant; helper 95 unused. |
| E20 | Single-flight kept. |
| E21 | **Contained:** one retry timer with back-off in `app.py` (F-05). |
| E22 | **Contained:** 5-min negative cache in `facts.py` (F-24). |
| E23 | **Impossible:** atomic writes + sensor mirror; no `pending_charge.json` (F-09). |
| E24 | **Contained:** UTC-epoch grid + transition-night rail; HA Jinja unchanged (F-19). |
| E25 | **Helper program:** split at 00:00:30 (F-18). **Leftover clocks:** overwrite on apply (C16). C15 twelve-cell table is closed residual. |
| E26 | **Impossible:** independent SELL / CHARGE machines; timer from `Intent.charge.start` (F-17). |
| E27 | **LOCAL fix carried into `facts.py`:** one p10 contract (F-12) — must be fixed, v2 does not fix it by shape. |
| E28 | **LOCAL + alert:** `forecast_accuracy.py` kept; clip alert in `present.py` (F-13). |
| E29 | **Contained** (primary): AD writes only the watchdog revert; all HA writers queued; midnight expiry retired/staggered. **Impossible** in §17.8 (F-02). |
| E30 | **Impossible:** pure policy; exception → hold Intent, `ok=False`, notification (F-10). |
| E31 | **LOCAL fix still needed** (HA YAML, stage 1); watchdog backstop (F-03). |
| E32 | **Contained:** helper-flip-only lead; HA compares with `last_payload` (F-11). **Impossible** in §17.8. |

### 17.5 Estimates (vs today)

| | Today (rev 59) | v2 target | Confidence |
| --- | --- | --- | --- |
| Non-empty lines | ≈14,800 v1 + shipped v2 writer ~4.3k leftover classifier | After P7+P6: facts+policy+rails+thin writer+present+app ≈5–8k (not the old 4.5k overnight). Writer target 400–800 if apply is dumb. Pack stays fat until P6. | M |
| Plans / day | 17–34 | 6–10 | H |
| Recorder / LTS pulls | most runs (30-min TTL misses) | once per day + startup | H |
| Disk writes / day | ≈45 MB (1.5 MB history rewrite × runs + 90 KB archives) | &lt;0.5 MB (JSONL append, 10 KB archives) | H |
| Places that encode charge state | 7 | 1 | H |
| Places that enforce “live window immutable” | 4 | 1 | H |
| Validator rules re-scoring money | V7 V8 V10 V10b V14b | 0 | H |

### 17.6 Risks

- **Money-logic regression while re-expressing D18/D29/D30 on one trajectory** (M). Mitigation: shadow parity (§17.7) against archived contexts; start archiving full `Facts` now so the harness has complete rates (today’s `plan_*.json` truncates export lists).
- **Writer rewrite on a live inverter** (M). Mitigation: shadow-compare expected helper state vs current actuator output for a week. HA YAML in stages 2–4 stays at the stage-1 hygiene contract (below); optional cut is §17.8 after stage 4 soaks.
- **HA-side contract drift** (L): stage 1 applies hygiene only — F-03 (`queued`, `in_window` every stop mode, default target 10, drop `battery_soc`) and F-20 (`min_soc` default 20). Do not rewrite the writer contract in stages 2–4. Alternative §17.8 is the later HA cut.
- **Kill-switch independence** (L in primary; see alternative).

### 17.7 Staged migration (prove parity before switching writers)

1. **Now (docs only, rev 60):** freeze the contract; catalogue above is the acceptance list.
2. **Stage 1 — LOCAL must-fixes inside selectable v2 (rev 61, landed except as noted).** v1 product code was not changed. **Must-fix first (from the code review):**
   - **F-01** re-run `validate_plan` after the post-rail mutations (or move them before the rails) and refuse to actuate when the plan changed; test V15 FORCE_OFF + `prefer_negative_arbitrage` → `charge.enabled=False`.
   - **F-03** Force Grid enforce: `mode: queued`; `in_window` required in **all** stop modes; default target 10; drop the `battery_soc` trigger (HA YAML — the only HA edit in stage 1, together with F-20).
   - **F-04** `reserved_arm` timer survives hold-only extras: cancel only when the new plan positively removes the charge with valid rates/forecast, or re-derive the timer from pending/helpers on every run; test reserve → hold with export count 0 → timer still set.
   - **F-05** single `_retry_timer` (cancel-before-schedule, back-off, stop 18:00).
   - **F-06** green test suite (fix the six stale assertions) and a pytest gate before Samba deploy.
   - **F-07** `build_performance_review` once per day (`primary_daily` / `midnight_arm`), aggregated per calendar day; stop labelling policy plans “fallback”.
   - **F-20** HA Export enforce `min_soc` default 20 (and AD fallback 20, not 10).
   Then the cadence/hygiene items: fingerprint skip; `extra_cover` only within 3 pp of keep / trough; drop the 00:05 `retry_rates`; JSONL decision history + atomic writes (F-09); publish-on-change (F-15); negative recorder cache (F-24); ROI at 16:05 only; day-keyed cache; delete Grok wire, `recompute_export_revenue_gbp` (F-08) and `apps.yaml` keys (F-22). Verify: runs/day ≤ 12, identical plans/day, suite green, no validator error on an actuated plan for 7 days.
3. **Stage 2 — `policy.py` in shadow:** compute `Intent` every run, log diff vs the live plan (mode, windows ±0 HH, kWh ±10 %, keep / target ±2 pp). Target ≥95 % parity over 10 days including one D18 evening, one ≤0 fill day, one bridge night, one BMS-slice night. Replay against the 876 archived plans where the archive has enough rates.
4. **Stage 3 — switch the decision** to `policy.py` + `rails.py`; delete `prefer_*` soup, post-policy re-apply, validator economics and the rebuild loop. Actuator unchanged.
5. **Stage 4 — `writer.py` in shadow** (expected helper state vs actual for 7 days incl. one reserved-today window and one midnight rollover), then switch; delete `pending_charge.json`, `midnight_arm` arm step, `reserved_arm`, `high_cap_payload_blocked` paths (the invariant is now structural). HA automations unchanged.
6. **Stage 5 — cleanup:** bak pile, Phase 1 helpers, `live_*_lf.py`, ceiling helper.

### 17.8 Alternative (one physical writer, HA as dead-man’s switch)

Same components, but `writer.py` writes `v2#swm:*` and the cap payload itself at its own timers, and the two HA automations are cut to their **revert branch only** (“helper OFF or date ≠ today or out of window → idle caps / `swm:2`”, ~10 lines of YAML each). Pros: one copy of `in_window`, no minute-tick Jinja duplicating Python, no cap read-back referee. Cons: if AppDaemon dies mid-window the HA revert still fires (good), but nothing arms (acceptable: fail-closed); HA automation YAML must change (out of the “never touch HA” comfort zone). Confidence **M**. Recommended only after the primary’s stage 4 has soaked; not as the first move.

**Not proposed:** Predbat; writing `sellTime*`; collapsing to AppDaemon-only with no HA backstop; changing the money rules’ semantics.

---

## 18. Delivery roadmap — v2 (doc-only, rev 64)

**This section is a pointer, not the build spec.** Implementers build against [`V2-DELIVERY-ROADMAP.md`](V2-DELIVERY-ROADMAP.md). That file freezes C1–**C16**, phases P0–P7, E/F matrix, tickets, and locked questions. Architecture: [`topics/architecture.md`](topics/architecture.md).

- **Status:** document only. **Not an implementation.** Production stays on v1. Do not deploy, restart AppDaemon, write to `Z:`, or edit HA unless the owner asks.
- **Already shipped (P0–P4 code + C15):** selectable v2 + shadow. P4 soak is calendar. C15 leftover classifier is **closed residual**.
- **C16 / P7 (2026-09-08):** world → slot trajectory → trough need → dumb apply. Two-timescale load (D31). 5 min sync re-applies last Intent. Next **code** when the owner asks. Selector stays v1. P4 95 % vs v1 is **not** a P7 veto.
- **the owner 2026-09-07 (Q1–Q5 locked):** Q1 **No**. Q2 **No** (no §17.8). Q3 **leave `solarSell` ON**. Q4 Solcast site = operational homework. Q5 calendar soak on **shipped** C15 v2.
- **the owner 2026-09-08 (Q6 locked):** trajectory is the target architecture. Implement P7 only when asked. Do not hunt leftover wrap.
- **If this file and §17 disagree on money semantics, §0–§15 win. If they disagree on need math, leftover programs, cadence, or delivery order, the roadmap + `topics/architecture.md` win.**
- **Canvas:** `ai-solar-v2-delivery-roadmap.canvas.tsx`.
