# Cloud Agent Handoff

Start-here guide for an AI agent picking up work in this repository. Pair this with
`AGENTS.md` (adherence rules), `MEMORY.md` (locked decisions + router), and
`CURRENT_STEP.md` (the task in flight).

> This file is maintained by agents. Keep it current whenever the run/test commands, the
> environment, the test baseline, or the safety rules change.

## 1. What this project is

The **Daily Grok Energy Arbitrage Planner** ("AI Solar") — a Home Assistant AppDaemon app
that plans home-battery charge/discharge and grid export against Octopus Agile tariffs for
a single site (Surrey UK, Europe/London), to minimise the house electricity bill.

The live system runs on the Home Assistant host and drives a SunSynk/SolarSynk inverter
through existing HA helpers via a Phase 2 **overlay**. This repository is the design +
source-mirror + test workspace, not the live runtime.

## 2. Repository layout

| Path | What it is |
|---|---|
| `Daily-Grok-Energy-Arbitrage-Planner-Design.md` | The design spec (authoritative). |
| `Daily-Grok-Energy-Arbitrage-Planner-Design.docx` | Generated Word version of the spec. |
| `md-to-docx.js`, `package.json`, `package-lock.json` | Node tool that builds the `.docx`. |
| `ha-deploy/` | Mirrors of the AppDaemon planner modules (`live_*.py`), deploy scripts, and the `test_*.py` suite. |
| `MEMORY.md` | Locked live rules (one screen) + router to `topics/` (topics live outside this repo). |
| `CURRENT_STEP.md` | The immediate compile/deploy/verify step. |
| `INVERTER_SETTINGS.md` | SolarSynk v3 write API reference. |
| `visuals/` | Design visualisation JPEGs. |
| `.cursor/environment.json`, `requirements-dev.txt` | Cloud Agent dev environment config. |

Note: `MEMORY.md` refers to `topics/*.md` and to AppDaemon paths like
`/addon_configs/a0d7b954_appdaemon/apps/ai_solar/`. Those are **not** in this repo; they
exist on the maintainer's machine and the HA host. Do not assume they are checked out.

## 3. Environment setup

Handled automatically on Cloud Agents by `.cursor/environment.json`
(`npm ci` + `pip3 install --user -r requirements-dev.txt`). To set up manually:

```bash
npm ci
pip3 install --user -r requirements-dev.txt
```

Toolchain: Node 22, Python 3.12 (both provided by the default base image).

## 4. How to run and verify

### Build the design document

```bash
node md-to-docx.js
```

Produces `Daily-Grok-Energy-Arbitrage-Planner-Design.docx` (a valid Microsoft Word 2007+
file, ~70 KB). This is the full end-to-end behavior of App 1.

The `.docx` is **derived** from the `.md` and is committed for convenience. It must be
regenerated and committed whenever the `.md` changes; a `.docx` whose "revision" no
longer matches the `.md` header is stale and should be rebuilt with this command.

Note: every run writes a byte-different `.docx` even when nothing changed, because
`docProps/core.xml` embeds creation timestamps — so `git status` will always show it
modified after a build. To judge whether the content actually changed, compare the
"Core Spec (revision N)" text (or `word/document.xml`) rather than the raw bytes. Do not
commit a rebuilt `.docx` unless the `.md` changed.

### Run the planner test suite

```bash
python3 -m pytest ha-deploy/ -q
```

**Expected baseline (5 Dec 2026): `668 passed, 37 failed`.** The 37 failures are pre-existing
and were unchanged by the Nov–Dec 2026 work; they are tests written for earlier design
revisions, and the production code on the HA host is the reference (live code is at rev 64). They are deterministic (explicit dates, no clock dependence)
and are not a regression. Do not edit planner logic to make them pass unless the task is
explicitly to restore that superseded behavior. If any of the 668 previously-passing tests
start failing, that **is** a regression — investigate.

## 5. What cannot be done from a Cloud Agent

- Deploying to the live AppDaemon host (Samba copy of `live_*.py` + MCP restart of
  `a0d7b954_appdaemon`). That requires access to the HA host / mapped Samba shares.
- Reading/writing live inverter or HA state.
- The commands in `CURRENT_STEP.md` (paths under `/addon_configs/…`, `ha apps restart`).
  They target the HA host. The local equivalent for compile/grep checks is the mirror in
  `ha-deploy/live_<module>.py` (e.g. `ha-deploy/live_performance.py`).

Do the code and test work here; leave the deploy step to the maintainer's environment
described in `MEMORY.md` › Deploy.

## 6. Safety rules (never break)

See `MEMORY.md` for the authoritative, current list. The non-negotiables:

- Control is an **overlay** — never rewrite `sellTime*`, `pav`, `energyMode`, `Pac`, or
  `solarSell`.
- Never write high Force-Grid SoC caps (`c1–c4/c6`) outside a planned charge window;
  `c5` stays 10; helper-off/watchdog reverts caps to 10%.
- Honor the D30 BMS 20% drain floor; the plan path is policy-only (no Grok API on plan).
- Not this product: Predbat, legacy unprefixed `export_schedule_*` control, Capex payback
  UI.

## 7. Where decisions live

- Current locked rules and the decision map: `MEMORY.md`.
- Detailed policy/math and history: the `topics/*.md` files referenced by `MEMORY.md`
  (outside this repo).
- The immediate step: `CURRENT_STEP.md`.

---

# Appendix: maintainer handoff (local copy, kept when merging main)

### Cloud agent handoff — AI Solar

**Mission:** Continue development and ops of the Daily Grok Energy Arbitrage Planner — a Home Assistant AppDaemon system that optimises battery charge/discharge and export for house £ savings at Surrey UK (Europe/London), without rewriting SunSynk core inverter settings.

---

### Repo & workspace

- **GitHub (cloud remote):** https://github.com/naximov-collab/Solar — `main` @ `e1aa78a` (*Initial commit: AI Solar planner workspace (rev 55+)*)
- **Local workspace:** `C:\Users\owner\grok\ai-solar`
- **Git status (2026-09-01):** clean working tree, branch `main` up to date with `origin/main`. This handoff file is new and uncommitted until the owner commits it.
- **Origin push to Cursor-hosted repo blocked** — no namespace / no `owner-account` access. **GitHub is the cloud remote.**
- **Design doc:** `Daily-Grok-Energy-Arbitrage-Planner-Design.md` — **Core Spec rev 56** (≤0p cluster fill, D29 cover-first, D30 BMS 20% drain floor)
- **Router memory:** `MEMORY.md` in repo root — points to topic files; do not append revision changelogs there
- **Topic memory (durable):** `C:\Users\owner\.grok\memory\ai-solar-a76ce209\topics\` — core-spec, architecture, operations, surplus-and-load, solarsynk-v3, validator, self-learning
- **Skills (read before deploy/design work):**
  - `C:\Users\owner\.grok\skills\ai-solar-design\SKILL.md`
  - `C:\Users\owner\.grok\skills\ha-step-by-step-build\SKILL.md`
  - `C:\Users\owner\.grok\skills\route-memory\SKILL.md` (new decisions → topic files)

---

### Deploy path

| What | Where |
|---|---|
| **Samba (preferred on the owner's PC)** | `Z:\a0d7b954_appdaemon\apps\ai_solar` (Z: → `\\HOMEASSISTANT\addon_configs`) |
| **UNC fallback** (TUI / no Z: drive) | `\\HOMEASSISTANT\app_configs\a0d7b954_appdaemon\apps\ai_solar` |
| **Local source mirrors** | `C:\Users\owner\grok\ai-solar\ha-deploy\live_*.py` |
| **AppDaemon slug** | `a0d7b954_appdaemon` |
| **HA MCP namespace** | `user-home-assistant` |
| **Runtime data** | `/config/ai_solar/` — `last_*.json`, `history/plan_*.json`, `forecast_accuracy.json` |

**File map** (`ha-deploy` → runtime):

| Local | Deployed |
|---|---|
| `live_planner.py` | `planner.py` |
| `live_surplus.py` | `surplus.py` |
| `live_packager.py` | `packager.py` |
| `live_validator.py` | `validator.py` |
| `live_actuator.py` | `actuator.py` |
| `live_plain_english.py` | `plain_english.py` |
| `live_grok_client.py` | `grok_client.py` |
| `live_forecast_accuracy.py` | `forecast_accuracy.py` |
| `live_performance.py` | `performance.py` |

**Deploy workflow (agent default — not SSH):**
1. Backup each target: `*.bak_yyyyMMdd_HHmmss`
2. `Copy-Item` local → Samba path; **SHA256 must match**
3. Restart AppDaemon via MCP: `ha_manage_addon` slug `a0d7b954_appdaemon` action `restart`
4. Verify via **sensor attributes** (`sensor.ai_solar_*`) — prefer over log grep
5. MCP **cannot write AppDaemon app sources** — Samba for files only

---

### Live system state (rev 55–56 policy)

**Phase 2 overlay live** since 2026-08-17. Gates: `input_select.ai_solar_control_phase=inverter_live`, kill ON, `actuator_writes_enabled=true`, rails. Overlay only — **never rewrite the six SunSynk times.**

- **Sell** = Export Schedule `v2#swm:0` / `v2#swm:2`
- **Charge** = Force Grid caps (`c5` stays **10** always)
- **Plan path is policy-only — no Grok API** (tips removed; `plain_english` is local)
- **Primary run:** 16:05 (`input_datetime.ai_solar_primary_run_time`); north star = house **£**, not export kWh

**Policy stack (priority order):**
- **D30 BMS 20% drain floor** — never plan a trough below 20%. Hardware BMS still force-charges ~15→30% at live tariff. Helper **15** is a *sell* floor only — do not change it. D30 is the *drain* floor. Do not fill to 30%.
- **D28 weather-bridge** — p10 cover includes today; cloudy stretch fills toward 100% and sells only clip
- **D18** arbitrage — correctly **OFF during D28 weather-bridge**; logic still live when p10 covers post-refill
- **D25, D19, D17 + D26** mean reserve / hole-charge
- **D29 agile buy (rev 56):** cover-first; **≤0p always force-charges** toward 100% (need = headroom, even if D28 off / p10 already covered). Picker uses the **full ≤0 cluster** (not single cheapest HH); if still short, grow into adjacent 15p-eligible slots (never 16:00–20:00). **Fill 100% only at ≤0p.** 15p-vs-peak is cover-slice only. Tomorrow ≤0 fill stamped even if today's cover pick misses. `c5` stays 10.

**Safety / UX guards:**
- **Charge-cap failsafe:** no high Force Grid caps (`c1–c4/c6`) outside planned charge window; helper-off / watchdog reverts caps to **10%**
- **§7 Option B house card:** slim `full_text` — mode, windows+£ when live, battery %, soft why, compact House/Sun forecasts. Engineer dump stays off the house message.
- **SOC restart guard (2026-08-30):** never publish `Battery ~0%` from unavailable/unknown/false-zero after HA restart. Use last-good SOC (TTL) or soft-wait + hold overlay; real low SOC (5–15%) still plans.
- **Mid-sell (19:07 fix, rev 48 hardened):** keep in-progress HH; skip `extra_soc` while armed export window is live
- **D22 holiday settle:** away days still get load actuals from full meter history (labelled `(away)`); D11 training + D22 load-scale ratios still skip holidays
- **D27 holiday:** load insight only (Overview toggle + from/to) — not a vacation scene, not the kill switch

---

### Changes deployed this session (Aug 29–31 2026)

1. **Plan message Option B** — summarised House/Sun forecasts in slim `full_text` (`plain_english.py`)
2. **Holiday load actuals fix** — forecast card backfilled 24–28 Aug away-day actuals labelled `(away)` (`performance.py` / D22 settle)
3. **SOC restart guard** — false 0% after HA restart no longer published to plan message (`planner.py` / overlay hold)
4. **≤0 negative import (rev 56, ~30 Aug)** — always charge to fill; picker uses full ≤0 cluster not single cheapest HH; extend with cheap slots if short (`surplus.py`)

---

### Reviews & open items

- **Architecture review:** keep current shape; simplify later (PolicyIntent idea). Canvas: `C:\Users\owner\.cursor\projects\c-Users-owner-grok-ai-solar\canvases\ai-solar-architecture-review.canvas.tsx`
- Spring 2025 baseline bills were taken from statements; earlier finance-app figures were wrong
- **D18 arbitrage review:** correctly OFF during D28 weather-bridge; re-evaluate when p10 covers post-refill
- **Heat Miser:** HA can set floor limit **28°C**; cannot change install/system type in HA
- **Overview dashboard:** Wiser removed from Overview
- **CURRENT_STEP.md** in repo points at recommendation audit trail (`performance.py` / `recommendations.jsonl`) — verify + restart if continuing that thread

---

### Do not

- Rewrite `sellTime*` / `pav` / `energyMode` / `Pac` / `solarSell`
- Use Predbat as this product
- Default to SSH deploy — **Samba direct deploy is the agent default**
- Commit secrets (`.env`, credentials); `node_modules` is gitignored
- Append revision changelogs to `MEMORY.md` — route new decisions to topic files
- Use legacy unprefixed `export_schedule_*` for new AI Solar control

---

### Key entities & dashboards

- Plan summary: `sensor.ai_solar_plan_summary` attr `full_text`
- Forecast accuracy: `sensor.ai_solar_forecast_accuracy` (+ `history_table_html`)
- Kill switch: `input_boolean.ai_solar_kill_switch`
- Holiday: `input_boolean.ai_solar_holiday_mode` + `input_datetime.ai_solar_holiday_from` / `_to`
- Dashboards: Plan view `ai-solar`; Octopus accuracy tab `/octopus-costs/accuracy`
- Inverter write API reference: `INVERTER_SETTINGS.md`

---

### First tasks if continuing

1. **Commit this handoff file** — `CLOUD_AGENT_HANDOFF.md` is new; repo was otherwise clean at `e1aa78a`
2. **Read `MEMORY.md` + relevant topic file** before any policy or deploy change
3. If picking up recommendation audit: follow `CURRENT_STEP.md` (compile `performance.py`, restart AppDaemon, check logs)
4. Any further code changes: deploy via Samba, SHA256 verify, MCP restart, confirm on live sensors

---

*Handoff compiled 2026-09-01 from session work Aug 29–31 2026. Owner: paste this entire document into a new Cursor cloud agent chat to bootstrap context.*
