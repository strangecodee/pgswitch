"""Hardened PostgreSQL HOT Recovery: State Machine, Fencing, Replication Health, and Failback."""

import json
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from . import catalog
from .config import (
    DOCKER_NETWORK,
    MAX_ACCEPTABLE_LAG_BYTES,
    MAX_ACCEPTABLE_LAG_SEC,
    PG_DB,
    PG_PASSWORD,
    PG_PRIMARY_CONTAINER,
    PG_STANDBY_CONTAINER,
    PG_USER,
    REPL_PASS,
    REPL_USER,
)

HA_STATES = (
    "HEALTHY",
    "PRIMARY_UNAVAILABLE",
    "FENCING_IN_PROGRESS",
    "PRIMARY_FENCED",
    "STANDBY_VALIDATING",
    "PROMOTION_IN_PROGRESS",
    "PROMOTED",
    "FAILOVER_FAILED",
    "REJOIN_REQUIRED",
)

ALLOWED_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "HEALTHY": ("PRIMARY_UNAVAILABLE", "FENCING_IN_PROGRESS", "FAILOVER_FAILED"),
    "PRIMARY_UNAVAILABLE": ("FENCING_IN_PROGRESS", "HEALTHY", "FAILOVER_FAILED"),
    "FENCING_IN_PROGRESS": ("PRIMARY_FENCED", "FAILOVER_FAILED"),
    "PRIMARY_FENCED": ("STANDBY_VALIDATING", "FAILOVER_FAILED", "REJOIN_REQUIRED"),
    "STANDBY_VALIDATING": ("PROMOTION_IN_PROGRESS", "FAILOVER_FAILED"),
    "PROMOTION_IN_PROGRESS": ("PROMOTED", "FAILOVER_FAILED"),
    "PROMOTED": ("REJOIN_REQUIRED", "HEALTHY"),
    "REJOIN_REQUIRED": ("HEALTHY", "FENCING_IN_PROGRESS", "FAILOVER_FAILED"),
    "FAILOVER_FAILED": ("FENCING_IN_PROGRESS", "REJOIN_REQUIRED", "HEALTHY"),
}


class HAConflictError(RuntimeError):
    """Raised when a concurrent HOT failover or failback is already in progress."""


_ha_lock = threading.Lock()


def _run_cmd(cmd: List[str], input_bytes: Optional[bytes] = None, timeout: int = 30) -> Tuple[int, bytes, bytes]:
    proc = subprocess.run(
        cmd,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _container_running(container: str) -> bool:
    rc, out, _ = _run_cmd(["docker", "inspect", "-f", "{{.State.Running}}", container], timeout=5)
    return rc == 0 and out.decode("utf-8", errors="ignore").strip().lower() == "true"


def _psql_json(container: str, sql: str, dbname: str = PG_DB) -> Optional[Dict[str, Any]]:
    rc, out, _ = _run_cmd(
        ["docker", "exec", container, "psql", "-U", PG_USER, "-d", dbname, "-tAc", sql],
        timeout=5,
    )
    if rc != 0 or not out:
        return None
    try:
        return json.loads(out.decode("utf-8").strip())
    except json.JSONDecodeError:
        return None


def _check_node_writable(container: str, dbname: str = PG_DB) -> bool:
    if not _container_running(container):
        return False
    sql = "BEGIN; CREATE TEMP TABLE _pgswitch_wcheck(id int); INSERT INTO _pgswitch_wcheck VALUES (1); COMMIT;"
    rc, _, _ = _run_cmd(
        ["docker", "exec", container, "psql", "-U", PG_USER, "-d", dbname, "-v", "ON_ERROR_STOP=1", "-c", sql],
        timeout=5,
    )
    return rc == 0


def ensure_cluster_state() -> Dict[str, Any]:
    state = catalog.get_cluster_state("pg-cluster")
    if state:
        return state
    return catalog.upsert_cluster_state(
        db_id="pg-cluster",
        state="HEALTHY",
        active_primary=PG_PRIMARY_CONTAINER,
        standby_node=PG_STANDBY_CONTAINER,
        fenced_nodes=[],
        metadata={"initialized": True},
    )


def _transition(
    target_state: str,
    active_primary: Optional[str] = None,
    standby_node: Optional[str] = None,
    fenced_nodes: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cur = ensure_cluster_state()
    cur_state = cur["state"]
    if target_state != cur_state and target_state not in ALLOWED_TRANSITIONS.get(cur_state, ()):
        raise ValueError(f"Invalid HA state transition: {cur_state} -> {target_state}")
    return catalog.upsert_cluster_state(
        db_id="pg-cluster",
        state=target_state,
        active_primary=active_primary or cur["active_primary"],
        standby_node=standby_node or cur["standby_node"],
        fenced_nodes=fenced_nodes if fenced_nodes is not None else cur["fenced_nodes"],
        metadata=metadata if metadata is not None else cur["metadata"],
    )


def _audit(
    event_type: str,
    state: str,
    container_name: Optional[str] = None,
    lsn: Optional[str] = None,
    lag_bytes: Optional[int] = None,
    lag_sec: Optional[float] = None,
    duration_ms: int = 0,
    error: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    catalog.add_ha_audit_event(
        event_id=f"ha-{uuid.uuid4().hex[:10]}",
        db_id="pg-cluster",
        event_type=event_type,
        state=state,
        container_name=container_name,
        lsn=lsn,
        lag_bytes=lag_bytes,
        lag_sec=lag_sec,
        duration_ms=duration_ms,
        error=error,
        details=details,
    )


def inspect_ha_health() -> Dict[str, Any]:
    """Inspect detailed primary/standby replication health, LSNs, byte/time lag, and writable primaries."""
    cs = ensure_cluster_state()
    primary_c = cs["active_primary"]
    standby_c = cs["standby_node"]

    def _inspect_node(c_name: str) -> Dict[str, Any]:
        running = _container_running(c_name)
        if not running:
            return {"container": c_name, "running": False, "reachable": False, "in_recovery": None, "writable": False}

        info = _psql_json(
            c_name,
            """
            SELECT json_build_object(
                'in_recovery', pg_is_in_recovery(),
                'current_lsn', CASE WHEN pg_is_in_recovery() THEN NULL ELSE pg_current_wal_lsn()::text END,
                'receive_lsn', CASE WHEN pg_is_in_recovery() THEN pg_last_wal_receive_lsn()::text ELSE NULL END,
                'replay_lsn', CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn()::text ELSE NULL END,
                'replay_ts', CASE WHEN pg_is_in_recovery() THEN pg_last_xact_replay_timestamp()::text ELSE NULL END,
                'replay_lag_bytes', CASE
                    WHEN pg_is_in_recovery() AND pg_last_wal_receive_lsn() IS NOT NULL AND pg_last_wal_replay_lsn() IS NOT NULL
                    THEN pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn())::bigint
                    ELSE 0
                END,
                'replay_lag_sec', CASE
                    WHEN pg_is_in_recovery() AND pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0.0
                    WHEN pg_is_in_recovery() THEN COALESCE(EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp()), 0.0)::float
                    ELSE 0.0
                END,
                'wal_receiver_status', CASE WHEN pg_is_in_recovery() THEN (SELECT status FROM pg_stat_wal_receiver LIMIT 1) ELSE NULL END,
                'replication', CASE WHEN NOT pg_is_in_recovery() THEN (
                    SELECT json_build_object(
                        'state', state,
                        'sync_state', sync_state,
                        'sent_lsn', sent_lsn::text,
                        'write_lsn', write_lsn::text,
                        'flush_lsn', flush_lsn::text,
                        'replay_lsn', replay_lsn::text,
                        'lag_bytes', COALESCE(pg_wal_lsn_diff(sent_lsn, replay_lsn)::bigint, 0)
                    ) FROM pg_stat_replication LIMIT 1
                ) ELSE NULL END
            )::text;
            """,
        )
        if not info:
            return {"container": c_name, "running": True, "reachable": False, "in_recovery": None, "writable": False}

        writable = not bool(info["in_recovery"])
        return {
            "container": c_name,
            "running": True,
            "reachable": True,
            **info,
            "writable": writable,
        }

    p_info = _inspect_node(primary_c)
    s_info = _inspect_node(standby_c)

    writable_primaries = [n["container"] for n in (p_info, s_info) if n.get("writable")]

    # Compute authoritative lag_bytes and lag_sec
    lag_bytes = 0
    if p_info.get("replication") and p_info["replication"].get("lag_bytes") is not None:
        lag_bytes = int(p_info["replication"]["lag_bytes"])
    elif s_info.get("replay_lag_bytes") is not None:
        lag_bytes = int(s_info["replay_lag_bytes"])

    lag_sec = float(s_info.get("replay_lag_sec") or 0.0)
    last_replayed_lsn = s_info.get("replay_lsn") or (p_info.get("replication") or {}).get("replay_lsn") or p_info.get("current_lsn")

    return {
        "db_id": "pg-cluster",
        "cluster_state": cs,
        "primary": p_info,
        "standby": s_info,
        "lag_bytes": lag_bytes,
        "lag_sec": round(lag_sec, 2),
        "last_replayed_lsn": last_replayed_lsn,
        "writable_primaries": writable_primaries,
        "split_brain_detected": len(writable_primaries) > 1,
        "max_acceptable_lag_bytes": MAX_ACCEPTABLE_LAG_BYTES,
        "max_acceptable_lag_sec": MAX_ACCEPTABLE_LAG_SEC,
    }


def preflight_hot_failover(allow_data_loss: bool = False) -> Dict[str, Any]:
    """Dry-run preflight for HOT failover. Does NOT stop, promote, or modify any database."""
    health = inspect_ha_health()
    cs = health["cluster_state"]
    p_info = health["primary"]
    s_info = health["standby"]
    blockers: List[str] = []
    warnings: List[str] = []

    already_promoted = (
        cs["state"] in ("PROMOTED", "REJOIN_REQUIRED")
        and p_info.get("writable") is True
        and s_info.get("running") is False
    )

    if already_promoted:
        return {
            **health,
            "already_promoted": True,
            "lossy_failover_risk": False,
            "estimated_potential_data_loss": "0 bytes (already promoted)",
            "fencing_required": False,
            "promotion_readiness": "ALREADY_PROMOTED",
            "blockers": [],
            "warnings": ["Active primary is already promoted and old primary is fenced."],
            "can_proceed": True,
        }

    if health["split_brain_detected"]:
        warnings.append(f"Split-brain detected ({', '.join(health['writable_primaries'])}). Old primary must be fenced before promotion.")

    if not s_info.get("reachable"):
        blockers.append(f"Target standby {s_info['container']} is not reachable.")
    elif s_info.get("in_recovery") is not True:
        blockers.append(f"Target standby {s_info['container']} is not in recovery mode (in_recovery={s_info.get('in_recovery')}).")

    lossy_risk = (
        health["lag_bytes"] > MAX_ACCEPTABLE_LAG_BYTES
        or health["lag_sec"] > MAX_ACCEPTABLE_LAG_SEC
    )
    if lossy_risk:
        msg = f"Replication lag ({health['lag_bytes']} bytes / {health['lag_sec']}s) exceeds threshold ({MAX_ACCEPTABLE_LAG_BYTES} B / {MAX_ACCEPTABLE_LAG_SEC}s)."
        if allow_data_loss:
            warnings.append(f"LOSSY FAILOVER AUTHORIZED: {msg}")
        else:
            blockers.append(f"{msg} Explicit allow_data_loss=true authorization required.")

    fencing_required = bool(p_info.get("running"))
    if p_info.get("reachable") and p_info.get("writable"):
        warnings.append(f"Original primary {p_info['container']} is still running/writable and will be fenced (stopped) prior to promotion.")

    est_loss = f"{health['lag_bytes']} bytes (~{health['lag_sec']}s)" if (health["lag_bytes"] or health["lag_sec"]) else "0 bytes (synchronous/caught up)"

    return {
        **health,
        "already_promoted": False,
        "lossy_failover_risk": lossy_risk,
        "estimated_potential_data_loss": est_loss,
        "fencing_required": fencing_required,
        "promotion_readiness": "READY" if not blockers else "BLOCKED",
        "blockers": blockers,
        "warnings": warnings,
        "can_proceed": len(blockers) == 0,
    }


def fence_container(container: str) -> Dict[str, Any]:
    """Container-level fencing for the Docker lab: stops container and verifies it cannot accept writes."""
    if _container_running(container):
        rc, _, err = _run_cmd(["docker", "stop", "-t", "5", container], timeout=20)
        if rc != 0:
            raise RuntimeError(f"Fencing failed: could not stop {container}: {err.decode('utf-8', errors='ignore')}")

    if _container_running(container):
        raise RuntimeError(f"Fencing verification failed: {container} is still running")

    if _check_node_writable(container):
        raise RuntimeError(f"Fencing verification failed: {container} still accepts writes")

    return {"fenced": True, "container": container, "running": False, "writable": False}


def execute_hot_failover(allow_data_loss: bool = False) -> Dict[str, Any]:
    """Execute split-brain-safe HOT failover with strict primary fencing and write verification."""
    if not _ha_lock.acquire(blocking=False):
        raise HAConflictError("Concurrent HOT failover or failback already in progress")

    rec_id = f"rec-hot-{uuid.uuid4().hex[:8]}"
    start_ns = time.perf_counter_ns()
    steps: List[str] = []
    cs = ensure_cluster_state()
    old_primary = cs["active_primary"]
    target_standby = cs["standby_node"]

    try:
        _audit("FAILOVER_REQUESTED", cs["state"], container_name=target_standby, details={"allow_data_loss": allow_data_loss})

        preflight = preflight_hot_failover(allow_data_loss=allow_data_loss)
        _audit(
            "PREFLIGHT_COMPLETED",
            cs["state"],
            container_name=target_standby,
            lsn=preflight.get("last_replayed_lsn"),
            lag_bytes=preflight.get("lag_bytes"),
            lag_sec=preflight.get("lag_sec"),
            details={"can_proceed": preflight["can_proceed"], "blockers": preflight["blockers"]},
        )
        _audit(
            "REPLICATION_HEALTH_EVALUATED",
            cs["state"],
            container_name=target_standby,
            lsn=preflight.get("last_replayed_lsn"),
            lag_bytes=preflight.get("lag_bytes"),
            lag_sec=preflight.get("lag_sec"),
        )

        # Idempotent handling if already promoted
        if preflight.get("already_promoted"):
            rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
            steps.append(f"Idempotent check: {old_primary} is already promoted and standby {target_standby} is fenced.")
            return catalog.add_recovery_event(
                {
                    "id": rec_id,
                    "db_id": "pg-cluster",
                    "engine": "postgresql",
                    "strategy": "HOT",
                    "target_point": preflight.get("last_replayed_lsn") or "already-promoted",
                    "status": "NOOP",
                    "rto_ms": rto_ms,
                    "steps": steps,
                    "details": {"active_primary": old_primary, "fenced": cs["fenced_nodes"]},
                    "report": {"recovery_id": rec_id, "final_status": "NOOP", "state": cs["state"]},
                }
            )

        if not preflight["can_proceed"]:
            raise ValueError("; ".join(preflight["blockers"]))

        # Step 1: Fence old primary BEFORE promotion
        _transition("FENCING_IN_PROGRESS")
        _audit("FENCING_INITIATED", "FENCING_IN_PROGRESS", container_name=old_primary)
        steps.append(f"Fencing original primary {old_primary}...")

        fence_res = fence_container(old_primary)
        fenced_list = sorted(set(cs["fenced_nodes"]) | {old_primary})
        _transition("PRIMARY_FENCED", fenced_nodes=fenced_list)
        _audit("FENCING_VERIFIED", "PRIMARY_FENCED", container_name=old_primary, details=fence_res)
        steps.append(f"Verified {old_primary} is fenced (running=False, writable=False).")

        # Step 2: Validate standby
        _transition("STANDBY_VALIDATING")
        s_health = inspect_ha_health()["standby"]
        if not s_health.get("reachable") or s_health.get("in_recovery") is not True:
            raise RuntimeError(f"Standby {target_standby} failed validation before promotion")
        steps.append(f"Validated standby {target_standby} (in_recovery=true, replay_lsn={s_health.get('replay_lsn')}).")

        # Step 3: Promote standby without --force
        _transition("PROMOTION_IN_PROGRESS")
        rc_prom, out_prom, err_prom = _run_cmd(
            ["docker", "exec", target_standby, "psql", "-U", PG_USER, "-d", "postgres", "-tAc", "SELECT pg_promote(true, 30);"],
            timeout=35,
        )
        if rc_prom != 0 or out_prom.decode("utf-8", errors="ignore").strip() not in ("t", "true"):
            raise RuntimeError(f"pg_promote() failed on {target_standby}: {err_prom.decode('utf-8', errors='ignore')}")

        # Verify exited recovery mode
        in_rec = True
        for _ in range(30):
            chk = _psql_json(target_standby, "SELECT json_build_object('in_recovery', pg_is_in_recovery(), 'lsn', CASE WHEN pg_is_in_recovery() THEN NULL ELSE pg_current_wal_lsn()::text END)::text;")
            if chk and chk.get("in_recovery") is False:
                in_rec = False
                new_lsn = chk.get("lsn")
                break
            time.sleep(0.2)

        if in_rec:
            raise RuntimeError(f"{target_standby} did not exit recovery mode after pg_promote()")
        _audit("STANDBY_PROMOTED", "PROMOTION_IN_PROGRESS", container_name=target_standby, lsn=new_lsn)
        steps.append(f"Promoted {target_standby} to PRIMARY (pg_is_in_recovery=false, lsn={new_lsn}).")

        # Step 4: Verify new primary accepts writes and ONLY ONE writable primary exists
        if not _check_node_writable(target_standby):
            raise RuntimeError(f"New primary {target_standby} failed write verification")
        if _check_node_writable(old_primary):
            raise RuntimeError(f"CRITICAL: Old primary {old_primary} is still writable after fencing!")

        _audit("NEW_PRIMARY_VERIFIED", "PROMOTION_IN_PROGRESS", container_name=target_standby, lsn=new_lsn)
        steps.append(f"Verified {target_standby} accepts writes and exactly 1 writable primary exists.")

        # Step 5: Update authoritative cluster metadata -> PROMOTED -> REJOIN_REQUIRED
        _transition("PROMOTED", active_primary=target_standby, standby_node=old_primary, fenced_nodes=fenced_list)
        _transition("REJOIN_REQUIRED", active_primary=target_standby, standby_node=old_primary, fenced_nodes=fenced_list)

        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        _audit(
            "FAILOVER_COMPLETED",
            "REJOIN_REQUIRED",
            container_name=target_standby,
            lsn=new_lsn,
            lag_bytes=preflight.get("lag_bytes"),
            lag_sec=preflight.get("lag_sec"),
            duration_ms=rto_ms,
        )

        report = {
            "recovery_id": rec_id,
            "database_engine": "postgresql",
            "strategy": "HOT",
            "old_primary": old_primary,
            "new_primary": target_standby,
            "fenced": True,
            "writable_primaries": [target_standby],
            "new_primary_lsn": new_lsn,
            "lag_bytes_at_failover": preflight.get("lag_bytes"),
            "actual_duration_ms": rto_ms,
            "final_status": "SUCCESS",
        }
        event = catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": "pg-cluster",
                "engine": "postgresql",
                "strategy": "HOT",
                "target_point": new_lsn or "latest-streaming-lsn",
                "status": "SUCCESS",
                "rto_ms": rto_ms,
                "steps": steps,
                "details": {"new_primary": target_standby, "old_primary_fenced": old_primary},
                "report": report,
            }
        )
        catalog.add_timeline_event(
            event_id=f"tl-{rec_id}",
            db_id="pg-cluster",
            engine="postgresql",
            event_type="HOT_FAILOVER",
            log_ref=target_standby,
            description=f"Fenced {old_primary} & promoted {target_standby} to PRIMARY (RTO: {rto_ms} ms)",
        )
        return event
    except Exception as exc:
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        try:
            _transition("FAILOVER_FAILED", metadata={"last_error": str(exc)})
        except Exception:
            pass
        _audit("FAILOVER_FAILED", "FAILOVER_FAILED", container_name=target_standby, duration_ms=rto_ms, error=str(exc))
        catalog.add_recovery_event(
            {
                "id": rec_id,
                "db_id": "pg-cluster",
                "engine": "postgresql",
                "strategy": "HOT",
                "target_point": "failed",
                "status": "FAILED",
                "rto_ms": rto_ms,
                "steps": steps + [f"FAILED: {exc}"],
                "details": {"error": str(exc)},
                "report": {"recovery_id": rec_id, "final_status": "FAILED", "error": str(exc)},
            }
        )
        raise
    finally:
        _ha_lock.release()


def rejoin_old_primary(prefer_pg_rewind: bool = True) -> Dict[str, Any]:
    """Safely rejoin the old/fenced primary as a read-only standby of the active primary."""
    if not _ha_lock.acquire(blocking=False):
        raise HAConflictError("Concurrent HOT failover or failback already in progress")

    start_ns = time.perf_counter_ns()
    cs = ensure_cluster_state()
    new_primary = cs["active_primary"]
    old_primary = cs["standby_node"]
    steps: List[str] = []

    try:
        _audit("OLD_PRIMARY_REJOIN_INITIATED", cs["state"], container_name=old_primary)
        if not _container_running(new_primary) or _check_node_writable(new_primary) is False:
            raise RuntimeError(f"Active primary {new_primary} is not running or not writable")

        # Never allow old_primary to restart as writable: fence it first
        if _container_running(old_primary):
            fence_container(old_primary)
        steps.append(f"Confirmed {old_primary} is stopped/fenced prior to rejoin.")

        # Check if pg_rewind is safe (data_checksums or wal_log_hints enabled on new_primary)
        chk_hints = _psql_json(
            new_primary,
            "SELECT json_build_object('checksums', current_setting('data_checksums'), 'hints', current_setting('wal_log_hints'))::text;",
        )
        rewind_safe = bool(chk_hints and (chk_hints.get("checksums") == "on" or chk_hints.get("hints") == "on"))
        method = "pg_basebackup"

        if prefer_pg_rewind and rewind_safe:
            method = "pg_rewind"
            steps.append(f"pg_rewind is safe (checksums={chk_hints['checksums']}, wal_log_hints={chk_hints['hints']}); running pg_rewind...")
            cmd_rewind = (
                f"pg_rewind --target-pgdata=/var/lib/postgresql/data "
                f"--source-server='host={new_primary} port=5432 user={PG_USER} password={PG_PASSWORD} dbname=postgres' && "
                f"touch /var/lib/postgresql/data/standby.signal && "
                f"echo \"primary_conninfo = 'host={new_primary} port=5432 user={REPL_USER} password={REPL_PASS}'\" >> /var/lib/postgresql/data/postgresql.auto.conf && "
                f"chown -R postgres:postgres /var/lib/postgresql/data && chmod 0700 /var/lib/postgresql/data"
            )
            rc_rw, _, err_rw = _run_cmd(
                ["docker", "run", "--rm", "--volumes-from", old_primary, "--network", DOCKER_NETWORK, "postgres:16", "bash", "-c", cmd_rewind],
                timeout=90,
            )
            if rc_rw != 0:
                steps.append(f"pg_rewind fallback triggered ({err_rw.decode('utf-8', errors='ignore')[:120]}); rebuilding via pg_basebackup...")
                method = "pg_basebackup"

        if method == "pg_basebackup":
            steps.append(f"Rebuilding {old_primary} as standby via pg_basebackup from {new_primary}...")
            cmd_bb = (
                f"rm -rf /var/lib/postgresql/data/* && "
                f"PGPASSWORD='{REPL_PASS}' pg_basebackup -h {new_primary} -p 5432 -U {REPL_USER} -D /var/lib/postgresql/data -Fp -Xs -P -R && "
                f"chown -R postgres:postgres /var/lib/postgresql/data && chmod 0700 /var/lib/postgresql/data"
            )
            rc_bb, _, err_bb = _run_cmd(
                ["docker", "run", "--rm", "--volumes-from", old_primary, "--network", DOCKER_NETWORK, "postgres:16", "bash", "-c", cmd_bb],
                timeout=120,
            )
            if rc_bb != 0:
                raise RuntimeError(f"pg_basebackup rebuild failed: {err_bb.decode('utf-8', errors='ignore')}")

        # Start old_primary — it now has standby.signal so it boots strictly as a read-only standby
        rc_st, _, err_st = _run_cmd(["docker", "start", old_primary], timeout=30)
        if rc_st != 0:
            raise RuntimeError(f"Failed to start rejoined standby {old_primary}: {err_st.decode('utf-8', errors='ignore')}")

        # Wait for standby to accept read-only queries and confirm streaming
        rejoined_ok = False
        for _ in range(40):
            info = _psql_json(
                old_primary,
                "SELECT json_build_object('in_recovery', pg_is_in_recovery(), 'wal_status', (SELECT status FROM pg_stat_wal_receiver LIMIT 1))::text;",
            )
            if info and info.get("in_recovery") is True:
                rejoined_ok = True
                break
            time.sleep(0.5)

        if not rejoined_ok:
            raise RuntimeError(f"Rejoined {old_primary} did not come up in recovery (standby) mode")

        if _check_node_writable(old_primary):
            raise RuntimeError(f"CRITICAL: Rejoined {old_primary} is writable instead of read-only standby!")

        _transition("HEALTHY", active_primary=new_primary, standby_node=old_primary, fenced_nodes=[])
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        _audit("FAILBACK_COMPLETED", "HEALTHY", container_name=old_primary, duration_ms=rto_ms, details={"method": method, "new_primary": new_primary})

        steps.append(f"Rejoined {old_primary} as read-only STANDBY of {new_primary} via {method} in {rto_ms} ms.")
        event = catalog.add_recovery_event(
            {
                "id": f"rejoin-{uuid.uuid4().hex[:8]}",
                "db_id": "pg-cluster",
                "engine": "postgresql",
                "strategy": "FAILBACK_REJOIN",
                "target_point": f"standby-of-{new_primary}",
                "status": "SUCCESS",
                "rto_ms": rto_ms,
                "steps": steps,
                "details": {"method": method, "active_primary": new_primary, "rejoined_standby": old_primary},
                "report": {"method": method, "final_status": "SUCCESS", "state": "HEALTHY"},
            }
        )
        return event
    except Exception as exc:
        rto_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        _audit("FAILBACK_FAILED", cs["state"], container_name=old_primary, duration_ms=rto_ms, error=str(exc))
        raise
    finally:
        _ha_lock.release()

