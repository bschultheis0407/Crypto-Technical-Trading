# BSS-51 Preflight Reject Reason Taxonomy

## Status
Ready for implementation use in execution preflight.

## Objective
Define deterministic reject reasons for `guarded`/`halted` state gating so runtime triage and tests can assert stable behavior.

## Reason Codes

| Code | Stage | Trigger | Required telemetry fields |
| --- | --- | --- | --- |
| `DRIFT_GUARD_HALTED_NEW_ENTRY_BLOCKED` | preflight | `drift_guard_state = halted` and order intent opens/increases position | `drift_guard_state`, `guard_actions_applied`, `preflight_reject_reason` |
| `DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD` | preflight | `drift_guard_state = guarded` and post-widening edge check fails | `drift_guard_state`, `guard_actions_applied`, `preflight_reject_reason` |
| `DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED` | preflight | `drift_guard_state = guarded` and `max_concurrent_exposure = 1` would be exceeded | `drift_guard_state`, `guard_actions_applied`, `preflight_reject_reason` |
| `DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK` | preflight | guard snapshot older than allowed age for decision boundary | `drift_guard_state`, `telemetry_age_sec`, `guard_actions_applied`, `preflight_reject_reason` |
| `DRIFT_GUARD_RESET_REQUIRED` | preflight/reset | prior `halted` latch not cleared by valid operator reset flow | `drift_guard_state`, `guard_actions_applied`, `preflight_reject_reason` |

## Behavioral Requirements
- Emit exactly one reason code per rejected order attempt.
- Reason codes are immutable identifiers; only add new codes, never repurpose existing code strings.
- Reject reason must be present whenever submit invocation is suppressed by guard logic.
- `halted` suppressions must occur before downstream submit path invocation.

## Test Assertions (minimum)
- `halted` entry attempt returns `DRIFT_GUARD_HALTED_NEW_ENTRY_BLOCKED`.
- `guarded` post-widening edge failure returns `DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD`.
- `guarded` exposure overflow returns `DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED`.
- stale snapshot handling returns `DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK`.
- latched halt without reset returns `DRIFT_GUARD_RESET_REQUIRED`.

## Dependency
- Execution preflight interface supports `preflight_reject_reason` as explicit structured field.

## Downstream Owner
- Execution Risk Engineer to wire code constants and integration tests to this taxonomy.
