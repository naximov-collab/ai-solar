# AGENTS.md

> **Showcase copy.** This is the agent guide from the private working repo, kept as evidence of how AI coding agents are run on this project. `MEMORY.md`, `CURRENT_STEP.md`, `INVERTER_SETTINGS.md`, the Home Assistant config snapshot, the chat/hand-off exports and the Word-doc generator stay in the private repo, so links to them here will not resolve.

Operating guide for AI agents (including Cursor Cloud Agents) working in this repository.
Read this file first, then read the guidance documents it points to, before making changes.

## Authoritative guidance documents

Read these in order. They are the source of truth for how this project works and what
is allowed. Treat them as binding, and keep them up to date as part of any change (see
"Maintaining this guidance" below).

1. **`CLOUD_AGENT_HANDOFF.md`** — how to get productive in this repo: what it is, what
   can be run here, run/test commands, and the safety rules that must never be broken.
2. **`MEMORY.md`** — the project "router". Current locked live rules (one screen) plus a
   map of where each decision lives. New decisions go in the matching `topics/` file, not
   as another changelog in `MEMORY.md`. Note: the `topics/` files referenced by
   `MEMORY.md` and the AppDaemon runtime paths live outside this repo (on the maintainer's
   machine / the Home Assistant host); do not assume they are checked out here.
3. **`CURRENT_STEP.md`** — the immediate task in flight: what to compile, deploy, and
   verify right now. It is short and changes often.

Supporting references (not agent instructions, but authoritative for their topic):
`Daily-Grok-Energy-Arbitrage-Planner-Design.md` (design spec) and `INVERTER_SETTINGS.md`
(SolarSynk write API).

## What this repository is

A workspace/mirror for the **Daily Grok Energy Arbitrage Planner** ("AI Solar") — a Home
Assistant AppDaemon product that plans battery charge/discharge against Octopus Agile
tariffs for a specific site (Surrey UK, Europe/London). The live runtime executes on
the Home Assistant host; this repo holds the design doc, the planner source mirrors and
their test suite (`ha-deploy/`), and a Word-doc generator for the design.

## What can actually be run here

There are two runnable pieces; both are one-shot (no long-running services). The live
inverter/HA deploy path is **not** reachable from a Cloud Agent — do not attempt it here.

### App 1 — design doc generator (Node.js)

Renders `Daily-Grok-Energy-Arbitrage-Planner-Design.md` into a Word `.docx`.

```bash
npm ci            # once, installs the `docx` dependency
node md-to-docx.js
# -> writes Daily-Grok-Energy-Arbitrage-Planner-Design.docx
```

### App 2 — planner test suite (Python)

Validates the AppDaemon planner logic mirrored in `ha-deploy/live_*.py`.

```bash
pip3 install --user -r requirements-dev.txt   # once, installs pytest
python3 -m pytest ha-deploy/ -q
```

**Expected baseline (5 Dec 2026): `668 passed, 37 failed`.** The 37 failures are pre-existing
and were unchanged by the Nov–Dec 2026 work; they are tests written for earlier design
revisions, and the production code on the HA host is the reference (live code is at rev 64). They use explicit dates (no
system-clock dependence) and are **not** an environment or regression signal. If the
counts change, investigate — do not "fix" these by editing planner logic unless the
task is explicitly to revive that superseded behavior.

## Development environment

Configured in `.cursor/environment.json` (repository-managed, so it applies automatically
to Cloud Agents on this branch). The default base image already provides Node 22 and
Python 3.12; `install` runs `npm ci` and installs `pytest`. No long-running `start`
process is needed.

## Safety — do not break these

From `MEMORY.md` (see it for the authoritative, current list):

- Never rewrite the six SunSynk times/keys: `sellTime*`, `pav`, `energyMode`, `Pac`,
  `solarSell`. Phase 2 control is an **overlay** only.
- Never write high Force-Grid SoC caps (`c1–c4/c6`) outside a planned charge window;
  helper-off / watchdog reverts caps to 10%. `c5` stays 10.
- Respect the D30 BMS 20% drain floor and the plan-path being policy-only (no Grok API on
  the plan path).
- Do not introduce Predbat, legacy unprefixed `export_schedule_*` control, or a Capex
  payback UI as this product.

## Maintaining this guidance

These documents must be **maintained and adhered to**:

- Update `CURRENT_STEP.md` when the in-flight task changes.
- Record new locked decisions per `MEMORY.md`'s router rules (in the right `topics/` file,
  not as a changelog in `MEMORY.md`).
- Update `CLOUD_AGENT_HANDOFF.md` whenever run/test commands, the environment, the test
  baseline, or the safety rules change.
- `Daily-Grok-Energy-Arbitrage-Planner-Design.docx` is a **derived** artifact. Whenever
  `Daily-Grok-Energy-Arbitrage-Planner-Design.md` changes, regenerate it with
  `node md-to-docx.js` and commit both together so the Word copy never lags the source.
- Keep this `AGENTS.md` in sync when the above change.
