"""Production-grade Point-in-Time Recovery (PITR) engine for PostgreSQL 16 and MySQL 8."""

import io
import json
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
    DOCKER_NETWORK,
    MYSQL_CONTAINER,
    MYSQL_DB,
    MYSQL_PASSWORD,
    MYSQL_PITR_PORT_START,
    MYSQL_USER,
    PG_DB,
    PG_PASSWORD,
    PG_PITR_PORT_START,
    PG_PRIMARY_CONTAINER,
    PG_USER,
    PITR_COMMAND_TIMEOUT,
)
from .storage import sha256_bytes, storage


class RecoveryConflictError(RuntimeError):
    """Raised when a concurrent recovery is already in progress for the target database."""


_locks_guard = threading.Lock()
_recovery_locks: Dict[str, threading.Lock] = {}


def _get_db_lock(db_id: str) -> threading.Lock:
    with _locks_guard:
        if db_id not in _recovery_locks:
            _recovery_locks[db_id] = threading.Lock()
        return _recovery_locks[db_id]


def _run_cmd(
    cmd: List[str],
    input_bytes: Optional[bytes] = None,
    timeout: int = PITR_COMMAND_TIMEOUT,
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
    for port in range(start_port, start_port + 80):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError(f"No free port available near {start_port}")


def parse_iso_utc(ts_str: str) -> datetime:
    if not ts_str or not isinstance(ts_str, str):
        raise ValueError("Recovery timestamp must be a non-empty ISO-8601 string")
    cleaned = ts_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    elif " " in cleaned and "T" not in cleaned and "+" not in cleaned:
        cleaned = cleaned.replace(" ", "T") + "+00:00"
    elif "T" in cleaned and "+" not in cleaned and "-" not in cleaned[10:]:
        cleaned = cleaned + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid recovery timestamp '{ts_str}': expected ISO-8601 format") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_identifier(name: str, label: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise ValueError(f"Invalid {label}: {name}")
    return name


def cleanup_container(container_name: str) -> bool:
    rc, _, _ = _run_cmd(["docker", "rm", "-f", container_name], timeout=20)
    return rc == 0


# ============================================================================
# POSTGRESQL 16 PHYSICAL BASE BACKUPS & WAL PITR
# ============================================================================

def sync_pg_wal_archive() -> List[str]:
    """Sync WAL segments and .history files from pgswitch-primary:/wal_archive to MinIO wal-logs."""
    rc, out, _ = _run_cmd(["docker", "exec", PG_PRIMARY_CONTAINER, "ls", "-1", "/wal_archive"], timeout=10)
    if rc != 0 or not out:
        return [o["key"] for o in storage.list_objects("wal-logs")]

    existing = {o["key"] for o in storage.list_objects("wal-logs")}
    synced: List[str] = []
    for line in out.decode("utf-8", errors="ignore").splitlines():
        fname = line.strip()
        if not fname or fname.endswith(".backup"):
            continue
        if fname not in existing:
            rc_cat, data, _ = _run_cmd(
                ["docker", "exec", PG_PRIMARY_CONTAINER, "cat", f"/wal_archive/{fname}"],
                timeout=15,
            )
            if rc_cat == 0 and data:
                storage.put_object("wal-logs", fname, data)
        synced.append(fname)
        if not fname.endswith(".history"):
            catalog.add_timeline_event(
                event_id=f"wal-{fname}",
                db_id="pg-cluster",
                engine="postgresql",
                event_type="WAL_SEGMENT",
                log_ref=fname,
                description=f"Archived PostgreSQL WAL segment {fname} -> /wal_archive & MinIO wal-logs",
            )
    return sorted(set(synced) | existing)


def _wal_seq_tuple(seg: str) -> Optional[Tuple[int, int, int]]:
    if not re.fullmatch(r"[0-9A-Fa-f]{24}", seg):
        return None
    tli = int(seg[0:8], 16)
    hi = int(seg[8:16], 16)
    lo = int(seg[16:24], 16)
    return (tli, hi, lo)


def _check_wal_continuity(segments: List[str], start_seg: Optional[str]) -> Tuple[List[str], List[str]]:
    """Return (available_ordered_segments, missing_segments) starting from start_seg."""
    wal_files = sorted(s for s in segments if _wal_seq_tuple(s) is not None)
    if not wal_files:
        return [], [start_seg] if start_seg else ["NO_WAL_SEGMENTS"]

    if start_seg and start_seg not in wal_files:
        return [], [start_seg]

    filtered = [s for s in wal_files if not start_seg or s >= start_seg]
    missing: List[str] = []
    for idx in range(len(filtered) - 1):
        cur = _wal_seq_tuple(filtered[idx])
        nxt = _wal_seq_tuple(filtered[idx + 1])
        if cur and nxt and cur[0] == nxt[0] and cur[1] == nxt[1] and (nxt[2] - cur[2]) > 1:
            for gap in range(cur[2] + 1, nxt[2]):
                missing.append(f"{cur[0]:08X}{cur[1]:08X}{gap:08X}")
    return filtered, missing


def create_pg_physical_backup(db_name: str = PG_DB, storage_tier: str = "WARM") -> Dict[str, Any]:
    """Capture a physical pg_basebackup from pgswitch-primary, switch WAL, and upload to MinIO."""
    start_time = catalog.utc_now_iso()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_id = f"pitr-pg-{ts}-{uuid.uuid4().hex[:6]}"
    tmp_dir = f"/tmp/{backup_id}"

    rc_lsn, out_lsn, err_lsn = _run_cmd(
        [
            "docker",
            "exec",
            PG_PRIMARY_CONTAINER,
            "psql",
            "-U",
            PG_USER,
            "-d",
            "postgres",
            "-tAc",
            "SELECT pg_current_wal_lsn()::text || '|' || pg_walfile_name(pg_current_wal_lsn());",
        ],
        timeout=10,
    )
    if rc_lsn != 0 or "|" not in out_lsn.decode("utf-8", errors="ignore"):
        raise RuntimeError(f"Failed to read primary WAL LSN: {err_lsn.decode('utf-8', errors='ignore')}")

    start_lsn, start_seg = out_lsn.decode("utf-8").strip().split("|", 1)

    try:
        rc_bkp, _, err_bkp = _run_cmd(
            [
                "docker",
                "exec",
                PG_PRIMARY_CONTAINER,
                "pg_basebackup",
                "-U",
                PG_USER,
                "-D",
                tmp_dir,
                "-Ft",
                "-z",
                "-X",
                "fetch",
            ],
            timeout=PITR_COMMAND_TIMEOUT,
        )
        if rc_bkp != 0:
            raise RuntimeError(f"pg_basebackup failed: {err_bkp.decode('utf-8', errors='ignore')}")

        # Read backup_manifest for exact LSN/Timeline metadata
        rc_man, out_man, _ = _run_cmd(
            ["docker", "exec", PG_PRIMARY_CONTAINER, "cat", f"{tmp_dir}/backup_manifest"],
            timeout=10,
        )
        timeline_id = 1
        stop_lsn = start_lsn
        if rc_man == 0 and out_man:
            try:
                manifest = json.loads(out_man.decode("utf-8"))
                wal_ranges = manifest.get("WAL-Ranges", [])
                if wal_ranges:
                    timeline_id = int(wal_ranges[0].get("Timeline", 1))
                    start_lsn = wal_ranges[0].get("Start-LSN", start_lsn)
                    stop_lsn = wal_ranges[0].get("End-LSN", stop_lsn)
            except Exception:
                pass

        # Archive bundle as a single tar stream
        rc_tar, tar_bytes, err_tar = _run_cmd(
            ["docker", "exec", PG_PRIMARY_CONTAINER, "tar", "-cf", "-", "-C", tmp_dir, "."],
            timeout=PITR_COMMAND_TIMEOUT,
        )
        if rc_tar != 0 or not tar_bytes:
            raise RuntimeError(f"Failed to bundle pg_basebackup: {err_tar.decode('utf-8', errors='ignore')}")

        # Force WAL switch so backup WAL segment is archived immediately
        _run_cmd(
            ["docker", "exec", PG_PRIMARY_CONTAINER, "psql", "-U", PG_USER, "-d", "postgres", "-tAc", "SELECT pg_switch_wal();"],
            timeout=10,
        )
        rc_stop, out_stop, _ = _run_cmd(
            [
                "docker",
                "exec",
                PG_PRIMARY_CONTAINER,
                "psql",
                "-U",
                PG_USER,
                "-d",
                "postgres",
                "-tAc",
                "SELECT pg_walfile_name(pg_current_wal_lsn());",
            ],
            timeout=10,
        )
        stop_seg = out_stop.decode("utf-8").strip() if rc_stop == 0 and out_stop else start_seg
        end_time = catalog.utc_now_iso()

        object_key = f"pg-cluster/{backup_id}.tar"
        stored = storage.put_object("full-backups", object_key, tar_bytes)
        sync_pg_wal_archive()

        record = catalog.add_backup(
            {
                "id": backup_id,
                "db_id": "pg-cluster",
                "engine": "postgresql",
                "db_name": db_name,
                "backup_type": "pg_basebackup",
                "storage_tier": storage_tier,
                "bucket": "full-backups",
                "object_key": object_key,
                "size_bytes": stored["size_bytes"],
                "sha256": stored["sha256"],
                "status": "COMPLETED",
                "start_time": start_time,
                "end_time": end_time,
                "start_lsn": start_lsn,
                "stop_lsn": stop_lsn,
                "timeline_id": timeline_id,
                "wal_coverage": {"start_segment": start_seg, "stop_segment": stop_seg},
                "metadata_json": {"storage_backend": stored["backend"]},
            }
        )
        catalog.add_timeline_event(
            event_id=f"evt-{backup_id}",
            db_id="pg-cluster",
            engine="postgresql",
            event_type="PHYSICAL_BASEBACKUP",
            log_ref=object_key,
            description=f"PG16 physical basebackup {backup_id} (LSN {start_lsn}..{stop_lsn}, WAL {start_seg})",
            created_at=end_time,
        )
        return record
    finally:
        _run_cmd(["docker", "exec", PG_PRIMARY_CONTAINER, "rm", "-rf", tmp_dir], timeout=15)


def plan_pg_pitr(backup_id: Optional[str], target_point: Optional[str]) -> Dict[str, Any]:
    """Validate prerequisites and generate a dry-run recovery plan for PostgreSQL 16 PITR."""
    blockers: List[str] = []
    phys_backups = catalog.list_backups("pg-cluster", backup_type="pg_basebackup")
    bkp = catalog.get_backup(backup_id) if backup_id else (phys_backups[0] if phys_backups else None)

    if not bkp:
        return {
            "db_id": "pg-cluster",
            "engine": "postgresql",
            "selected_backup": None,
            "requested_target": target_point,
            "required_logs": [],
            "available_logs": [],
            "missing_logs": ["NO_PHYSICAL_BASEBACKUP"],
            "estimated_duration_sec": 0,
            "validation_status": "BLOCKED",
            "blockers": ["No physical pg_basebackup found. Capture a physical base backup first."],
            "can_proceed": False,
        }

    if bkp["backup_type"] != "pg_basebackup":
        blockers.append(f"Backup {bkp['id']} is '{bkp['backup_type']}', not a physical pg_basebackup.")

    target_dt: Optional[datetime] = None
    if target_point:
        try:
            target_dt = parse_iso_utc(target_point)
            bkp_end_dt = parse_iso_utc(bkp["end_time"] or bkp["created_at"])
            now_dt = datetime.now(timezone.utc)
            if target_dt < bkp_end_dt:
                blockers.append(
                    f"Target timestamp {target_point} is earlier than base backup end_time ({bkp['end_time']})."
                )
            if (target_dt - now_dt).total_seconds() > 10:
                blockers.append(f"Target timestamp {target_point} is in the future beyond available WAL range.")
        except ValueError as exc:
            blockers.append(str(exc))

    all_wal = sync_pg_wal_archive()
    start_seg = (bkp.get("wal_coverage") or {}).get("start_segment")
    avail_wal, missing_wal = _check_wal_continuity(all_wal, start_seg)
    if missing_wal:
        blockers.append(f"Missing required WAL segments: {', '.join(missing_wal)}")

    # Verify backup artifact exists and checksum matches
    raw = storage.get_object(bkp["bucket"], bkp["object_key"])
    if raw is None:
        blockers.append(f"Backup artifact {bkp['object_key']} is missing from storage.")
    elif sha256_bytes(raw) != bkp["sha256"]:
        blockers.append("Backup SHA-256 checksum mismatch (corrupted backup artifact).")

    return {
        "db_id": "pg-cluster",
        "engine": "postgresql",
        "selected_backup": bkp["id"],
        "backup_end_time": bkp.get("end_time"),
        "requested_target": target_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if target_dt else "latest",
        "required_logs": avail_wal,
        "available_logs": all_wal,
        "missing_logs": missing_wal,
        "log_availability": "COMPLETE" if not missing_wal else "INCOMPLETE",
        "estimated_duration_sec": 8 + len(avail_wal),
        "validation_status": "READY" if not blockers else "BLOCKED",
        "blockers": blockers,
        "can_proceed": len(blockers) == 0,
    }


def execute_pg_pitr(
    db_name: str = PG_DB,
    backup_id: Optional[str] = None,
    target_point: Optional[str] = None,
    keep_instance: bool = True,
    validation_sql: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute genuine PostgreSQL 16 PITR into an isolated container using recovery.signal + WAL replay."""
    lock = _get_db_lock("pg-cluster")
    if not lock.acquire(blocking=False):
        raise RecoveryConflictError("Concurrent recovery already in progress for pg-cluster")

    rec_id = f"rec-pg-{uuid.uuid4().hex[:8]}"
    started_at = catalog.utc_now_iso()
    start_ns = time.perf_counter_ns()
    steps: List[str] = []
    container_name = f"pgswitch-pitr-pg-{rec_id}"

    try:
        plan = plan_pg_pitr(backup_id, target_point)
        if not plan["can_proceed"]:
            raise ValueError("; ".join(plan["blockers"]))

        bkp = catalog.get_backup(plan["selected_backup"])
        assert bkp is not None
        raw_tar = storage.get_object(bkp["bucket"], bkp["object_key"])
        assert raw_tar is not None

        steps.append(f"Validated physical base backup {bkp['id']} (SHA-256 OK) and {len(plan['required_logs'])} WAL segments")

        # Unpack base.tar.gz and pg_wal.tar.gz from bundle
        tar_buf = io.BytesIO(raw_tar)
        base_gz: Optional[bytes] = None
        wal_gz: Optional[bytes] = None
        with tarfile.open(fileobj=tar_buf, mode="r:*") as tf:
            for member in tf.getmembers():
                if member.name.endswith("base.tar.gz"):
                    f = tf.extractfile(member)
                    if f:
                        base_gz = f.read()
                elif member.name.endswith("pg_wal.tar.gz"):
                    f = tf.extractfile(member)
                    if f:
                        wal_gz = f.read()

        if not base_gz:
            raise RuntimeError("Invalid pg_basebackup bundle: base.tar.gz missing")

        host_port = _find_free_port(PG_PITR_PORT_START)
        steps.append(f"Spinning up isolated PostgreSQL 16 container {container_name} on port {host_port}...")
        rc_run, _, err_run = _run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "--network",
                DOCKER_NETWORK,
                "-p",
                f"{host_port}:5432",
                "postgres:16",
                "sleep",
                "3600",
            ],
            timeout=30,
        )
        if rc_run != 0:
            raise RuntimeError(f"Failed to start isolated PG container: {err_run.decode('utf-8', errors='ignore')}")

        # Prepare PGDATA and /wal_restore inside isolated container
        _run_cmd(["docker", "exec", container_name, "mkdir", "-p", "/var/lib/postgresql/data", "/wal_restore"], timeout=10)
        rc_ex, _, err_ex = _run_cmd(
            ["docker", "exec", "-i", container_name, "tar", "-xzf", "-", "-C", "/var/lib/postgresql/data"],
            input_bytes=base_gz,
            timeout=60,
        )
        if rc_ex != 0:
            raise RuntimeError(f"Failed to extract base.tar.gz: {err_ex.decode('utf-8', errors='ignore')}")

        if wal_gz:
            _run_cmd(["docker", "exec", container_name, "mkdir", "-p", "/var/lib/postgresql/data/pg_wal"], timeout=10)
            _run_cmd(
                ["docker", "exec", "-i", container_name, "tar", "-xzf", "-", "-C", "/var/lib/postgresql/data/pg_wal"],
                input_bytes=wal_gz,
                timeout=30,
            )

        # Retrieve WAL segments + .history files from MinIO wal-logs into /wal_restore
        wal_objs = [o["key"] for o in storage.list_objects("wal-logs")]
        restored_wal_count = 0
        for wal_name in set(plan["required_logs"]) | {w for w in wal_objs if w.endswith(".history")}:
            w_bytes = storage.get_object("wal-logs", wal_name)
            if w_bytes:
                _run_cmd(
                    ["docker", "exec", "-i", container_name, "tee", f"/wal_restore/{wal_name}"],
                    input_bytes=w_bytes,
                    timeout=15,
                )
                restored_wal_count += 1
        steps.append(f"Retrieved {restored_wal_count} WAL/history files from MinIO wal-logs into /wal_restore")

        # Configure recovery.signal & postgresql.auto.conf
        _run_cmd(["docker", "exec", container_name, "touch", "/var/lib/postgresql/data/recovery.signal"], timeout=10)
        conf_lines = [
            "restore_command = 'cp /wal_restore/%f %p'",
            "recovery_target_action = 'promote'",
        ]
        if target_point:
            iso_target = parse_iso_utc(target_point).strftime("%Y-%m-%d %H:%M:%S+00")
            conf_lines.append(f"recovery_target_time = '{iso_target}'")
            conf_lines.append("recovery_target_inclusive = 'true'")

        _run_cmd(
            ["docker", "exec", "-i", container_name, "tee", "-a", "/var/lib/postgresql/data/postgresql.auto.conf"],
            input_bytes=("\n" + "\n".join(conf_lines) + "\n").encode("utf-8"),
            timeout=10,
        )
        _run_cmd(
            ["docker", "exec", container_name, "chown", "-R", "postgres:postgres", "/var/lib/postgresql/data", "/wal_restore"],
            timeout=15,
        )
        _run_cmd(["docker", "exec", container_name, "chmod", "0700", "/var/lib/postgresql/data"], timeout=10)

        # Start PostgreSQL via pg_ctl inside container so it replays WAL and promotes
        rc_start, out_start, err_start = _run_cmd(
            [
                "docker",
                "exec",
                "-u",
                "postgres",
                container_name,
                "pg_ctl",
                "-D",
                "/var/lib/postgresql/data",
                "-l",
                "/tmp/pg_pitr.log",
                "-o",
                "-c listen_addresses=* -c hot_standby=on -c archive_mode=off",
                "-w",
                "-t",
                "60",
                "start",
            ],
            timeout=65,
        )
        if rc_start != 0:
            _, pg_log, _ = _run_cmd(["docker", "exec", container_name, "cat", "/tmp/pg_pitr.log"], timeout=5)
            raise RuntimeError(
                f"Isolated PostgreSQL failed to start: {err_start.decode('utf-8', errors='ignore')} | {pg_log.decode('utf-8', errors='ignore')[-1800:]}"
            )
        steps.append(f"Started isolated PostgreSQL 16 with recovery.signal (target={plan['requested_target']})")

        # Wait for WAL replay & promotion (pg_is_in_recovery() == f)
        promoted = False
        for _ in range(90):
            rc_r, out_r, _ = _run_cmd(
                ["docker", "exec", container_name, "psql", "-U", PG_USER, "-d", "postgres", "-tAc", "SELECT pg_is_in_recovery();"],
                timeout=5,
            )
            if rc_r == 0 and out_r.decode("utf-8", errors="ignore").strip() == "f":
                promoted = True
                break
            time.sleep(0.5)

        if not promoted:
            _, pg_log, _ = _run_cmd(["docker", "exec", container_name, "cat", "/tmp/pg_pitr.log"], timeout=5)
            raise RuntimeError(
                f"Isolated PostgreSQL recovery timed out or failed to promote after WAL replay | {pg_log.decode('utf-8', errors='ignore')[-600:]}"
            )

        # Validate database accessibility, schemas, and tables
        rc_val, out_val, err_val = _run_cmd(
            [
                "docker",
                "exec",
                container_name,
                "psql",
                "-U",
                PG_USER,
                "-d",
                db_name,
                "-tAc",
                "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';",
            ],
            timeout=10,
        )
        if rc_val != 0:
            raise RuntimeError(f"Post-PITR validation failed on {db_name}: {err_val.decode('utf-8', errors='ignore')}")
        table_count = int(out_val.decode("utf-8").strip() or 0)

        custom_check = None
        if validation_sql:
            rc_c, out_c, _ = _run_cmd(
                ["docker", "exec", container_name, "psql", "-U", PG_USER, "-d", db_name, "-tAc", validation_sql],
                timeout=10,
            )
            custom_check = out_c.decode("utf-8", errors="ignore").strip() if rc_c == 0 else None

        ended_at = catalog.utc_now_iso()
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        steps.append(f"WAL replay complete & promoted! Verified {table_count} tables in {db_name} ({rto_ms} ms)")

        report = {
            "recovery_id": rec_id,
            "database_engine": "postgresql",
            "backup_id": bkp["id"],
            "recovery_target": plan["requested_target"],
            "start_time": started_at,
            "end_time": ended_at,
            "actual_duration_ms": rto_ms,
            "wal_replay_status": f"REPLAYED_{restored_wal_count}_SEGMENTS",
            "integrity_verification": "SHA256_AND_PG_PROMOTE_OK",
            "validation_results": {
                "database": db_name,
                "tables_found": table_count,
                "isolated_container": container_name,
                "isolated_port": host_port,
                "custom_check": custom_check,
            },
            "final_status": "SUCCESS",
        }

        event = catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": "pg-cluster",
                "engine": "postgresql",
                "strategy": "WARM",
                "target_point": plan["requested_target"],
                "backup_id": bkp["id"],
                "status": "SUCCESS",
                "rto_ms": rto_ms,
                "steps": steps,
                "details": {
                    "isolated_container": container_name,
                    "isolated_port": host_port,
                    "restored_db": db_name,
                    "backup_id": bkp["id"],
                },
                "report": report,
            }
        )
        catalog.add_timeline_event(
            event_id=f"tl-{rec_id}",
            db_id="pg-cluster",
            engine="postgresql",
            event_type="WARM_PITR_RECOVERY",
            log_ref=container_name,
            description=f"PG16 WAL PITR to {plan['requested_target']} succeeded in {rto_ms} ms",
        )
        if not keep_instance:
            cleanup_container(container_name)
        return event
    except Exception as exc:
        cleanup_container(container_name)
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": "pg-cluster",
                "engine": "postgresql",
                "strategy": "WARM",
                "target_point": target_point,
                "backup_id": backup_id,
                "status": "FAILED",
                "rto_ms": rto_ms,
                "steps": steps + [f"FAILED: {exc}"],
                "details": {"error": str(exc)},
                "report": {"recovery_id": rec_id, "final_status": "FAILED", "error": str(exc)},
            }
        )
        raise
    finally:
        lock.release()


# ============================================================================
# MYSQL 8 FULL BACKUP (WITH BINLOG COORDS) & BINARY LOG PITR
# ============================================================================

def sync_mysql_binlogs() -> List[Dict[str, Any]]:
    """Sync MySQL binary log files from pgswitch-mysql:/var/lib/mysql to MinIO binlogs bucket."""
    rc, out, _ = _run_cmd(
        ["docker", "exec", MYSQL_CONTAINER, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-N", "-B", "-e", "SHOW BINARY LOGS;"],
        timeout=10,
    )
    existing = {o["key"] for o in storage.list_objects("binlogs")}
    binlogs: List[Dict[str, Any]] = []
    if rc == 0 and out:
        for line in out.decode("utf-8", errors="ignore").splitlines():
            parts = line.strip().split("\t")
            if len(parts) < 2:
                continue
            fname, size_str = parts[0], parts[1]
            binlogs.append({"file": fname, "size_bytes": int(size_str)})
            # Always refresh the active/latest binlog or upload new ones
            rc_cat, data, _ = _run_cmd(
                ["docker", "exec", MYSQL_CONTAINER, "cat", f"/var/lib/mysql/{fname}"],
                timeout=20,
            )
            if rc_cat == 0 and data:
                storage.put_object("binlogs", fname, data)
            if fname not in existing:
                catalog.add_timeline_event(
                    event_id=f"binlog-{fname}",
                    db_id="mysql-prod",
                    engine="mysql",
                    event_type="BINLOG_FILE",
                    log_ref=fname,
                    description=f"MySQL ROW binlog {fname} ({size_str} bytes) -> MinIO binlogs",
                )
    return binlogs


def create_mysql_pitr_backup(db_name: str = MYSQL_DB, storage_tier: str = "WARM") -> Dict[str, Any]:
    """Capture a MySQL full backup with --source-data=2 binlog coordinates and sync binlogs."""
    _validate_identifier(db_name, "database name")
    start_time = catalog.utc_now_iso()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_id = f"pitr-mysql-{ts}-{uuid.uuid4().hex[:6]}"

    rc, out, err = _run_cmd(
        [
            "docker",
            "exec",
            MYSQL_CONTAINER,
            "mysqldump",
            f"-u{MYSQL_USER}",
            f"-p{MYSQL_PASSWORD}",
            "--single-transaction",
            "--flush-logs",
            "--source-data=2",
            "--set-gtid-purged=OFF",
            "--routines",
            "--triggers",
            "--databases",
            db_name,
        ],
        timeout=PITR_COMMAND_TIMEOUT,
    )
    if rc != 0 or not out:
        raise RuntimeError(f"mysqldump PITR backup failed: {err.decode('utf-8', errors='ignore')}")

    header = out[:8192].decode("utf-8", errors="ignore")
    m = re.search(r"(?:SOURCE_LOG_FILE|MASTER_LOG_FILE)='([^']+)',\s*(?:SOURCE_LOG_POS|MASTER_LOG_POS)=(\d+)", header)
    binlog_file = m.group(1) if m else None
    binlog_pos = int(m.group(2)) if m else None

    end_time = catalog.utc_now_iso()
    object_key = f"mysql-prod/{backup_id}.sql"
    stored = storage.put_object("full-backups", object_key, out)
    binlogs = sync_mysql_binlogs()

    record = catalog.add_backup(
        {
            "id": backup_id,
            "db_id": "mysql-prod",
            "engine": "mysql",
            "db_name": db_name,
            "backup_type": "mysql_pitr_full",
            "storage_tier": storage_tier,
            "bucket": "full-backups",
            "object_key": object_key,
            "size_bytes": stored["size_bytes"],
            "sha256": stored["sha256"],
            "status": "COMPLETED",
            "start_time": start_time,
            "end_time": end_time,
            "binlog_file": binlog_file,
            "binlog_pos": binlog_pos,
            "wal_coverage": {"binlog_files": [b["file"] for b in binlogs]},
            "metadata_json": {"storage_backend": stored["backend"]},
        }
    )
    catalog.add_timeline_event(
        event_id=f"evt-{backup_id}",
        db_id="mysql-prod",
        engine="mysql",
        event_type="MYSQL_PITR_BACKUP",
        log_ref=f"{binlog_file}:{binlog_pos}",
        description=f"MySQL full backup {backup_id} at {binlog_file}:{binlog_pos}",
        created_at=end_time,
    )
    return record


def _ensure_mysqlbinlog_image() -> str:
    """Ensure a lightweight image with mysqlbinlog 8.0 is available when server image omits it."""
    image = "pgswitch-mysql-tools:8.0"
    rc, _, _ = _run_cmd(["docker", "exec", "pgswitch-mysql", "true"], timeout=5)
    rc_img, _, _ = _run_cmd(["docker", "run", "--rm", image, "which", "mysqlbinlog"], timeout=10)
    if rc_img == 0:
        return image
    dockerfile = (
        "FROM ubuntu:24.04\n"
        "RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends mysql-client-8.0 mysql-server-core-8.0 tzdata && rm -rf /var/lib/apt/lists/*\n"
    ).encode("utf-8")
    rc_b, _, err_b = _run_cmd(["docker", "build", "-t", image, "-"], input_bytes=dockerfile, timeout=240)
    if rc_b != 0:
        raise RuntimeError(f"Failed to build {image} for mysqlbinlog: {err_b.decode('utf-8', errors='ignore')}")
    return image


def _ordered_binlogs(available: List[str], start_file: Optional[str]) -> Tuple[List[str], List[str]]:
    files = sorted(f for f in available if re.fullmatch(r"mysql-bin\.\d+", f))
    if not files:
        return [], [start_file] if start_file else ["NO_BINLOGS"]
    if start_file and start_file not in files:
        return [], [start_file]
    filtered = [f for f in files if not start_file or f >= start_file]
    missing: List[str] = []
    for idx in range(len(filtered) - 1):
        cur_num = int(filtered[idx].split(".")[1])
        nxt_num = int(filtered[idx + 1].split(".")[1])
        if nxt_num - cur_num > 1:
            for g in range(cur_num + 1, nxt_num):
                missing.append(f"mysql-bin.{g:06d}")
    return filtered, missing


def plan_mysql_pitr(
    backup_id: Optional[str],
    target_point: Optional[str] = None,
    start_position: Optional[int] = None,
    stop_position: Optional[int] = None,
) -> Dict[str, Any]:
    """Validate prerequisites and build a recovery plan for MySQL 8 PITR."""
    blockers: List[str] = []
    pitr_backups = catalog.list_backups("mysql-prod", backup_type="mysql_pitr_full")
    bkp = catalog.get_backup(backup_id) if backup_id else (pitr_backups[0] if pitr_backups else None)

    if not bkp:
        return {
            "db_id": "mysql-prod",
            "engine": "mysql",
            "selected_backup": None,
            "requested_target": target_point,
            "required_logs": [],
            "available_logs": [],
            "missing_logs": ["NO_MYSQL_PITR_BACKUP"],
            "estimated_duration_sec": 0,
            "validation_status": "BLOCKED",
            "blockers": ["No MySQL PITR backup with binlog coordinates found."],
            "can_proceed": False,
        }

    if not bkp.get("binlog_file") or bkp.get("binlog_pos") is None:
        blockers.append(f"Backup {bkp['id']} lacks binlog coordinates.")

    target_dt: Optional[datetime] = None
    if target_point:
        try:
            target_dt = parse_iso_utc(target_point)
            bkp_end_dt = parse_iso_utc(bkp["end_time"] or bkp["created_at"])
            now_dt = datetime.now(timezone.utc)
            if target_dt < bkp_end_dt:
                blockers.append(f"Target timestamp {target_point} is earlier than backup end_time ({bkp['end_time']}).")
            if (target_dt - now_dt).total_seconds() > 10:
                blockers.append(f"Target timestamp {target_point} is in the future beyond available binlogs.")
        except ValueError as exc:
            blockers.append(str(exc))

    if start_position is not None and stop_position is not None and stop_position <= start_position:
        blockers.append("stop_position must be greater than start_position.")

    sync_mysql_binlogs()
    avail_objs = [o["key"] for o in storage.list_objects("binlogs")]
    req_logs, missing_logs = _ordered_binlogs(avail_objs, bkp.get("binlog_file"))
    if missing_logs:
        blockers.append(f"Missing required MySQL binlogs: {', '.join(missing_logs)}")

    raw = storage.get_object(bkp["bucket"], bkp["object_key"])
    if raw is None:
        blockers.append(f"Backup artifact {bkp['object_key']} is missing from storage.")
    elif sha256_bytes(raw) != bkp["sha256"]:
        blockers.append("Backup SHA-256 checksum mismatch (corrupted backup artifact).")

    return {
        "db_id": "mysql-prod",
        "engine": "mysql",
        "selected_backup": bkp["id"],
        "backup_end_time": bkp.get("end_time"),
        "binlog_start": f"{bkp.get('binlog_file')}:{start_position or bkp.get('binlog_pos')}",
        "requested_target": target_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if target_dt else (f"pos:{stop_position}" if stop_position else "latest"),
        "required_logs": req_logs,
        "available_logs": sorted(avail_objs),
        "missing_logs": missing_logs,
        "log_availability": "COMPLETE" if not missing_logs else "INCOMPLETE",
        "estimated_duration_sec": 10 + len(req_logs) * 2,
        "validation_status": "READY" if not blockers else "BLOCKED",
        "blockers": blockers,
        "can_proceed": len(blockers) == 0,
    }


def execute_mysql_pitr(
    db_name: str = MYSQL_DB,
    backup_id: Optional[str] = None,
    target_point: Optional[str] = None,
    start_position: Optional[int] = None,
    stop_position: Optional[int] = None,
    keep_instance: bool = True,
    validation_sql: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute genuine MySQL 8 PITR into an isolated container using full dump + mysqlbinlog replay."""
    _validate_identifier(db_name, "database name")
    lock = _get_db_lock("mysql-prod")
    if not lock.acquire(blocking=False):
        raise RecoveryConflictError("Concurrent recovery already in progress for mysql-prod")

    rec_id = f"rec-my-{uuid.uuid4().hex[:8]}"
    started_at = catalog.utc_now_iso()
    start_ns = time.perf_counter_ns()
    steps: List[str] = []
    container_name = f"pgswitch-pitr-my-{rec_id}"

    try:
        plan = plan_mysql_pitr(backup_id, target_point, start_position, stop_position)
        if not plan["can_proceed"]:
            raise ValueError("; ".join(plan["blockers"]))

        bkp = catalog.get_backup(plan["selected_backup"])
        assert bkp is not None
        raw_sql = storage.get_object(bkp["bucket"], bkp["object_key"])
        assert raw_sql is not None

        steps.append(f"Validated MySQL full backup {bkp['id']} (SHA-256 OK) and {len(plan['required_logs'])} binlog files")

        host_port = _find_free_port(MYSQL_PITR_PORT_START)
        steps.append(f"Spinning up isolated MySQL 8.0 container {container_name} on port {host_port}...")
        rc_run, _, err_run = _run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "--network",
                DOCKER_NETWORK,
                "-p",
                f"{host_port}:3306",
                "-e",
                f"MYSQL_ROOT_PASSWORD={MYSQL_PASSWORD}",
                "-e",
                "TZ=UTC",
                "mysql:8.0",
                "--skip-log-bin",
                "--server-id=99",
            ],
            timeout=30,
        )
        if rc_run != 0:
            raise RuntimeError(f"Failed to start isolated MySQL container: {err_run.decode('utf-8', errors='ignore')}")

        # Wait for isolated MySQL to finish init and accept authenticated SQL connections
        ready = False
        for _ in range(60):
            rc_ping, _, _ = _run_cmd(
                ["docker", "exec", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-e", "SELECT 1;"],
                timeout=5,
            )
            if rc_ping == 0:
                ready = True
                break
            time.sleep(1)

        if not ready:
            raise RuntimeError("Isolated MySQL container failed to become ready in time")

        # Restore base SQL dump into isolated MySQL
        rc_res, _, err_res = _run_cmd(
            ["docker", "exec", "-i", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}"],
            input_bytes=raw_sql,
            timeout=PITR_COMMAND_TIMEOUT,
        )
        if rc_res != 0:
            raise RuntimeError(f"Failed to restore MySQL base backup: {err_res.decode('utf-8', errors='ignore')}")
        steps.append(f"Restored full backup {bkp['id']} into isolated MySQL {container_name}")

        # Copy binlogs from MinIO binlogs bucket and replay via mysqlbinlog in exact order
        eff_start_pos = start_position if start_position is not None else int(bkp["binlog_pos"])
        stop_dt_arg = None
        if target_point:
            stop_dt_arg = parse_iso_utc(target_point).strftime("%Y-%m-%d %H:%M:%S")

        # Check if mysqlbinlog exists inside container; otherwise use pgswitch-mysql-tools:8.0
        rc_chk, _, _ = _run_cmd(["docker", "exec", container_name, "which", "mysqlbinlog"], timeout=5)
        use_tools_image = rc_chk != 0
        tools_image = _ensure_mysqlbinlog_image() if use_tools_image else ""

        replayed_files = 0
        for idx, bl_file in enumerate(plan["required_logs"]):
            bl_bytes = storage.get_object("binlogs", bl_file)
            if not bl_bytes:
                raise RuntimeError(f"Missing binlog {bl_file} during replay")

            mb_opts = ["--skip-gtids", f"--database={db_name}"]
            if idx == 0 and eff_start_pos:
                mb_opts.append(f"--start-position={eff_start_pos}")
            if stop_dt_arg:
                mb_opts.append(f"--stop-datetime={stop_dt_arg}")
            if stop_position is not None and idx == len(plan["required_logs"]) - 1:
                mb_opts.append(f"--stop-position={stop_position}")

            if use_tools_image:
                mb_cmd = ["docker", "run", "--rm", "-i", "-e", "TZ=UTC", tools_image, "mysqlbinlog", *mb_opts, "-"]
                rc_mb, mb_sql, err_mb = _run_cmd(mb_cmd, input_bytes=bl_bytes, timeout=PITR_COMMAND_TIMEOUT)
            else:
                _run_cmd(["docker", "exec", container_name, "mkdir", "-p", "/tmp/binlogs"], timeout=10)
                _run_cmd(["docker", "exec", "-i", container_name, "tee", f"/tmp/binlogs/{bl_file}"], input_bytes=bl_bytes, timeout=20)
                mb_cmd = ["docker", "exec", "-e", "TZ=UTC", container_name, "mysqlbinlog", *mb_opts, f"/tmp/binlogs/{bl_file}"]
                rc_mb, mb_sql, err_mb = _run_cmd(mb_cmd, timeout=PITR_COMMAND_TIMEOUT)

            if rc_mb != 0:
                raise RuntimeError(
                    f"mysqlbinlog failed on {bl_file}: {err_mb.decode('utf-8', errors='ignore')} {mb_sql[:200].decode('utf-8', errors='ignore')}"
                )

            if mb_sql:
                rc_ap, _, err_ap = _run_cmd(
                    ["docker", "exec", "-i", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}"],
                    input_bytes=mb_sql,
                    timeout=PITR_COMMAND_TIMEOUT,
                )
                if rc_ap != 0:
                    raise RuntimeError(f"Binlog replay failed on {bl_file}: {err_ap.decode('utf-8', errors='ignore')}")
            replayed_files += 1

        steps.append(f"Replayed {replayed_files} binary log file(s) via mysqlbinlog (target={plan['requested_target']})")

        # Validate isolated MySQL database
        rc_val, out_val, err_val = _run_cmd(
            [
                "docker",
                "exec",
                container_name,
                "mysql",
                f"-u{MYSQL_USER}",
                f"-p{MYSQL_PASSWORD}",
                "-N",
                "-B",
                "-e",
                f"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='{db_name}';",
            ],
            timeout=10,
        )
        if rc_val != 0:
            raise RuntimeError(f"Post-PITR validation failed on {db_name}: {err_val.decode('utf-8', errors='ignore')}")
        table_count = int(out_val.decode("utf-8").strip() or 0)

        custom_check = None
        if validation_sql:
            rc_c, out_c, _ = _run_cmd(
                ["docker", "exec", container_name, "mysql", f"-u{MYSQL_USER}", f"-p{MYSQL_PASSWORD}", "-N", "-B", db_name, "-e", validation_sql],
                timeout=10,
            )
            custom_check = out_c.decode("utf-8", errors="ignore").strip() if rc_c == 0 else None

        ended_at = catalog.utc_now_iso()
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        steps.append(f"MySQL PITR verified! {table_count} tables accessible in {db_name} ({rto_ms} ms)")

        report = {
            "recovery_id": rec_id,
            "database_engine": "mysql",
            "backup_id": bkp["id"],
            "recovery_target": plan["requested_target"],
            "start_time": started_at,
            "end_time": ended_at,
            "actual_duration_ms": rto_ms,
            "wal_replay_status": f"REPLAYED_{replayed_files}_BINLOGS",
            "integrity_verification": "SHA256_AND_MYSQLBINLOG_OK",
            "validation_results": {
                "database": db_name,
                "tables_found": table_count,
                "isolated_container": container_name,
                "isolated_port": host_port,
                "custom_check": custom_check,
            },
            "final_status": "SUCCESS",
        }

        event = catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": "mysql-prod",
                "engine": "mysql",
                "strategy": "WARM",
                "target_point": plan["requested_target"],
                "backup_id": bkp["id"],
                "status": "SUCCESS",
                "rto_ms": rto_ms,
                "steps": steps,
                "details": {
                    "isolated_container": container_name,
                    "isolated_port": host_port,
                    "restored_db": db_name,
                    "backup_id": bkp["id"],
                },
                "report": report,
            }
        )
        catalog.add_timeline_event(
            event_id=f"tl-{rec_id}",
            db_id="mysql-prod",
            engine="mysql",
            event_type="WARM_PITR_RECOVERY",
            log_ref=container_name,
            description=f"MySQL8 binlog PITR to {plan['requested_target']} succeeded in {rto_ms} ms",
        )
        if not keep_instance:
            cleanup_container(container_name)
        return event
    except Exception as exc:
        cleanup_container(container_name)
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": "mysql-prod",
                "engine": "mysql",
                "strategy": "WARM",
                "target_point": target_point,
                "backup_id": backup_id,
                "status": "FAILED",
                "rto_ms": rto_ms,
                "steps": steps + [f"FAILED: {exc}"],
                "details": {"error": str(exc)},
                "report": {"recovery_id": rec_id, "final_status": "FAILED", "error": str(exc)},
            }
        )
        raise
    finally:
        lock.release()

