"""Measured battery path efficiencies: one source for the planner.

Measured 2026-10-19 from 60 days of Sunsynk counters (battery counters are DC side):
AC -> battery counter 0.921 (10 night grid-charge windows),
battery counter -> AC 0.903 (61 night discharge windows).
"""

ETA_CHARGE = 0.92  # into battery: battery kWh = AC kWh x eta_c; AC needed = battery kWh / eta_c
ETA_DISCHARGE = 0.90  # out of battery: AC kWh = battery kWh x eta_d
ETA_ROUND_TRIP = ETA_CHARGE * ETA_DISCHARGE
