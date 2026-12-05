# Architecture (trajectory)

Use when: how leftover energy and kWh-need are computed, how a plan reaches the inverter, v1/v2 switch, cadence, or leftover helper clocks. Money D-rules stay in the Core Spec. Build order and conflict IDs stay in `V2-DELIVERY-ROADMAP.md` (**C16**).

> **Live state, 2026-11-13:** production runs **v2** (`ai_solar_architecture` = v2) with the **Cosy** strategy (`cosy_policy.py`; Flux family caps 18 %). The "production stays on v1" lines below are historical. Inverter writes go through a one-slot mailbox with an empty-before-write rule for every writer. See `MEMORY.md` → Current and `chat-export-2026-09-18/ACCESS-AND-DEPLOY.md` → Inverter mailbox. Audit: `HA-AUDIT-2026-11-13.md`.

**Rev 64 (2026-09-08) target shape; rev 66 cheapest-≤0 priority is live on v1 and v2 (2026-09-26).** Production stays on **v1**. This file is the **target** architecture: world snapshot → slot trajectory → windows from the trough → dumb apply. It replaces leftover-vs-tonight (**C15**) as the writer design. C15’s twelve fixtures are **closed residual** — do not add a 13th cell. Do not treat the 7–8 Sep hunt log in `~/.grok/memory/ai-solar-a76ce209/topics/architecture.md` as open tickets.

P7 is on the HA v2 modules. Do not flip `input_select.ai_solar_architecture` to v2 (P5 is owner-only).

---

## 0. Live today vs this target

| | Live now (selector **v1**) | This file (target) |
| --- | --- | --- |
| Decision | v1 pack → surplus blobs → D-modes → validator rebuild | Facts world → one slot path → D-rules as **constraints** |
| Need (kWh) | `remaining_today + after_midnight − planned_PV`, then clocks | Trough of a half-hour SOC walk |
| Load | D11 shape × one in-day scale on **all** remaining slots | Shape + D22 slow level + **short residual that expires** (D31) |
| Leftover electricity | Mixed with leftover **programs** on HA helpers | **SOC now**. Helper clocks are not energy |
| Writer | C15 leftover-vs-tonight classifier (~4.3k lines) | Idempotent apply. Overwrite ghosts. Three rails only |
| Cadence | Empty HOLD extras that skip apply | Full path on events; 5 min **sync** re-applies last Intent |
| Predbat | Off. Not the product | Same *physics* (receding path). Not their optimiser, MLP, or inverter writes |

v1 production behaviour is unchanged until P6. **P8-13** closed-loop landed 2026-09-14 14:36. **P9** cost chooser (`chooser.py`) is the v2 decision layer — D-rules filter, objective scores. Selector still **v1**. Shadow compare stays; same clocks + kWh mismatch is `expected_c16`. Do not flip. P9-06 soak is owner-only. **2026-09-18 08:11:** D29 `fill_100` leads only adjacent **≤2p** HH (`FILL_LEAD_MAX`; 6 Sep 08:30 @1p). Do not lead at 15p (5 Sep D18 morning, G1′ −£4.59→−£3.38). Do not thin unpublished cover to 4.2 / tonight-only (9 Sep save becomes 10 Sep @31p). Closed-loop G1′ Δ **−£4.69**; G2 **1 vs 3 PASS**. Leftovers: 19 Aug D30 vs v1 3h<20; 6 Sep until-fill restack still hides the 08:30 lead; 9 Sep p10 6.9. Selector **v1**. Bak `trajectory.py.bak_20260918_081121`.

---

## 1. First principles

1. **Leftover energy is SOC.** Read it. Recompute need from now. Do not remember last night’s kWh window.
2. **Leftover programs are not state.** HA restamps `valid_date` to today after midnight. Last night’s `17:30–00:30` is a ghost. Tonight’s Intent **overwrites** it.
3. **Prices are a published curve** until Agile lands (~16:00). Simulate to the last known slot. Do not invent tomorrow’s 4–7pm. Fail-closed or hold past unpublished Agile.
4. **PV scale is slow; remaining-today clouds move.** D24 replace-not-stack. Intra-day bias on today’s remaining slots only. Never smear remaining PV as `hours_left × blob`. Planned expected PV for cover; p10 only for the weather-bridge.
5. **Load is the input that evolves.** Shape is stable. House level drifts over days. This hour can spike and die. A morning wash must not rewrite 02:00 drain.
6. **Windows are outputs.** Duration = kWh / inverter kW. Not memory.
7. **Live start is the only actuation memory.** If a session is already ON and this Intent is the same session, do not move start. End may tighten. Keep / target may move (safety-monotone).
8. **Apply is dumb and never skipped** because Export or Force Grid looks armed.
9. **Not Predbat the product.** No neural load. No minute-by-minute cost DP. No `sellTime*` / `pav` / `energyMode`. HA stays the physical mailbox writer (Q2 locked No).

---

## 2. Pipeline

```text
facts.py   → World / Facts   (now, SOC, last known prices, planned+p10 PV per HH,
                              load shape × slow × short residual, holiday,
                              live session + start if helper ON)
policy.py  → Intent          (walk the horizon; need = trough lift; sellable =
                              surplus that still leaves p10 cover; D-rules are
                              constraints on that path; windows from kWh / kW)
chooser.py → Intent'         (P9: ≤12 candidates scored with wear + terminal;
                              D18 / ≤0 fill stay constraints. Flag default ON)
rails.py   → Intent'         (invariants only; never scores money; no rebuild)
writer.py  → helpers         (write those windows; overwrite leftover clocks;
                              SELL{idle,armed,live} × CHARGE{idle,reserved,live})
present.py → §7 card, sensors, JSONL
v2.py      → full decide on events; 5 min sync re-applies last Intent
HA         → Export swm 0/2 + Force Grid caps (c5 = 10). Payload sentence below.
```

Selector: `input_select.ai_solar_architecture` (`v1` / `v2`). Unknown → v1.

**HA payload** (necessary, **not** sufficient): helper ON ∧ `valid_date` = today ∧ in window ∧ SOC test → payload; else idle. After midnight HA restamps `valid_date` to today, leftover wrap clocks **satisfy that sentence**. The extra gate is **not** a leftover-vs-tonight table. It is: WriterState owns a **live** session **or** this apply just wrote tonight’s Intent. Ghosts die on the next apply.

---

## 3. World snapshot

Every full decide builds one immutable Facts object:

| Field | Source | Horizon |
| --- | --- | --- |
| `now`, `soc`, energy, capacity, P_charge, P_export | Inverter / last-good SOC (TTL 30 min) | Instant |
| Import / export p per HH | Octopus remaining + published tomorrow | **Last known slot only** |
| PV planned per HH | D24 daily `site × raw` plus **v2 per-bucket** morning/midday/afternoon scale (14d, clip 0.50–1.10); intra-day on **today remaining**; high-spread days lean expected only | Solcast days |
| PV p10 per HH | Solcast p10 × site (and bucket) scale × empirical p10_scale; **not** spread-leaned | Weather-bridge |
| Load shape per HH | v1: D11 weighted **mean**. **v2:** per-slot weighted **median**, tighter day-type (1.0 / 0.6 / 0.2; same-weekday only when ≥4), both tails dropped | Each forward day |
| Load slow scale | v1 D22 5d 0.85–1.15. **v2** `load_bias_14d` 0.70–1.20 on unbiased 00:05 | Whole days |
| Load short residual (D31) | Last 1–3 h vs shape × slow | **Next 2–4 h, then 0** |
| Holiday | D27 40% + 1.5 kWh occasional | Overlapping hours |
| Live session | Helper ON ∧ in window ∧ same session as last Intent | Start pinned |

Recorder / LTS stay **day-cached**. Empty recorder → 5 min negative cache (F-24). Horizon object stays C5: `{state: ok \| unknown \| bad, p10_deficit_kwh, mean_deficit_kwh, days}`. Policy fails closed on `unknown`.

---

## 4. Load — two timescales (D11 + D22 + D31)

| Layer | Learns from | Applies to | Must not do |
| --- | --- | --- | --- |
| **Shape (D11)** | Weighted HH history | Every forward day | Let Grok or Predbat ML invent kWh |
| **Slow level (D22)** | Last 5 completed actual÷forecast | Whole days, including overnight and tomorrow | Train on holiday days |
| **Short residual (D31)** | Last 1–3 hours vs shape × slow | Next 2–4 hours only, then decay to zero | Scale 02:00 because of a 10:00 wash |

**v2 shape (2026-09-15):** `facts.v2_hh_profile_for_day` — recency × day-type **weighted median**, drop lowest **and** highest daily total, same-weekday-only when ≥4 samples. Built from surplus `daily_slot_profiles` metadata; **v1 `build_hh_load_profile` mean / 1.0/0.7/0.5 is unchanged**. Remaining today is still calibrated to surplus `remaining_today_kwh` so overnight kWh stays on the v1 total.

**v2 score the 16:05 leftover:** ledger `load_fc_1605_remaining_kwh` + `load_used_1605_kwh`; remaining actual = day actual − used. Card column + G6′ harness print. Skip remaining % if used is missing.

**v2 PV buckets + clear-sky:** morning 06–11 / midday 11–15 / afternoon 15–20 from archived Solcast HH + hourly `pv_etotal`. Spread lean on expected only when (p90−p10)/p50 is high. Card ☀ = clear-sky day (spread ≤ 0.50). Scheduled `extra_solcast_morning` at 06:30 (not live-window skipped).

Meter floor and D27 stay. Live power is a nowcast hint, not a new daily total.

**Worked miss (why D31 exists):** morning used 1.45× profile-so-far. Today’s one in-day scale is `1 + 0.85 × (1.45 − 1) ≈ 1.38` on **every** remaining slot. Overnight 18:00–07:00 then asks ~1.6 kWh extra buy. That is a wrong need, not a leftover-wrap miss.

**Cover / D18 / D30 must not** use `hours_left` to smear remaining PV or remaining load as one blob. Walk the slots.

---

## 5. Slot trajectory

For each half-hour from `now` until the last known Agile slot (and p10 weather as far as Solcast):

```text
SOC[t+1] = clip(SOC[t] + PV[t] − load[t] + grid_charge[t] − export_sell[t],
                floor = 20%,  ceiling = 100%)
```

No linear `pv * hours_until / hours_left`. No `remaining_today + overnight − planned_PV` as the need.

**Need (kWh to buy)** = lift required so the simulated trough stays ≥ **20%** until the next **real** cheap recharge (≤0 cluster only; when none is published, the walk stops at tomorrow 08:00). A positive-price pack fill is today's best-price valley, not a strictly-under-5p headroom fill (rev 69). That fill is not the trough walk.

**Sellable** = energy that still leaves p10 cover intact (D28). Clip-only on a cloudy stretch. D18 until-cheap still wins if tomorrow ≤0 can restore sold kWh.

**Fill toward 93%** at import ≤ 0 (headroom, whole cluster). A positive price fills the pack only as today's best-price valley (rev 69). 15p-vs-peak stays a cover-slice.

**Windows** = cheapest legal slots that deliver that kWh, length = kWh / P / η, rounded up to whole HH. They are outputs of this path.

---

## 6. D-rules are constraints on the same path

Priority is unchanged (Core Spec): **D30** always-on floor > **D28** weather attach → mode **D18 > D25 > D19 > D17** → **D26** mean reserve / hole-charge + **D29** agile buy. D23 gates buy-to-sell. D27 is load only.

They stop being separate leftover **programs**. They read one trough / one sellable / one slot grid.

| Rule | On the path |
| --- | --- |
| D30 | Trough ≥ 20% until next real recharge. Buy just enough. Do not fill to 30%. A 21:00+ preference yields to a slot before 16:00 when the 20% trip is earlier. Peak only when no such slot remains (rev 70). |
| D28 | On iff horizon `ok` and p10 (today remaining + forward) does not cover. Fill toward 100%; sell only p10 clip. Fail-closed on `unknown`. |
| D29 | Whole ≤0 window toward 93%. Positive-price pack fill is today's best-price valley only (rev 69). Else cover-slice to the next cheap slot. No charge 16:00–20:00. |
| D18 | Tomorrow ≤0 can restore sold kWh → sell to until-cheap keep (trough math, not blob). |
| D19 / D25 / D17 / D23 / D26 | Same £ tests, scored on the same remaining slots. |

---

## 7. Dumb apply (writer)

`apply(Intent)` writes the existing helpers. Compare `last_payload`. Write only on diff.

| Must | Must not |
| --- | --- |
| Overwrite leftover wrap / leftover morning clocks | Skip because helper ON / Export looks armed |
| Pin **start** while this session is live (I4 / C13) | Move start mid-window |
| Tighten end / raise keep / lower target | Invent tomorrow clocks on today’s Force Grid |
| Split a midnight-crossing window at 00:00:30 into two **today-only** programs (I16 helper program) | Treat leftover wrap as tonight because `valid_date=today` |
| Keep wrap charge **pending** while wrap sell is armed/live (both must not go live) | Run empty HOLD extras that preserve ghosts |
| Re-derive timers from Intent + WriterState on every apply and startup | Classify leftover vs tonight with a twelve-cell table |

**Three rails (physics + HA, not folklore):**

1. Monotone live start.
2. No tomorrow clocks on today’s helper — store in Intent / WriterState; stamp at 00:00:30 / plan at 00:05.
3. Live sell and live charge must not overlap. Same-night wrap pair may overlap at midnight on the **card**; charge stays pending until the sell has ended.

**Charge / sell machines** (unchanged names):

| State | Charge | Sell |
| --- | --- | --- |
| idle | helper OFF, caps 10 | Export OFF |
| reserved / armed | times + target + date, helper **OFF** until start−2 | Export **ON** before the window (armed) |
| live | helper ON, high caps ≤ target, `c5` = 10 | Export ON, in window |

High caps exist only in `charge=live`. Reserved charge with Force Grid ON before start−2 is a leftover helper — next apply turns it OFF and keeps the reservation.

**I5 extras (amended):** skip a **full decide** only while WriterState owns a **live** window (or an armed tonight sell that this Intent still owns and is approaching). Do **not** skip the 5 min **sync apply**. Do **not** skip because a leftover helper is ON.

**Pin / adopt:** pin live only if WriterState owns the session **or** this Intent still matches a live helper. Do not auto-pin leftover wrap on empty WriterState. Compose-authoritative HOLD (`primary_daily`, `run_now`, `button_state`, `architecture_switch`, `startup`) writes the new Intent (often idle leftover clocks). Extra / `midnight_arm` / `reserved_arm` still F-04-keep **owned** reserved (C3).

Fail-closed unknown horizon: do not restore unstarted D28 `cover`/`hole`. Keep `fill_bridge` / `bms_slice` / `d18_refill`.

---

## 8. Cadence

| When | What |
| --- | --- |
| 00:05 | Full trajectory (date flip, leftover programs die by overwrite) |
| 16:05 | Full trajectory (Agile complete). +15/30/60 retry until both sides ≥12 HH or 18:00 (C4) |
| Solcast refresh | Full if remaining-today or tomorrow planned PV moves ≥ 1 / 2 kWh |
| SOC off the last path | Full (band, or projected floor miss). 1 pp when SOC ≤ 23% |
| D31 residual crosses ~0.8 kWh or ±15% remaining | Full |
| Live window end +15 s | Full (next window is an output, not a leftover promote table) |
| Every 5 min, world unchanged | **Sync:** re-apply last Intent. No archive, no ROI, no recorder pull |
| Empty HOLD extra | **Never.** That is how leftover wrap survived |

Fingerprint skip still avoids disk spam **after** apply has overwritten helpers. `last_payload` compare stops F-11 rewrite loops.

Expected: a handful of full decides per day plus cheap syncs — not 288 money plans, and not 17–34 empty HOLDs.

---

## 9. Four SOC numbers (never merge)

15 = hardware BMS trip (never a helper) · **20** = D30 drain floor = `input_number.ai_solar_soc_floor` · 10 = idle / `c5` · plan target = `Intent.charge.soc_end` (90, or 100 on `fill_bridge` / D18 refill). Live sell keep = `export_schedule_min_soc` (D18 keep, often 23).

---

## 10. Predbat (principle only)

Predbat already snapshots the world, walks slots, and overwrites the inverter every 5 minutes. This architecture takes that **physics** and stops.

It does **not** take: their cost search, Load ML (autoregressive 5 min → weekday blend), 50/10 PV haircut stacked on site scale, car/iBoost/VPP, or mailbox writes. Their classic in-day smear is the same overnight bug D31 deletes. A deeper £ optimiser on a 1.6 kWh false need is still wrong.

Accuracy that matters here: the trough and the load timescale. Not more machinery.

---

## 11. C15 residual (closed — do not extend)

**What it was:** HA date-flip made leftover wrap look like tonight. WriterState ownership + time bands + twelve fixtures (T-P3-09). Shipped 2026-09-08 11:11. Suite mapped 32/32; full `ha-deploy` pytest 660/0.

**Why it is not the architecture:** it classified leftover *programs*. Need was still a blob. Empty HOLD extras skipped apply. That is the 7–8 Sep novel.

**Stop:** do not add a 13th leftover-wrap lock. Do not change `_same_or_tighten` / `_today_piece` / `_live_session_same` to chase leftover wrap. A live soak miss on **shipped** C15 v2 is observe-only unless the owner reopens P7. Energy/leftover work is **C16 / P7**, not another C15 cell.

The twelve cells remain a **regression pack** for the shipped writer until P7 replaces apply. After P7, those tests become “apply overwrites leftover clocks” / “wrap pair: sell live, charge pending” — not a taxonomy.

---

## 12. Implementer stop rules

1. A phase is done when **its acceptance table** is green — not when “no remaining bugs” feels true.
2. P4 **code** is the shadow hook + replay. P4 **soak** is calendar. Missing live D18 is not a coding task and is **not** a leftover-wrap ticket.
3. **Do not hunt leftover wrap.** C15 is closed. Next energy/writer work is P7 (trajectory + dumb apply) **when the owner asks**.
4. Do not flip the selector to v2 (P5 is owner-only).
5. Do not change v1 money / rails / actuator. Do not edit `packager.py` / `surplus.py` / `forecast_accuracy.py` to match (Q1 locked No) until P6.
6. Do not implement Predbat, Load ML, or §17.8 (Q2 locked No).
7. After P7 deploys once (selector still v1): stop. Watch soak. Do not reopen C15.

---

## 13. Mid-day architecture switch (unchanged)

To v2: adopt helpers (idle 10 if reserved/off; pin a live sell/charge). To v1: cancel v2 timers + failsafe idle if no live window. Production stays on v1 unless the owner is soaking.
