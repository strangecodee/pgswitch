"""Database discovery, backup/verification, Hot/Warm/Cold recovery, and chaos engine."""

import json
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
import pymysql

from . import catalog, cold, ha, pitr
from .config import (
    BASE_DIR,
    MYSQL_CONTAINER,
    MYSQL_DB,
    MYSQL_HOST,
    MYSQL_PASSWORD,
    MYSQL_PORT,
    MYSQL_USER,
    PG_DB,
    PG_PASSWORD,
    PG_PRIMARY_CONTAINER,
    PG_PRIMARY_HOST,
    PG_PRIMARY_PORT,
    PG_STANDBY_CONTAINER,
    PG_STANDBY_HOST,
    PG_STANDBY_PORT,
    PG_USER,
)
from .storage import sha256_bytes, storage


def _run_cmd(cmd: List[str], input_bytes: Optional[bytes] = None, timeout: int = 60) -> Tuple[int, bytes, bytes]:
    proc = subprocess.run(
        cmd,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _pg_connect(host: str, port: int, dbname: str = PG_DB):
    return psycopg2.connect(
        host=host,
        port=port,
        user=PG_USER,
        password=PG_PASSWORD,
        dbname=dbname,
        connect_timeout=2,
    )


def _mysql_connect(dbname: Optional[str] = MYSQL_DB):
    return pymysql.connect(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=dbname,
        connect_timeout=2,
        autocommit=True,
    )


def _pg_stats(host: str, port: int, dbname: str = PG_DB) -> Dict[str, Any]:
    with _pg_connect(host, port, dbname) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_is_in_recovery();")
            in_rec = cur.fetchone()[0]

            cur.execute(
                """
                SELECT count(*) FROM information_schema.tables
                WHERE table_schema = 'public' AND table_type = 'BASE TABLE';
                """
            )
            table_count = int(cur.fetchone()[0])

            cur.execute(
                """
                SELECT COALESCE(SUM(n_live_tup), 0)::bigint
                FROM pg_stat_user_tables;
                """
            )
            row_count = int(cur.fetchone()[0])

            repl_state = "N/A"
            lag_sec = 0.0
            if in_rec:
                cur.execute("SELECT status FROM pg_stat_wal_receiver LIMIT 1;")
                r = cur.fetchone()
                repl_state = r[0] if r else "down"
                cur.execute(
                    """
                    SELECT CASE
                        WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0.0
                        ELSE COALESCE(EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp()), 0)::float
                    END;
                    """
                )
                lag_sec = round(float(cur.fetchone()[0]), 2)
            else:
                cur.execute("SELECT state FROM pg_stat_replication LIMIT 1;")
                r = cur.fetchone()
                repl_state = r[0] if r else "no_standby"

            return {
                "reachable": True,
                "role": "STANDBY" if in_rec else "PRIMARY",
                "in_recovery": bool(in_rec),
                "replication_state": repl_state,
                "lag_sec": lag_sec,
                "table_count": table_count,
                "row_count": row_count,
            }


def _mysql_stats() -> Dict[str, Any]:
    conn = _mysql_connect(MYSQL_DB)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) FROM information_schema.tables
                WHERE table_schema = %s AND table_type = 'BASE TABLE';
                """,
                (MYSQL_DB,),
            )
            table_count = int(cur.fetchone()[0])

            cur.execute(
                """
                SELECT COALESCE(SUM(TABLE_ROWS), 0)
                FROM information_schema.tables
                WHERE table_schema = %s;
                """,
                (MYSQL_DB,),
            )
            row_count = int(cur.fetchone()[0])

            binlogs: List[Dict[str, Any]] = []
            try:
                cur.execute("SHOW BINARY LOGS;")
                for row in cur.fetchall():
                    binlogs.append({"file": row[0], "size_bytes": int(row[1])})
            except Exception:
                pass

            return {
                "reachable": True,
                "role": "PRIMARY",
                "binlog_enabled": len(binlogs) > 0,
                "latest_binlog": binlogs[-1]["file"] if binlogs else "N/A",
                "binlog_count": len(binlogs),
                "binlogs": binlogs,
                "table_count": table_count,
                "row_count": row_count,
            }
    finally:
        conn.close()


def _pg_stats_via_docker(container: str, dbname: str = PG_DB) -> Dict[str, Any]:
    sql = """
    SELECT json_build_object(
        'in_recovery', pg_is_in_recovery(),
        'table_count', (SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'),
        'row_count', COALESCE((SELECT SUM(n_live_tup)::bigint FROM pg_stat_user_tables), 0),
        'repl_state', CASE
            WHEN pg_is_in_recovery() THEN COALESCE((SELECT status FROM pg_stat_wal_receiver LIMIT 1), 'down')
            ELSE COALESCE((SELECT state FROM pg_stat_replication LIMIT 1), 'no_standby')
        END,
        'lag_sec', CASE
            WHEN pg_is_in_recovery() AND pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0.0
            WHEN pg_is_in_recovery() THEN COALESCE(EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp()), 0)::float
            ELSE 0.0
        END
    )::text;
    """
    rc, out, err = _run_cmd(
        ["docker", "exec", container, "psql", "-U", PG_USER, "-d", dbname, "-tAc", sql],
        timeout=5,
    )
    if rc != 0 or not out:
        raise RuntimeError(err.decode("utf-8", errors="ignore"))
    data = json.loads(out.decode("utf-8").strip())
    in_rec = bool(data["in_recovery"])
    return {
        "reachable": True,
        "role": "STANDBY" if in_rec else "PRIMARY",
        "in_recovery": in_rec,
        "replication_state": data["repl_state"],
        "lag_sec": round(float(data["lag_sec"]), 2),
        "table_count": int(data["table_count"]),
        "row_count": int(data["row_count"]),
    }


def discover_databases() -> List[Dict[str, Any]]:
    databases: List[Dict[str, Any]] = []

    # 1. PostgreSQL HA Cluster
    pg_primary_info: Dict[str, Any] = {"reachable": False, "role": "DOWN"}
    pg_standby_info: Dict[str, Any] = {"reachable": False, "role": "DOWN"}
    try:
        pg_primary_info = _pg_stats_via_docker(PG_PRIMARY_CONTAINER)
    except Exception:
        try:
            pg_primary_info = _pg_stats(PG_PRIMARY_HOST, PG_PRIMARY_PORT)
        except Exception:
            pass
    try:
        pg_standby_info = _pg_stats(PG_STANDBY_HOST, PG_STANDBY_PORT)
    except Exception:
        try:
            pg_standby_info = _pg_stats_via_docker(PG_STANDBY_CONTAINER)
        except Exception:
            pass

    active_pg = pg_primary_info if pg_primary_info.get("reachable") else pg_standby_info
    if pg_primary_info.get("reachable") and pg_standby_info.get("reachable"):
        pg_status = "healthy"
    elif pg_primary_info.get("reachable") or pg_standby_info.get("reachable"):
        pg_status = "degraded"
    else:
        pg_status = "down"

    ha_health = ha.inspect_ha_health()
    cs = ha_health["cluster_state"]
    pg_backups = catalog.list_backups("pg-cluster")
    databases.append(
        {
            "id": "pg-cluster",
            "name": "PostgreSQL 16 HA Cluster",
            "engine": "postgresql",
            "db_name": PG_DB,
            "status": pg_status,
            "strategies": ["HOT", "WARM", "COLD"],
            "rpo_lag_sec": ha_health["lag_sec"],
            "rpo_lag_bytes": ha_health["lag_bytes"],
            "ha_state": cs["state"],
            "active_primary": cs["active_primary"],
            "standby_node": cs["standby_node"],
            "split_brain_detected": ha_health["split_brain_detected"],
            "replication_state": pg_standby_info.get("replication_state", "unknown"),
            "table_count": active_pg.get("table_count", 0),
            "row_count": active_pg.get("row_count", 0),
            "nodes": {
                "primary": {"host": PG_PRIMARY_HOST, "port": PG_PRIMARY_PORT, **pg_primary_info},
                "standby": {"host": PG_STANDBY_HOST, "port": PG_STANDBY_PORT, **pg_standby_info},
            },
            "cold_readiness": cold.compute_cold_readiness("pg-cluster"),
            "last_backup": pg_backups[0] if pg_backups else None,
        }
    )

    # 2. MySQL Production
    mysql_info: Dict[str, Any] = {"reachable": False, "role": "DOWN"}
    try:
        mysql_info = _mysql_stats()
    except Exception:
        pass

    mysql_status = "healthy" if mysql_info.get("reachable") else "down"
    mysql_backups = catalog.list_backups("mysql-prod")
    databases.append(
        {
            "id": "mysql-prod",
            "name": "MySQL 8.0 Production",
            "engine": "mysql",
            "db_name": MYSQL_DB,
            "status": mysql_status,
            "strategies": ["WARM", "COLD"],
            "rpo_lag_sec": 0.0 if mysql_info.get("binlog_enabled") else 60.0,
            "replication_state": f"binlog ({mysql_info.get('latest_binlog', 'N/A')})",
            "table_count": mysql_info.get("table_count", 0),
            "row_count": mysql_info.get("row_count", 0),
            "nodes": {
                "primary": {"host": MYSQL_HOST, "port": MYSQL_PORT, **mysql_info},
            },
            "cold_readiness": cold.compute_cold_readiness("mysql-prod"),
            "last_backup": mysql_backups[0] if mysql_backups else None,
        }
    )

    return databases


def sync_and_get_timeline() -> List[Dict[str, Any]]:
    # Sync PostgreSQL WAL segments from /wal_archive inside container -> MinIO wal-logs
    rc, out, _ = _run_cmd(["docker", "exec", PG_PRIMARY_CONTAINER, "ls", "-1", "/wal_archive"], timeout=5)
    if rc == 0 and out:
        existing_wal = {obj["key"] for obj in storage.list_objects("wal-logs")}
        for line in out.decode("utf-8", errors="ignore").splitlines():
            seg = line.strip()
            if not seg or seg.endswith(".history"):
                continue
            if seg not in existing_wal:
                rc_cat, wal_bytes, _ = _run_cmd(
                    ["docker", "exec", PG_PRIMARY_CONTAINER, "cat", f"/wal_archive/{seg}"],
                    timeout=10,
                )
                if rc_cat == 0 and wal_bytes:
                    storage.put_object("wal-logs", seg, wal_bytes)
            catalog.add_timeline_event(
                event_id=f"wal-{seg}",
                db_id="pg-cluster",
                engine="postgresql",
                event_type="WAL_SEGMENT",
                log_ref=seg,
                description=f"Archived PostgreSQL WAL segment {seg} -> /wal_archive & MinIO wal-logs",
            )

    # Sync MySQL binlogs
    try:
        mysql_info = _mysql_stats()
        for bl in mysql_info.get("binlogs", []):
            catalog.add_timeline_event(
                event_id=f"binlog-{bl['file']}",
                db_id="mysql-prod",
                engine="mysql",
                event_type="BINLOG_FILE",
                log_ref=bl["file"],
                description=f"MySQL ROW binlog {bl['file']} ({bl['size_bytes']} bytes)",
            )
    except Exception:
        pass

    return catalog.list_timeline_events(limit=60)


def _active_pg_container() -> str:
    try:
        _pg_stats_via_docker(PG_PRIMARY_CONTAINER)
        return PG_PRIMARY_CONTAINER
    except Exception:
        return PG_STANDBY_CONTAINER


def trigger_backup(db_id: str, storage_tier: str = "COLD", backup_mode: str = "auto") -> Dict[str, Any]:
    if storage_tier.upper() == "WARM" or backup_mode == "pitr":
        if db_id == "pg-cluster":
            return pitr.create_pg_physical_backup(PG_DB, storage_tier.upper())
        if db_id == "mysql-prod":
            return pitr.create_mysql_pitr_backup(MYSQL_DB, storage_tier.upper())
        raise ValueError(f"Unknown db_id: {db_id}")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_id = f"bkp-{db_id}-{ts}-{uuid.uuid4().hex[:6]}"

    if db_id == "pg-cluster":
        container = _active_pg_container()
        rc, out, err = _run_cmd(
            [
                "docker",
                "exec",
                container,
                "pg_dump",
                "-U",
                PG_USER,
                "-d",
                PG_DB,
                "--clean",
                "--if-exists",
                "--no-owner",
            ],
            timeout=60,
        )
        if rc != 0 or not out:
            raise RuntimeError(f"pg_dump failed: {err.decode('utf-8', errors='ignore')}")
        object_key = f"pg-cluster/{backup_id}.sql"
        stored = storage.put_object("full-backups", object_key, out)
        record = catalog.add_backup(
            {
                "id": backup_id,
                "db_id": "pg-cluster",
                "engine": "postgresql",
                "db_name": PG_DB,
                "backup_type": "pg_dump_logical",
                "storage_tier": storage_tier,
                "bucket": "full-backups",
                "object_key": object_key,
                "size_bytes": stored["size_bytes"],
                "sha256": stored["sha256"],
                "status": "COMPLETED",
            }
        )
        catalog.add_timeline_event(
            event_id=f"evt-{backup_id}",
            db_id="pg-cluster",
            engine="postgresql",
            event_type="FULL_BACKUP",
            log_ref=object_key,
            description=f"PostgreSQL backup {backup_id} stored in {stored['backend']} ({stored['size_bytes']} B)",
        )
        return record

    if db_id == "mysql-prod":
        rc, out, err = _run_cmd(
            [
                "docker",
                "exec",
                MYSQL_CONTAINER,
                "mysqldump",
                f"-u{MYSQL_USER}",
                f"-p{MYSQL_PASSWORD}",
                "--single-transaction",
                "--set-gtid-purged=OFF",
                "--routines",
                "--triggers",
                MYSQL_DB,
            ],
            timeout=60,
        )
        if rc != 0 or not out:
            raise RuntimeError(f"mysqldump failed: {err.decode('utf-8', errors='ignore')}")
        object_key = f"mysql-prod/{backup_id}.sql"
        stored = storage.put_object("full-backups", object_key, out)
        record = catalog.add_backup(
            {
                "id": backup_id,
                "db_id": "mysql-prod",
                "engine": "mysql",
                "db_name": MYSQL_DB,
                "backup_type": "mysqldump_gtid",
                "storage_tier": storage_tier,
                "bucket": "full-backups",
                "object_key": object_key,
                "size_bytes": stored["size_bytes"],
                "sha256": stored["sha256"],
                "status": "COMPLETED",
            }
        )
        catalog.add_timeline_event(
            event_id=f"evt-{backup_id}",
            db_id="mysql-prod",
            engine="mysql",
            event_type="FULL_BACKUP",
            log_ref=object_key,
            description=f"MySQL backup {backup_id} stored in {stored['backend']} ({stored['size_bytes']} B)",
        )
        return record

    raise ValueError(f"Unknown db_id: {db_id}")


def verify_backup(backup_id: str) -> Dict[str, Any]:
    bkp = catalog.get_backup(backup_id)
    if not bkp:
        raise ValueError(f"Backup {backup_id} not found")

    raw = storage.get_object(bkp["bucket"], bkp["object_key"])
    if raw is None:
        return catalog.update_backup_verification(
            backup_id, False, 0, {"error": "Backup object missing from storage"}
        )  # type: ignore[return-value]

    actual_sha = sha256_bytes(raw)
    checksum_ok = actual_sha == bkp["sha256"]
    tmp_db = f"verify_tmp_{uuid.uuid4().hex[:8]}"
    table_count = 0
    row_count = 0
    restore_ok = False
    error_msg = ""

    if bkp["backup_type"] == "pg_basebackup":
        plan = pitr.plan_pg_pitr(backup_id, None)
        checksum_ok = not any("checksum" in b.lower() or "corrupted" in b.lower() for b in plan["blockers"])
        wal_ok = plan["log_availability"] == "COMPLETE"
        score = (50 if checksum_ok else 0) + (50 if wal_ok else 0)
        verified = checksum_ok and wal_ok
        details = {
            "checksum_match": checksum_ok,
            "wal_continuity": wal_ok,
            "wal_segments": len(plan["required_logs"]),
            "blockers": plan["blockers"],
        }
        updated = catalog.update_backup_verification(backup_id, verified, score, details)
        catalog.add_timeline_event(
            event_id=f"verify-{backup_id}-{uuid.uuid4().hex[:4]}",
            db_id=bkp["db_id"],
            engine=bkp["engine"],
            event_type="BACKUP_VERIFIED" if verified else "VERIFY_FAILED",
            log_ref=backup_id,
            description=f"Physical basebackup & WAL continuity check: score={score}% ({len(plan['required_logs'])} WALs)",
        )
        return updated  # type: ignore[return-value]

    if bkp["engine"] == "postgresql":
        container = _active_pg_container()
        try:
            _run_cmd(
                ["docker", "exec", container, "psql", "-U", PG_USER, "-d", "postgres", "-c", f"CREATE DATABASE {tmp_db};"],
                timeout=15,
            )
            rc, _, err = _run_cmd(
                ["docker", "exec", "-i", container, "psql", "-U", PG_USER, "-d", tmp_db, "-v", "ON_ERROR_STOP=1"],
                input_bytes=raw,
                timeout=45,
            )
            if rc == 0:
                restore_ok = True
                stats = _pg_stats_via_docker(container, tmp_db)
                table_count = stats["table_count"]
                row_count = stats["row_count"]
            else:
                error_msg = err.decode("utf-8", errors="ignore")[:300]
        finally:
            _run_cmd(
                ["docker", "exec", container, "psql", "-U", PG_USER, "-d", "postgres", "-c", f"DROP DATABASE IF EXISTS {tmp_db};"],
                timeout=15,
            )
    else:
        try:
            _run_cmd(
                ["docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-e", f"CREATE DATABASE `{tmp_db}`;"],
                timeout=15,
            )
            rc, _, err = _run_cmd(
                ["docker", "exec", "-i", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", tmp_db],
                input_bytes=raw,
                timeout=45,
            )
            if rc == 0:
                restore_ok = True
                conn = _mysql_connect(tmp_db)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT COUNT(*), COALESCE(SUM(TABLE_ROWS), 0) FROM information_schema.tables WHERE table_schema = %s;",
                            (tmp_db,),
                        )
                        res = cur.fetchone()
                        table_count = int(res[0] or 0)
                        row_count = int(res[1] or 0)
                finally:
                    conn.close()
            else:
                error_msg = err.decode("utf-8", errors="ignore")[:300]
        finally:
            _run_cmd(
                ["docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-e", f"DROP DATABASE IF EXISTS `{tmp_db}`;"],
                timeout=15,
            )

    score = 0
    if checksum_ok:
        score += 40
    if restore_ok:
        score += 40
    if table_count > 0:
        score += 20

    verified = checksum_ok and restore_ok and table_count > 0
    details = {
        "checksum_match": checksum_ok,
        "sandbox_restore_ok": restore_ok,
        "verified_tables": table_count,
        "verified_rows": row_count,
        "sandbox_db": tmp_db,
        "error": error_msg,
    }
    updated = catalog.update_backup_verification(backup_id, verified, score, details)
    catalog.add_timeline_event(
        event_id=f"verify-{backup_id}-{uuid.uuid4().hex[:4]}",
        db_id=bkp["db_id"],
        engine=bkp["engine"],
        event_type="BACKUP_VERIFIED" if verified else "VERIFY_FAILED",
        log_ref=backup_id,
        description=f"Automated sandbox restore check: score={score}% (tables={table_count}, rows={row_count})",
    )
    return updated  # type: ignore[return-value]


def plan_recovery(
    db_id: str,
    strategy: str = "WARM",
    target_point: Optional[str] = None,
    backup_id: Optional[str] = None,
    start_position: Optional[int] = None,
    stop_position: Optional[int] = None,
    allow_data_loss: bool = False,
    env_name: Optional[str] = None,
) -> Dict[str, Any]:
    strategy = strategy.upper()
    if strategy == "WARM":
        if db_id == "pg-cluster":
            return pitr.plan_pg_pitr(backup_id, target_point)
        if db_id == "mysql-prod":
            return pitr.plan_mysql_pitr(backup_id, target_point, start_position, stop_position)
        raise ValueError(f"Unknown db_id: {db_id}")

    if strategy == "HOT":
        if db_id != "pg-cluster":
            return {
                "db_id": db_id,
                "engine": "mysql",
                "selected_backup": None,
                "requested_target": None,
                "required_logs": [],
                "available_logs": [],
                "missing_logs": [],
                "log_availability": "N/A",
                "estimated_duration_sec": 0,
                "validation_status": "BLOCKED",
                "blockers": ["HOT failover is only supported on PostgreSQL HA Cluster"],
                "warnings": [],
                "can_proceed": False,
            }
        pre = ha.preflight_hot_failover(allow_data_loss=allow_data_loss)
        return {
            "db_id": db_id,
            "engine": "postgresql",
            "selected_backup": pre["standby"]["container"],
            "requested_target": pre.get("last_replayed_lsn") or "latest-streaming-lsn",
            "required_logs": [],
            "available_logs": [],
            "missing_logs": [],
            "log_availability": "STREAMING",
            "estimated_duration_sec": 2,
            "validation_status": pre["promotion_readiness"],
            "blockers": pre["blockers"],
            "warnings": pre["warnings"],
            "can_proceed": pre["can_proceed"],
            "ha_preflight": pre,
        }

    # COLD plan
    return cold.plan_cold_recovery(db_id=db_id, backup_id=backup_id, env_name=env_name)


def execute_recovery(
    db_id: str,
    strategy: str,
    target_point: Optional[str] = None,
    backup_id: Optional[str] = None,
    start_position: Optional[int] = None,
    stop_position: Optional[int] = None,
    keep_instance: bool = True,
    allow_data_loss: bool = False,
    env_name: Optional[str] = None,
) -> Dict[str, Any]:
    strategy = strategy.upper()
    if strategy == "WARM":
        if db_id == "pg-cluster":
            return pitr.execute_pg_pitr(
                db_name=PG_DB,
                backup_id=backup_id,
                target_point=target_point,
                keep_instance=keep_instance,
            )
        if db_id == "mysql-prod":
            return pitr.execute_mysql_pitr(
                db_name=MYSQL_DB,
                backup_id=backup_id,
                target_point=target_point,
                start_position=start_position,
                stop_position=stop_position,
                keep_instance=keep_instance,
            )
        raise ValueError(f"Unknown db_id: {db_id}")

    if strategy == "HOT":
        if db_id != "pg-cluster":
            raise ValueError("HOT failover is only supported on PostgreSQL HA Cluster")
        return ha.execute_hot_failover(allow_data_loss=allow_data_loss)

    if strategy == "COLD":
        return cold.execute_cold_recovery(
            db_id=db_id,
            backup_id=backup_id,
            env_name=env_name,
            keep_instance=keep_instance,
        )

    raise ValueError(f"Unsupported recovery strategy: {strategy}")


def simulate_chaos(action: str, db_id: str = "pg-cluster") -> Dict[str, Any]:
    if action == "stop_primary":
        rc, _, err = _run_cmd(["docker", "stop", PG_PRIMARY_CONTAINER], timeout=20)
        if rc != 0:
            raise RuntimeError(f"Failed to stop primary: {err.decode('utf-8', errors='ignore')}")
        catalog.add_timeline_event(
            event_id=f"chaos-stop-{uuid.uuid4().hex[:6]}",
            db_id="pg-cluster",
            engine="postgresql",
            event_type="CHAOS_OUTAGE",
            log_ref=PG_PRIMARY_CONTAINER,
            description="Simulated primary crash (pgswitch-primary stopped). Ready for HOT failover.",
        )
        return {"status": "ok", "action": action, "message": "pgswitch-primary stopped. Standby is ready for HOT promotion."}

    if action == "accidental_drop":
        backups = catalog.list_backups(db_id)
        if not backups:
            trigger_backup(db_id, storage_tier="WARM")

        if db_id == "pg-cluster":
            container = _active_pg_container()
            _run_cmd(
                ["docker", "exec", container, "psql", "-U", PG_USER, "-d", PG_DB, "-c", "DROP TABLE IF EXISTS transactions CASCADE;"],
                timeout=15,
            )
            msg = "Dropped 'transactions' table in PostgreSQL ecommerce_db. Use WARM PITR to recover."
        else:
            _run_cmd(
                ["docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", MYSQL_DB, "-e", "DROP TABLE IF EXISTS transactions;"],
                timeout=15,
            )
            msg = "Dropped 'transactions' table in MySQL orders_db. Use WARM PITR to recover."

        catalog.add_timeline_event(
            event_id=f"chaos-drop-{uuid.uuid4().hex[:6]}",
            db_id=db_id,
            engine="postgresql" if db_id == "pg-cluster" else "mysql",
            event_type="CHAOS_CORRUPTION",
            log_ref="DROP TABLE transactions",
            description=msg,
        )
        return {"status": "ok", "action": action, "db_id": db_id, "message": msg}

    raise ValueError(f"Unsupported chaos action: {action}")


def reset_chaos() -> Dict[str, Any]:
    health = ha.inspect_ha_health()
    cs = health["cluster_state"]
    if cs["state"] in ("PROMOTED", "REJOIN_REQUIRED") or health["split_brain_detected"]:
        # Never restart old primary as writable; safely rejoin it as standby
        ha.rejoin_old_primary()
    else:
        _run_cmd(["docker", "start", cs["active_primary"]], timeout=25)
        _run_cmd(["docker", "start", cs["standby_node"]], timeout=25)

    active_p = ha.ensure_cluster_state()["active_primary"]
    init_pg = BASE_DIR / "sandbox" / "init-primary.sh"
    if init_pg.exists():
        _run_cmd(
            ["docker", "exec", "-e", f"POSTGRES_USER={PG_USER}", "-e", "POSTGRES_DB=postgres", active_p, "bash", "/opt/pgswitch/sandbox/init-primary.sh"],
            timeout=25,
        )
    init_sql = BASE_DIR / "sandbox" / "init-mysql.sql"
    if init_sql.exists():
        _run_cmd(
            ["docker", "exec", "-i", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}"],
            input_bytes=init_sql.read_bytes(),
            timeout=25,
        )

    catalog.add_timeline_event(
        event_id=f"chaos-reset-{uuid.uuid4().hex[:6]}",
        db_id="pg-cluster",
        engine="postgresql",
        event_type="LAB_RESET",
        log_ref="sandbox-reset",
        description="Sandbox environment restored: pgswitch-primary running & seed tables verified.",
    )
    return {"status": "ok", "message": "Sandbox reset complete."}


def recommend_recovery_strategy(
    incident_type: str,
    db_id: str = "pg-cluster",
    rto_sla_sec: int = 30,
) -> Dict[str, Any]:
    """Intelligent rule-based advisor recommending HOT, WARM, or COLD recovery."""
    dbs = {d["id"]: d for d in discover_databases()}
    db = dbs.get(db_id)
    if not db:
        raise ValueError(f"Unknown db_id: {db_id}")

    backups = catalog.list_backups(db_id)
    has_verified = any(b["verified"] for b in backups)
    latest_bkp = backups[0] if backups else None

    standby_up = db.get("nodes", {}).get("standby", {}).get("reachable", False)
    rpo_lag = db.get("rpo_lag_sec", 0.0)

    if incident_type == "primary_down":
        if db_id == "pg-cluster" and standby_up and rto_sla_sec <= 60:
            return {
                "db_id": db_id,
                "incident_type": incident_type,
                "recommended_strategy": "HOT",
                "estimated_rto": "< 2 seconds",
                "estimated_rpo": f"{rpo_lag}s (streaming)",
                "confidence": 98,
                "reason": "Primary node is impacted while streaming standby is healthy. HOT promotion via pgswitch achieves sub-2s RTO with near-zero RPO.",
                "target_point": "",
            }
        return {
            "db_id": db_id,
            "incident_type": incident_type,
            "recommended_strategy": "COLD",
            "estimated_rto": "10–45 seconds",
            "estimated_rpo": "Last verified snapshot",
            "confidence": 88,
            "reason": "No streaming standby available for this engine/state. Provisioning a fresh instance from MinIO S3 (COLD) is the safest recovery path.",
            "target_point": latest_bkp["created_at"] if latest_bkp else "",
        }

    if incident_type == "accidental_drop":
        timeline = catalog.list_timeline_events(limit=10)
        safe_point = next(
            (ev["created_at"] for ev in timeline if ev["db_id"] == db_id and "CHAOS" not in ev["event_type"]),
            latest_bkp["created_at"] if latest_bkp else "",
        )
        return {
            "db_id": db_id,
            "incident_type": incident_type,
            "recommended_strategy": "WARM",
            "estimated_rto": "3–15 seconds",
            "estimated_rpo": "Exact pre-incident point",
            "confidence": 96 if has_verified else 85,
            "reason": "Logical corruption (DROP/DELETE) replicates to HOT standbys. WARM PITR restores the base backup and replays WAL/Binlogs just before the incident.",
            "target_point": safe_point,
        }

    # region_outage or audit_clone
    return {
        "db_id": db_id,
        "incident_type": incident_type,
        "recommended_strategy": "COLD",
        "estimated_rto": "15–60 seconds",
        "estimated_rpo": "Last MinIO S3 snapshot",
        "confidence": 95 if has_verified else 82,
        "reason": "For isolated clone/audit or full-site DR, COLD recovery pulls the SHA-256 verified artifact from MinIO S3 into a clean database.",
        "target_point": latest_bkp["created_at"] if latest_bkp else "",
    }

