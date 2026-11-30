#!/bin/bash
set -euo pipefail

REPL_USER="${REPL_USER:-replicator}"
REPL_PASS="${REPL_PASS:-replicator_pass}"

echo "[init-primary] Configuring replication role '$REPL_USER' and seeding ecommerce_db..."
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    DO \$\$
    BEGIN
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '${REPL_USER}') THEN
            CREATE ROLE ${REPL_USER} WITH REPLICATION LOGIN PASSWORD '${REPL_PASS}';
        END IF;
    END
    \$\$;

    SELECT 'CREATE DATABASE ecommerce_db'
    WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'ecommerce_db')\gexec
EOSQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "ecommerce_db" <<-EOSQL
    CREATE TABLE IF NOT EXISTS customers (
        id SERIAL PRIMARY KEY,
        name VARCHAR(120) NOT NULL,
        email VARCHAR(160) UNIQUE NOT NULL,
        tier VARCHAR(32) DEFAULT 'standard',
        created_at TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS products (
        id SERIAL PRIMARY KEY,
        sku VARCHAR(64) UNIQUE NOT NULL,
        name VARCHAR(160) NOT NULL,
        price NUMERIC(10,2) NOT NULL,
        stock INT NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS orders (
        id SERIAL PRIMARY KEY,
        customer_id INT REFERENCES customers(id),
        total_amount NUMERIC(10,2) NOT NULL,
        status VARCHAR(32) NOT NULL DEFAULT 'paid',
        created_at TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS transactions (
        id SERIAL PRIMARY KEY,
        order_id INT REFERENCES orders(id),
        payment_ref VARCHAR(64) NOT NULL,
        amount NUMERIC(10,2) NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );

    INSERT INTO customers (name, email, tier) VALUES
        ('Aarav Sharma', 'aarav@example.com', 'enterprise'),
        ('Priya Nair', 'priya@example.com', 'pro'),
        ('Rohan Verma', 'rohan@example.com', 'standard'),
        ('Meera Iyer', 'meera@example.com', 'enterprise')
    ON CONFLICT (email) DO NOTHING;

    INSERT INTO products (sku, name, price, stock) VALUES
        ('SKU-1001', 'Cloud NVMe Storage Pack', 199.00, 120),
        ('SKU-1002', 'HA Cluster License', 499.00, 45),
        ('SKU-1003', 'DR Snapshot Addon', 99.00, 300)
    ON CONFLICT (sku) DO NOTHING;

    INSERT INTO orders (customer_id, total_amount, status)
    SELECT c.id, v.amt, v.st
    FROM (VALUES
        ('aarav@example.com', 698.00, 'completed'),
        ('priya@example.com', 199.00, 'completed'),
        ('rohan@example.com', 99.00, 'pending'),
        ('meera@example.com', 499.00, 'completed')
    ) AS v(email, amt, st)
    JOIN customers c ON c.email = v.email
    WHERE NOT EXISTS (SELECT 1 FROM orders);

    INSERT INTO transactions (order_id, payment_ref, amount)
    SELECT o.id, 'TXN-' || o.id || '-PG', o.total_amount
    FROM orders o
    WHERE NOT EXISTS (SELECT 1 FROM transactions);
EOSQL

echo "[init-primary] Updating pg_hba.conf for replication..."
{
    echo "host replication ${REPL_USER} 0.0.0.0/0 scram-sha-256"
    echo "host all all 0.0.0.0/0 scram-sha-256"
} >> "$PGDATA/pg_hba.conf"

pg_ctl -D "$PGDATA" reload
echo "[init-primary] Primary initialization complete."
