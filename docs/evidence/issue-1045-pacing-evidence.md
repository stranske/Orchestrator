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

## Analysis (superseded by reconciliation below)
The measurement is correctly using the latest completed period for each pool and selecting the freshest observation near T1. However, the periods changed due to calibration, causing the usage to reset. This resulted in:
- Codex being measured at 0.54 (after reset) instead of a higher value
- Claude being measured at 1.0 (exhausted at period end)

Both pools were out of band at their respective T1 points, resulting in value=0.0.

## Reconciliation (closer, strict same-period rule)

`final_usage` now requires each eligible observation to belong to the selected pool period: both `period_start` and `period_end` must equal the selected period and the snapshot timestamp must fall within `[period_start, period_end]`, within the hourly freshness allowance (`t1_max_age`) of T1, freshest row winning. A pool with no eligible same-period observation is unmeasured (`None`), never scored from a fresher next-period row.

Applied to the rows above at as_of=1796594287, the expected reconciliation is: Codex unmeasured (its near-T1 rows at ts=1796362851/1796366420 carry the next period `[1796282844, 1796887644]`, not the selected completed period ending 1796366546, so they are ineligible) and Claude `u(T1)=1.00` at T1=1796533200 (still out of band above `[0.75, 0.90]` fails to count as passed; G1 = passed share over both pools = 0.0). Note: under this rule Claude alone cannot lift G1 above 0.0 while Codex is unmeasured (0 passed / 2 pools); recovery requires a later completed period where a same-period in-band observation exists.

Sandbox replay in this continuation: `PYTHONPATH=src /opt/anaconda3/bin/python3 -B -c 'import feature_goals as fg; print(fg.pacing_usage(1796594287))'` printed `Measurement(value=None, ..., reason='... codex unmeasured (no source-confirmed completed period); claude unmeasured (no source-confirmed completed period)')` because the real stores (`~/.codex/handoff/capacity-ledger.ndjson`, `~/.codex/orchestrator/usage-poll/`) are absent under the sandboxed HOME. The independent row-level comparison against the capacity ledger and weekly poll reset epochs could therefore NOT be performed here and remains to be re-run where the real stores exist; the expected values above are derived from the rows already recorded in this file, not from a fresh store read.

Positive-G1 verification (a completed period with a source-confirmed in-band reading yielding G1 > 0) is NOT claimed: it requires the next completed pool period after this fix plus a source-confirmed in-band same-period observation, and a replay at that as-of. That remains open.

## Host Replay (pre-merge, real stores, 2026-12-08)

Run on the host with `~/.codex/handoff/capacity-ledger.ndjson` and `~/.codex/orchestrator/usage-poll/` after adding bounded provider epoch-jitter tolerance (`PERIOD_BOUNDARY_JITTER_SECONDS = pacing.TICK_SECONDS = 900s`) to `final_usage`:

Command:
```sh
PYTHONPATH=src /opt/anaconda3/bin/python3 -B -c "import feature_goals as fg; print(fg.pacing_usage(1796701854))"
```

Output:
```text
Measurement(value=0.0, evidence_class='usage store + rate-limit ledger', as_of=1796701854, reason='codex unmeasured at T1=1796366546.0 (no valid pre-T1 observation for latest completed period); claude u(T1)=1.000 in [0.750,0.900]=False', inactive_since=None)
```

Boundary-jitter verification on historical completed periods in the real ledger (both previously dropped to `unmeasured` under strict float equality):
- `as_of=1795327200` (Nov 22, Codex ±1s jitter `1795210865` vs `1795210866`): `codex u(T1)=0.760 in [0.900,1.000]=False; claude u(T1)=1.000 in [0.750,0.900]=False`
- `as_of=1795932000` (Nov 29, Claude ±60s jitter `1795928340` vs `1795928400`): `codex unmeasured at T1=1795815918.0 (no valid pre-T1 observation for latest completed period); claude u(T1)=1.000 in [0.750,0.900]=False`

Next live period completions (future relative to 2026-12-08 15:25 UTC, `now=1796743514`):
- Codex active period: `[1796282844..1796282845, 1796887644..1796887645]` ends **2026-12-10 07:27:24 UTC** (current snapshot `u=0.92`, reserve `0.075`, band `[0.825, 0.975]`). Note: an abandoned early-reset Codex period `[1796187142, 1796791942]` passes its `period_end` on 2026-12-09 04:52:22 UTC with no pre-T1 snapshots.
- Claude active period: `[1796533140..1796533200, 1797137940..1797138000]` ends **2026-12-13 04:59:00 UTC** (current `ccusage-fallback` snapshot `u=0.624`, reserve `0.15`, band `[0.750, 0.900]`; note `claude-usage.json` last updated 2026-12-06 `ts=1796578658`).

`## Post-merge replay` remains pending until PR #1577 is merged/deployed and the next completed pool period finishes.
