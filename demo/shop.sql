-- Fake data. Every fourth user is inactive, but many of those still have orders.
CREATE TABLE users (
    id int PRIMARY KEY,
    email text NOT NULL UNIQUE,
    phone text,
    active boolean NOT NULL
);
CREATE TABLE products (
    id int PRIMARY KEY,
    name text NOT NULL,
    price numeric(10, 2) NOT NULL
);
CREATE TABLE orders (
    id int PRIMARY KEY,
    user_id int NOT NULL REFERENCES users ON DELETE CASCADE,
    product_id int NOT NULL REFERENCES products,
    created_at timestamptz NOT NULL
);
CREATE TABLE payments (
    id int PRIMARY KEY,
    order_id int NOT NULL REFERENCES orders ON DELETE CASCADE,
    amount numeric(10, 2) NOT NULL
);
CREATE INDEX ON orders (user_id);
CREATE INDEX ON payments (order_id);

INSERT INTO users SELECT i, 'user' || i || '@example.com', '555-' || i, i % 4 <> 0 FROM generate_series(1, 1000) i;
INSERT INTO products SELECT i, 'Product ' || i, i * 5 FROM generate_series(1, 50) i;
INSERT INTO orders SELECT i, i % 1000 + 1, i % 50 + 1, now() - i * interval '1 hour' FROM generate_series(1, 3000) i;
INSERT INTO payments SELECT i, i, (i % 50 + 1) * 5 FROM generate_series(1, 3000) i;
