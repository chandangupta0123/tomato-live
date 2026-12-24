# Tomato Live | Engineering walkthrough

[Live dashboard](https://tomato-live-u1n7.onrender.com/) · [OpenAPI](https://tomato-live-u1n7.onrender.com/docs) · [Source](https://github.com/chandangupta0123/tomato-live) · [Integration tests](https://github.com/chandangupta0123/tomato-live/blob/a69b61e/test_live.py)

**Opening pitch.** I built a backend that dispatches food orders to nearby riders and lets customers follow the delivery. On Render, 100 riders completed 300 orders in a 62-second test run. The simulator observed zero duplicate assignments and zero capacity violations. I also tested what happens when a rider ignores an offer, a customer cannot be reached, or several customers report poor service.

## 01 · Give a three-minute demo

1. **0:00–0:35 · Show the contract.** Open API docs and point to the order, payment, rider and tracking endpoints. In the dashboard, select Online · standard and press Run delivery. Open API activity and expand the create response to show the order ID, total and status.
2. **0:35–1:10 · Explain dispatch.** Point out the progress line. In queue includes READY orders still waiting for acceptance. Open offers is the subset with a live reservation. Both counters can return to zero after acceptance. The demo rider waits three seconds so the offer is visible.
3. **1:10–1:40 · Show the customer view.** Filter API activity to SSE and expand a tracking event. Compare its ETA with a later event. Ask Tomato “Where is my order?” and “Why is it late?” The current status comes from the authorized order record. If delivery has finished, use the event history to explain the journey.
4. **1:40–2:20 · Demonstrate a failure.** Select Phone off · full refund. Show UNREACHABLE, return to the restaurant, CANCELLED and REFUNDED. The demo shortens a five-minute wait to five seconds. The mock ledger records one refund. No external money moves.
5. **2:20–3:00 · Show evidence.** Expand Dispatch performance & delays. Explain that current metrics cover the latest hour. Use the benchmark replay below for the historical run, then show the four-order review test.

## 02 · How one order moves

![The order API, worker, rider API and tracking service share transactional SQLite storage](docs/walkthrough/system.png)

- **M1 · Identity and access.** Customer, restaurant, rider and admin JWTs carry role and expiry. Ownership checks prevent one customer reading another order. Invalid coordinates return 422. API errors share an error object with code and message. Dashboard operators use a one-hour secure session.
- **M2 · Legal transitions.** PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED. The restaurant accepts and prepares a paid order. Only the assigned rider or an authorized admin advances the handoff. Reusing an Idempotency-Key with the same customer and payload returns the existing order. A changed payload conflicts. A customer can cancel while PLACED. Restaurant or admin cancellation is allowed through READY.
- **M3 · Locations.** Each rider sends GPS pings about every five seconds. A write replaces the last position and updates a SQLite R-tree. Bounding boxes narrow the search before Haversine distance ranking. After 60 seconds without a ping, dispatch skips that rider and tracking suppresses the ETA.
- **M4 · Dispatch.** READY and a queue job commit together. The worker starts with a 5 km radius, skips full, stale or paused riders and reserves capacity for pending offers. After 30 seconds it prefers an untried eligible rider. A late acceptance returns 409 even if the worker has not yet cleaned up the offer.
- **M5 · Tracking.** Authenticated SSE snapshots contain status, location and ETA. The server shares committed updates per order and sends heartbeat comments. A live verification saw the ETA fall from 452 to 118 to 0 seconds. The dashboard route is schematic.
- **M6 · Payments.** The webhook checks HMAC-SHA256 over the timestamp and exact request bytes, a five-minute time window, event uniqueness, order and amount. A forged event returned 401, a valid event 200 and its replay 409. Standard orders require online payment. COD has its own evaluation endpoint.
- **M7 · Grounded AI.** The assistant selects get_order or explain_delay. The server reads the order again and formats the answer from stored facts. A local fallback handles provider failures. Admin delay categories include kitchen preparation, assignment waits, missing rider signals, pickup delays and long transit. These are indicators, not proof of the cause.

## 03 · What stops double assignment?

![Parallel acceptance test with one success and fifteen conflicts](docs/walkthrough/race.png)

**Walkthrough answer.** I serialize writes with a transaction. An exclusive index allows one pending or accepted offer per order. Acceptance checks the expiry, rider identity, availability and capacity, then updates only a READY order whose rider is still empty. A database trigger also checks capacity. If two requests race, the second sees a closed offer or an order that is already assigned.

The test sends 16 attempts for the same offer through a 12-worker pool. A separate test issues eight concurrent creates with one key and checks that only one order ID is returned. The expiry test advances the saved deadline, verifies that the late request fails, and checks that a different rider receives the offer.

## 04 · How I tested 300 orders on Render

![Accelerated replay of measured delivery checkpoints from the Render benchmark](docs/walkthrough/benchmark.gif)

**Scope.** This was a 300-order, 100-rider test. It did not measure 300 simultaneous riders. The animated checkpoints are reconstructed from the simulator output. They are not a screen recording. The benchmark ran on [revision 9167493](https://github.com/chandangupta0123/tomato-live/tree/9167493), before the later dashboard login and rating changes.

| Measurement | Recorded result |
|---|---|
| Test population | 300 customers, 100 moving riders, 5 restaurants |
| Capacity | 2 orders per rider, 200 slots total |
| Delivery checkpoints | 50 at 38.7 s · 100 at 41.9 s · 150 at 47.4 s |
| Final checkpoints | 200 at 49.5 s · 250 at 53.9 s · 300 at 60.1 s |
| End-to-end client runtime | 62.0 s including final rider loops, within 120 s |
| HTTP activity | 3,593 requests · 1.203 s at the 95th percentile |
| Simulator checks | All 300 delivered · 0 duplicate assignments observed · 0 overloads observed |
| Queue after completion | 0 waiting jobs · 0 open offers |

**What changed after the first run?** The original 10-connection run timed out at 200 deliveries. I cached rider occupancy within each dispatch write transaction and increased the client limit to 48 connections. Both changed, so the result cannot isolate the effect of either change.

**Why did some orders wait?** Only 200 slots existed for 300 orders. The service snapshot had 301 orders, including a separate API verification. Its ready-to-offer P95 was 17.304 seconds and ready-to-acceptance P95 was 19.59 seconds. It recorded 191 acceptances while the rider already carried work, 100 expanded-radius offers and no retries. These figures include the extra order. The burst test does not establish sustained performance for 50,000 orders a day.

### Free-tier regression check

The [shared-feed release](https://github.com/chandangupta0123/tomato-live/commit/04d450d) completed the same 300-order, 100-rider Render workload with 48 connections in 62.3 seconds. All orders completed with no duplicate assignment or capacity violation observed. The 3,813 HTTP requests had a P95 of 1.109 seconds. The separate API check verified SSE updates at 452, 118 and 0 seconds of ETA and both AI tools. [GitHub CI passed](https://github.com/chandangupta0123/tomato-live/actions/runs/51657414671).

The 301-order service snapshot included the extra API check. First-offer P95 went from 17.304 to 16.693 seconds, while acceptance P95 went from 19.59 to 23.495 seconds. The latter includes waiting for free slots and rider polling. One pair of runs cannot establish a causal change. The load simulator exercises dispatch, not concurrent SSE subscriptions.

### Reproduce the workload

Use a clean, authorized evaluation instance with ENABLE_EVAL enabled. Set BASE_URL and WEBHOOK_SECRET privately in the test shell. The simulator writes real test records. Keep other demo riders away from the test area.

~~~powershell
python -m pip install -r requirements.txt
python -m unittest -v
$env:SIM_CONNECTIONS = "48"
$env:SIM_LAT = "13.28"
python simulate.py 300
~~~

The [simulator](https://github.com/chandangupta0123/tomato-live/blob/9167493/simulate.py) creates actors, signs a payment for each order, advances it to READY, moves riders, polls offers and accepts them. It holds work for at least six seconds before completing pickup and delivery. It compares the created, assigned and delivered ID sets and checks rider identity, duplicate acceptance and active load. Use 10 connections for a comparison. Repeating the workload on newer code produces a new measurement.

## 05 · Rider reviews and fair dispatch

![Four-order replay showing rider A paused after three low reviews and rider B receiving the next order](docs/walkthrough/reviews.gif)

**Live example.** In a separate test on [revision a69b61e](https://github.com/chandangupta0123/tomato-live/tree/a69b61e), the closer rider A received three orders. Three different customers each gave two stars. A stayed eligible after the first two ratings. The third triggered a pause. Rider B received order four.

- **Eligibility.** Only the owning customer can rate a delivered order, once, from 1 to 5. The system considers up to ten latest reviews. A new low rating triggers a 24-hour pause if at least three distinct customers gave 1–2 stars and low reviews make up at least half of the sample.
- **What changes.** Open offers are withdrawn and requeued. Accepted deliveries stay with the rider. New or unrated riders remain eligible. Distance still decides among eligible riders. A paused rider can still appear online.
- **Try it.** Stay in the same tab. Run three successful deliveries and choose two stars each time. The demo reuses the rider and creates a new customer per run. The four-order API test used two riders to verify actual reassignment.
- **Production safeguard.** Evaluation accounts are synthetic. A real deployment would need verified customers, review-abuse detection and an appeal process. Ratings are a temporary eligibility rule, not a permanent ban.

## 06 · Extra features and failure handling

| Feature | What the judge can verify |
|---|---|
| Batching | One rider can carry two orders. Route planning compares legal pickup and drop-off sequences for up to three orders. Larger batches start with nearest eligible stops. |
| Surge response | With at least 20 outstanding jobs and a ten-second wait, the radius expands from 5 to 7.5 km. Same-restaurant pickups break equal-distance ties in surge. |
| GPS-based ETA | Smoothed speed from recent pings, estimated street distance, pickup time and intermediate stops. Defaults to 20 km/h without usable samples. There is no external traffic feed. |
| Incorrect address | A nearby rider requests a corrected pin. The customer can update it once within 1 km during the response window. ETA pauses while unresolved. |
| COD collection | The isolated demo requires the exact total. A cash declaration and delivery commit together. This records the rider’s declaration. |
| Doorstep refusal | No cash is collected. The return stays on the route and consumes capacity until the restaurant or admin confirms receipt. The payment becomes VOID. |
| Missed contact | A rider reports no response. After the deadline the rider or admin starts a return. A confirmed prepaid unreachable return creates one full mock refund. Other prepaid cancellations enter review. |
| Analytics | The public dashboard shows queue depth, live reservations, completed deliveries, dispatch percentiles, retries, surge and batching. Admin sign-in unlocks a delay breakdown for up to 500 active orders. |
| Rate limits | The app limits support calls, actor creation and admin sign-in. Counters live in the application process. |
| Engineering | Docker, Render deployment, OpenAPI, GitHub Actions, API inspector, load simulator and live verification script. |

## 07 · Interview questions and architectural trade-offs

**Why SQLite?** One free instance commits READY and its job together. WAL allows six read connections alongside a serialized writer. Write contention, local storage and one host are the trade-offs. I would migrate the orders, payments and job tables together to managed PostgreSQL first, retaining constraints. Then I would test recovery, lock rider and order rows during assignment, and claim jobs with SKIP LOCKED before adding workers.

**When would Redis help?** Multiple gateways need cross-process notifications. Pub/Sub can provide best-effort refresh hints with database snapshots on reconnect. Durable work needs a database queue or a transactional outbox with idempotent consumers for Streams or RabbitMQ. Redis GEO could cache locations alongside last-seen timestamps if spatial queries become the bottleneck.

**How does tracking scale today?** Subscribers share one feed per order. A committed rider ping wakes that rider’s feeds. Quiet orders reconcile every 15 seconds or earlier at the offline boundary. Each client buffers one latest snapshot, so slow clients can miss intermediate states. A test of 100 subscribers to one order needed one refresh read per rider update. This tested in-process fan-out, not 100 network connections.

**How accurate is ETA?** GPS speed and planned stops estimate progress. A street-distance multiplier approximates detours. The service cannot see turn restrictions, signals, closures or live traffic. I would measure prediction error against actual arrivals before adopting road routing.

**How do you detect unusual delays?** The service uses recent kitchen preparation times for the same restaurant and assignment times across the fleet. It needs ten usable observations among the latest 100 in seven days. Thresholds use 125% of the 90th percentile, bounded to 5–20 minutes for preparation and 30–300 seconds for assignment. Kitchen samples under one minute or over two hours are excluded. Sparse history falls back to fixed kitchen thresholds and ordinary waiting labels. Repeated offers and expanded searches are observable facts. Timing alone cannot establish a cause.

### Evidence and limits

**21 tests passed** locally on the shared-feed build, including rollback isolation, shared reads and the history threshold. The original 18 tests passed on the ratings build. They cover payment and access checks, concurrent acceptance, expiry, offline detection, unreachable returns, corrected pins, COD refusal and collection, support ownership, COD isolation, admin roles, batch routing, stale GPS, provider failure, surge, browser sessions, review permissions and paused-rider reassignment.

**What I would improve next.** The free Render service can sleep and lose its local SQLite file. A local file-backed restart test preserved the READY order and queue job. The [persistent blueprint](https://github.com/chandangupta0123/tomato-live/blob/main/render.persistent.yaml) is optional and inactive. For higher sustained throughput, I would measure writer contention and tracking fan-out, then evaluate a shared spatial database and event-driven tracking.

[API verification script](https://github.com/chandangupta0123/tomato-live/blob/main/verify_live.py) · [Dispatch worker](https://github.com/chandangupta0123/tomato-live/blob/main/dispatch.py) · [Order API](https://github.com/chandangupta0123/tomato-live/blob/main/main.py) · [AI support](https://github.com/chandangupta0123/tomato-live/blob/main/support.py)
