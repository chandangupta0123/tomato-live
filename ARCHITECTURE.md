# Tomato Live architecture

[Run locally](README.md) · [Live API](https://tomato-live-u1n7.onrender.com/docs) · [Demo and benchmark evidence](WALKTHROUGH.md)

Tomato Live runs FastAPI and an asynchronous dispatch worker in one Python process. The API commits a READY order and its dispatch job together. A separate worker selects a rider after commit. The HTTP request never waits for a rider search.

```mermaid
flowchart TD
    Actors[Customer, restaurant, rider, admin] --> API[FastAPI]
    Provider[Mock payment provider] -->|Signed webhook| API
    API -->|Orders, payments, reviews and pings| DB[(SQLite WAL and R-tree)]
    API -->|READY transaction| Jobs[SQLite jobs table]
    Jobs --> Worker[Async dispatch worker]
    Worker -->|Reserve capacity and create offer| DB
    DB -->|Committed changes| Hub[In-process tracking hub]
    Hub -->|Authenticated SSE| Customer[Customer]
    API --> Support[Support and delay classification]
    Support -->|Tool selection| Model[Gemini or local fallback]
    Support -->|Authorized order lookup| DB
```

## Request boundaries

| Component | Responsibility |
|---|---|
| [main.py](main.py) | JWT roles, ownership, input validation, order transitions, payment verification, offer acceptance and operator sessions |
| [dispatch.py](dispatch.py) | Transactions, R-tree queries, queue scheduling, rider capacity and route planning |
| [tracking.py](tracking.py) | One shared refresh task per watched order, rider notifications and subscriber cleanup |
| [support.py](support.py) | Tool selection, recent timing baselines and responses grounded in order data |
| [studio.html](studio.html) | Same-origin dashboard that exercises the HTTP APIs with synthetic actors |

## Order and payment invariants

1. A customer supplies an Idempotency-Key. A unique customer and key pair identifies the original order. A retry with a different payload returns 409.
2. The payment endpoint verifies HMAC-SHA256 over the timestamp, a dot and the exact body bytes. It checks timestamp freshness, amount and order state. Event IDs and order IDs are unique in the payments table. A replay cannot apply a second payment.
3. Standard orders progress through PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED. Online acceptance requires payment. Customers can cancel while PLACED. The restaurant or admin can cancel through READY. Cancellation removes the queued job and closes open offers.
4. COD creation is confined to the evaluation endpoint. The assigned rider must declare the exact amount to complete cash delivery. A refused order retains its capacity slot until the return is acknowledged. A confirmed unreachable prepaid return creates one mock refund per order. No external funds move.

## Dispatch and concurrency

The worker drains up to eight due jobs in a write transaction. A spatial bounding box narrows candidates, then Haversine distance determines proximity. Riders send pings about every five seconds. A rider silent for 60 seconds, paused by the rating policy or already full cannot receive new work. With at least 20 outstanding jobs and a wait of ten seconds, the default 5 km search expands to 7.5 km.

- **One rider per order.** A partial unique index allows one pending or accepted offer per order. Acceptance checks the rider and deadline, then conditionally updates only an unassigned READY order.
- **Capacity.** Active orders plus unexpired reservations count against capacity. The worker caches occupancy only during the current write transaction. Acceptance rechecks active load and a database trigger enforces the limit.
- **Timeout.** Offers expire after 30 seconds. Late acceptance returns 409 even before cleanup. The job becomes due again and the worker prefers eligible riders who have not tried the order.
- **Quality.** One review per delivered order is allowed from its customer. A new low rating triggers a 24-hour pause if at least three distinct customers rated 1–2 stars and at least half of the latest ten available reviews are low. Open offers are requeued while accepted deliveries continue.

## Tracking and support

Every SSE connection must pass an order access check. Committed changes wake the relevant order or rider feeds. Each subscriber buffers only the latest snapshot. A 15-second reconciliation and an earlier offline check cover quiet periods. Slow clients may miss intermediate states and can reconnect for the current snapshot.

Routes respect pickup before drop-off. Up to three orders use a minimum-distance search. Larger batches use nearest eligible stops until three remain. ETA includes planned stops, a street-distance multiplier and smoothed GPS speed with a 20 km/h fallback. It does not use live road traffic.

The support provider selects an order lookup or delay explanation. The backend checks ownership and reads current facts before composing the response. Provider failures fall back to local routing. Delay classification uses operational signals and, with enough history, recent restaurant preparation and fleet assignment times. These are indicators, not proof of a cause.

## Deployment and failure modes

The [Dockerfile](Dockerfile) runs one Uvicorn process. File-backed SQLite uses WAL, six read connections and one serialized writer. Queue jobs survive process restarts only while the database file survives. The free Render deployment can sleep and lose local data. Demo users can create fresh actors through the evaluation endpoint. Admin sessions are in memory and expire after one hour or restart.

The public grading instance uses synthetic data and the challenge payment fixture. Keep real credentials out of source control. Disable evaluation and replace test credentials before any real deployment.

For multi-host deployment, first migrate the transactional tables and job claims to PostgreSQL with row-level locks. Then add workers and a broker for cross-process tracking notifications. Retain database snapshots for reconnects. The [optional disk configuration](render.persistent.yaml) is inactive.

## Verification

Run `python -m unittest -v` for local tests. Use [verify_live.py](verify_live.py) for an end-to-end check and [simulate.py](simulate.py) for the load test on an isolated evaluation instance. The [walkthrough](WALKTHROUGH.md) records the workload, limitations and measured results. The 2.3.0 Render run completed **300 orders with 100 riders in 62.3 seconds**, with zero duplicate assignments or capacity violations observed by the simulator.
