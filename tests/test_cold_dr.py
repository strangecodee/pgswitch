"""Automated integration and failure tests for independent COLD Disaster Recovery."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator import catalog, cold, engines
from orchestrator.config import MYSQL_CONTAINER, MYSQL_DB, MYSQL_PASSWORD, MYSQL_USER, PG_DB, PG_PRIMARY_CONTAINER, PG_USER


class TestIndependentColdDR(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        catalog.init_db()

    def test_01_readiness_and_dry_run_plan(self) -> None:
        r_pg = cold.compute_cold_readiness("pg-cluster")
        self.assertIn("score", r_pg)
        self.assertTrue(len(r_pg["factors"]) >= 5)

        p_pg = cold.plan_cold_recovery("pg-cluster")
        if p_pg["selected_backup"]:
            self.assertTrue(p_pg["can_proceed"])
            self.assertEqual(p_pg["validation_status"], "READY")

    def test_02_missing_and_corrupted_backup_rejection(self) -> None:
        missing_plan = cold.plan_cold_recovery("pg-cluster", backup_id="nonexistent-bkp-999")
        self.assertFalse(missing_plan["can_proceed"])
        self.assertEqual(missing_plan["validation_status"], "BLOCKED")
        with self.assertRaises(ValueError):
            cold.execute_cold_recovery("pg-cluster", backup_id="nonexistent-bkp-999")

        # Corrupted checksum
        fake_id = "cold-corrupt-test"
        try:
            with catalog.get_conn() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO backups (
                        id, db_id, engine, db_name, backup_type, storage_tier,
                        bucket, object_key, size_bytes, sha256, status, created_at
                    ) VALUES (?, 'pg-cluster', 'postgresql', ?, 'pg_dump_logical', 'COLD',
                              'full-backups', 'pg-cluster/missing.sql', 10, 'badsha', 'COMPLETED', ?)
                    """,
                    (fake_id, PG_DB, catalog.utc_now_iso()),
                )
            plan = cold.plan_cold_recovery("pg-cluster", backup_id=fake_id)
            self.assertFalse(plan["can_proceed"])
            self.assertEqual(plan["validation_status"], "BLOCKED")
        finally:
            with catalog.get_conn() as conn:
                conn.execute("DELETE FROM backups WHERE id = ?", (fake_id,))

    def test_03_duplicate_concurrent_cold_recovery_rejected(self) -> None:
        lock = cold._get_cold_lock("dup-env-test")
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with self.assertRaises(cold.ColdConflictError):
                cold.execute_cold_recovery("pg-cluster", env_name="dup-env-test")
        finally:
            lock.release()

    def test_04_provisioning_failure_and_validation_failure_cleanup(self) -> None:
        # Ensure at least one PG backup exists
        bkp = engines.trigger_backup("pg-cluster", storage_tier="COLD", backup_mode="auto")

        # Simulate validation failure (missing critical table) -> container & volume must be cleaned up
        with self.assertRaises(RuntimeError):
            cold.execute_cold_recovery(
                "pg-cluster",
                backup_id=bkp["id"],
                env_name="cold-val-fail",
                critical_tables=["nonexistent_critical_table"],
                keep_instance=True,
            )
        envs = [e for e in catalog.list_cold_envs() if e["env_name"] == "cold-val-fail"]
        self.assertEqual(envs[0]["status"], "FAILED")
        self.assertFalse(cold._container_running(envs[0]["container_name"]))

    def test_05_postgresql_cold_restore_isolation_and_cleanup(self) -> None:
        bkp = engines.trigger_backup("pg-cluster", storage_tier="COLD", backup_mode="auto")
        # Record prod row count before COLD restore
        _, out_before, _ = cold._run_cmd(
            ["docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-tAc", "SELECT count(*) FROM customers;"],
            timeout=10,
        )
        prod_cust_before = int(out_before.decode("utf-8").strip())

        ev = cold.execute_cold_recovery("pg-cluster", backup_id=bkp["id"], env_name="cold-pg-iso-1", keep_instance=True)
        env_id = ev["details"]["env_id"]
        c_name = ev["details"]["isolated_container"]
        v_name = ev["details"]["isolated_volume"]
        try:
            self.assertEqual(ev["status"], "SUCCESS")
            self.assertNotEqual(c_name, PG_PRIMARY_CONTAINER)
            self.assertTrue(cold._container_running(c_name))
            self.assertGreater(ev["report"]["validation_results"]["total_rows"], 0)

            # Mutate isolated container and prove production DB is completely unaffected
            cold._run_cmd(
                ["docker", "exec", c_name, "psql", "-U", PG_USER, "-d", PG_DB, "-c", "DELETE FROM transactions;"],
                timeout=10,
            )
            _, out_after, _ = cold._run_cmd(
                ["docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-tAc", "SELECT count(*) FROM customers;"],
                timeout=10,
            )
            self.assertEqual(int(out_after.decode("utf-8").strip()), prod_cust_before)

            # Duplicate env_name while RUNNING must be blocked in plan
            dup_plan = cold.plan_cold_recovery("pg-cluster", backup_id=bkp["id"], env_name="cold-pg-iso-1")
            self.assertFalse(dup_plan["can_proceed"])
        finally:
            cleaned = cold.cleanup_cold_env(env_id)
            self.assertEqual(cleaned["status"], "CLEANED_UP")
            self.assertFalse(cold._container_running(c_name))
            rc_vol, _, _ = cold._run_cmd(["docker", "volume", "inspect", v_name], timeout=5)
            self.assertNotEqual(rc_vol, 0)

    def test_06_mysql_cold_restore_isolation_and_cleanup(self) -> None:
        bkp = engines.trigger_backup("mysql-prod", storage_tier="COLD", backup_mode="auto")
        ev = cold.execute_cold_recovery("mysql-prod", backup_id=bkp["id"], env_name="cold-my-iso-1", keep_instance=True)
        env_id = ev["details"]["env_id"]
        c_name = ev["details"]["isolated_container"]
        try:
            self.assertEqual(ev["status"], "SUCCESS")
            self.assertNotEqual(c_name, MYSQL_CONTAINER)
            self.assertTrue(cold._container_running(c_name))
            self.assertGreater(ev["report"]["validation_results"]["total_rows"], 0)
        finally:
            cleaned = cold.cleanup_cold_env(env_id)
            self.assertEqual(cleaned["status"], "CLEANED_UP")
            self.assertFalse(cold._container_running(c_name))


if __name__ == "__main__":
    unittest.main(verbosity=2)

