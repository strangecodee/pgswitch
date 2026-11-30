#!/bin/bash
set -euo pipefail

PGDATA="${PGDATA:-/var/lib/postgresql/data}"
PGPRIMARY_HOST="${PGPRIMARY_HOST:-pg-primary}"
PGPRIMARY_PORT="${PGPRIMARY_PORT:-5432}"
REPL_USER="${REPL_USER:-replicator}"
REPL_PASS="${REPL_PASS:-replicator_pass}"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
    echo "[init-standby] Waiting for primary at ${PGPRIMARY_HOST}:${PGPRIMARY_PORT}..."
    until pg_isready -h "$PGPRIMARY_HOST" -p "$PGPRIMARY_PORT" -U "$REPL_USER" >/dev/null 2>&1; do
        sleep 1
    done

    echo "[init-standby] Running pg_basebackup from ${PGPRIMARY_HOST}:${PGPRIMARY_PORT}..."
    mkdir -p "$PGDATA"
    rm -rf "${PGDATA:?}"/*

    PGPASSWORD="$REPL_PASS" pg_basebackup \
        -h "$PGPRIMARY_HOST" \
        -p "$PGPRIMARY_PORT" \
        -U "$REPL_USER" \
        -D "$PGDATA" \
        -Fp \
        -Xs \
        -P \
        -R

    chown -R postgres:postgres "$PGDATA"
    chmod 0700 "$PGDATA"
    echo "[init-standby] Base backup complete. Standby signal configured."
else
    echo "[init-standby] Existing PGDATA detected; skipping pg_basebackup."
fi

exec docker-entrypoint.sh postgres -c hot_standby=on -c listen_addresses='*'

