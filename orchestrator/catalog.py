"""SQLite metadata catalog for backups, PITR coordinates, verification scores, recovery reports, and log timeline."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .config import SQLITE_PATH


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def get_conn():
    conn = sqlite3.connect(str(SQLITE_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: Dict[str, str]) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col, col_def in columns.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS backups (
                id TEXT PRIMARY KEY,
                db_id TEXT NOT NULL,
                engine TEXT NOT NULL,
                db_name TEXT NOT NULL,
                backup_type TEXT NOT NULL,
                storage_tier TEXT NOT NULL DEFAULT 'COLD',
                bucket TEXT NOT NULL,
                object_key TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'COMPLETED',
                verified INTEGER NOT NULL DEFAULT 0,
                assurance_score INTEGER NOT NULL DEFAULT 0,
                verification_details TEXT DEFAULT '{}',
                start_time TEXT,
                end_time TEXT,
                start_lsn TEXT,
                stop_lsn TEXT,
                timeline_id INTEGER,
                wal_coverage TEXT DEFAULT '{}',
                binlog_file TEXT,
                binlog_pos INTEGER,
                metadata_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS recovery_events (
                id TEXT PRIMARY KEY,
                db_id TEXT NOT NULL,
                engine TEXT NOT NULL,
                strategy TEXT NOT NULL,
                target_point TEXT,
                backup_id TEXT,
                status TEXT NOT NULL,
                rto_ms INTEGER NOT NULL DEFAULT 0,
                steps_json TEXT NOT NULL DEFAULT '[]',
                details_json TEXT NOT NULL DEFAULT '{}',
                report_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS timeline_events (
                id TEXT PRIMARY KEY,
                db_id TEXT NOT NULL,
                engine TEXT NOT NULL,
                event_type TEXT NOT NULL,
                log_ref TEXT NOT NULL,
                description TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cluster_state (
                db_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                active_primary TEXT NOT NULL,
                standby_node TEXT NOT NULL,
                fenced_nodes TEXT NOT NULL DEFAULT '[]',
                last_transition_at TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS ha_audit_events (
                id TEXT PRIMARY KEY,
                db_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                state TEXT NOT NULL,
                container_name TEXT,
                lsn TEXT,
                lag_bytes INTEGER,
                lag_sec REAL,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cold_environments (
                id TEXT PRIMARY KEY,
                env_name TEXT NOT NULL,
                db_id TEXT NOT NULL,
                engine TEXT NOT NULL,
                engine_version TEXT NOT NULL,
                db_name TEXT NOT NULL,
                backup_id TEXT NOT NULL,
                container_name TEXT NOT NULL,
                volume_name TEXT NOT NULL,
                host_port INTEGER NOT NULL,
                status TEXT NOT NULL,
                validation_json TEXT NOT NULL DEFAULT '{}',
                report_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                cleaned_up_at TEXT
            );
            """
        )
        # Safe schema migration for existing catalog.db instances
        _ensure_columns(
            conn,
            "backups",
            {
                "start_time": "TEXT",
                "end_time": "TEXT",
                "start_lsn": "TEXT",
                "stop_lsn": "TEXT",
                "timeline_id": "INTEGER",
                "wal_coverage": "TEXT DEFAULT '{}'",
                "binlog_file": "TEXT",
                "binlog_pos": "INTEGER",
                "metadata_json": "TEXT DEFAULT '{}'",
            },
        )
        _ensure_columns(conn, "recovery_events", {"report_json": "TEXT DEFAULT '{}'"})


def add_backup(record: Dict[str, Any]) -> Dict[str, Any]:
    created = record.get("created_at", utc_now_iso())
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO backups (
                id, db_id, engine, db_name, backup_type, storage_tier,
                bucket, object_key, size_bytes, sha256, status,
                verified, assurance_score, verification_details,
                start_time, end_time, start_lsn, stop_lsn, timeline_id,
                wal_coverage, binlog_file, binlog_pos, metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["id"],
                record["db_id"],
                record["engine"],
                record["db_name"],
                record["backup_type"],
                record.get("storage_tier", "COLD"),
                record["bucket"],
                record["object_key"],
                record["size_bytes"],
                record["sha256"],
                record.get("status", "COMPLETED"),
                1 if record.get("verified") else 0,
                record.get("assurance_score", 0),
                json.dumps(record.get("verification_details", {})),
                record.get("start_time", created),
                record.get("end_time", created),
                record.get("start_lsn"),
                record.get("stop_lsn"),
                record.get("timeline_id"),
                json.dumps(record.get("wal_coverage", {})),
                record.get("binlog_file"),
                record.get("binlog_pos"),
                json.dumps(record.get("metadata_json", {})),
                created,
            ),
        )
    return get_backup(record["id"])  # type: ignore[return-value]


def _parse_json(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _row_to_backup(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["verified"] = bool(d["verified"])
    d["verification_details"] = _parse_json(d.get("verification_details"), {})
    d["wal_coverage"] = _parse_json(d.get("wal_coverage"), {})
    d["metadata_json"] = _parse_json(d.get("metadata_json"), {})
    return d


def list_backups(db_id: Optional[str] = None, backup_type: Optional[str] = None) -> List[Dict[str, Any]]:
    query = "SELECT * FROM backups"
    clauses = []
    params: List[Any] = []
    if db_id:
        clauses.append("db_id = ?")
        params.append(db_id)
    if backup_type:
        clauses.append("backup_type = ?")
        params.append(backup_type)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created_at DESC"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row_to_backup(r) for r in rows]


def get_backup(backup_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM backups WHERE id = ?", (backup_id,)).fetchone()
    return _row_to_backup(row) if row else None


def update_backup_verification(
    backup_id: str, verified: bool, score: int, details: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    status = "VERIFIED" if verified else "VERIFY_FAILED"
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE backups
            SET verified = ?, assurance_score = ?, verification_details = ?, status = ?
            WHERE id = ?
            """,
            (1 if verified else 0, score, json.dumps(details), status, backup_id),
        )
    return get_backup(backup_id)


def add_recovery_event(record: Dict[str, Any]) -> Dict[str, Any]:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO recovery_events (
                id, db_id, engine, strategy, target_point, backup_id,
                status, rto_ms, steps_json, details_json, report_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["id"],
                record["db_id"],
                record["engine"],
                record["strategy"],
                record.get("target_point"),
                record.get("backup_id"),
                record["status"],
                record.get("rto_ms", 0),
                json.dumps(record.get("steps", [])),
                json.dumps(record.get("details", {})),
                json.dumps(record.get("report", {})),
                record.get("created_at", utc_now_iso()),
            ),
        )
    return record


def list_recovery_events(limit: int = 20) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM recovery_events ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["steps"] = _parse_json(d.pop("steps_json", "[]"), [])
        d["details"] = _parse_json(d.pop("details_json", "{}"), {})
        d["report"] = _parse_json(d.pop("report_json", "{}"), {})
        out.append(d)
    return out


def add_timeline_event(
    event_id: str, db_id: str, engine: str, event_type: str, log_ref: str, description: str, created_at: Optional[str] = None
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO timeline_events (
                id, db_id, engine, event_type, log_ref, description, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (event_id, db_id, engine, event_type, log_ref, description, created_at or utc_now_iso()),
        )


def list_timeline_events(limit: int = 60) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM timeline_events ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_cluster_state(db_id: str = "pg-cluster") -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cluster_state WHERE db_id = ?", (db_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["fenced_nodes"] = _parse_json(d.get("fenced_nodes"), [])
    d["metadata"] = _parse_json(d.pop("metadata_json", "{}"), {})
    return d


def upsert_cluster_state(
    db_id: str,
    state: str,
    active_primary: str,
    standby_node: str,
    fenced_nodes: List[str],
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ts = utc_now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO cluster_state (
                db_id, state, active_primary, standby_node, fenced_nodes, last_transition_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(db_id) DO UPDATE SET
                state = excluded.state,
                active_primary = excluded.active_primary,
                standby_node = excluded.standby_node,
                fenced_nodes = excluded.fenced_nodes,
                last_transition_at = excluded.last_transition_at,
                metadata_json = excluded.metadata_json
            """,
            (db_id, state, active_primary, standby_node, json.dumps(fenced_nodes), ts, json.dumps(metadata or {})),
        )
    return get_cluster_state(db_id)  # type: ignore[return-value]


def add_ha_audit_event(
    event_id: str,
    db_id: str,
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
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO ha_audit_events (
                id, db_id, event_type, state, container_name, lsn,
                lag_bytes, lag_sec, duration_ms, error, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                db_id,
                event_type,
                state,
                container_name,
                lsn,
                lag_bytes,
                lag_sec,
                duration_ms,
                error,
                json.dumps(details or {}),
                utc_now_iso(),
            ),
        )


def list_ha_audit_events(db_id: str = "pg-cluster", limit: int = 50) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM ha_audit_events WHERE db_id = ? ORDER BY created_at DESC LIMIT ?",
            (db_id, limit),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["details"] = _parse_json(d.pop("details_json", "{}"), {})
        out.append(d)
    return out


def add_cold_env(record: Dict[str, Any]) -> Dict[str, Any]:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO cold_environments (
                id, env_name, db_id, engine, engine_version, db_name, backup_id,
                container_name, volume_name, host_port, status, validation_json, report_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["id"],
                record["env_name"],
                record["db_id"],
                record["engine"],
                record["engine_version"],
                record["db_name"],
                record["backup_id"],
                record["container_name"],
                record["volume_name"],
                record["host_port"],
                record["status"],
                json.dumps(record.get("validation", {})),
                json.dumps(record.get("report", {})),
                record.get("created_at", utc_now_iso()),
            ),
        )
    return get_cold_env(record["id"])  # type: ignore[return-value]


def update_cold_env(
    env_id: str,
    status: str,
    validation: Optional[Dict[str, Any]] = None,
    report: Optional[Dict[str, Any]] = None,
    cleaned_up_at: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE cold_environments
            SET status = ?,
                validation_json = COALESCE(?, validation_json),
                report_json = COALESCE(?, report_json),
                cleaned_up_at = COALESCE(?, cleaned_up_at)
            WHERE id = ?
            """,
            (
                status,
                json.dumps(validation) if validation is not None else None,
                json.dumps(report) if report is not None else None,
                cleaned_up_at,
                env_id,
            ),
        )
    return get_cold_env(env_id)


def _row_to_cold_env(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["validation"] = _parse_json(d.pop("validation_json", "{}"), {})
    d["report"] = _parse_json(d.pop("report_json", "{}"), {})
    return d


def get_cold_env(env_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cold_environments WHERE id = ?", (env_id,)).fetchone()
    return _row_to_cold_env(row) if row else None


def list_cold_envs(status: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM cold_environments WHERE status = ? ORDER BY created_at DESC", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM cold_environments ORDER BY created_at DESC").fetchall()
    return [_row_to_cold_env(r) for r in rows]
