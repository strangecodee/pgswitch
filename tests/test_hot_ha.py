"""Automated integration and failure tests for hardened HOT recovery, fencing, and failback."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator import catalog, ha
from orchestrator.config import PG_PRIMARY_CONTAINER, PG_STANDBY_CONTAINER


class TestHardenedHOTRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        catalog.init_db()
        p_writable = ha._check_node_writable(PG_PRIMARY_CONTAINER)
        s_writable = ha._check_node_writable(PG_STANDBY_CONTAINER)
        active = PG_PRIMARY_CONTAINER if p_writable else (PG_STANDBY_CONTAINER if s_writable else PG_PRIMARY_CONTAINER)
        standby = PG_STANDBY_CONTAINER if active == PG_PRIMARY_CONTAINER else PG_PRIMARY_CONTAINER
        catalog.upsert_cluster_state(
            db_id="pg-cluster",
            state="HEALTHY",
            active_primary=active,
            standby_node=standby,
            fenced_nodes=[],
            metadata={"test_init": True},
        )
        health = ha.inspect_ha_health()
        if health["split_brain_detected"] or not health["standby"].get("in_recovery"):
            ha.rejoin_old_primary(prefer_pg_rewind=False)

    def test_01_healthy_cluster_and_dry_run_non_destructive(self) -> None:
        health = ha.inspect_ha_health()
        self.assertEqual(len(health["writable_primaries"]), 1)
        self.assertFalse(health["split_brain_detected"])
        self.assertTrue(health["standby"]["in_recovery"])

        pre = ha.preflight_hot_failover(allow_data_loss=False)
        self.assertTrue(pre["can_proceed"])
        self.assertTrue(pre["fencing_required"])
        # Confirm dry-run did not stop or promote anything
        after = ha.inspect_ha_health()
        self.assertEqual(after["writable_primaries"], health["writable_primaries"])

    def test_02_state_machine_invalid_transition_and_concurrency(self) -> None:
        with self.assertRaises(ValueError):
            ha._transition("PROMOTED")  # Cannot jump directly from HEALTHY -> PROMOTED

        self.assertTrue(ha._ha_lock.acquire(blocking=False))
        try:
            with self.assertRaises(ha.HAConflictError):
                ha.execute_hot_failover()
        finally:
            ha._ha_lock.release()

    def test_03_lag_above_threshold_requires_authorization(self) -> None:
        fake_health = ha.inspect_ha_health()
        fake_health["lag_bytes"] = ha.MAX_ACCEPTABLE_LAG_BYTES + 1024
        with patch("orchestrator.ha.inspect_ha_health", return_value=fake_health):
            blocked = ha.preflight_hot_failover(allow_data_loss=False)
            self.assertFalse(blocked["can_proceed"])
            self.assertTrue(blocked["lossy_failover_risk"])

            allowed = ha.preflight_hot_failover(allow_data_loss=True)
            self.assertTrue(allowed["can_proceed"])
            self.assertTrue(any("LOSSY FAILOVER AUTHORIZED" in w for w in allowed["warnings"]))

    def test_04_standby_unavailable_blocks_failover(self) -> None:
        fake_health = ha.inspect_ha_health()
        fake_health["standby"] = {"container": PG_STANDBY_CONTAINER, "running": False, "reachable": False, "in_recovery": None}
        with patch("orchestrator.ha.inspect_ha_health", return_value=fake_health):
            pre = ha.preflight_hot_failover()
            self.assertFalse(pre["can_proceed"])
            self.assertEqual(pre["promotion_readiness"], "BLOCKED")

    def test_05_fencing_failure_aborts_promotion(self) -> None:
        cs_before = ha.ensure_cluster_state()
        with patch("orchestrator.ha.fence_container", side_effect=RuntimeError("Simulated fencing failure")):
            with self.assertRaises(RuntimeError):
                ha.execute_hot_failover()
        cs_after = ha.ensure_cluster_state()
        self.assertEqual(cs_after["state"], "FAILOVER_FAILED")
        # Restore state to HEALTHY for subsequent tests
        catalog.upsert_cluster_state(
            db_id="pg-cluster",
            state="HEALTHY",
            active_primary=cs_before["active_primary"],
            standby_node=cs_before["standby_node"],
            fenced_nodes=[],
        )

    def test_06_live_failover_fencing_idempotency_and_failback_rejoin(self) -> None:
        cs_before = ha.ensure_cluster_state()
        old_p = cs_before["active_primary"]
        target_s = cs_before["standby_node"]

        # 1. Execute live failover while primary is running (simulating timeout/partition -> must fence first!)
        ev = ha.execute_hot_failover(allow_data_loss=False)
        self.assertEqual(ev["status"], "SUCCESS")
        self.assertEqual(ev["report"]["old_primary"], old_p)
        self.assertEqual(ev["report"]["new_primary"], target_s)
        self.assertTrue(ev["report"]["fenced"])

        # 2. Verify old primary is fenced (not running, not writable) and new primary IS writable
        self.assertFalse(ha._container_running(old_p))
        self.assertFalse(ha._check_node_writable(old_p))
        self.assertTrue(ha._check_node_writable(target_s))

        health = ha.inspect_ha_health()
        self.assertEqual(health["writable_primaries"], [target_s])
        self.assertFalse(health["split_brain_detected"])

        # 3. Repeated failover request must be idempotent (NOOP)
        ev_repeat = ha.execute_hot_failover(allow_data_loss=False)
        self.assertEqual(ev_repeat["status"], "NOOP")

        # 4. Failback / rejoin old primary as read-only standby
        fb = ha.rejoin_old_primary(prefer_pg_rewind=True)
        self.assertEqual(fb["status"], "SUCCESS")

        health_after = ha.inspect_ha_health()
        self.assertEqual(health_after["cluster_state"]["state"], "HEALTHY")
        self.assertEqual(health_after["writable_primaries"], [target_s])
        self.assertFalse(health_after["split_brain_detected"])
        self.assertTrue(health_after["standby"]["in_recovery"])
        self.assertFalse(ha._check_node_writable(old_p))

        # 5. Verify structured HA audit events were recorded
        audits = [a["event_type"] for a in catalog.list_ha_audit_events("pg-cluster", limit=25)]
        for expected in (
            "FAILOVER_REQUESTED",
            "PREFLIGHT_COMPLETED",
            "FENCING_INITIATED",
            "FENCING_VERIFIED",
            "STANDBY_PROMOTED",
            "NEW_PRIMARY_VERIFIED",
            "FAILOVER_COMPLETED",
            "OLD_PRIMARY_REJOIN_INITIATED",
            "FAILBACK_COMPLETED",
        ):
            self.assertIn(expected, audits, f"Missing audit event {expected}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

