# AI Solar — Design Visual Pack (Rev 10)

JPEG visualisations matching `Daily-Grok-Energy-Arbitrage-Planner-Design.md` (revision 10).

| File | Content |
| --- | --- |
| `01-system-architecture.jpg` | Hybrid pipeline: packager → Grok → validator V1–V16 → actuator → runtime guards; HA sources; safe surfaces; no Predbat |
| `02-daily-data-flow.jpg` | ~16:05 daily loop: HA → packager → Grok API → validate → shadow vs live → SolarSynk via existing automations |
| `03-decision-tree-schedule.jpg` | Afternoon 10-step decision tree, same-day constraints, example timeline 16:00–24:00 |
| `04-roi-value-hierarchy.jpg` | Money-first ranks 1–6; post-sale target; min export rate; **15p** min charge spread |
| `05-key-elements.jpg` | Inputs · Brain · Outputs · User UI at a glance |
| `06-ui-plan-dashboard.jpg` | Mock **ai-solar-plan**: badges, ROI tiles, discharge/hold/charge + rationale |
| `07-ui-config-dashboard.jpg` | Mock **ai-solar-config**: safety, **seasonal overnight**, economics + **15p** charge gate, schedule |

## Accuracy notes

- **Same-day only** export/charge helpers; charge example **23:00–23:30** (not next-day 02:00).
- **V15 auto-charge** when import ≤0 or (peak − import) ≥ **£0.15**.
- **Post-sale SOC** ≈ 10% floor + overnight use% + buffer (summer default **33%**).
- Grok **never** writes `input_text.solarsynkv3_*_settings` directly.
- UI mockups are illustrative HA-style layouts, not screenshots of a live install.

## Document fixes made while producing this pack (rev 10)

1. Charge example window corrected to **same calendar day**.
2. Wording updated so charge is **auto (V15)**, not “advisory only”.
3. Decision tree step 4 no longer says “publish charge advisories” only.
