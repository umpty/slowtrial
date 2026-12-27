CREATE TABLE digits (d INT NOT NULL PRIMARY KEY);
INSERT INTO digits VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9);
CREATE TABLE customers (
    id INT NOT NULL PRIMARY KEY,
    email VARCHAR(190) NOT NULL,
    name VARCHAR(100) NOT NULL,
    phone VARCHAR(20) NOT NULL,
    city VARCHAR(60) NOT NULL,
    points INT NULL,
    created_at DATETIME NOT NULL,
    UNIQUE KEY email (email),
    KEY phone (phone),
    KEY points (points)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_general_ci;
CREATE TABLE orders (
    id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    customer_id INT NOT NULL,
    status VARCHAR(20) NOT NULL,
    total DECIMAL(10, 2) NOT NULL,
    created_at DATETIME NULL,
    shipped_on DATE NULL,
    changed_at TIMESTAMP NULL,
    reference VARCHAR(40) NULL,
    remark TEXT NULL,
    KEY created (created_at),
    KEY shipped (shipped_on),
    KEY changed (changed_at)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_general_ci;
CREATE TABLE codes (
    code VARCHAR(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci NOT NULL PRIMARY KEY,
    text VARCHAR(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci NOT NULL
) ENGINE = InnoDB;
INSERT INTO customers
SELECT n + 1, CONCAT('User', n + 1, '@example.test'), CONCAT('Name ', CRC32(n) % 5000),
    CONCAT('06', LPAD(CRC32(CONCAT('p', n)) % 100000000, 8, '0')),
    ELT(1 + CRC32(CONCAT('c', n)) % 5, 'Utrecht', 'Leiden', 'Breda', 'Assen', 'Venlo'),
    IF(n % 7 = 0, NULL, n % 100), '2024-01-01' + INTERVAL n % 700 DAY
FROM (SELECT a.d + 10 * b.d + 100 * c.d + 1000 * e.d AS n
    FROM digits a, digits b, digits c, digits e) numbers;
INSERT INTO orders (customer_id, status, total, created_at, shipped_on, changed_at, reference)
SELECT IF(CRC32(CONCAT('o', n)) % 2, 1, 1 + CRC32(CONCAT('k', n)) % 10000),
    ELT(1 + (CRC32(CONCAT('s', n)) % 100 >= 90) + (CRC32(CONCAT('s', n)) % 100 >= 98),
        'paid', 'sent', 'open'),
    (CRC32(CONCAT('t', n)) % 100000) / 100,
    IF(n % 50 = 0, NULL, '2025-01-01' + INTERVAL CRC32(CONCAT('d', n)) % 62208000 SECOND),
    IF(n % 40 = 0, NULL, '2025-01-01' + INTERVAL CRC32(CONCAT('e', n)) % 720 DAY),
    IF(n % 30 = 0, NULL, '2025-01-01' + INTERVAL CRC32(CONCAT('f', n)) % 62208000 SECOND),
    IF(n % 10 = 0, NULL, CONCAT('R', CRC32(CONCAT('r', n))))
FROM (SELECT a.d + 10 * b.d + 100 * c.d + 1000 * e.d + 10000 * f.d + 100000 * g.d AS n
    FROM digits a, digits b, digits c, digits e, digits f, digits g WHERE g.d < 2) numbers
ORDER BY n;
INSERT INTO codes VALUES ('paid', 'Paid'), ('sent', 'Sent'), ('open', 'Open');
CREATE TABLE payments (
    id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    customer_id INT NOT NULL,
    amount INT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers (id)
) ENGINE = InnoDB;
INSERT INTO payments (customer_id, amount)
SELECT customer_id, id % 1000 FROM orders WHERE id <= 60000 AND customer_id <= 10000;
CREATE VIEW open_orders AS SELECT * FROM orders WHERE status = 'open';
ANALYZE TABLE customers, orders, codes;
