"""Independent COLD Disaster Recovery engine with isolated containers, volumes, and validation."""

import io
import re
import socket
import subprocess
import tarfile
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import catalog
from .config import (
    COLD_COMMAND_TIMEOUT,
    DOCKER_NETWORK,
    MYSQL_COLD_PORT_START,
    MYSQL_DB,
    MYSQL_PASSWORD,
    MYSQL_USER,
    PG_COLD_PORT_START,
    PG_DB,
    PG_PASSWORD,
    PG_USER,
)
from .storage import sha256_bytes, storage


class ColdConflictError(RuntimeError):
    """Raised when a duplicate or concurrent COLD recovery is requested."""


_cold_locks_guard = threading.Lock()
_cold_locks: Dict[str, threading.Lock] = {}
_port_lock = threading.Lock()
_allocated_ports: set = set()


def _get_cold_lock(key: str) -> threading.Lock:
    with _cold_locks_guard:
        if key not in _cold_locks:
            _cold_locks[key] = threading.Lock()
        return _cold_locks[key]


def _run_cmd(
    cmd: List[str],
    input_bytes: Optional[bytes] = None,
    timeout: int = COLD_COMMAND_TIMEOUT,
) -> Tuple[int, bytes, bytes]:
    proc = subprocess.run(
        cmd,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _find_free_port(start_port: int) -> int:
    with _port_lock:
        used_ports = {e["host_port"] for e in catalog.list_cold_envs("RUNNING")} | _allocated_ports
        for port in range(start_port, start_port + 80):
            if port in used_ports:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex(("127.0.0.1", port)) != 0:
                    _allocated_ports.add(port)
                    return port
    raise RuntimeError(f"No free port available near {start_port}")


def _validate_env_name(env_name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,48}", env_name):
        raise ValueError(f"Invalid recovery environment name '{env_name}': use 2-48 alphanumeric, '.', '_', '-' chars")
    return env_name


def _container_running(container: str) -> bool:
    rc, out, _ = _run_cmd(["docker", "inspect", "-f", "{{.State.Running}}", container], timeout=5)
    return rc == 0 and out.decode("utf-8", errors="ignore").strip().lower() == "true"


def _safe_cleanup_docker(container_name: str, volume_name: str) -> None:
    if container_name.startswith("pgswitch-cold-"):
        _run_cmd(["docker", "rm", "-f", container_name], timeout=20)
    if volume_name.startswith("pgswitch-cold-vol-"):
        _run_cmd(["docker", "volume", "rm", "-f", volume_name], timeout=15)


def compute_cold_readiness(db_id: str) -> Dict[str, Any]:
    """Compute real COLD DR readiness score from verified backups, age, integrity, and storage."""
    backups = catalog.list_backups(db_id)
    verified_backups = [b for b in backups if b["verified"]]
    latest = verified_backups[0] if verified_backups else (backups[0] if backups else None)
    storage.ensure_buckets()

    factors: List[Dict[str, Any]] = []
    score = 0

    # Factor 1: Latest verified full backup
    if latest and latest["verified"]:
        score += 30
        factors.append({"factor": "latest_verified_backup", "points": 30, "max": 30, "ok": True, "detail": f"{latest['id']} is VERIFIED"})
    else:
        factors.append({"factor": "latest_verified_backup", "points": 0, "max": 30, "ok": False, "detail": "No verified backup available"})

    # Factor 2: Backup age
    age_hours = None
    if latest:
        try:
            created = datetime.fromisoformat(latest["created_at"].replace("Z", "+00:00"))
            age_hours = round((datetime.now(timezone.utc) - created).total_seconds() / 3600.0, 2)
            if age_hours <= 24:
                score += 20
                factors.append({"factor": "backup_age", "points": 20, "max": 20, "ok": True, "detail": f"{age_hours}h old (<= 24h)"})
            elif age_hours <= 72:
                score += 10
                factors.append({"factor": "backup_age", "points": 10, "max": 20, "ok": True, "detail": f"{age_hours}h old (<= 72h)"})
            else:
                factors.append({"factor": "backup_age", "points": 0, "max": 20, "ok": False, "detail": f"{age_hours}h old (> 72h)"})
        except Exception:
            factors.append({"factor": "backup_age", "points": 0, "max": 20, "ok": False, "detail": "Unparseable timestamp"})
    else:
        factors.append({"factor": "backup_age", "points": 0, "max": 20, "ok": False, "detail": "No backup"})

    # Factor 3: Backup integrity (SHA-256 & object readable)
    integrity_ok = False
    if latest:
        raw = storage.get_object(latest["bucket"], latest["object_key"])
        integrity_ok = raw is not None and len(raw) > 0 and sha256_bytes(raw) == latest["sha256"]
    if integrity_ok:
        score += 20
        factors.append({"factor": "backup_integrity", "points": 20, "max": 20, "ok": True, "detail": "SHA-256 verified"})
    else:
        factors.append({"factor": "backup_integrity", "points": 0, "max": 20, "ok": False, "detail": "Missing or checksum mismatch"})

    # Factor 4: Storage availability
    if storage.minio_available:
        score += 15
        factors.append({"factor": "storage_availability", "points": 15, "max": 15, "ok": True, "detail": "MinIO S3 online"})
    else:
        score += 10
        factors.append({"factor": "storage_availability", "points": 10, "max": 15, "ok": True, "detail": "Local S3 mirror fallback"})

    # Factor 5: Restore verification history
    if verified_backups:
        score += 15
        factors.append({"factor": "verification_history", "points": 15, "max": 15, "ok": True, "detail": f"{len(verified_backups)} verified backup(s)"})
    else:
        factors.append({"factor": "verification_history", "points": 0, "max": 15, "ok": False, "detail": "0 verified backups in history"})

    return {
        "db_id": db_id,
        "score": score,
        "ready": score >= 70 and integrity_ok,
        "age_hours": age_hours,
        "factors": factors,
    }


def plan_cold_recovery(
    db_id: str,
    backup_id: Optional[str] = None,
    env_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Non-destructive dry-run plan for independent COLD DR provisioning."""
    if db_id not in ("pg-cluster", "mysql-prod"):
        raise ValueError(f"Unknown db_id: {db_id}")

    blockers: List[str] = []
    if env_name:
        _validate_env_name(env_name)
        existing_running = [e for e in catalog.list_cold_envs("RUNNING") if e["env_name"] == env_name]
        if existing_running:
            blockers.append(f"Recovery environment '{env_name}' is already RUNNING ({existing_running[0]['container_name']}).")

    backups = catalog.list_backups(db_id)
    chosen = catalog.get_backup(backup_id) if backup_id else (backups[0] if backups else None)
    engine = "postgresql" if db_id == "pg-cluster" else "mysql"

    if not chosen:
        return {
            "db_id": db_id,
            "engine": engine,
            "selected_backup": None,
            "requested_target": None,
            "backup_size_bytes": 0,
            "backup_type": None,
            "backup_created_at": None,
            "storage_location": None,
            "verification_status": "MISSING",
            "integrity_ok": False,
            "required_logs": [],
            "available_logs": [],
            "missing_logs": ["NO_FULL_BACKUP"],
            "log_availability": "N/A",
            "estimated_duration_sec": 0,
            "validation_status": "BLOCKED",
            "blockers": blockers + [f"No full backup available for {db_id}."],
            "can_proceed": False,
        }

    if chosen["db_id"] != db_id:
        blockers.append(f"Backup {chosen['id']} belongs to {chosen['db_id']}, not {db_id}.")

    raw = storage.get_object(chosen["bucket"], chosen["object_key"])
    integrity_ok = False
    if raw is None or len(raw) == 0:
        blockers.append(f"Backup object {chosen['bucket']}/{chosen['object_key']} is missing or empty.")
    elif sha256_bytes(raw) != chosen["sha256"]:
        blockers.append(f"Backup {chosen['id']} failed SHA-256 integrity check (corrupted artifact).")
    else:
        integrity_ok = True

    return {
        "db_id": db_id,
        "engine": chosen["engine"],
        "selected_backup": chosen["id"],
        "requested_target": chosen["created_at"],
        "backup_size_bytes": chosen["size_bytes"],
        "backup_type": chosen["backup_type"],
        "backup_created_at": chosen["created_at"],
        "storage_location": f"s3://{chosen['bucket']}/{chosen['object_key']}",
        "verification_status": "VERIFIED" if chosen["verified"] else "UNVERIFIED",
        "integrity_ok": integrity_ok,
        "required_logs": [],
        "available_logs": [],
        "missing_logs": [],
        "log_availability": "FULL_SNAPSHOT",
        "estimated_duration_sec": 12 if chosen["engine"] == "postgresql" else 20,
        "validation_status": "READY" if not blockers else "BLOCKED",
        "blockers": blockers,
        "can_proceed": len(blockers) == 0,
    }


def _validate_restored_db(
    engine: str,
    container_name: str,
    db_name: str,
    critical_tables: List[str],
) -> Dict[str, Any]:
    if engine == "postgresql":
        rc1, out1, err1 = _run_cmd(
            ["docker", "exec", container_name, "psql", "-U", PG_USER, "-d", db_name, "-tAc", "SELECT 1;"],
            timeout=10,
        )
        if rc1 != 0 or out1.decode("utf-8", errors="ignore").strip() != "1":
            raise RuntimeError(f"PostgreSQL SELECT 1 failed: {err1.decode('utf-8', errors='ignore')}")

        rc_t, out_t, _ = _run_cmd(
            [
                "docker", "exec", container_name, "psql", "-U", PG_USER, "-d", db_name, "-tAc",
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE';",
            ],
            timeout=10,
        )
        tables = [t.strip() for t in out_t.decode("utf-8", errors="ignore").splitlines() if t.strip()]
        if not tables:
            raise RuntimeError(f"Data validation failed: 0 tables found in restored database {db_name}")

        row_counts: Dict[str, int] = {}
        for tbl in tables:
            if not re.fullmatch(r"[A-Za-z0-9_]+", tbl):
                continue
            rc_c, out_c, _ = _run_cmd(
                ["docker", "exec", container_name, "psql", "-U", PG_USER, "-d", db_name, "-tAc", f"SELECT count(*) FROM {tbl};"],
                timeout=10,
            )
            row_counts[tbl] = int(out_c.decode("utf-8", errors="ignore").strip() or 0) if rc_c == 0 else 0

        missing_critical = [t for t in critical_tables if t not in tables]
        if missing_critical:
            raise RuntimeError(f"Data validation failed: missing critical tables {missing_critical}")
        if sum(row_counts.values()) <= 0:
            raise RuntimeError("Data validation failed: restored tables contain 0 rows")

        return {"select_1": True, "tables": tables, "table_count": len(tables), "row_counts": row_counts, "total_rows": sum(row_counts.values())}

    # MySQL validation
    rc1, out1, err1 = _run_cmd(
        ["docker", "exec", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-N", "-B", db_name, "-e", "SELECT 1;"],
        timeout=10,
    )
    if rc1 != 0 or out1.decode("utf-8", errors="ignore").strip() != "1":
        raise RuntimeError(f"MySQL SELECT 1 failed: {err1.decode('utf-8', errors='ignore')}")

    rc_t, out_t, _ = _run_cmd(
        [
            "docker", "exec", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-N", "-B", "-e",
            f"SELECT table_name FROM information_schema.tables WHERE table_schema='{db_name}' AND table_type='BASE TABLE';",
        ],
        timeout=10,
    )
    tables = [t.strip() for t in out_t.decode("utf-8", errors="ignore").splitlines() if t.strip()]
    if not tables:
        raise RuntimeError(f"Data validation failed: 0 tables found in restored MySQL database {db_name}")

    row_counts = {}
    for tbl in tables:
        if not re.fullmatch(r"[A-Za-z0-9_]+", tbl):
            continue
        rc_c, out_c, _ = _run_cmd(
            ["docker", "exec", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-N", "-B", db_name, "-e", f"SELECT COUNT(*) FROM `{tbl}`;"],
            timeout=10,
        )
        row_counts[tbl] = int(out_c.decode("utf-8", errors="ignore").strip() or 0) if rc_c == 0 else 0

    missing_critical = [t for t in critical_tables if t not in tables]
    if missing_critical:
        raise RuntimeError(f"Data validation failed: missing critical tables {missing_critical}")
    if sum(row_counts.values()) <= 0:
        raise RuntimeError("Data validation failed: restored MySQL tables contain 0 rows")

    return {"select_1": True, "tables": tables, "table_count": len(tables), "row_counts": row_counts, "total_rows": sum(row_counts.values())}


def execute_cold_recovery(
    db_id: str,
    backup_id: Optional[str] = None,
    env_name: Optional[str] = None,
    critical_tables: Optional[List[str]] = None,
    keep_instance: bool = True,
) -> Dict[str, Any]:
    """Provision a genuinely independent container + volume, restore backup, and validate data."""
    rec_id = f"cold-{uuid.uuid4().hex[:8]}"
    eff_env_name = _validate_env_name(env_name or f"{db_id}-{rec_id}")
    lock = _get_cold_lock(eff_env_name)
    if not lock.acquire(blocking=False):
        raise ColdConflictError(f"Duplicate/concurrent COLD recovery already in progress for '{eff_env_name}'")

    start_ns = time.perf_counter_ns()
    started_at = catalog.utc_now_iso()
    steps: List[str] = []
    engine = "postgresql" if db_id == "pg-cluster" else "mysql"
    engine_ver = "16" if engine == "postgresql" else "8.0"
    db_name = PG_DB if engine == "postgresql" else MYSQL_DB
    short = "pg" if engine == "postgresql" else "my"
    container_name = f"pgswitch-cold-{short}-{rec_id}"
    volume_name = f"pgswitch-cold-vol-{rec_id}"
    host_port = 0
    created_env = False

    try:
        plan = plan_cold_recovery(db_id, backup_id=backup_id, env_name=eff_env_name)
        if not plan["can_proceed"]:
            raise ValueError("; ".join(plan["blockers"]))

        bkp = catalog.get_backup(plan["selected_backup"])
        assert bkp is not None
        raw = storage.get_object(bkp["bucket"], bkp["object_key"])
        assert raw is not None
        steps.append(f"Validated backup {bkp['id']} ({bkp['backup_type']}, {bkp['size_bytes']} B, SHA-256 OK)")

        host_port = _find_free_port(PG_COLD_PORT_START if engine == "postgresql" else MYSQL_COLD_PORT_START)
        catalog.add_cold_env(
            {
                "id": rec_id,
                "env_name": eff_env_name,
                "db_id": db_id,
                "engine": engine,
                "engine_version": engine_ver,
                "db_name": bkp["db_name"],
                "backup_id": bkp["id"],
                "container_name": container_name,
                "volume_name": volume_name,
                "host_port": host_port,
                "status": "PROVISIONING",
            }
        )
        created_env = True

        rc_vol, _, err_vol = _run_cmd(["docker", "volume", "create", volume_name], timeout=15)
        if rc_vol != 0:
            raise RuntimeError(f"Failed to create isolated volume {volume_name}: {err_vol.decode('utf-8', errors='ignore')}")
        steps.append(f"Created isolated data volume {volume_name}")

        if engine == "postgresql":
            if bkp["backup_type"] == "pg_basebackup":
                # Physical basebackup restore into isolated volume
                tar_buf = io.BytesIO(raw)
                base_gz: Optional[bytes] = None
                wal_gz: Optional[bytes] = None
                with tarfile.open(fileobj=tar_buf, mode="r:*") as tf:
                    for m in tf.getmembers():
                        if m.name.endswith("base.tar.gz"):
                            f = tf.extractfile(m)
                            if f:
                                base_gz = f.read()
                        elif m.name.endswith("pg_wal.tar.gz"):
                            f = tf.extractfile(m)
                            if f:
                                wal_gz = f.read()
                if not base_gz:
                    raise RuntimeError("Invalid physical backup: base.tar.gz missing")

                rc_run, _, err_run = _run_cmd(
                    [
                        "docker", "run", "-d", "--name", container_name, "--network", DOCKER_NETWORK,
                        "-p", f"{host_port}:5432", "-v", f"{volume_name}:/var/lib/postgresql/data",
                        "postgres:16", "sleep", "3600",
                    ],
                    timeout=30,
                )
                if rc_run != 0:
                    raise RuntimeError(f"Container provisioning failed: {err_run.decode('utf-8', errors='ignore')}")
                _run_cmd(["docker", "exec", "-i", container_name, "tar", "-xzf", "-", "-C", "/var/lib/postgresql/data"], input_bytes=base_gz, timeout=60)
                if wal_gz:
                    _run_cmd(["docker", "exec", container_name, "mkdir", "-p", "/var/lib/postgresql/data/pg_wal"], timeout=10)
                    _run_cmd(["docker", "exec", "-i", container_name, "tar", "-xzf", "-", "-C", "/var/lib/postgresql/data/pg_wal"], input_bytes=wal_gz, timeout=30)
                _run_cmd(["docker", "exec", container_name, "chown", "-R", "postgres:postgres", "/var/lib/postgresql/data"], timeout=15)
                _run_cmd(["docker", "exec", container_name, "chmod", "0700", "/var/lib/postgresql/data"], timeout=10)
                rc_pg, _, err_pg = _run_cmd(
                    ["docker", "exec", "-u", "postgres", container_name, "pg_ctl", "-D", "/var/lib/postgresql/data", "-o", "-c listen_addresses=* -c archive_mode=off", "-w", "-t", "60", "start"],
                    timeout=65,
                )
                if rc_pg != 0:
                    raise RuntimeError(f"PostgreSQL startup failed: {err_pg.decode('utf-8', errors='ignore')}")
            else:
                rc_run, _, err_run = _run_cmd(
                    [
                        "docker", "run", "-d", "--name", container_name, "--network", DOCKER_NETWORK,
                        "-p", f"{host_port}:5432", "-v", f"{volume_name}:/var/lib/postgresql/data",
                        "-e", f"POSTGRES_USER={PG_USER}", "-e", f"POSTGRES_PASSWORD={PG_PASSWORD}", "-e", f"POSTGRES_DB={bkp['db_name']}",
                        "postgres:16",
                    ],
                    timeout=30,
                )
                if rc_run != 0:
                    raise RuntimeError(f"Container provisioning failed: {err_run.decode('utf-8', errors='ignore')}")

                ready = False
                for _ in range(45):
                    rc_r, out_r, _ = _run_cmd(["docker", "exec", container_name, "psql", "-U", PG_USER, "-d", bkp["db_name"], "-tAc", "SELECT 1;"], timeout=5)
                    if rc_r == 0 and out_r.decode("utf-8", errors="ignore").strip() == "1":
                        ready = True
                        break
                    time.sleep(0.5)
                if not ready:
                    raise RuntimeError("Isolated PostgreSQL container failed to start")
                steps.append(f"Provisioned & started isolated PostgreSQL 16 container {container_name} on port {host_port}")

                rc_imp, _, err_imp = _run_cmd(
                    ["docker", "exec", "-i", container_name, "psql", "-U", PG_USER, "-d", bkp["db_name"], "-v", "ON_ERROR_STOP=1"],
                    input_bytes=raw,
                    timeout=COLD_COMMAND_TIMEOUT,
                )
                if rc_imp != 0:
                    raise RuntimeError(f"PostgreSQL restore failed: {err_imp.decode('utf-8', errors='ignore')}")
                steps.append(f"Restored logical backup into {container_name}:{bkp['db_name']}")
        else:
            rc_run, _, err_run = _run_cmd(
                [
                    "docker", "run", "-d", "--name", container_name, "--network", DOCKER_NETWORK,
                    "-p", f"{host_port}:3306", "-v", f"{volume_name}:/var/lib/mysql",
                    "-e", f"MYSQL_ROOT_PASSWORD={MYSQL_PASSWORD}", "-e", f"MYSQL_DATABASE={bkp['db_name']}",
                    "mysql:8.0", "--skip-log-bin", "--server-id=101",
                ],
                timeout=30,
            )
            if rc_run != 0:
                raise RuntimeError(f"MySQL container provisioning failed: {err_run.decode('utf-8', errors='ignore')}")

            ready = False
            for _ in range(60):
                rc_r, _, _ = _run_cmd(["docker", "exec", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-e", "SELECT 1;"], timeout=5)
                if rc_r == 0:
                    ready = True
                    break
                time.sleep(1)
            if not ready:
                raise RuntimeError("Isolated MySQL container failed to start")
            steps.append(f"Provisioned & started isolated MySQL 8.0 container {container_name} on port {host_port}")

            imp_cmd = ["docker", "exec", "-i", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}"]
            if bkp["backup_type"] != "mysql_pitr_full":
                imp_cmd.append(bkp["db_name"])
            rc_imp, _, err_imp = _run_cmd(imp_cmd, input_bytes=raw, timeout=COLD_COMMAND_TIMEOUT)
            if rc_imp != 0:
                raise RuntimeError(f"MySQL restore failed: {err_imp.decode('utf-8', errors='ignore')}")
            steps.append(f"Restored MySQL backup into {container_name}:{bkp['db_name']}")

        default_critical = ["customers", "orders", "transactions"] if bkp["db_name"] in ("ecommerce_db", "orders_db") else []
        validation = _validate_restored_db(
            engine=engine,
            container_name=container_name,
            db_name=bkp["db_name"],
            critical_tables=critical_tables if critical_tables is not None else default_critical,
        )
        steps.append(f"Validated schema & data: {validation['table_count']} tables, {validation['total_rows']} rows (SELECT 1 OK)")

        ended_at = catalog.utc_now_iso()
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        report = {
            "recovery_id": rec_id,
            "env_name": eff_env_name,
            "database_engine": engine,
            "engine_version": engine_ver,
            "backup_id": bkp["id"],
            "container_name": container_name,
            "volume_name": volume_name,
            "host_port": host_port,
            "connection_uri": f"postgresql://{PG_USER}:***@127.0.0.1:{host_port}/{bkp['db_name']}" if engine == "postgresql" else f"mysql://{MYSQL_USER}:***@127.0.0.1:{host_port}/{bkp['db_name']}",
            "start_time": started_at,
            "end_time": ended_at,
            "actual_duration_ms": rto_ms,
            "validation_results": validation,
            "original_database_untouched": True,
            "final_status": "SUCCESS",
        }

        catalog.update_cold_env(rec_id, status="RUNNING" if keep_instance else "CLEANED_UP", validation=validation, report=report)
        event = catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": db_id,
                "engine": engine,
                "strategy": "COLD",
                "target_point": bkp["created_at"],
                "backup_id": bkp["id"],
                "status": "SUCCESS",
                "rto_ms": rto_ms,
                "steps": steps,
                "details": {
                    "env_id": rec_id,
                    "env_name": eff_env_name,
                    "isolated_container": container_name,
                    "isolated_volume": volume_name,
                    "isolated_port": host_port,
                    "restored_db": bkp["db_name"],
                    "backup_id": bkp["id"],
                },
                "report": report,
            }
        )
        catalog.add_timeline_event(
            event_id=f"tl-{rec_id}",
            db_id=db_id,
            engine=engine,
            event_type="COLD_RECOVERY",
            log_ref=container_name,
            description=f"COLD DR provisioned {container_name} (port {host_port}) from {bkp['id']} in {rto_ms} ms",
        )
        if not keep_instance:
            cleanup_cold_env(rec_id)
        return event
    except Exception as exc:
        _safe_cleanup_docker(container_name, volume_name)
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        if created_env:
            catalog.update_cold_env(rec_id, status="FAILED", validation={"error": str(exc)}, report={"final_status": "FAILED", "error": str(exc)})
        catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": db_id,
                "engine": engine,
                "strategy": "COLD",
                "target_point": backup_id or "latest",
                "backup_id": backup_id,
                "status": "FAILED",
                "rto_ms": rto_ms,
                "steps": steps + [f"FAILED: {exc}"],
                "details": {"error": str(exc), "env_name": eff_env_name},
                "report": {"recovery_id": rec_id, "final_status": "FAILED", "error": str(exc)},
            }
        )
        raise
    finally:
        lock.release()


def inspect_cold_env(env_id: str) -> Dict[str, Any]:
    env = catalog.get_cold_env(env_id)
    if not env:
        raise ValueError(f"COLD environment '{env_id}' not found")
    env["container_running"] = _container_running(env["container_name"])
    return env


def cleanup_cold_env(env_id: str) -> Dict[str, Any]:
    env = catalog.get_cold_env(env_id)
    if not env:
        raise ValueError(f"COLD environment '{env_id}' not found")
    _safe_cleanup_docker(env["container_name"], env["volume_name"])
    return catalog.update_cold_env(env_id, status="CLEANED_UP", cleaned_up_at=catalog.utc_now_iso())  # type: ignore[return-value]

