"""Configuration settings for the pgSwitch Backup & DR Orchestrator."""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
ORCHESTRATOR_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "frontend"
DATA_DIR = ORCHESTRATOR_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

SQLITE_PATH = Path(os.getenv("PGSWITCH_CATALOG_DB", str(DATA_DIR / "catalog.db")))
LOCAL_S3_DIR = DATA_DIR / "local_s3"
LOCAL_S3_DIR.mkdir(parents=True, exist_ok=True)

# PostgreSQL Cluster
PG_PRIMARY_HOST = os.getenv("PG_PRIMARY_HOST", "127.0.0.1")
PG_PRIMARY_PORT = int(os.getenv("PG_PRIMARY_PORT", "5432"))
PG_STANDBY_HOST = os.getenv("PG_STANDBY_HOST", "127.0.0.1")
PG_STANDBY_PORT = int(os.getenv("PG_STANDBY_PORT", "5433"))
PG_USER = os.getenv("PG_USER", "postgres")
PG_PASSWORD = os.getenv("PG_PASSWORD", "postgres")
PG_DB = os.getenv("PG_DB", "ecommerce_db")

# MySQL Production
MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
MYSQL_USER = os.getenv("MYSQL_USER", "root")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "mysqlpass")
MYSQL_DB = os.getenv("MYSQL_DB", "orders_db")

# Docker Container Names
PG_PRIMARY_CONTAINER = os.getenv("PG_PRIMARY_CONTAINER", "pgswitch-primary")
PG_STANDBY_CONTAINER = os.getenv("PG_STANDBY_CONTAINER", "pgswitch-standby")
MYSQL_CONTAINER = os.getenv("MYSQL_CONTAINER", "pgswitch-mysql")

# MinIO S3 Storage
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://127.0.0.1:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKETS = ("full-backups", "wal-logs", "binlogs")

# PITR & Isolated Recovery Settings
DOCKER_NETWORK = os.getenv("PGSWITCH_DOCKER_NETWORK", "sandbox_pgswitch-net")
PG_PITR_PORT_START = int(os.getenv("PG_PITR_PORT_START", "5540"))
MYSQL_PITR_PORT_START = int(os.getenv("MYSQL_PITR_PORT_START", "3320"))
PITR_COMMAND_TIMEOUT = int(os.getenv("PITR_COMMAND_TIMEOUT", "120"))

# HOT Failover Safety Thresholds
REPL_USER = os.getenv("REPL_USER", "replicator")
REPL_PASS = os.getenv("REPL_PASS", "replicator_pass")
MAX_ACCEPTABLE_LAG_BYTES = int(os.getenv("PGSWITCH_MAX_LAG_BYTES", str(16 * 1024 * 1024)))
MAX_ACCEPTABLE_LAG_SEC = float(os.getenv("PGSWITCH_MAX_LAG_SEC", "10.0"))

# Independent COLD DR Settings
PG_COLD_PORT_START = int(os.getenv("PG_COLD_PORT_START", "5640"))
MYSQL_COLD_PORT_START = int(os.getenv("MYSQL_COLD_PORT_START", "3420"))
COLD_COMMAND_TIMEOUT = int(os.getenv("COLD_COMMAND_TIMEOUT", "120"))

