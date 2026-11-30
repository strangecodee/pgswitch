"""Automated PITR integration and failure-scenario tests for PostgreSQL 16 and MySQL 8."""

import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator import catalog, pitr
from orchestrator.config import MYSQL_DB, MYSQL_PASSWORD, MYSQL_USER, PG_DB, PG_PRIMARY_CONTAINER, MYSQL_CONTAINER, PG_USER


class TestPITREndToEndAndFailures(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        catalog.init_db()

    def test_01_wal_and_binlog_continuity_checks(self) -> None:
        # Missing WAL gap detection
        avail, missing = pitr._check_wal_continuity(
            ["000000010000000000000003", "000000010000000000000005"],
            "000000010000000000000003",
        )
        self.assertEqual(missing, ["000000010000000000000004"])

        # Missing binlog gap detection
        ordered, bl_missing = pitr._ordered_binlogs(
            ["mysql-bin.000001", "mysql-bin.000003"],
            "mysql-bin.000001",
        )
        self.assertEqual(bl_missing, ["mysql-bin.000002"])

    def test_02_invalid_and_out_of_range_timestamps(self) -> None:
        with self.assertRaises(ValueError):
            pitr.parse_iso_utc("not-a-timestamp")

        future = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pg_plan = pitr.plan_pg_pitr(None, future)
        if pg_plan["selected_backup"]:
            self.assertFalse(pg_plan["can_proceed"])
            self.assertTrue(any("future" in b.lower() for b in pg_plan["blockers"]))

    def test_03_concurrent_recovery_lock_and_corrupted_backup(self) -> None:
        lock = pitr._get_db_lock("pg-cluster")
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with self.assertRaises(pitr.RecoveryConflictError):
                pitr.execute_pg_pitr(keep_instance=False)
        finally:
            lock.release()

        # Corrupted backup detection
        fake_id = "pitr-pg-corrupt-test"
        try:
            with catalog.get_conn() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO backups (
                        id, db_id, engine, db_name, backup_type, storage_tier,
                        bucket, object_key, size_bytes, sha256, status, created_at, end_time, wal_coverage
                    ) VALUES (?, 'pg-cluster', 'postgresql', ?, 'pg_basebackup', 'WARM',
                              'full-backups', 'pg-cluster/nonexistent.tar', 10, 'deadbeef', 'COMPLETED', ?, ?, '{}')
                    """,
                    (fake_id, PG_DB, catalog.utc_now_iso(), catalog.utc_now_iso()),
                )
            plan = pitr.plan_pg_pitr(fake_id, None)
            self.assertFalse(plan["can_proceed"])
            self.assertTrue(len(plan["blockers"]) > 0)
        finally:
            with catalog.get_conn() as conn:
                conn.execute("DELETE FROM backups WHERE id = ?", (fake_id,))

    def test_04_postgresql_pitr_abc_scenario(self) -> None:
        from orchestrator import ha
        if not ha._check_node_writable(PG_PRIMARY_CONTAINER):
            ha.execute_hot_failover()
            ha.rejoin_old_primary(prefer_pg_rewind=False)
        # 1. Create test table and insert record A
        pitr._run_cmd(
            [
                "docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-c",
                "DROP TABLE IF EXISTS pitr_test_items; CREATE TABLE pitr_test_items (id INT PRIMARY KEY, label TEXT); INSERT INTO pitr_test_items VALUES (1, 'A');",
            ],
            timeout=15,
        )
        # 2. Capture physical base backup
        bkp = pitr.create_pg_physical_backup(PG_DB, "WARM")
        self.assertEqual(bkp["backup_type"], "pg_basebackup")
        self.assertIsNotNone(bkp["start_lsn"])

        # 3. Insert record B & archive WAL
        time.sleep(1)
        pitr._run_cmd(
            [
                "docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-c",
                "INSERT INTO pitr_test_items VALUES (2, 'B');",
            ],
            timeout=15,
        )
        pitr._run_cmd(
            [
                "docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-c",
                "SELECT pg_switch_wal();",
            ],
            timeout=15,
        )
        time.sleep(2)
        _, out_ts, _ = pitr._run_cmd(
            [
                "docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-tAc",
                "SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"');",
            ],
            timeout=10,
        )
        target_ts = out_ts.decode("utf-8").strip()

        # 4. Insert record C after target_ts & archive WAL
        time.sleep(2)
        pitr._run_cmd(
            [
                "docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-c",
                "INSERT INTO pitr_test_items VALUES (3, 'C');",
            ],
            timeout=15,
        )
        pitr._run_cmd(
            [
                "docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-c",
                "SELECT pg_switch_wal();",
            ],
            timeout=15,
        )
        time.sleep(3)

        # 5. Execute isolated PG PITR to target_ts
        rec = pitr.execute_pg_pitr(
            db_name=PG_DB,
            backup_id=bkp["id"],
            target_point=target_ts,
            keep_instance=True,
            validation_sql="SELECT string_agg(label, ',' ORDER BY id) FROM pitr_test_items;",
        )
        container = rec["details"]["isolated_container"]
        try:
            self.assertEqual(rec["status"], "SUCCESS")
            labels = rec["report"]["validation_results"]["custom_check"]
            self.assertEqual(labels, "A,B", f"Expected A,B only after PG PITR, got {labels}")
        finally:
            pitr.cleanup_container(container)
            pitr._run_cmd(
                ["docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", PG_DB, "-c", "DROP TABLE IF EXISTS pitr_test_items;"],
                timeout=10,
            )

    def test_05_mysql_pitr_abc_scenario(self) -> None:
        # 1. Create test table and insert record A
        pitr._run_cmd(
            [
                "docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", MYSQL_DB, "-e",
                "DROP TABLE IF EXISTS pitr_test_items; CREATE TABLE pitr_test_items (id INT PRIMARY KEY, label VARCHAR(16)); INSERT INTO pitr_test_items VALUES (1, 'A');",
            ],
            timeout=15,
        )
        # 2. Capture full backup with binlog coordinates
        bkp = pitr.create_mysql_pitr_backup(MYSQL_DB, "WARM")
        self.assertEqual(bkp["backup_type"], "mysql_pitr_full")
        self.assertIsNotNone(bkp["binlog_file"])
        self.assertIsNotNone(bkp["binlog_pos"])

        # 3. Insert record B
        time.sleep(1)
        pitr._run_cmd(
            [
                "docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", MYSQL_DB, "-e",
                "INSERT INTO pitr_test_items VALUES (2, 'B');",
            ],
            timeout=15,
        )
        time.sleep(2)
        target_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 4. Insert record C after target_ts
        time.sleep(2)
        pitr._run_cmd(
            [
                "docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", MYSQL_DB, "-e",
                "INSERT INTO pitr_test_items VALUES (3, 'C');",
            ],
            timeout=15,
        )

        # 5. Execute isolated MySQL PITR to target_ts
        rec = pitr.execute_mysql_pitr(
            db_name=MYSQL_DB,
            backup_id=bkp["id"],
            target_point=target_ts,
            keep_instance=True,
            validation_sql="SELECT GROUP_CONCAT(label ORDER BY id SEPARATOR ',') FROM pitr_test_items;",
        )
        container = rec["details"]["isolated_container"]
        try:
            self.assertEqual(rec["status"], "SUCCESS")
            labels = rec["report"]["validation_results"]["custom_check"]
            self.assertEqual(labels, "A,B", f"Expected A,B only after MySQL PITR, got {labels}")
        finally:
            pitr.cleanup_container(container)
            pitr._run_cmd(
                ["docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", MYSQL_DB, "-e", "DROP TABLE IF EXISTS pitr_test_items;"],
                timeout=10,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)

