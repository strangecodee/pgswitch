# pgSwitch — Unified Database Backup & Recovery Platform

**pgSwitch** is a unified, multi-engine **Database Backup, Verification, High Availability (HA), Point-in-Time Recovery (PITR), and Independent Cold Disaster Recovery (DR)** control plane built for PostgreSQL 16 and MySQL 8.0.

---

## 1. Hackathon Problem Statement & Business Context

> **Challenge:** *Intelligent Database Backup & Recovery — Unified Database Backup & Recovery Platform*
> Design and build a unified platform that simplifies database backup management, enables reliable recovery, and supports flexible **Hot**, **Warm**, and **Cold** database recovery strategies.

Organizations managing databases across fragmented engines and environments face five recurring operational challenges:

| Challenge | Industry Pain Point | How pgSwitch Solves It |
| :--- | :--- | :--- |
| **1. Fragmented Backup Management** | Backups are scattered across engines (`pg_dump`, `pg_basebackup`, `mysqldump`) and storage locations with no central visibility. | **Unified Catalog + MinIO S3**: All PostgreSQL & MySQL logical/PITR backups are tracked in SQLite (`orchestrator/data/catalog.db`), SHA-256 hashed, and stored in MinIO S3 (`full-backups`, `wal-logs`, `binlogs`) with local mirror fallback. |
| **2. Complex Recovery Processes** | Restores are manual, slow, and error-prone under incident pressure. | **Dry-Run Preflight + Guided Workflows**: `POST /api/recover/plan` validates checksums, log continuity, fencing, and blockers *before* execution. Dedicated **HOT**, **WARM**, and **COLD** workspaces prevent operator mistakes. |
| **3. Transaction Log Tracking** | Correlating base backups with WAL segments or MySQL binlogs to pick a valid recovery point is difficult. | **Live WAL & Binlog Timeline**: `GET /api/logs/timeline` continuously syncs archived PostgreSQL WALs and MySQL binlogs into MinIO and lets operators search, filter, and click **Use Timestamp** to populate PITR targets. |
| **4. Different Recovery Requirements** | Not every incident needs the same RTO/RPO: node crashes need instant failover; accidental `DROP TABLE` needs exact-second PITR; compliance/DR needs isolated rebuilds. | **Three Genuine Strategies + Advisor**: Supports **HOT** (HA failover), **WARM** (isolated WAL/binlog PITR), and **COLD** (isolated container + volume DR), plus a rule-based **Recovery Strategy Advisor** (`/api/advisor/recommend`) driven by incident type and RTO SLA. |
| **5. Operational Reliability** | Teams lack proof that backups will actually restore when an outage hits. | **Automated Sandbox Verification & Readiness Scoring**: `POST /api/backups/{id}/verify` actually restores backups in a sandbox to compute an `assurance_score`, while `/api/cold/readiness/{db_id}` scores 5 live DR readiness factors. |

---

## 2. System Architecture

```text
+-----------------------------------------------------------------------------+
|             Single-Pane Web Dashboard (Vintage Paper Light/Dark)            |
|                          http://localhost:8000                              |
|  Overview | Databases | Backups | Recovery | HOT | WARM | COLD | Audit Logs |
+--------------------------------------+--------------------------------------+
                                       | REST API (FastAPI)
                                       v
+-----------------------------------------------------------------------------+
|                    FastAPI Control Plane (orchestrator/)                    |
|  - main.py     : API routes, lifespan, auto-backup policy, static serving   |
|  - engines.py  : DB discovery, backup triggers, verify, advisor, chaos      |
|  - ha.py       : HOT failover state machine, fencing, promotion, failback   |
|  - pitr.py     : WARM isolated PostgreSQL WAL & MySQL binlog PITR           |
|  - cold.py     : COLD isolated container/volume DR & 5-factor readiness     |
|  - catalog.py  : SQLite metadata (backups, recoveries, HA & COLD envs)      |
|  - storage.py  : MinIO S3 client (full-backups, wal-logs, binlogs)          |
+--------+-----------------------------+-----------------------------+--------+
         | pg_basebackup / psql        | mysqldump / mysqlbinlog     | S3 API
         v                             v                             v
+-----------------+           +-----------------+           +-----------------+
| PostgreSQL 16   |           |   MySQL 8.0     |           |    MinIO S3     |
| Primary (:5432) |           |  (orders_db)    |           |  (:9000/:9001)  |
| Standby (:5433) |           |  Port: 3306     |           | - full-backups  |
| /wal_archive    |           |  ROW Binlogs    |           | - wal-logs      |
+-----------------+           +-----------------+           | - binlogs       |
         |                             |                    +-----------------+
         v (Isolated WARM/COLD)        v (Isolated WARM/COLD)
+------------------------+    +------------------------+
| pgswitch-pitr-pg-*     |    | pgswitch-pitr-my-*     |
| pgswitch-cold-pg-*     |    | pgswitch-cold-my-*     |
| Ports: 5540+ / 5640+   |    | Ports: 3320+ / 3420+   |
+------------------------+    +------------------------+
```

---

## 3. Platform Features (Complete Breakdown)

### 1. Executive Overview & Live Telemetry
- **4-Metric Operational Strip**: Live **Total Databases**, **Healthy Databases**, **Verified Backups**, and **Recovery Readiness** (`%`) computed from backend discovery and SQLite catalog data.
- **Infrastructure Health Indicators**: Real-time **System Health**, **MinIO S3** connectivity (`Online` vs `Local Mirror` fallback), and **Auto-Backup Policy** (`ON/OFF`, 60s interval + auto-verify).
- **Recent Activity & DR Summary**: Consolidated feed of latest backup/recovery events with measured RTO and per-database DR readiness scores.

### 2. Multi-Engine Database Inventory (`Databases`)
- **PostgreSQL 16 HA Cluster & MySQL 8.0**: Automatic node discovery showing container roles (`PRIMARY • Read-Write`, `STANDBY • Read-Only`, `DOWN`), host/port bindings, table counts, and replication lag (`seconds` + `bytes` for PG; binlog state for MySQL).
- **Direct Operational Actions**: Trigger logical (`COLD`) or `PITR` (`WARM`) backups, open the strategy-aware **Recover** modal, or trigger **Rejoin Old Primary** directly when `REJOIN_REQUIRED`.

### 3. Unified Backup Catalog & Sandbox Verification (`Backups`)
- **Multi-Mode Backup Capture**:
  - PostgreSQL logical dumps (`pg_dump_logical`) and physical PITR base backups (`pg_basebackup`).
  - MySQL GTID logical dumps (`mysqldump_gtid`) and binlog-coordinated PITR full backups (`mysql_pitr_full`).
- **SHA-256 & MinIO S3 Storage**: Every artifact is checksummed with SHA-256 and uploaded to MinIO (`full-backups`) with local mirror fallback.
- **Automated Sandbox Restore Verification**: `Verify` spins up a sandbox restore test, validates data, and assigns a real `assurance_score` (`0–100%`).
- **Instant Client-Side Search & Filtering**: Filter by Backup ID/DB, Engine (`PostgreSQL` / `MySQL`), Backup Type, and Verification status (`Verified` / `Unverified`) without extra API calls.

### 4. Intelligent Recovery Strategy Advisor (`Recovery`)
- **Strategy Comparison**: Clear side-by-side cards for **HOT**, **WARM (PITR)**, and **COLD DR** with live cluster/readiness context.
- **Rule-Based Advisor (`POST /api/advisor/recommend`)**: Recommends the optimal strategy (`HOT`, `WARM`, or `COLD`) with confidence score, estimated RTO/RPO, and reasoning based on database, incident type (`primary_down`, `accidental_drop`, `region_outage`, `audit_clone`), and RTO SLA (`< 5s`, `< 30s`, `< 5m`).

### 5. Hardened HOT Failover Console (`HOT Failover`)
- **Live HA Topology & LSN Metrics**: Displays Active Primary (`writable`, WAL LSN) and Target Standby (`in_recovery`, `receive_lsn`, `replay_lsn`, `wal_receiver`, byte/time lag).
- **Fencing & Safety Guardrails**: Blocks promotion if standby is unavailable or lag exceeds thresholds (unless **Authorize potentially lossy failover** is explicitly checked), and fences the old primary before promoting the standby.
- **Preflight Dry-Run, Failover & Failback**: Preview readiness (`READY` / `BLOCKED`), execute controlled promotion, and safely rejoin the fenced primary via **Rejoin Old Primary** (`POST /api/ha/failback`).

### 6. WARM Point-in-Time Recovery Workbench (`WARM PITR`)
- **Dual-Engine PITR**: Supports PostgreSQL 16 WAL replay (`recovery.signal` + `recovery_target_time`) and MySQL 8.0 binlog replay (`mysqlbinlog` with UTC stop-datetime and optional `start_position` / `stop_position`).
- **Interactive WAL & Binlog Timeline**: Search by WAL segment, binlog filename, or description; filter by timestamp prefix or engine; click **Use Timestamp** to highlight and populate the target recovery point without auto-executing.
- **Isolated Non-Destructive Execution**: Always restores into a separate container (`5540+` / `3320+`) so live production databases remain untouched.

### 7. Independent COLD Disaster Recovery (`COLD DR`)
- **5-Factor Readiness Breakdown**: Visual progress bars for `latest_verified_backup`, `backup_age`, `backup_integrity`, `storage_availability`, and `verification_history`.
- **Isolated Environment Provisioning**: Creates a dedicated Docker volume (`pgswitch-cold-vol-*`) and container (`5640+` / `3420+`), validates SHA-256, restores data, and verifies `SELECT 1` + table/row counts.
- **Environment Inventory & Safe Cleanup**: Tracks `RUNNING`, `CLEANED_UP`, and `FAILED` environments with one-click **Cleanup** that removes only the targeted recovery container and volume.

### 8. Expandable Audit Logs & Lab Fault Simulation (`Audit Logs` + Chaos)
- **Recovery & RTO Audit Log**: Filter by ID/DB/backup, Strategy (`HOT`, `WARM`, `COLD`, `FAILBACK`), Engine, and Status (`SUCCESS`, `FAILED`, `NOOP`). Click any row to expand full execution details (`Recovery ID`, `Backup ID`, start/end timestamps, `integrity_verification`, `wal_replay_status`, `validation_results`, and `steps[]`).
- **HA Failover & Fencing Audit Trail**: Searchable, state-filterable log of every HA state transition and fencing check.
- **Guarded Lab Fault Simulation**: Safe demo triggers on HOT/WARM pages (`Stop PG Primary`, `Drop PG Table`, `Drop MySQL Table`, `Reset Sandbox`) behind confirmation dialogs.

### 9. UI/UX, Reliability & CLI Capabilities
- **Vintage Paper Light & Dark Modes**: Editorial paper theme (`#f5f1e6` light / `#2d2621` dark) with `Libre Baskerville`, `Lora`, and `IBM Plex Mono` typography and persistent `localStorage` toggle.
- **Duplicate-Click & Polling Protection**: `withActionLock` disables buttons with inline spinners during async operations; `isPolling` + JSON snapshot diffing prevent 5-second polls from disrupting active typing, scroll positions, or expanded audit rows.
- **HA CLI (`bin/pgswitch`)**: Standalone bash CLI for PostgreSQL HA status, promotion (`pgswitch promote --force --json`), and cluster management.

---

## 4. Repository Structure

```text
pgswitch/
├── bin/pgswitch                  # PostgreSQL HA CLI (status, promote, failback)
├── config/                       # HA CLI configuration & examples
├── frontend/
│   ├── index.html                # Single-pane UI (Tailwind + Vintage Paper theme)
│   ├── app.js                    # State management, filters, polling, action locks
│   └── velaris.js                # Legacy header shader module (with CSS fallback)
├── orchestrator/
│   ├── main.py                   # FastAPI entrypoint & REST endpoints
│   ├── config.py                 # Environment variables & defaults
│   ├── catalog.py                # SQLite catalog schema & queries
│   ├── storage.py                # MinIO S3 + local mirror abstraction
│   ├── engines.py                # Discovery, backups, verify, advisor, chaos
│   ├── ha.py                     # HOT HA state machine & fencing logic
│   ├── pitr.py                   # WARM PostgreSQL WAL & MySQL binlog PITR
│   ├── cold.py                   # COLD DR isolated provisioning & readiness
│   └── requirements.txt          # Python dependencies
├── sandbox/
│   ├── docker-compose.yml        # PG16 Primary/Standby, MySQL 8, MinIO lab
│   ├── init-primary.sh           # PG primary replication & WAL archive setup
│   ├── init-standby.sh           # PG standby streaming replication setup
│   └── init-mysql.sql            # MySQL orders_db seed & binlog setup
├── tests/
│   ├── test_hot_ha.py            # 6 integration & failure tests for HOT HA
│   ├── test_pitr.py              # 5 integration & failure tests for WARM PITR
│   └── test_cold_dr.py           # 6 integration & failure tests for COLD DR
└── start-platform.sh             # Starts Docker sandbox + FastAPI dashboard
```

---

## 5. Deep Dive: Hot, Warm (PITR) & Cold Recovery

| Strategy | Module | Mechanism | Isolation | Target Use Case |
| :--- | :--- | :--- | :--- | :--- |
| **HOT** | `orchestrator/ha.py` | Fencing old primary + promoting streaming standby + failback rejoin | In-place HA cluster | Primary node crash / HA failover |
| **WARM (PITR)** | `orchestrator/pitr.py` | Base backup restore + WAL (`recovery.signal`) or `mysqlbinlog` replay to UTC timestamp/pos | Isolated container (`5540+` / `3320+`) | Accidental `DROP TABLE` / logical corruption |
| **COLD** | `orchestrator/cold.py` | Fresh container + dedicated Docker volume (`pgswitch-cold-vol-*`) + schema/row validation | Isolated container + volume (`5640+` / `3420+`) | Region DR / audit clone / compliance testing |

### A. HOT Failover & Fencing (`orchestrator/ha.py`)
1. **Preflight Check (`POST /api/recover/plan`)**: Inspects primary/standby reachability, `pg_is_in_recovery()`, receive/replay LSNs, byte/time replication lag, and split-brain risk.
2. **State Machine**: Enforces valid transitions (`HEALTHY -> FENCING_IN_PROGRESS -> PRIMARY_FENCED -> STANDBY_VALIDATING -> PROMOTION_IN_PROGRESS -> PROMOTED -> REJOIN_REQUIRED`).
3. **Primary Fencing Before Promotion**: Fences the active primary container before promoting the standby so two writable primaries cannot exist simultaneously.
4. **Failback Rejoin (`POST /api/ha/failback`)**: Safely rewinds/rebuilds the fenced primary and rejoins it as a read-only streaming standby.
5. **Lag Guardrail**: Blocks failover when lag exceeds `MAX_ACCEPTABLE_LAG_BYTES` / `MAX_ACCEPTABLE_LAG_SEC` unless `allow_data_loss=true` is explicitly authorized.

### B. WARM Point-in-Time Recovery (`orchestrator/pitr.py`)
- **PostgreSQL 16 WAL PITR**:
  1. Captures physical base backup via `pg_basebackup -Ft -z -X fetch`, reads `backup_manifest` (Start/Stop LSN, Timeline ID), triggers `pg_switch_wal()`, and uploads to MinIO `full-backups`.
  2. `sync_pg_wal_archive()` uploads archived WAL segments to MinIO `wal-logs` and verifies sequence continuity (`_check_wal_continuity`).
  3. `execute_pg_pitr()` validates SHA-256, starts an isolated `postgres:16` container (`pgswitch-pitr-pg-*`, ports `5540+`), writes `recovery.signal` + `recovery_target_time`, replays WALs, promotes, and validates tables/rows without touching production.
- **MySQL 8.0 Binlog PITR**:
  1. Captures coordinated dump via `mysqldump --single-transaction --flush-logs --source-data=2 --set-gtid-purged=OFF` with `binlog_file` & `binlog_pos`.
  2. `sync_mysql_binlogs()` uploads `mysql-bin.*` to MinIO `binlogs` and checks sequence continuity.
  3. `execute_mysql_pitr()` builds/uses `pgswitch-mysql-tools:8.0`, starts an isolated `mysql:8.0` container (`pgswitch-pitr-my-*`, ports `3320+`, `--skip-log-bin`), restores the base dump, and replays ordered binlogs via `mysqlbinlog --skip-gtids` (`--start-position`, `--stop-datetime`, optional `--stop-position`).

### C. Independent COLD Disaster Recovery (`orchestrator/cold.py`)
1. **5-Factor Readiness Score (`/api/cold/readiness/{db_id}`)**: Evaluates `latest_verified_backup` (30 pts), `backup_age` (20 pts), `backup_integrity` (20 pts), `storage_availability` (15 pts), and `verification_history` (15 pts).
2. **Isolated Provisioning**: Validates SHA-256 checksum, creates a dedicated Docker named volume (`pgswitch-cold-vol-*`) and isolated container (`pgswitch-cold-pg-*` on `5640+` / `pgswitch-cold-my-*` on `3420+`), restores data, runs `SELECT 1` + table/row count validation, and records the environment in SQLite.
3. **Safe Cleanup**: `POST /api/cold/environments/{env_id}/cleanup` removes only the targeted `pgswitch-cold-*` container and `pgswitch-cold-vol-*` volume.

---

## 6. Quick Start & Running Tests

### Start the Platform (WSL / Linux)
```bash
cd /mnt/c/Users/Administrator/Desktop/Hackathon/opstree-hackathon/pgswitch
./start-platform.sh
```
Or, if the Docker sandbox containers are already up:
```bash
cd /mnt/c/Users/Administrator/Desktop/Hackathon/opstree-hackathon/pgswitch
source ~/.pgswitch-venv/bin/activate
uvicorn orchestrator.main:app --host 0.0.0.0 --port 8000
```
Open **`http://localhost:8000`** in your browser. The dashboard defaults to **Vintage Paper Light** and includes a **Paper Dark / Paper Light** toggle in the top bar.

### Run Automated Integration Test Suites
```bash
cd /mnt/c/Users/Administrator/Desktop/Hackathon/opstree-hackathon/pgswitch
source ~/.pgswitch-venv/bin/activate
python -m unittest -v tests/test_cold_dr.py   # 6/6 tests
python -m unittest -v tests/test_hot_ha.py    # 6/6 tests
python -m unittest -v tests/test_pitr.py      # 5/5 tests
```

---

## 7. REST API Reference

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Orchestrator & MinIO S3 connectivity status |
| `GET` | `/api/databases` | Live PG16 HA + MySQL 8 status, KPIs, and COLD readiness |
| `GET` | `/api/backups` | List cataloged backups (optional `?db_id=`) |
| `POST` | `/api/backups/trigger` | Capture `auto` (COLD) or `pitr` (WARM) backup |
| `POST` | `/api/backups/{backup_id}/verify` | Sandbox restore verification & assurance score |
| `GET` | `/api/logs/timeline` | Synced PG WAL segments, MySQL binlogs, and DR events |
| `POST` | `/api/recover/plan` | Non-destructive dry-run plan & blocker validation |
| `POST` | `/api/recover` | Execute `HOT`, `WARM` (PITR), or `COLD` recovery |
| `GET` | `/api/recover/history` | Recovery audit log with measured RTO (ms) & validation report |
| `POST` | `/api/recover/cleanup/{container_name}` | Remove isolated `pgswitch-pitr-*` container |
| `GET` | `/api/ha/status` | Live LSN replication health & HA fencing audit trail |
| `POST` | `/api/ha/failback` | Safely rejoin fenced primary as read-only standby |
| `GET` | `/api/cold/readiness/{db_id}` | 5-factor COLD DR readiness breakdown |
| `GET` | `/api/cold/environments` | List independent COLD DR environments |
| `POST` | `/api/cold/environments/{env_id}/cleanup` | Remove COLD container & dedicated volume |
| `POST` | `/api/advisor/recommend` | Strategy Advisor (`HOT` / `WARM` / `COLD`) by incident & SLA |
| `POST` | `/api/chaos/simulate` & `/api/chaos/reset` | Guarded lab fault simulation & sandbox reset |

---

## 8. Known Limitations & Security Scope

- **Local Hackathon Lab Scope**: FastAPI endpoints do not enforce user authentication and `CORSMiddleware` allows `*`. Add RBAC/authentication and restrict CORS origins before exposing outside localhost.
- **Container Fencing vs. Hardware STONITH**: HOT failover fences Docker containers locally (`docker stop` / isolation); production clusters require hardware IPMI/STONITH or cloud-API fencing.
- **Timeline Sync Latency**: `GET /api/logs/timeline` syncs WAL/binlog files from containers on demand (~5.5s observed in lab); frontend polling guards (`isPolling` + snapshot diffing) prevent overlapping requests.
- **In-Memory Auto-Backup Policy**: `AUTO_POLICY` (`60s` interval) resets to `OFF` when the FastAPI process restarts.

---

## 9. License

Licensed under the MIT License — see [LICENSE](LICENSE).
