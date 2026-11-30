CREATE DATABASE IF NOT EXISTS orders_db;
USE orders_db;

CREATE TABLE IF NOT EXISTS customers (
    id INT AUTO_INCREMENT PRIMARY KEY,
    full_name VARCHAR(120) NOT NULL,
    email VARCHAR(160) NOT NULL UNIQUE,
    region VARCHAR(64) DEFAULT 'ap-south-1',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    customer_id INT NOT NULL,
    order_ref VARCHAR(64) NOT NULL UNIQUE,
    total_usd DECIMAL(10,2) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'confirmed',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (customer_id) REFERENCES customers(id)
);

CREATE TABLE IF NOT EXISTS transactions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    order_id INT NOT NULL,
    gateway VARCHAR(32) NOT NULL,
    amount_usd DECIMAL(10,2) NOT NULL,
    settled TINYINT(1) DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (order_id) REFERENCES orders(id)
);

INSERT IGNORE INTO customers (id, full_name, email, region) VALUES
    (1, 'Vikram Patel', 'vikram@acme.io', 'ap-south-1'),
    (2, 'Sneha Kulkarni', 'sneha@acme.io', 'us-east-1'),
    (3, 'Kabir Mehta', 'kabir@acme.io', 'eu-west-1');

INSERT IGNORE INTO orders (id, customer_id, order_ref, total_usd, status) VALUES
    (1, 1, 'ORD-9001', 1250.00, 'confirmed'),
    (2, 2, 'ORD-9002', 420.50, 'shipped'),
    (3, 3, 'ORD-9003', 89.99, 'confirmed');

INSERT IGNORE INTO transactions (id, order_id, gateway, amount_usd, settled) VALUES
    (1, 1, 'stripe', 1250.00, 1),
    (2, 2, 'razorpay', 420.50, 1),
    (3, 3, 'stripe', 89.99, 1);

