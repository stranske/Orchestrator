# Pacing Evidence for Issue #1045

Collected on: 2026-12-06

## Codex Pool

### Latest Completed Period
- Period: [1795761746.0, 1796366546.0] (Nov 27, 2026 06:42:26 - Dec 4, 2026 06:42:26 UTC)
- T1: 1796366546.0

### Observations Near T1 (within 5400 seconds)
- Observation 1: ts=1796362851.380372, used_fraction=0.54, effective_reserve=0.075, period=[1796282844.0, 1796887644.0]
- Observation 2: ts=1796366420.380772, used_fraction=0.54, effective_reserve=0.075, period=[1796282844.0, 1796887644.0]

### Freshest Observation
- ts=1796366420.380772
- used_fraction=0.54
- effective_reserve=0.075
- band=[0.825, 0.975]
- in_band: False (0.54 < 0.825)

### Current State (Latest Snapshot)
- ts=1796593256.694349
- used_fraction=0.84
- effective_reserve=0.075
- band=[0.825, 0.975]
- in_band: True

### Usage Poll Records
- Source: codex-usage.ndjson, codex-usage.json
- Latest poll: ts=1796593256, age=252.418s, valid=True, used_fraction=0.84

### Rate Limit Incidents
- Total incidents: 84
- Recent incidents: Last on 2026-11-27 22:05:36 UTC

## Claude Pool

### Latest Completed Period
- Period: [1795928400.0, 1796533200.0] (Nov 28, 2026 05:00:00 - Dec 6, 2026 05:00:00 UTC)
- T1: 1796533200.0

### Observations Near T1 (within 7200 seconds)
- Observation 1: ts=1796532023.4462311, used_fraction=1.0, effective_reserve=0.15, period=[1795928400.0, 1796533200.0]

### Freshest Observation
- ts=1796532023.4462311
- used_fraction=1.0
- effective_reserve=0.15
- band=[0.75, 0.90]
- in_band: False (1.0 > 0.90)

### Current State (Latest Snapshot)
- ts=1796593256.694349
- used_fraction=0.19
- effective_reserve=0.15
- band=[0.75, 0.90]
- in_band: False (0.19 < 0.75)

### Usage Poll Records
- Source: claude-usage.ndjson, claude-usage.json
- Latest poll: ts=1796560840, age=246.418s, valid=True, used_fraction=0.01

### Rate Limit Incidents
- Total incidents: 65
- Recent incidents: Last on 2026-11-09 01:19:48 UTC

## Reconciliation

### Issue Identified
The measurement for capacity-pacing/G1 (pacing_usage) returns value=0.0 because:
- Codex: out of band (0.54 < 0.825) at T1=1796366546.0
- Claude: out of band (1.0 > 0.90) at T1=1796533200.0

However, current usage shows:
- Codex: in band (0.84 in [0.825, 0.975])
- Claude: out of band (0.19 < 0.75)

The discrepancy is due to period calibration: the period changed before the old period ended, so the snapshots near the old period end have the new period with reset usage.

### Measurement Result
```
Measurement(value=0.0, evidence_class='usage store + rate-limit ledger', as_of=1796594287, reason='codex u(T1)=0.540 in [0.825,0.975]=False; claude u(T1)=1.000 in [0.750,0.900]=False', inactive_since=None)
```

### Assertion Status
`assert m.value is not None and m.value > 0` - FAILS (value=0.0)

## Analysis
The measurement is correctly using the latest completed period for each pool and selecting the freshest observation near T1. However, the periods changed due to calibration, causing the usage to reset. This resulted in:
- Codex being measured at 0.54 (after reset) instead of a higher value
- Claude being measured at 1.0 (exhausted at period end)

Both pools were out of band at their respective T1 points, resulting in value=0.0.
