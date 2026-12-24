# Tomato Live

[Architecture](ARCHITECTURE.md) · [Animated walkthrough, benchmark results and demo script](WALKTHROUGH.md)

[Dispatch studio](https://tomato-live-u1n7.onrender.com/) · [API reference](https://tomato-live-u1n7.onrender.com/docs) · [Health](https://tomato-live-u1n7.onrender.com/health)

FastAPI dispatch backend for a single city. Python 3.12, SQLite WAL with R-tree, a persistent job queue, JWT and server-sent events. The API and worker start together.

## Run

```sh
python -m pip install -r requirements.txt
python -m unittest -v
# Create .env using the settings below
python -m uvicorn main:app --port 8000
```

Open [Swagger UI](http://localhost:8000/docs) or /openapi.json. Check /health for database readiness.

| Environment | Setting |
|---|---|
| WEBHOOK_SECRET | Required. Use the test signing value from the assignment for evaluation only |
| ENABLE_EVAL | true for the simulator and grading. Defaults to false |
| JWT_SECRET | Generate with python -c "import secrets; print(secrets.token_hex(48))". Without it tokens expire on restart |
| GEMINI_API_KEY | Optional Google credential for tool selection |
| GEMINI_MODEL | gemini-3.1-flash-lite |
| DB_PATH | tomato.db on local disk |
| RADIUS_KM | 5 |

Use plain KEY=value lines in .env. Environment variables take precedence. Keep credentials out of Git. The Render Blueprint provisions one free Docker web service. Connect this repository, select New Blueprint, supply the two secret fields and check /health and /docs. Free instances may sleep and lose local data on redeploy or restart. For durable hosting attach a persistent disk, set DB_PATH under its mount and run one instance. Disable evaluation outside grading. Its public fixture endpoint creates identities and the payment key is shared with graders.

## Exercise the contract

1. POST /api/eval/actors with `{"riders":2,"restaurants":1,"customers":1,"near":{"lat":12.97,"lng":77.59},"rider_capacity":2}`. Returned tokens last 24 hours. Use Authorization Bearer with the corresponding token. For ops, with the same configured JWT_SECRET run `python -c "import main; print(main.token('ops','admin'))"` privately.
2. As customer POST /api/orders with Idempotency-Key and `{"restaurant_id":"...","total":12900,"dropoff":{"lat":12.98,"lng":77.60}}`. Amounts are positive integer minor units. Omitted dropoff defaults to the customer position. Identical retries return the same order, changed payloads conflict.
3. POST /api/payments/webhook with `{"id":"evt-1","type":"payment.succeeded","data":{"order_id":"...","amount":12900}}`. See simulate.payment for executable signing. X-Signature is t=unix_seconds,v1=hex HMAC-SHA256 over timestamp, dot and exact body bytes. Five-minute tolerance. Replays, duplicate payments and mismatches return 409. Payment unlocks restaurant acceptance.
4. Restaurant POST /api/orders/{id}/status with `{"status":"ACCEPTED"}` then READY. Customers may cancel PLACED orders. Restaurants and admins may cancel before pickup. Use CANCELLED. Refund processing is out of scope.
5. Riders POST /api/riders/{id}/location with lat and lng every five seconds. GET /api/riders/{id}/offers and POST /api/riders/{id}/offers/{offerId}/accept. Assigned riders post PICKED_UP then DELIVERED. GET /api/riders/{id}/route combines active orders using minimum-distance legal stop sequences for up to three orders, then nearest eligible stops for larger batches until three remain.
6. Customers GET /api/orders/{id} or stream snapshots using the command below. SSE shares a feed per order and refreshes after committed changes, with a 15-second safety refresh and heartbeat comments. Reconnect for current state. Short intermediate states may coalesce. ETA follows the assigned route, including other stops, with 90 seconds per pickup and 45 per handoff. Distance uses a 1.18 street factor. Recent GPS speeds over 2�30 second intervals are smoothed and bounded to 6�45 km/h, discarding jumps over 75 km/h. After 120 seconds without usable samples it defaults to 20 km/h. This estimates slowdowns without a live road traffic feed. A stale signal suppresses ETA.

```sh
curl -N -H "Authorization: Bearer $TOKEN" "$BASE_URL/api/orders/$ORDER_ID/track"
```

POST /api/support/ask with `{"order_id":"...","question":"Why is it late?"}`. Gemini receives the question and chooses get_order or explain_delay. The server enforces ownership, reads current facts and renders the answer. Missing credentials, provider errors or a 20 calls/minute budget switch to local routing. Inspect provider and tool in the response. GET /api/admin/delays classifies up to 500 oldest active records using payment, preparation, assignment, pickup, signal and transit evidence. These are operational indicators, not confirmed root causes. Support allows 30 requests per identity per minute and fixtures 60 per source address. API errors use `{"error":{"code":409,"message":"..."}}`.

## Walkthrough

- READY and the queue row commit together. The independent worker polls every 150 ms, claims up to eight due jobs per write transaction and reschedules misses after a second. Restarting with the same file recovers pending work.
- SQLite BEGIN IMMEDIATE serializes writers. A partial unique index protects each order. Both active orders and unexpired reservations consume capacity. Acceptance checks owner, clock, online state and load before a conditional assignment and queue deletion in one transaction.
- A late accept returns 409 even before cleanup runs. At 30 seconds the worker expires the offer and prioritizes untried riders, then least recently offered. A lone rider may receive a new offer with a new ID.
- Only the latest position is retained. R-tree bounding boxes narrow candidates before Haversine ranking. Riders silent for 60 seconds are excluded. With at least 20 outstanding jobs, orders waiting ten seconds expand to 1.5 times the base radius.
- A shared connection and short locked transactions keep the single-node design simple. Hot zones, large queues and many concurrent SSE readers can saturate it. For horizontal scale move positions to Redis GEO, reservations and jobs to PostgreSQL with row locks, and publish committed changes to streaming gateways.

## Load test

Use a clean isolated instance. Export WEBHOOK_SECRET in the simulator shell and optionally BASE_URL (default http://127.0.0.1:8000). Run `python simulate.py` for 200 orders or `python simulate.py 300` for the larger workload. One hundred moving riders poll, accept, pick up and deliver. The client checks ownership, duplicate assignment and capacity and fails on timeout. Use a fresh database per run to avoid dispatch to idle fixtures from earlier tests.

## Dispatch studio

Open / on localhost or HTTPS and press Run delivery. Use an isolated evaluation instance with ENABLE_EVAL=true and WEBHOOK_SECRET=whsec_aiopen_r2_test. The browser signs only with this public challenge fixture. Never use this configuration for real transactions. The demo writes real test records, moves a simulated rider at accelerated speed and consumes authenticated SSE. The diagram interpolates longitude along the test route. Expand activity rows for JSON. Tokens are redacted. Fleet metrics refresh every four seconds via GET /api/eval/metrics. Expand Dispatch performance & delays to see timing metrics. Delay counts appear automatically.

For a disposable local demo in PowerShell after installing requirements:

~~~powershell
$env:ENABLE_EVAL="true"
$env:WEBHOOK_SECRET="whsec_aiopen_r2_test"
$env:DB_PATH=":memory:"
python -m uvicorn main:app --port 8731
~~~

Open http://127.0.0.1:8731/ or run node smoke.cjs (Node 24, simulated DOM, live HTTP). Use a fresh server for load tests so unrelated riders cannot capture offers. Run python benchmark.py for an isolated in-memory ASGI check. For HTTP use python simulate.py 300 with BASE_URL set to the server origin and the matching WEBHOOK_SECRET. Neither check measures public network latency or disk durability.

A database trigger checks capacity again on assignment and status updates. The worker still reserves slots for pending offers. SQLite serializes writes and file-backed deployments use six query-only WAL readers alongside one serialized writer. For larger fleets measure lock waits and SSE polling load before scaling out. Use persistent storage for deployments that must survive restarts.

## Doorstep exceptions

Choose a scenario in Dispatch studio. ONLINE remains the default and requires a verified payment before acceptance. Standard POST /api/orders rejects COD. POST /api/eval/cod-orders requires ENABLE_EVAL=true and can be disabled with ENABLE_COD_DEMO=false. These isolated demo orders skip online payment and reject provider webhooks. The rider must record the exact integer total with COLLECT_COD to complete a cash handoff. This records a rider declaration, not independent evidence of cash.

POST /api/orders/{id}/delivery accepts an action object during PICKED_UP. GET on the same URL returns the authorized event history. Order reads and SSE expose issue, attempts, deadline (Unix seconds) and payment_status. ETA pauses during exceptions.

| Action | Actor and effect |
|---|---|
| UNREACHABLE | Assigned rider within 200 m reports no contact. Customer has 300 seconds to reply with AVAILABLE. |
| ADDRESS_UNCLEAR | Assigned rider within 1 km requests a corrected pin. Customer may UPDATE_PIN once within 300 seconds with a pin object containing lat and lng, within 1 km of the original. |
| START_RETURN | Rider or admin after the deadline. Explicit action required. Route changes to the restaurant. |
| REFUSE_COD | Customer or assigned rider at arrival. Starts a return without recording payment. |
| RECEIVE_RETURN | Owning restaurant or admin acknowledges the return. Releases capacity, closes as CANCELLED and marks unpaid cash VOID or prepaid REFUNDED for missed contact. Other prepaid cancellations remain REFUND_REVIEW. A unique mock refund entry credits the full amount once per order. No external funds move. The paid flag records the original payment. |
| COLLECT_COD | Assigned rider within 200 m supplies amount equal to total. Payment and delivery commit together. |

Arrival checks use a rider ping under 60 seconds old. The API records failed contact reports and does not infer whether a device is switched off. No SMS, call or external refund is sent. The phone-off scenario sets demo_timeout=true at creation in evaluation mode only, simulating the five-minute wait in five seconds without a customer response. To reproduce a missed window, use the API or run python -m unittest -v (the timeout test advances the stored deadline). Run node smoke.cjs with one of online, phone, pin, cash or refuse against a local evaluation instance.

## Operations and reproducibility

GET /api/eval/metrics returns queue and fleet gauges plus the latest 1,000 ready orders in the last hour. offer_p95 and accept_p95 are seconds from READY to first offer and successful acceptance respectively, calculated only for completed steps. Batched counts acceptances with another active order. Retries count offers after the first. Surge counts orders offered with expanded radius. During surge a same-restaurant pickup breaks equal distance ties. Rider occupancy is cached only within one serialized dispatch transaction.

The dashboard reads aggregate counts from GET /api/eval/delays while expanded. GET /api/admin/delays returns individual records and requires an admin JWT.

For a remote run set BASE_URL and WEBHOOK_SECRET, then run python simulate.py 300. SIM_CONNECTIONS controls the request concurrency cap (48 by default, 10 for the original client). SIM_LAT allows an isolated test area. Timing includes actor creation and the final rider loops. Use a warm, dedicated service with no unrelated orders or online riders nearby. The script asserts rider identity, unique acceptance, maximum active load, final delivery count and a 120 second deadline. A timeout leaves test data in place.

## Optional persistent deployment

The active render.yaml stays free and ephemeral. render.persistent.yaml is a separate opt-in paid blueprint with a 1 GB disk mounted at /var/data, DB_PATH=/var/data/tomato.db and evaluation disabled. Do not apply it without approving billing. It creates a separate service and does not migrate earlier data. Run one instance and one worker. For migration use SQLite online backup while writes are paused, restore before starting the new service and verify integrity and record counts. Keep JWT_SECRET stable across restarts if existing tokens must remain valid.

## Rider ratings and dispatch visibility

In queue is the number of READY jobs awaiting acceptance, including jobs with an open offer. Open offers is the unexpired pending subset. Both drop after acceptance. The demo refreshes at READY, offer discovery and acceptance, waits three seconds before the simulated rider accepts, and retains a progress line. The worker has no artificial delay.

After delivery the owning customer can POST /api/orders/{id}/rating with {"stars": 1} through 5 once. GET /api/riders/{id}/ratings returns the authenticated rider's last-ten summary. A new 1–2 star review triggers a 24-hour pause when at least three distinct customer IDs rated low and low reviews are at least half of the latest ten (or fewer if fewer exist). Existing assignments continue. Pending offers move to the next eligible rider. The nearest eligible rider still wins, including unrated riders. Ratings and pauses share the deployment's database lifetime.

Run three successful deliveries in the same tab with a low rating after each. The demo uses a fresh customer each time and reuses the same rider until paused. Evaluation identities are synthetic and do not prove distinct real people. Production use would need verified accounts, abuse checks and an appeal process.

## Live HTTP/2 load test

Use Node 20+ and an isolated evaluation deployment with HTTP/2 at the public edge.
Set BASE_URL to the HTTPS origin and WEBHOOK_SECRET to the mock signing secret
in the shell. Set SIM_LAT to a separate valid latitude away from other test fleets.
Run `node simulate-h2.cjs`. This creates real evaluation records. A failed run
can leave open orders. Use a fresh database for independent measurements.

The client multiplexes 36 order producers and 100 moving riders, signs each payment,
polls for offers, and waits six seconds after acceptance before pickup. It verifies
assignment uniqueness, ownership, capacity and delivery within 120 seconds.
The Python HTTP/1.1 simulator remains available for comparison. Transport, polling
and scheduling differ, so compare results only with the client identified.

On Render 2.4.0 the HTTP/2 run completed 300 deliveries at 45.71 s and finished
at 47.52 s (3,766 requests, 1,423 ms request p95). The Python 48-connection
run from the same workstation timed out at 72 deliveries. These results include
network and client overhead. They do not guarantee a time for other clients.
