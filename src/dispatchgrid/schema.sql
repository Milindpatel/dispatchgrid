-- dispatchgrid schema (idempotent; applied at startup)

CREATE TABLE IF NOT EXISTS drivers (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    vehicle     TEXT NOT NULL CHECK (vehicle IN ('bike', 'car', 'van')),
    status      TEXT NOT NULL DEFAULT 'offline' CHECK (status IN ('offline', 'available', 'busy')),
    lat         DOUBLE PRECISION,
    lon         DOUBLE PRECISION,
    cell5       TEXT,
    seen_at     TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS drivers_available_cell ON drivers (cell5) WHERE status = 'available';

CREATE TABLE IF NOT EXISTS orders (
    id               UUID PRIMARY KEY,
    idempotency_key  TEXT UNIQUE,
    status           TEXT NOT NULL CHECK (status IN ('pending','assigned','picked_up','delivered','cancelled','expired')),
    size             TEXT NOT NULL CHECK (size IN ('small','medium','large')),
    pickup_lat       DOUBLE PRECISION NOT NULL,
    pickup_lon       DOUBLE PRECISION NOT NULL,
    pickup_cell5     TEXT NOT NULL,
    dropoff_lat      DOUBLE PRECISION NOT NULL,
    dropoff_lon      DOUBLE PRECISION NOT NULL,
    price_cents      INTEGER NOT NULL CHECK (price_cents > 0),
    surge            NUMERIC(4,2) NOT NULL,
    driver_id        TEXT REFERENCES drivers(id),
    pickup_eta_s     DOUBLE PRECISION,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    assigned_at      TIMESTAMPTZ,
    picked_up_at     TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS orders_pending ON orders (created_at) WHERE status = 'pending';
-- A driver can hold at most one active job: enforced by the database, not just the app.
CREATE UNIQUE INDEX IF NOT EXISTS orders_one_active_job_per_driver
    ON orders (driver_id) WHERE status IN ('assigned', 'picked_up');

CREATE TABLE IF NOT EXISTS order_rejections (
    order_id   UUID NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    driver_id  TEXT NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (order_id, driver_id)
);

CREATE TABLE IF NOT EXISTS surge_cells (
    cell        TEXT PRIMARY KEY,
    ewma_ratio  DOUBLE PRECISION NOT NULL,
    multiplier  NUMERIC(4,2) NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dispatch_runs (
    id               BIGSERIAL PRIMARY KEY,
    at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    strategy         TEXT NOT NULL,
    pending          INTEGER NOT NULL,
    candidates       INTEGER NOT NULL,
    candidate_pairs  INTEGER NOT NULL,
    assigned         INTEGER NOT NULL,
    expired          INTEGER NOT NULL,
    mean_eta_s       DOUBLE PRECISION,
    duration_ms      DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id         BIGSERIAL PRIMARY KEY,
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind       TEXT NOT NULL,
    order_id   UUID,
    driver_id  TEXT,
    data       JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS events_order ON events (order_id, id);
