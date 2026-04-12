#!/usr/bin/env python3
"""Execution preflight/submit integration for BTC 5m drift-guard actions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

REJECT_DRIFT_GUARD_HALTED_NEW_ENTRY_BLOCKED = "DRIFT_GUARD_HALTED_NEW_ENTRY_BLOCKED"
REJECT_DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD = (
    "DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD"
)
REJECT_DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED = "DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED"
REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK = (
    "DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK"
)
REJECT_DRIFT_GUARD_RESET_REQUIRED = "DRIFT_GUARD_RESET_REQUIRED"


@dataclass(frozen=True)
class PreflightConfig:
    base_no_trade_widening_bps: float = 0.0
    max_concurrent_exposure: int = 2
    hard_freshness_limit_sec: int = 1800
    augment_profile_name: str = "AUGMENT"
    augment_checkpoint_min_realized_pnl_usd: float = 0.0
    augment_checkpoint_max_drawdown_usd: float = 600.0
    enforce_augment_checkpoint_gate: bool = True
    enforce_slippage_circuit_breaker: bool = True
    rolling_slippage_window_trades: int = 5
    rolling_slippage_threshold_bps: float = 8.0
    max_resting_order_age_ms: int = 90000
    stale_order_ttl_action: str = "cancel_reprice"


@dataclass(frozen=True)
class PreflightDecision:
    allow_new_entry: bool
    no_trade_widening_bps: float
    max_concurrent_exposure: int
    reason_code: str
    guard_state: str
    checkpoint_gate: dict[str, Any]
    applied_actions: dict[str, Any]
    slippage_circuit_breaker: dict[str, Any] = field(default_factory=dict)
    snapshot_id: str | None = None
    snapshot_timestamp: str | None = None


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _extract_guard_state(guard_payload: dict[str, Any]) -> str:
    state = str(guard_payload.get("state", "normal")).strip().lower()
    if state in {"normal", "guarded", "halted"}:
        return state
    return "halted"


def _is_valid_iso8601_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    candidate = value.strip().replace("Z", "+00:00")
    try:
        datetime.fromisoformat(candidate)
        return True
    except ValueError:
        return False


def _extract_snapshot_contract(
    guard_payload: dict[str, Any],
) -> tuple[str, list[str], int, dict[str, Any]] | None:
    contract = guard_payload.get("snapshot_contract")
    if contract is None:
        return None
    if not isinstance(contract, dict):
        return (
            "invalid",
            ["snapshot_schema_invalid"],
            0,
            {"state": "invalid", "reason_codes": ["contract_field_missing"]},
        )

    as_of_ts = contract.get("as_of_ts")
    telemetry_age_sec_raw = contract.get("telemetry_age_sec")
    reason_codes_raw = contract.get("reason_codes")
    compatibility_raw = contract.get("snapshot_contract_compatibility")

    if not _is_valid_iso8601_timestamp(as_of_ts):
        return (
            "invalid",
            ["snapshot_schema_invalid"],
            0,
            {"state": "invalid", "reason_codes": ["contract_field_missing"]},
        )
    if not isinstance(reason_codes_raw, list):
        return (
            "invalid",
            ["snapshot_schema_invalid"],
            0,
            {"state": "invalid", "reason_codes": ["contract_field_missing"]},
        )
    if not isinstance(compatibility_raw, dict):
        return (
            "invalid",
            ["snapshot_schema_invalid"],
            0,
            {"state": "invalid", "reason_codes": ["contract_field_missing"]},
        )

    compatibility_state = str(compatibility_raw.get("state", "")).strip().lower()
    compatibility_reason_codes_raw = compatibility_raw.get("reason_codes")
    if compatibility_state not in {"compatible", "incompatible"}:
        return (
            "invalid",
            ["snapshot_schema_invalid"],
            0,
            {"state": "invalid", "reason_codes": ["contract_field_missing"]},
        )
    if not isinstance(compatibility_reason_codes_raw, list):
        return (
            "invalid",
            ["snapshot_schema_invalid"],
            0,
            {"state": "invalid", "reason_codes": ["contract_field_missing"]},
        )

    reason_codes = [str(code).strip().lower() for code in reason_codes_raw if str(code).strip()]
    compatibility_reason_codes = [
        str(code).strip().lower()
        for code in compatibility_reason_codes_raw
        if str(code).strip()
    ]
    state = _extract_guard_state(contract)
    telemetry_age_sec = _safe_int(telemetry_age_sec_raw, default=0)
    compatibility = {
        "state": compatibility_state,
        "reason_codes": compatibility_reason_codes,
    }

    if "snapshot_missing" in reason_codes:
        return ("missing", reason_codes, telemetry_age_sec, compatibility)
    if "snapshot_schema_invalid" in reason_codes:
        return ("invalid", reason_codes, telemetry_age_sec, compatibility)
    if "snapshot_stale_halted" in reason_codes:
        return ("halted", reason_codes, telemetry_age_sec, compatibility)
    if "snapshot_stale_guarded" in reason_codes and state == "normal":
        state = "guarded"
    return (state, reason_codes, telemetry_age_sec, compatibility)


def _extract_snapshot_boundary(guard_payload: dict[str, Any]) -> tuple[str | None, str | None]:
    contract = guard_payload.get("snapshot_contract")
    if not isinstance(contract, dict):
        return (None, None)

    snapshot_id_raw = contract.get("snapshot_id", guard_payload.get("snapshot_id"))
    snapshot_id = None
    if snapshot_id_raw is not None:
        snapshot_id_candidate = str(snapshot_id_raw).strip()
        snapshot_id = snapshot_id_candidate or None

    snapshot_ts_raw = contract.get("snapshot_timestamp", contract.get("as_of_ts"))
    snapshot_timestamp = None
    if _is_valid_iso8601_timestamp(snapshot_ts_raw):
        snapshot_timestamp = str(snapshot_ts_raw).strip()

    return (snapshot_id, snapshot_timestamp)


def _extract_checkpoint_observation(guard_payload: dict[str, Any]) -> dict[str, float | None]:
    checkpoint = guard_payload.get("checkpoint_7d", {})
    if not isinstance(checkpoint, dict):
        return {"realizedPnlUsd": None, "maxDrawdownUsd": None}
    return {
        "realizedPnlUsd": _safe_float(checkpoint.get("realizedPnlUsd"), default=0.0)
        if checkpoint.get("realizedPnlUsd") is not None
        else None,
        "maxDrawdownUsd": _safe_float(checkpoint.get("maxDrawdownUsd"), default=0.0)
        if checkpoint.get("maxDrawdownUsd") is not None
        else None,
    }


def _evaluate_guarded_edge_after_widening(
    guard_payload: dict[str, Any],
    widening_bps: float,
) -> dict[str, Any]:
    edge_signal_bps_raw = guard_payload.get("edge_signal_bps")
    min_edge_bps_raw = guard_payload.get("min_edge_bps", 0.0)
    if edge_signal_bps_raw is None:
        return {
            "evaluated": False,
            "status": "pass",
            "reason_code": "guarded_edge_validation_not_applicable",
        }

    edge_signal_bps = _safe_float(edge_signal_bps_raw, default=0.0)
    min_edge_bps = _safe_float(min_edge_bps_raw, default=0.0)
    widened_min_edge_bps = min_edge_bps + widening_bps
    status = "pass" if edge_signal_bps >= widened_min_edge_bps else "fail"
    return {
        "evaluated": True,
        "status": status,
        "reason_code": (
            REJECT_DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD
            if status == "fail"
            else "guarded_edge_validation_passed"
        ),
        "edge_signal_bps": edge_signal_bps,
        "min_edge_bps": min_edge_bps,
        "widened_min_edge_bps": widened_min_edge_bps,
        "widening_bps": widening_bps,
    }


def _evaluate_augment_checkpoint_gate(
    guard_payload: dict[str, Any],
    cfg: PreflightConfig,
) -> dict[str, Any]:
    profile = str(guard_payload.get("strategy_profile", "")).strip().upper()
    checkpoint = _extract_checkpoint_observation(guard_payload)
    thresholds = {
        "minRealizedPnlUsd": cfg.augment_checkpoint_min_realized_pnl_usd,
        "maxDrawdownUsd": cfg.augment_checkpoint_max_drawdown_usd,
    }

    if not cfg.enforce_augment_checkpoint_gate:
        return {
            "enabled": False,
            "status": "pass",
            "failing_metric": None,
            "observed": checkpoint,
            "thresholds": thresholds,
            "reason_code": "augment_checkpoint_gate_disabled",
        }

    if profile != cfg.augment_profile_name.strip().upper():
        return {
            "enabled": False,
            "status": "pass",
            "failing_metric": None,
            "observed": checkpoint,
            "thresholds": thresholds,
            "reason_code": "augment_checkpoint_not_applicable",
        }

    realized_pnl = checkpoint.get("realizedPnlUsd")
    max_drawdown = checkpoint.get("maxDrawdownUsd")

    if realized_pnl is None:
        return {
            "enabled": True,
            "status": "fail",
            "failing_metric": "minRealizedPnlUsd",
            "observed": checkpoint,
            "thresholds": thresholds,
            "reason_code": "augment_checkpoint_missing_realized_pnl",
        }

    if max_drawdown is None:
        return {
            "enabled": True,
            "status": "fail",
            "failing_metric": "maxDrawdownUsd",
            "observed": checkpoint,
            "thresholds": thresholds,
            "reason_code": "augment_checkpoint_missing_max_drawdown",
        }

    if realized_pnl < cfg.augment_checkpoint_min_realized_pnl_usd:
        return {
            "enabled": True,
            "status": "fail",
            "failing_metric": "minRealizedPnlUsd",
            "observed": checkpoint,
            "thresholds": thresholds,
            "reason_code": "augment_checkpoint_failed_min_realized_pnl",
        }

    if max_drawdown > cfg.augment_checkpoint_max_drawdown_usd:
        return {
            "enabled": True,
            "status": "fail",
            "failing_metric": "maxDrawdownUsd",
            "observed": checkpoint,
            "thresholds": thresholds,
            "reason_code": "augment_checkpoint_failed_max_drawdown",
        }

    return {
        "enabled": True,
        "status": "pass",
        "failing_metric": None,
        "observed": checkpoint,
        "thresholds": thresholds,
        "reason_code": "augment_checkpoint_passed",
    }


def _extract_rolling_slippage_samples_bps(guard_payload: dict[str, Any]) -> list[float]:
    samples_raw = guard_payload.get("rolling_realized_slippage_bps")
    if not isinstance(samples_raw, list):
        return []
    samples: list[float] = []
    for value in samples_raw:
        try:
            sample = float(value)
        except (TypeError, ValueError):
            continue
        # Only count adverse slippage against the guardrail.
        samples.append(max(sample, 0.0))
    return samples


def _evaluate_slippage_circuit_breaker(
    guard_payload: dict[str, Any],
    cfg: PreflightConfig,
) -> dict[str, Any]:
    threshold_bps = max(cfg.rolling_slippage_threshold_bps, 0.0)
    window_trades = max(cfg.rolling_slippage_window_trades, 1)
    samples = _extract_rolling_slippage_samples_bps(guard_payload)
    window_samples = samples[:window_trades]

    if not cfg.enforce_slippage_circuit_breaker:
        return {
            "enabled": False,
            "status": "pass",
            "reason_code": "slippage_circuit_breaker_disabled",
            "window_bps": 0.0,
            "threshold_bps": threshold_bps,
            "window_trades": len(window_samples),
        }

    if len(window_samples) < window_trades:
        return {
            "enabled": True,
            "status": "pass",
            "reason_code": "slippage_circuit_breaker_insufficient_window",
            "window_bps": round(sum(window_samples) / len(window_samples), 6)
            if window_samples
            else 0.0,
            "threshold_bps": threshold_bps,
            "window_trades": len(window_samples),
        }

    window_bps = sum(window_samples) / len(window_samples)
    status = "fail" if window_bps > threshold_bps else "pass"
    return {
        "enabled": True,
        "status": status,
        "reason_code": (
            "execution_slippage_circuit_breaker_breached"
            if status == "fail"
            else "execution_slippage_within_threshold"
        ),
        "window_bps": round(window_bps, 6),
        "threshold_bps": threshold_bps,
        "window_trades": len(window_samples),
    }


def preflight_gate_entry(
    guard_payload: dict[str, Any],
    live_open_exposure: int,
    config: PreflightConfig | None = None,
    halt_latch_active: bool = False,
) -> PreflightDecision:
    cfg = config or PreflightConfig()
    actions = guard_payload.get("guard_actions", {})
    snapshot = _extract_snapshot_contract(guard_payload)
    snapshot_id, snapshot_timestamp = _extract_snapshot_boundary(guard_payload)
    boundary_kwargs = {
        "snapshot_id": snapshot_id,
        "snapshot_timestamp": snapshot_timestamp,
    }
    checkpoint_gate = _evaluate_augment_checkpoint_gate(guard_payload, cfg)
    slippage_circuit_breaker = _evaluate_slippage_circuit_breaker(guard_payload, cfg)

    if snapshot is None:
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code="drift_guard_snapshot_missing",
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "state_override": "halted",
                "snapshot_contract_required": True,
            },
        )

    state, snapshot_reason_codes, telemetry_age_sec, compatibility = snapshot
    if state == "missing":
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code="drift_guard_snapshot_missing",
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "state_override": "halted",
                "snapshot_reason_codes": snapshot_reason_codes,
                "snapshot_contract_compatibility": compatibility,
            },
        )
    if state == "invalid":
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code="drift_guard_snapshot_schema_invalid",
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "state_override": "halted",
                "snapshot_reason_codes": snapshot_reason_codes,
                "snapshot_contract_compatibility": compatibility,
            },
        )
    if compatibility["state"] == "incompatible":
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code="drift_guard_snapshot_contract_incompatible",
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "state_override": "halted",
                "snapshot_contract_compatibility": compatibility,
                "snapshot_reason_codes": snapshot_reason_codes,
            },
        )
    if state == "halted" and "snapshot_stale_halted" in snapshot_reason_codes:
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code=REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK,
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "state_override": "halted",
                "snapshot_reason_codes": snapshot_reason_codes,
                "snapshot_contract_compatibility": compatibility,
            },
        )

    if telemetry_age_sec >= cfg.hard_freshness_limit_sec:
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code="drift_guard_snapshot_stale_hard_limit",
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "state_override": "halted",
                "telemetry_age_sec": telemetry_age_sec,
                "hard_freshness_limit_sec": cfg.hard_freshness_limit_sec,
                "snapshot_contract_compatibility": compatibility,
            },
        )

    if halt_latch_active and not bool(guard_payload.get("halt_latch_reset", False)):
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code=REJECT_DRIFT_GUARD_RESET_REQUIRED,
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "suppress_new_entries": True,
                "halt_latch_active": True,
                "halt_latch_reset_required": True,
            },
        )

    if checkpoint_gate["enabled"] and checkpoint_gate["status"] == "fail":
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code=str(checkpoint_gate["reason_code"]),
            guard_state=state,
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "suppress_new_entries": True,
                "checkpoint_gate_blocked": True,
                "failing_metric": checkpoint_gate["failing_metric"],
                "thresholds": checkpoint_gate["thresholds"],
                "observed": checkpoint_gate["observed"],
            },
        )

    if slippage_circuit_breaker["enabled"] and slippage_circuit_breaker["status"] == "fail":
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code=str(slippage_circuit_breaker["reason_code"]),
            guard_state=state,
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "suppress_new_entries": True,
                "slippage_circuit_breaker_blocked": True,
                "window_bps": slippage_circuit_breaker["window_bps"],
                "threshold_bps": slippage_circuit_breaker["threshold_bps"],
                "window_trades": slippage_circuit_breaker["window_trades"],
            },
        )

    if state == "halted":
        return PreflightDecision(
            allow_new_entry=False,
            no_trade_widening_bps=cfg.base_no_trade_widening_bps,
            max_concurrent_exposure=0,
            reason_code=REJECT_DRIFT_GUARD_HALTED_NEW_ENTRY_BLOCKED,
            guard_state="halted",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "suppress_new_entries": True,
                "max_concurrent_exposure": 0,
                "no_trade_widening_bps": cfg.base_no_trade_widening_bps,
            },
        )

    if state == "guarded":
        guarded_widening = _safe_float(actions.get("no_trade_widening_bps"), default=6.0)
        guarded_cap = _safe_int(actions.get("max_concurrent_exposure"), default=1)
        widened_threshold_bps = cfg.base_no_trade_widening_bps + guarded_widening
        guarded_edge_validation = _evaluate_guarded_edge_after_widening(
            guard_payload,
            widening_bps=widened_threshold_bps,
        )
        if guarded_edge_validation["evaluated"] and guarded_edge_validation["status"] == "fail":
            return PreflightDecision(
                allow_new_entry=False,
                no_trade_widening_bps=widened_threshold_bps,
                max_concurrent_exposure=0,
                reason_code=REJECT_DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD,
                guard_state="guarded",
                checkpoint_gate=checkpoint_gate,
                slippage_circuit_breaker=slippage_circuit_breaker,
                **boundary_kwargs,
                applied_actions={
                    "suppress_new_entries": True,
                    "guarded_edge_validation": guarded_edge_validation,
                    "no_trade_widening_bps": widened_threshold_bps,
                },
            )

        effective_cap = max(0, min(cfg.max_concurrent_exposure, guarded_cap))
        allow_entry = live_open_exposure < effective_cap
        reason = "ok" if allow_entry else REJECT_DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED
        return PreflightDecision(
            allow_new_entry=allow_entry,
            no_trade_widening_bps=widened_threshold_bps,
            max_concurrent_exposure=effective_cap,
            reason_code=reason,
            guard_state="guarded",
            checkpoint_gate=checkpoint_gate,
            slippage_circuit_breaker=slippage_circuit_breaker,
            **boundary_kwargs,
            applied_actions={
                "suppress_new_entries": False,
                "guarded_edge_validation": guarded_edge_validation,
                "max_concurrent_exposure": effective_cap,
                "no_trade_widening_bps": widened_threshold_bps,
            },
        )

    allow_entry = live_open_exposure < cfg.max_concurrent_exposure
    reason = "ok" if allow_entry else "base_exposure_cap_reached"
    return PreflightDecision(
        allow_new_entry=allow_entry,
        no_trade_widening_bps=cfg.base_no_trade_widening_bps,
        max_concurrent_exposure=cfg.max_concurrent_exposure,
        reason_code=reason,
        guard_state="normal",
        checkpoint_gate=checkpoint_gate,
        slippage_circuit_breaker=slippage_circuit_breaker,
        **boundary_kwargs,
        applied_actions={
            "suppress_new_entries": False,
            "max_concurrent_exposure": cfg.max_concurrent_exposure,
            "no_trade_widening_bps": cfg.base_no_trade_widening_bps,
        },
    )


def submit_entry_order(
    symbol: str,
    side: str,
    qty: float,
    decision: PreflightDecision,
) -> dict[str, Any]:
    if not decision.allow_new_entry:
        return {
            "submitted": False,
            "reason_code": decision.reason_code,
            "guard_state": decision.guard_state,
            "snapshot_id": decision.snapshot_id,
            "snapshot_timestamp": decision.snapshot_timestamp,
            "order": None,
        }

    return {
        "submitted": True,
        "reason_code": "submitted",
        "guard_state": decision.guard_state,
        "snapshot_id": decision.snapshot_id,
        "snapshot_timestamp": decision.snapshot_timestamp,
        "order": {
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "snapshot_id": decision.snapshot_id,
            "snapshot_timestamp": decision.snapshot_timestamp,
            "no_trade_widening_bps": decision.no_trade_widening_bps,
        },
    }


def execute_entry_cycle(
    guard_payload: dict[str, Any],
    symbol: str,
    side: str,
    qty: float,
    live_open_exposure: int,
    config: PreflightConfig | None = None,
    halt_latch_active: bool = False,
    submit_order_fn: Callable[[str, str, float, PreflightDecision], dict[str, Any]] = submit_entry_order,
) -> dict[str, Any]:
    decision = preflight_gate_entry(
        guard_payload,
        live_open_exposure=live_open_exposure,
        config=config,
        halt_latch_active=halt_latch_active,
    )

    submit_invoked = decision.allow_new_entry
    if submit_invoked:
        submit_result = submit_order_fn(symbol, side, qty, decision)
    else:
        submit_result = {
            "submitted": False,
            "reason_code": decision.reason_code,
            "guard_state": decision.guard_state,
            "snapshot_id": decision.snapshot_id,
            "snapshot_timestamp": decision.snapshot_timestamp,
            "order": None,
        }

    report = build_execution_report(decision, submit_result, guard_payload)
    report["submit_invoked"] = submit_invoked
    return {
        "decision": decision,
        "submit_result": submit_result,
        "report": report,
    }


def apply_stale_order_ttl_guardrail(
    resting_orders: list[dict[str, Any]],
    now_ts_ms: int,
    config: PreflightConfig | None = None,
) -> dict[str, Any]:
    cfg = config or PreflightConfig()
    ttl_ms = max(0, cfg.max_resting_order_age_ms)
    action = str(cfg.stale_order_ttl_action).strip().lower() or "cancel_reprice"

    active_orders: list[dict[str, Any]] = []
    stale_orders: list[dict[str, Any]] = []
    risk_events: list[dict[str, Any]] = []

    for order in resting_orders:
        order_id = str(order.get("order_id") or order.get("id") or "").strip() or "unknown"
        symbol = str(order.get("symbol", "UNKNOWN")).strip().upper() or "UNKNOWN"
        created_at_ms = _safe_int(order.get("created_at_ms"), default=now_ts_ms)
        order_age_ms = max(0, now_ts_ms - created_at_ms)

        if order_age_ms > ttl_ms:
            stale_orders.append(
                {
                    "order_id": order_id,
                    "symbol": symbol,
                    "order_age_ms": order_age_ms,
                    "ttl_ms": ttl_ms,
                    "action": action,
                    "reason_code": "stale_order_ttl_breached",
                }
            )
            risk_events.append(
                {
                    "order_id": order_id,
                    "symbol": symbol,
                    "order_age_ms": order_age_ms,
                    "ttl_ms": ttl_ms,
                    "action": action,
                }
            )
            continue

        active_orders.append(order)

    return {
        "ttl_ms": ttl_ms,
        "action": action,
        "active_orders": active_orders,
        "stale_orders": stale_orders,
        "cancel_requests": stale_orders,
        "risk_events": risk_events,
    }


def build_execution_report(
    decision: PreflightDecision,
    submit_result: dict[str, Any],
    guard_payload: dict[str, Any],
    stale_order_ttl_guard: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ts_utc": _now_utc_iso(),
        "guard_state": decision.guard_state,
        "augment_checkpoint_gate": decision.checkpoint_gate,
        "slippage_circuit_breaker": decision.slippage_circuit_breaker,
        "preflight_snapshot_id": decision.snapshot_id,
        "preflight_snapshot_timestamp": decision.snapshot_timestamp,
        "submit_snapshot_id": submit_result.get("snapshot_id"),
        "submit_snapshot_timestamp": submit_result.get("snapshot_timestamp"),
        "guard_reason_codes": guard_payload.get("snapshot_contract", {}).get("reason_codes", []),
        "snapshot_contract_compatibility": guard_payload.get("snapshot_contract", {}).get(
            "snapshot_contract_compatibility",
            {"state": "missing", "reason_codes": []},
        ),
        "applied_action": decision.applied_actions,
        "preflight_reason_code": decision.reason_code,
        "entry_submitted": submit_result.get("submitted", False),
        "submit_reason_code": submit_result.get("reason_code"),
        "stale_order_ttl_guard": stale_order_ttl_guard or {
            "ttl_ms": None,
            "action": None,
            "active_orders": [],
            "stale_orders": [],
            "cancel_requests": [],
            "risk_events": [],
        },
    }
