# AI Solar: a home battery planner that runs a real house

Started as a Grok-powered planner. **Has controlled a real inverter every day since August 2026.** Built by Ivan with Grok Build / Grok Bot agents, Cursor and Claude.

**Status: controlling a real inverter every day since 17 August 2026** (Phase 2 overlay went live at design revision 46). Still developed weekly: latest change 5 December 2026.

AI Solar is a Home Assistant (AppDaemon) system Ivan built for a house in Surrey, UK. Every day it decides when a 32 kWh home battery on an 8 kW SunSynk hybrid inverter should charge from the grid, hold, or sell back to the grid. It plans against Octopus Energy's half-hourly prices (Agile, then Flux from October and Cosy from November 2026), the solar forecast and the house's learned usage. Then it writes the plan to the inverter behind safety rails.

This repository is a cleaned showcase copy of my private working repo. It holds four projects that share one runtime:

| Project | What it does | Where |
|---|---|---|
| **1. The planner** | Plans charge, hold and sell each day, then writes it to the inverter safely | `ha-deploy/live_*.py` |
| **2. Solar battery card** | A read-only dashboard feed that explains today's plan in plain English | `ha-deploy/ai_solar_card/` |
| **3. Stored-energy cost** | Tracks what the energy in the battery actually cost, as a weighted-average cost pool | `ha-deploy/ai_solar_stored_cost/` |
| **4. Tariff comparison** | Prices the house's real metered half-hours on Agile, Flux and Cosy over 30 days | `ha-deploy/tariff_compare/` |

<p align="center">
  <img src="visuals/01-system-architecture.jpg" width="49%" alt="Early design: system architecture" />
  <img src="visuals/06-ui-plan-dashboard.jpg" width="49%" alt="Early design mock-up: plan dashboard" />
</p>

*The images above are design-stage visuals and mock-ups from revision 10 of the spec, not screenshots of the live install.*
> Screenshot placeholder: `docs/screenshots/battery-card.png` (the live "Solar battery" card, to be captured from Home Assistant).

## The problem
UK time-of-use tariffs pay off only if the battery is full before the 16:00–19:00 peak, sells only what the house won't need, and never runs below the battery management system's 20% floor. Off-the-shelf tools either needed hand-tuning every day or fought the inverter's own schedule. I wanted something that plans on its own, explains its choices and fails safe.

## How it is built

```mermaid
flowchart LR
  subgraph Inputs
    A[Octopus half-hourly prices<br/>Agile / Flux / Cosy]
    B[Solcast PV forecast]
    C[Learned house load<br/>half-hour profile]
    D[Battery SOC and<br/>inverter state]
  end
  A & B & C & D --> F[facts.py<br/>deterministic facts]
  F --> P[policy + chooser<br/>D-rules, cost chooser]
  P --> R[rails.py<br/>safety checks, fail-closed]
  R --> W[writer.py<br/>state machine + watchdog]
  W --> HA[Home Assistant helpers] --> INV[SunSynk inverter]
  P --> PR[present / explain<br/>plain-English plan]
  PR --> CARD[Solar battery card]
  INV --> SC[Stored-energy cost pool]
  A --> TC[Tariff comparison<br/>Agile vs Flux vs Cosy]
```

- **Planner (v2):** `live_facts.py` → `live_policy.py` / `live_chooser.py` → `live_rails.py` → `live_writer.py`, with tariff-specific policies in `live_flux_policy.py` and `live_cosy_policy.py`. There are about 32,000 lines of Python in the planner modules alone.
- **Safety:**
  - The planner never rewrites the inverter's six base timer keys. Control is an overlay only.
  - Charge caps are written only inside a planned window. A watchdog resets them to 10% if the planner goes quiet.
  - The 20% battery floor is a hard rail.
  - There is a kill switch.
  - Any failed rail means no write.
- **Stored-energy cost:** pure-Python maths with no AppDaemon imports, so it can be tested on its own. It counts grid charge at price ÷ charge efficiency and PV charge at zero.
- **Tariff comparison:** prices the same smart-meter half-hours on each tariff pair. It handles the 23- and 25-hour clock-change days by keying every slot on its UTC start.
- **Stack:** Python 3, Home Assistant + AppDaemon, Octopus Energy API, Solcast, SunSynk (SolarSynk v3 integration), Lovelace dashboards, pytest.

## Where Grok and AI come in (honestly)
- **It started as a Grok-powered planner.** The spec is still called *Daily Grok-Powered Energy Arbitrage Planner*. From July 2026, xAI's Grok was sent a slim JSON view of prices, forecast and battery state (`live_grok_client.py`, `build_grok_view` in `live_packager.py`) and returned a structured plan. A deterministic validator (V1–V16) checked the plan before anything reached the inverter. Grok never wrote an inverter setting directly.
- **Then the model was taken off the money path on purpose.** On 21 August 2026 the plan moved to a deterministic policy, because it is auditable, repeatable and costs nothing per run. `test_no_grok_on_plan.py` enforces this. The Grok client is still in the repo, and the design history records why the change was made.
- **AI agents do the coding, under Ivan's direction.** Ivan sets the goals, make the decisions (they are dated in the spec and in code comments) and approve every deploy. AI coding agents write and test the code: Grok CLI agents working with project skills and topic memory, Cursor cloud agents, and Claude, which is credited as co-author on 11 of the 20 commits in the working repo. `AGENTS.md` and `CLOUD_AGENT_HANDOFF.md` are the rules those agents work under: what they may run, the safety rules they must never break and the expected test baseline. The review and delivery guides break agent work into tickets with acceptance gates: `V2-P8-CODE-REVIEW-2026-09-14.md`, `V2-P8-DELIVERY-GUIDE.md` and `V2-P9-OPTIMISER-GUIDE.md`.

## How it is managed
- **One living spec.** `Daily-Grok-Energy-Arbitrage-Planner-Design.md` is at revision 80 (revisions 28–80 are logged between 29 July and mid-October 2026). Every decision is recorded with its date and reason.
- **Tests:** 50 test files and 705 tests. The current run is **668 passed, 37 known failures**. The 37 are tests written for superseded design revisions and are listed in `ha-deploy/KNOWN_BASELINE_FAILURES.txt`. The rule is to investigate if the count changes, and never to "fix" one by editing planner logic.
- **Replay fixtures:** recorded live contexts and plan archives in `ha-deploy/fixtures/` let the planner be replayed against real days (`tools/replay_v2.py`).
- **Deploys:** the runtime lives on the Home Assistant host. A deploy is backup → copy → SHA-256 check → AppDaemon restart → log check. Agents may deploy only when Ivan asks in that session.
- **Shadow first:** v2 ran in shadow beside v1 until it beat it, then v1 was retired at revision 77 (13 October 2026).

## Running the tests
```bash
pip install -r requirements-dev.txt
python3 -m pytest ha-deploy -q     # expect 668 passed, 37 known failures
```

## Privacy
This is a cleaned copy:
- the inverter serial, Octopus account, meter serials and MPANs, local IP addresses, names and file paths are replaced with placeholders;
- the holiday-let parts (annexe heating control and the bookings feed) and the Home Assistant config snapshot are left out;
- secrets live in Home Assistant's `secrets.yaml` and were never in either repo.

The working repo stays private.
