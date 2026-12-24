# dispatchgrid

[![CI](https://github.com/Milindpatel/dispatchgrid/actions/workflows/ci.yml/badge.svg)](https://github.com/Milindpatel/dispatchgrid/actions/workflows/ci.yml)

**dispatchgrid** is a courier and ride dispatch engine for a delivery marketplace, with the kind of guarantees a real one needs. Pending orders are collected into short batches. Each batch is matched against nearby, capable drivers using a geohash candidate search and a **from-scratch Hungarian (Kuhn-Munkres) solver**, so orders get globally optimal assignments instead of greedy "nearest driver wins". Per-cell **surge pricing** is smoothed with an EWMA and hysteresis. Prices are locked with **HMAC-signed, expiring quote tokens**. All state lives in PostgreSQL, and a dispatcher that is safe to run on any number of replicas guarantees that a driver is never double-booked. A seeded city simulator acts as an evaluation harness, and CI uses it to check that the optimal matcher beats greedy.

On the default simulated city (70 couriers, 4 orders/min, 1 hour, seed 7), switching from greedy to batch-optimal matching gives these results:

| metric | greedy | optimal | change |
|---|---:|---:|---:|
| mean customer wait to pickup | 1002 s | 713 s | **−29%** |
| p90 wait | 1661 s | 1220 s | **−27%** |
| mean pickup ETA at assignment | 676 s | 472 s | **−30%** |
| orders delivered | 154 | 183 | **+19%** |
| orders expired (unserved after 15 min) | 39 | 31 | −21% |

Reproduce with `python -m dispatchgrid simulate`.

## Features

- **Exact k-nearest candidate search** over a hand-written geohash codec (encode/decode/neighbours, antimeridian-safe). Rings expand only until the k-th best distance is proven, and tests check the results against brute force.
- **Global batch assignment**: a rectangular Hungarian solver handles forbidden pairs. It first maximises the number of orders served, then minimises total pickup ETA. The problem is split into connected components so city-scale batches stay cheap.
- **Fairness under scarcity**: an ageing credit lets long-waiting orders win contested drivers.
- **Hard constraints**: vehicle capability (bike / car / van × small / medium / large), maximum pickup radius, stale-heartbeat filtering, and per-order driver exclusions after a rejection.
- **Surge pricing per geohash-5 cell** (~4.9 × 3.5 km): an EWMA of unmet demand over idle supply, quantised steps, a rate limit on each change, hysteresis against flicker, a cap, and decay back to ×1.0.
- **Signed quotes**: the price the customer saw (including surge) is bound into an HMAC-SHA256 token with an expiry. A tampered, expired or mismatched token is rejected.
- **Idempotent order placement** via an `Idempotency-Key` header. A replay returns the original order. Reusing a key with a different request returns 409.
- **Explicit state machines** for orders (`pending → assigned → picked_up → delivered`, plus reject/cancel/expire) and drivers (`offline ⇄ available ⇄ busy`). They are validated under row locks, and an invalid transition returns 409.
- **Safe on many replicas**: each tick takes a transaction-scoped advisory lock (`pg_try_advisory_xact_lock`), candidates are read with `FOR UPDATE SKIP LOCKED`, and a **partial unique index** enforces one active job per driver in the database itself.
- **Event log and live feed**: every transition is appended to `events`. Committed events fan out over a WebSocket (`/v1/live`) with bounded per-subscriber queues.
- **Live dashboard** at `/`: a canvas map showing drivers, job lines, waiting orders and surge cells, plus KPIs and the event stream. `DEMO_MODE` drives it with simulated couriers and customers through the real service layer.
- **Ops endpoints**: `POST /v1/dispatch/tick`, `GET /v1/dispatch/runs` (per-tick stats and solver latency), `GET /v1/surge`, `GET /v1/snapshot`.

## Architecture

```mermaid
flowchart LR
    subgraph Clients
      C[Customer app] -->|POST /v1/quotes<br/>POST /v1/orders| API
      D[Driver app] -->|location heartbeats<br/>status, pickup, deliver, reject| API
      UI[Dashboard] <-->|WebSocket /v1/live| API
    end

    subgraph dispatchgrid["dispatchgrid (FastAPI, N replicas)"]
      API[HTTP API + validation] --> SVC[DispatchService<br/>state machines, row locks]
      SVC --> PR[pricing<br/>fare + HMAC quote tokens]
      LOOP[dispatch loop<br/>every DISPATCH_INTERVAL_S] --> TICK
      SVC --> TICK[tick<br/>advisory-lock leader]
      TICK --> IDX[geohash index<br/>exact kNN]
      IDX --> HUN[Hungarian solver<br/>per component]
      TICK --> SRG[surge engine<br/>EWMA + hysteresis]
      SVC --> BUS[broadcaster<br/>post-commit fan-out]
    end

    SVC <--> PG[(PostgreSQL<br/>drivers, orders, rejections,<br/>surge_cells, dispatch_runs, events)]
    TICK <--> PG
    SIM[simulate.py<br/>seeded city eval] -.uses.-> IDX
    SIM -.uses.-> HUN
    SIM -.uses.-> SRG
```

**One dispatch tick, inside a single transaction:**

1. `pg_try_advisory_xact_lock`: if another replica is already ticking, return `skipped` straight away instead of queueing behind it.
2. Expire pending orders older than `ORDER_TTL_S`.
3. Lock up to `BATCH_MAX` pending orders (`FOR UPDATE SKIP LOCKED`).
4. Load available, non-stale drivers in the 3×3 geohash-5 neighbourhood of those pickups (`FOR UPDATE SKIP LOCKED`). This uses a partial index on `cell5 WHERE status = 'available'`.
5. Build sparse edges through the in-memory geohash index, applying capability, radius and rejection filters. Cost = pickup ETA − ageing credit.
6. Solve each connected component with the Hungarian algorithm, then write the assignments and mark the drivers busy.
7. Step the surge cells with the unmet demand and idle supply left after matching.
8. Record a `dispatch_runs` row and the events, then commit, then publish to WebSocket subscribers.

## Tech stack

Python 3.12+ · FastAPI · Pydantic v2 · psycopg 3 (async) + psycopg-pool · PostgreSQL 16/17 · vanilla JS canvas dashboard · pytest + pytest-asyncio + httpx · ruff · mypy `--strict` · Docker / docker compose · GitHub Actions.

No external API keys are needed. The geospatial maths, the assignment solver and the surge model use only the standard library.

## Quick start

With Docker:

```bash
cp .env.example .env            # set QUOTE_SECRET
docker compose up --build
open http://localhost:8000      # live dashboard (DEMO_MODE=true)
```

Locally against your own PostgreSQL:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
createdb dispatch               # or: psql -c 'CREATE DATABASE dispatch'
export DATABASE_URL=postgresql://postgres:postgres@localhost:5432/dispatch
export QUOTE_SECRET=$(python -c "import secrets;print(secrets.token_urlsafe(32))")
DEMO_MODE=true python -m dispatchgrid serve --port 8000
```

Try the API by hand:

```bash
curl -s localhost:8000/v1/drivers -H 'content-type: application/json' \
  -d '{"id":"alice","name":"Alice","vehicle":"car"}'
curl -s localhost:8000/v1/drivers/alice/location -H 'content-type: application/json' -d '{"lat":43.651,"lon":-79.381}'
curl -s localhost:8000/v1/drivers/alice/status   -H 'content-type: application/json' -d '{"status":"available"}'

TOKEN=$(curl -s localhost:8000/v1/quotes -H 'content-type: application/json' \
  -d '{"pickup":{"lat":43.65,"lon":-79.38},"dropoff":{"lat":43.67,"lon":-79.40},"size":"small"}' | jq -r .quote_token)
curl -s localhost:8000/v1/orders -H 'content-type: application/json' -H 'Idempotency-Key: demo-1' \
  -d "{\"quote_token\":\"$TOKEN\"}"
curl -s -X POST localhost:8000/v1/dispatch/tick
```

Run the offline evaluation (no database needed):

```bash
python -m dispatchgrid simulate --drivers 70 --orders-per-min 4 --seed 7
```

## Testing

```bash
ruff check . && ruff format --check .
mypy
pytest -v          # 92 tests; integration tests need PostgreSQL
```

The integration tests use `TEST_DATABASE_URL` (or `DATABASE_URL`), which defaults to `postgresql://postgres:postgres@localhost:5432/dispatch_test`. The database is created if it is missing, and its schema is reset at the start of the session. If PostgreSQL can't be reached, the integration tests are skipped and the unit tests still run.

The tests cover:

- **Property tests against brute force**: the Hungarian solver is checked against exhaustive search on 40 random rectangular matrices with forbidden cells, and the geohash kNN is checked against linear scan.
- **Matching behaviour**: the classic greedy trap, capability, radius and exclusions, ageing-credit priority, and "optimal never worse than greedy".
- **Surge and pricing**: ramp rate and cap, hysteresis, decay, quote tampering, wrong-key and expiry checks.
- **API flows against real PostgreSQL**: the full delivery lifecycle with event history, idempotency replay and conflict, rejection then reassignment, stale drivers, cancel freeing a driver, expiry, surge reaching quotes, and **six concurrent ticks never double-assigning a driver**.
- **Evaluation gate**: on three seeds, optimal must beat greedy on mean pickup ETA and customer wait.

## Design decisions and trade-offs

- **Batching versus immediacy.** Holding orders for a tick (2 s by default) costs a little latency but lets the solver see contention. In the simulation this is where the 27–30% wait improvement comes from. The interval can be tuned per city.
- **Hungarian instead of min-cost flow or an LP.** Each tick is a pure bipartite assignment, so O(n²m) per component is fast. Splitting into components keeps n small in practice (single-digit milliseconds in the demo). Forbidden pairs become a penalty larger than any feasible total, which gives "serve as many as possible, then cheapest" from one solve.
- **Stateless replicas.** The geohash index is rebuilt per tick from PostgreSQL rather than kept as shared in-memory state. This costs one indexed query per tick, but any replica can dispatch and nothing needs warming after a failover. Redis GEO would be the next step at much higher heartbeat volumes; see the roadmap.
- **Advisory lock plus `SKIP LOCKED` plus a partial unique index.** These are three layers on purpose. The advisory lock stops duplicate work. `SKIP LOCKED` means a driver whose row is mid-update never stalls the batch. The unique index makes double-booking impossible even if the application logic is wrong.
- **ETA model.** Great-circle distance × 1.35 detour factor ÷ vehicle speed. It is simple and deterministic. A real deployment would plug in a routing engine (OSRM/Valhalla); the matcher only needs a cost function.
- **Surge uses unmet demand after matching**, not raw demand. A cell full of orders that all got drivers shouldn't surge. Hysteresis and a per-tick change cap trade responsiveness for price stability.
- **Quote tokens instead of a quotes table.** A stateless HMAC means no write per quote, and price integrity is preserved. The trade-off is that a quote can't be revoked early, which is why the TTL is short (120 s).

## Roadmap

- Driver offer/accept flow with timeouts, instead of auto-accept.
- Multi-stop batching (pooling two small orders on one route) by extending the cost model to insertion cost.
- Redis GEO / streams for very high-frequency location heartbeats, with PostgreSQL kept as the system of record.
- A pluggable routing-engine ETA provider (OSRM) with a cache by geohash pair.
- Prometheus metrics for tick latency, match rate and surge distribution.
- Demand-elasticity in the simulator, so surge effects on conversion can be evaluated.

## License

MIT © Milind Patel
