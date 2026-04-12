import json
import unittest
from unittest.mock import Mock
from pathlib import Path

from scripts.execution_drift_integration import (
    PreflightConfig,
    REJECT_DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD,
    REJECT_DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED,
    REJECT_DRIFT_GUARD_RESET_REQUIRED,
    REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK,
    apply_stale_order_ttl_guardrail,
    build_execution_report,
    execute_entry_cycle,
    preflight_gate_entry,
    submit_entry_order,
)

ROOT = Path(__file__).resolve().parents[1]


def load_fixture(name: str) -> dict:
    with open(ROOT / "fixtures" / name, "r", encoding="utf-8") as f:
        return json.load(f)


class ExecutionDriftIntegrationTests(unittest.TestCase):
    def test_normal_state_allows_entry_without_widening(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        decision = preflight_gate_entry(payload, live_open_exposure=0)
        submit = submit_entry_order("BTC", "buy", 1.0, decision)
        report = build_execution_report(decision, submit, payload)

        self.assertTrue(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "normal")
        self.assertEqual(decision.no_trade_widening_bps, 0.0)
        self.assertEqual(decision.reason_code, "ok")
        self.assertTrue(submit["submitted"])
        self.assertEqual(report["guard_state"], "normal")
        self.assertEqual(report["preflight_snapshot_id"], "snap-btc-5m-2026-04-12t034500z")
        self.assertEqual(report["submit_snapshot_id"], "snap-btc-5m-2026-04-12t034500z")
        self.assertEqual(
            report["preflight_snapshot_timestamp"],
            "2026-04-12T03:45:00Z",
        )
        self.assertEqual(
            report["submit_snapshot_timestamp"],
            "2026-04-12T03:45:00Z",
        )

    def test_guarded_state_applies_widening_and_cap(self) -> None:
        payload = load_fixture("drift_guard_guarded.json")
        decision = preflight_gate_entry(payload, live_open_exposure=0)

        self.assertTrue(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "guarded")
        self.assertEqual(decision.no_trade_widening_bps, 6.0)
        self.assertEqual(decision.max_concurrent_exposure, 1)

    def test_guarded_state_rejects_when_exposure_cap_reached(self) -> None:
        payload = load_fixture("drift_guard_guarded.json")
        decision = preflight_gate_entry(payload, live_open_exposure=1)
        submit = submit_entry_order("BTC", "buy", 1.0, decision)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.reason_code, REJECT_DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED)
        self.assertFalse(submit["submitted"])
        self.assertEqual(submit["reason_code"], REJECT_DRIFT_GUARD_GUARDED_EXPOSURE_CAP_EXCEEDED)

    def test_guarded_widening_is_applied_before_edge_validation(self) -> None:
        payload = load_fixture("drift_guard_guarded.json")
        payload["min_edge_bps"] = 10.0
        payload["edge_signal_bps"] = 15.0

        decision = preflight_gate_entry(payload, live_open_exposure=0)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(
            decision.reason_code,
            REJECT_DRIFT_GUARD_GUARDED_EDGE_BELOW_WIDENED_THRESHOLD,
        )
        edge_validation = decision.applied_actions["guarded_edge_validation"]
        self.assertEqual(edge_validation["status"], "fail")
        self.assertEqual(edge_validation["widening_bps"], 6.0)
        self.assertEqual(edge_validation["widened_min_edge_bps"], 16.0)

    def test_transition_normal_to_guarded_to_halted_across_cycles(self) -> None:
        normal_payload = load_fixture("drift_guard_normal.json")
        guarded_payload = load_fixture("drift_guard_guarded.json")
        halted_payload = load_fixture("drift_guard_halted.json")

        normal_cycle = execute_entry_cycle(
            normal_payload,
            symbol="BTC",
            side="buy",
            qty=1.0,
            live_open_exposure=0,
        )
        self.assertTrue(normal_cycle["decision"].allow_new_entry)
        self.assertEqual(normal_cycle["decision"].guard_state, "normal")

        guarded_cycle = execute_entry_cycle(
            guarded_payload,
            symbol="BTC",
            side="buy",
            qty=1.0,
            live_open_exposure=0,
        )
        self.assertTrue(guarded_cycle["decision"].allow_new_entry)
        self.assertEqual(guarded_cycle["decision"].guard_state, "guarded")
        self.assertEqual(guarded_cycle["decision"].no_trade_widening_bps, 6.0)
        self.assertEqual(
            guarded_cycle["report"]["preflight_snapshot_id"],
            guarded_cycle["report"]["submit_snapshot_id"],
        )

        halted_cycle = execute_entry_cycle(
            halted_payload,
            symbol="BTC",
            side="buy",
            qty=1.0,
            live_open_exposure=0,
        )
        self.assertFalse(halted_cycle["decision"].allow_new_entry)
        self.assertEqual(halted_cycle["decision"].guard_state, "halted")
        self.assertFalse(halted_cycle["report"]["submit_invoked"])
        self.assertEqual(
            halted_cycle["decision"].reason_code,
            REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK,
        )

    def test_halted_state_suppresses_new_entries(self) -> None:
        payload = load_fixture("drift_guard_halted.json")
        decision = preflight_gate_entry(payload, live_open_exposure=0)
        submit = submit_entry_order("BTC", "sell", 1.0, decision)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "halted")
        self.assertEqual(decision.reason_code, REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK)
        self.assertFalse(submit["submitted"])

    def test_halted_to_normal_without_reset_remains_blocked(self) -> None:
        halted_payload = load_fixture("drift_guard_halted.json")
        normal_payload = load_fixture("drift_guard_normal.json")

        halted_decision = preflight_gate_entry(halted_payload, live_open_exposure=0)
        self.assertFalse(halted_decision.allow_new_entry)
        self.assertEqual(
            halted_decision.reason_code,
            REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK,
        )

        blocked_without_reset = preflight_gate_entry(
            normal_payload,
            live_open_exposure=0,
            halt_latch_active=True,
        )
        self.assertFalse(blocked_without_reset.allow_new_entry)
        self.assertEqual(
            blocked_without_reset.reason_code,
            REJECT_DRIFT_GUARD_RESET_REQUIRED,
        )

        reset_payload = dict(normal_payload)
        reset_payload["halt_latch_reset"] = True
        allowed_after_reset = preflight_gate_entry(
            reset_payload,
            live_open_exposure=0,
            halt_latch_active=True,
        )
        self.assertTrue(allowed_after_reset.allow_new_entry)
        self.assertEqual(allowed_after_reset.reason_code, "ok")

    def test_halted_state_never_invokes_submit_in_execution_cycle(self) -> None:
        payload = load_fixture("drift_guard_halted.json")
        submit_order_fn = Mock(side_effect=AssertionError("submit should not be called"))

        result = execute_entry_cycle(
            payload,
            symbol="BTC",
            side="buy",
            qty=1.0,
            live_open_exposure=0,
            submit_order_fn=submit_order_fn,
        )

        submit_order_fn.assert_not_called()
        self.assertFalse(result["report"]["submit_invoked"])
        self.assertFalse(result["submit_result"]["submitted"])
        self.assertEqual(
            result["submit_result"]["reason_code"],
            REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK,
        )

    def test_stale_snapshot_fail_safe_blocks_new_entries(self) -> None:
        payload = load_fixture("drift_guard_stale.json")
        config = PreflightConfig(hard_freshness_limit_sec=1800)
        decision = preflight_gate_entry(payload, live_open_exposure=0, config=config)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "halted")
        self.assertEqual(decision.reason_code, REJECT_DRIFT_GUARD_STALE_SNAPSHOT_CONSERVATIVE_BLOCK)
        self.assertEqual(decision.max_concurrent_exposure, 0)

    def test_missing_snapshot_contract_blocks_new_entries(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        payload.pop("snapshot_contract", None)
        decision = preflight_gate_entry(payload, live_open_exposure=0)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "halted")
        self.assertEqual(decision.reason_code, "drift_guard_snapshot_missing")

    def test_invalid_snapshot_contract_blocks_new_entries(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        payload["snapshot_contract"] = {
            "as_of_ts": "not-a-timestamp",
            "telemetry_age_sec": 120,
            "state": "normal",
            "reason_codes": ["within_thresholds"],
        }
        decision = preflight_gate_entry(payload, live_open_exposure=0)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "halted")
        self.assertEqual(decision.reason_code, "drift_guard_snapshot_schema_invalid")

    def test_missing_contract_compatibility_blocks_new_entries(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        payload["snapshot_contract"].pop("snapshot_contract_compatibility", None)
        decision = preflight_gate_entry(payload, live_open_exposure=0)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "halted")
        self.assertEqual(decision.reason_code, "drift_guard_snapshot_schema_invalid")

    def test_incompatible_contract_compatibility_blocks_new_entries(self) -> None:
        payload = load_fixture("drift_guard_contract_incompatible.json")
        decision = preflight_gate_entry(payload, live_open_exposure=0)
        submit = submit_entry_order("BTC", "buy", 1.0, decision)
        report = build_execution_report(decision, submit, payload)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.guard_state, "halted")
        self.assertEqual(decision.reason_code, "drift_guard_snapshot_contract_incompatible")
        self.assertEqual(
            decision.applied_actions["snapshot_contract_compatibility"]["state"],
            "incompatible",
        )
        self.assertFalse(submit["submitted"])
        self.assertEqual(report["preflight_reason_code"], "drift_guard_snapshot_contract_incompatible")
        self.assertEqual(report["snapshot_contract_compatibility"]["state"], "incompatible")
        self.assertEqual(
            report["snapshot_contract_compatibility"]["reason_codes"],
            ["contract_version_unsupported"],
        )

    def test_augment_checkpoint_fail_blocks_default_promotion(self) -> None:
        payload = load_fixture("drift_guard_augment_checkpoint_fail.json")
        config = PreflightConfig(
            augment_checkpoint_min_realized_pnl_usd=200.0,
            augment_checkpoint_max_drawdown_usd=150.0,
            enforce_augment_checkpoint_gate=True,
        )

        decision = preflight_gate_entry(payload, live_open_exposure=0, config=config)
        submit = submit_entry_order("BTC", "buy", 1.0, decision)
        report = build_execution_report(decision, submit, payload)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.reason_code, "augment_checkpoint_failed_min_realized_pnl")
        self.assertEqual(decision.checkpoint_gate["status"], "fail")
        self.assertEqual(decision.checkpoint_gate["failing_metric"], "minRealizedPnlUsd")
        self.assertFalse(submit["submitted"])
        self.assertEqual(report["augment_checkpoint_gate"]["status"], "fail")
        self.assertEqual(report["augment_checkpoint_gate"]["failing_metric"], "minRealizedPnlUsd")

    def test_augment_checkpoint_pass_allows_default_promotion(self) -> None:
        payload = load_fixture("drift_guard_augment_checkpoint_pass.json")
        config = PreflightConfig(
            augment_checkpoint_min_realized_pnl_usd=200.0,
            augment_checkpoint_max_drawdown_usd=150.0,
            enforce_augment_checkpoint_gate=True,
        )

        decision = preflight_gate_entry(payload, live_open_exposure=0, config=config)
        submit = submit_entry_order("BTC", "buy", 1.0, decision)
        report = build_execution_report(decision, submit, payload)

        self.assertTrue(decision.allow_new_entry)
        self.assertEqual(decision.reason_code, "ok")
        self.assertEqual(decision.checkpoint_gate["status"], "pass")
        self.assertIsNone(decision.checkpoint_gate["failing_metric"])
        self.assertTrue(submit["submitted"])
        self.assertEqual(report["augment_checkpoint_gate"]["status"], "pass")

    def test_slippage_breaker_below_threshold_allows_entry(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        payload["rolling_realized_slippage_bps"] = [4.0, 5.0, 6.0, 4.0, 6.0]
        config = PreflightConfig(
            enforce_slippage_circuit_breaker=True,
            rolling_slippage_window_trades=5,
            rolling_slippage_threshold_bps=6.0,
        )

        decision = preflight_gate_entry(payload, live_open_exposure=0, config=config)
        report = build_execution_report(decision, submit_entry_order("BTC", "buy", 1.0, decision), payload)

        self.assertTrue(decision.allow_new_entry)
        self.assertEqual(decision.reason_code, "ok")
        self.assertEqual(decision.slippage_circuit_breaker["status"], "pass")
        self.assertEqual(decision.slippage_circuit_breaker["window_bps"], 5.0)
        self.assertEqual(report["slippage_circuit_breaker"]["window_trades"], 5)

    def test_slippage_breaker_exact_threshold_boundary_allows_entry(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        payload["rolling_realized_slippage_bps"] = [6.0, 6.0, 6.0, 6.0, 6.0]
        config = PreflightConfig(
            enforce_slippage_circuit_breaker=True,
            rolling_slippage_window_trades=5,
            rolling_slippage_threshold_bps=6.0,
        )

        decision = preflight_gate_entry(payload, live_open_exposure=0, config=config)
        self.assertTrue(decision.allow_new_entry)
        self.assertEqual(decision.reason_code, "ok")
        self.assertEqual(decision.slippage_circuit_breaker["status"], "pass")
        self.assertEqual(decision.slippage_circuit_breaker["window_bps"], 6.0)

    def test_slippage_breaker_above_threshold_blocks_entry(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        payload["rolling_realized_slippage_bps"] = [7.0, 8.0, 7.5, 8.5, 7.0]
        config = PreflightConfig(
            enforce_slippage_circuit_breaker=True,
            rolling_slippage_window_trades=5,
            rolling_slippage_threshold_bps=7.0,
        )

        decision = preflight_gate_entry(payload, live_open_exposure=0, config=config)
        submit = submit_entry_order("BTC", "buy", 1.0, decision)
        report = build_execution_report(decision, submit, payload)

        self.assertFalse(decision.allow_new_entry)
        self.assertEqual(decision.reason_code, "execution_slippage_circuit_breaker_breached")
        self.assertEqual(decision.slippage_circuit_breaker["status"], "fail")
        self.assertEqual(decision.applied_actions["window_trades"], 5)
        self.assertEqual(decision.applied_actions["threshold_bps"], 7.0)
        self.assertFalse(submit["submitted"])
        self.assertEqual(report["slippage_circuit_breaker"]["window_bps"], 7.6)

    def test_slippage_breaker_recovery_window_normalizes(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        breached_window = [9.0, 9.0, 8.0, 9.0, 10.0]
        recovered_window = [3.0, 4.0, 3.5, 4.5, 4.0]
        config = PreflightConfig(
            enforce_slippage_circuit_breaker=True,
            rolling_slippage_window_trades=5,
            rolling_slippage_threshold_bps=7.0,
        )

        payload["rolling_realized_slippage_bps"] = breached_window
        blocked = preflight_gate_entry(payload, live_open_exposure=0, config=config)
        self.assertFalse(blocked.allow_new_entry)
        self.assertEqual(blocked.reason_code, "execution_slippage_circuit_breaker_breached")

        payload["rolling_realized_slippage_bps"] = recovered_window
        recovered = preflight_gate_entry(payload, live_open_exposure=0, config=config)
        self.assertTrue(recovered.allow_new_entry)
        self.assertEqual(recovered.reason_code, "ok")
        self.assertEqual(recovered.slippage_circuit_breaker["status"], "pass")

    def test_stale_order_ttl_cancels_and_emits_structured_risk_events(self) -> None:
        resting_orders = [
            {"order_id": "ord-1", "symbol": "BTC", "created_at_ms": 1_000},
            {"order_id": "ord-2", "symbol": "BTC", "created_at_ms": 96_000},
        ]
        config = PreflightConfig(max_resting_order_age_ms=90_000, stale_order_ttl_action="cancel_reprice")

        result = apply_stale_order_ttl_guardrail(resting_orders, now_ts_ms=100_000, config=config)

        self.assertEqual(result["ttl_ms"], 90_000)
        self.assertEqual(result["action"], "cancel_reprice")
        self.assertEqual(len(result["active_orders"]), 1)
        self.assertEqual(result["active_orders"][0]["order_id"], "ord-2")
        self.assertEqual(len(result["cancel_requests"]), 1)
        self.assertEqual(result["cancel_requests"][0]["order_id"], "ord-1")
        self.assertEqual(result["cancel_requests"][0]["symbol"], "BTC")
        self.assertEqual(result["cancel_requests"][0]["order_age_ms"], 99_000)
        self.assertEqual(result["cancel_requests"][0]["ttl_ms"], 90_000)
        self.assertEqual(result["cancel_requests"][0]["action"], "cancel_reprice")

        risk_event = result["risk_events"][0]
        self.assertEqual(
            set(risk_event.keys()),
            {"order_id", "symbol", "order_age_ms", "ttl_ms", "action"},
        )
        self.assertEqual(risk_event["order_id"], "ord-1")
        self.assertEqual(risk_event["symbol"], "BTC")

    def test_stale_order_ttl_boundary_equal_ttl_does_not_cancel(self) -> None:
        resting_orders = [{"order_id": "ord-3", "symbol": "BTC", "created_at_ms": 10_000}]
        config = PreflightConfig(max_resting_order_age_ms=90_000)

        result = apply_stale_order_ttl_guardrail(resting_orders, now_ts_ms=100_000, config=config)

        self.assertEqual(len(result["active_orders"]), 1)
        self.assertEqual(len(result["cancel_requests"]), 0)
        self.assertEqual(len(result["risk_events"]), 0)

    def test_execution_report_includes_stale_order_ttl_guard_block(self) -> None:
        payload = load_fixture("drift_guard_normal.json")
        decision = preflight_gate_entry(payload, live_open_exposure=0)
        submit = submit_entry_order("BTC", "buy", 1.0, decision)
        stale_guard = apply_stale_order_ttl_guardrail(
            resting_orders=[
                {"order_id": "ord-1", "symbol": "BTC", "created_at_ms": 1_000},
            ],
            now_ts_ms=100_000,
            config=PreflightConfig(max_resting_order_age_ms=90_000),
        )

        report = build_execution_report(decision, submit, payload, stale_order_ttl_guard=stale_guard)

        self.assertIn("stale_order_ttl_guard", report)
        self.assertEqual(report["stale_order_ttl_guard"]["ttl_ms"], 90_000)
        self.assertEqual(report["stale_order_ttl_guard"]["risk_events"][0]["order_id"], "ord-1")


if __name__ == "__main__":
    unittest.main()
