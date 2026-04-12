# AUGMENT Pre-Cycle Risk Gate (7-day Checkpoint)

This runbook wires the approved 7-day checkpoint into pre-cycle execution gating for default `AUGMENT` promotion.

## Snapshot Boundary Integrity (T1)

Execution preflight now carries a single snapshot boundary through submit path in one loop cycle:

- Reads `snapshot_contract.snapshot_id` and `snapshot_contract.as_of_ts` once in preflight.
- Emits the same boundary in execution report fields:
  - `preflight_snapshot_id`
  - `submit_snapshot_id`
  - `preflight_snapshot_timestamp`
  - `submit_snapshot_timestamp`
- Any halted outcome skips submit invocation (`submit_invoked=false`) in `execute_entry_cycle`.

## Snapshot Contract Compatibility Gate

Execution preflight now consumes `snapshot_contract.snapshot_contract_compatibility` and enforces fail-closed behavior:

- `state=compatible` allows preflight to continue to normal/guarded/halted checks.
- `state=incompatible` blocks entries with `preflight_reason_code=drift_guard_snapshot_contract_incompatible`.
- Missing/malformed compatibility payload blocks entries with `preflight_reason_code=drift_guard_snapshot_schema_invalid`.

### Verification Command

```bash
python3 -m unittest -v tests/test_execution_drift_integration.py -k compatibility
```

### Reason-Code Mapping

- `drift_guard_snapshot_contract_incompatible`: compatibility validator returned `state=incompatible`.
- `drift_guard_snapshot_schema_invalid`: compatibility payload missing or malformed (`contract_field_missing` path).
- Upstream compatibility reason codes (for example `contract_version_missing`, `contract_version_unsupported`, `contract_field_missing`) are surfaced in `snapshot_contract_compatibility.reason_codes` and copied into `applied_action.snapshot_contract_compatibility`.

## Gate Configuration

```json
{
  "strategy_profile": "AUGMENT",
  "checkpoint_gate": {
    "enforce": true,
    "minRealizedPnlUsd": 200.0,
    "maxDrawdownUsd": 150.0
  },
  "slippage_circuit_breaker": {
    "enforce": true,
    "rollingWindowTrades": 5,
    "rollingThresholdBps": 8.0
  }
}
```

## Pass/Fail Rules

- `pass` if `checkpoint_7d.realizedPnlUsd >= minRealizedPnlUsd` AND `checkpoint_7d.maxDrawdownUsd <= maxDrawdownUsd`
- `fail` otherwise
- when `fail`, preflight blocks new entries and returns the failing metric in operator-visible report output

## Halt Latch Reset Rule (T2)

- If prior loop is halted, next loop remains blocked until explicit reset (`halt_latch_reset=true`).
- Blocked reason code is deterministic: `DRIFT_GUARD_RESET_REQUIRED`.
- Reset restores normal preflight evaluation path.

## BSS-51 Reject-Reason Constants

Execution preflight/submit gating uses the taxonomy constants from
`docs/bss-51_preflight_reject_reason_taxonomy.md`:

- `DRIFT_GUARD_HALTED_NEW_ENTRY_BLOCKED`
- `DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD`
- `DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED`
- `DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK`
- `DRIFT_GUARD_RESET_REQUIRED`

## Operator-visible Preflight Output

The preflight report now includes `augment_checkpoint_gate` with:

- `status`: `pass` or `fail`
- `failing_metric`: `minRealizedPnlUsd` or `maxDrawdownUsd` (or `null` on pass)
- `observed`: observed checkpoint values
- `thresholds`: configured gate thresholds

The preflight report also includes `slippage_circuit_breaker` with:

- `status`: `pass` or `fail`
- `window_bps`: adverse realized slippage average over the rolling window
- `threshold_bps`: configured breach threshold
- `window_trades`: count of samples in the evaluated window
- `reason_code`: `execution_slippage_circuit_breaker_breached` on fail

## Slippage Circuit-Breaker Behavior

- Gate applies before entry submission in normal and guarded states.
- Boundary behavior is deterministic: `window_bps == threshold_bps` passes; only `window_bps > threshold_bps` blocks.
- Blocked entries return `preflight_reason_code=execution_slippage_circuit_breaker_breached`.

### Verification Command

```bash
python3 -m unittest -v tests/test_execution_drift_integration.py -k slippage_breaker
```

### Sample Blocked Decision Payload

```json
{
  "applied_action": {
    "slippage_circuit_breaker_blocked": true,
    "suppress_new_entries": true,
    "threshold_bps": 7.0,
    "window_bps": 7.6,
    "window_trades": 5
  },
  "entry_submitted": false,
  "preflight_reason_code": "execution_slippage_circuit_breaker_breached",
  "slippage_circuit_breaker": {
    "enabled": true,
    "reason_code": "execution_slippage_circuit_breaker_breached",
    "status": "fail",
    "threshold_bps": 7.0,
    "window_bps": 7.6,
    "window_trades": 5
  }
}
```

## Dry-run Evidence (Failure Case)

Input fixture: `fixtures/drift_guard_augment_checkpoint_fail.json`

```json
{
  "applied_action": {
    "checkpoint_gate_blocked": true,
    "failing_metric": "minRealizedPnlUsd",
    "observed": {
      "maxDrawdownUsd": 110.0,
      "realizedPnlUsd": 150.0
    },
    "suppress_new_entries": true,
    "thresholds": {
      "maxDrawdownUsd": 150.0,
      "minRealizedPnlUsd": 200.0
    }
  },
  "augment_checkpoint_gate": {
    "enabled": true,
    "failing_metric": "minRealizedPnlUsd",
    "observed": {
      "maxDrawdownUsd": 110.0,
      "realizedPnlUsd": 150.0
    },
    "reason_code": "augment_checkpoint_failed_min_realized_pnl",
    "status": "fail",
    "thresholds": {
      "maxDrawdownUsd": 150.0,
      "minRealizedPnlUsd": 200.0
    }
  },
  "entry_submitted": false,
  "guard_state": "normal",
  "preflight_reason_code": "augment_checkpoint_failed_min_realized_pnl",
  "submit_reason_code": "augment_checkpoint_failed_min_realized_pnl"
}
```

## Stale-Order TTL Guardrail (BTC 5m Execution Loop)

Execution loop now evaluates each resting order age against a configurable TTL and fail-safes stale orders before new entry activity:

- Config: `max_resting_order_age_ms` and `stale_order_ttl_action` (`cancel_reprice` default).
- Breach condition: `order_age_ms > ttl_ms`.
- Auto-action: stale orders are emitted as `cancel_requests` for cancel/reprice handling.
- Structured risk events now include required fields:
  - `order_id`
  - `symbol`
  - `order_age_ms`
  - `ttl_ms`
  - `action`

### Verification Command

```bash
python3 -m unittest -v tests/test_execution_drift_integration.py -k stale_order_ttl
```

### Sample Structured Risk Event

```json
{
  "order_id": "ord-1",
  "symbol": "BTC",
  "order_age_ms": 99000,
  "ttl_ms": 90000,
  "action": "cancel_reprice"
}
```
