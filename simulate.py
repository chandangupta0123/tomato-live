"""Run against an isolated evaluation deployment."""

import asyncio
import hashlib
import hmac
import json
import os
import random
import sys
import time
import uuid

import httpx


def bearer(actor):
    return {"Authorization": "Bearer " + actor["token"]}


def payment(o, secret, stamp=None):
    stamp = str(stamp or int(time.time()))
    raw = json.dumps(
        dict(
            id=uuid.uuid4().hex,
            type="payment.succeeded",
            data=dict(order_id=o["id"], amount=o["total"]),
        )
    ).encode()
    sig = hmac.new(
        secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256
    ).hexdigest()
    return dict(
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Signature": f"t={stamp},v1={sig}",
        },
    )


async def simulate(n=200, transport=None):
    secret = os.environ["WEBHOOK_SECRET"]
    start = time.monotonic()
    async with httpx.AsyncClient(
        base_url=os.getenv("BASE_URL", "http://127.0.0.1:8000") + "/api/",
        timeout=45,
        transport=transport,
        limits=httpx.Limits(max_connections=12, max_keepalive_connections=12),
    ) as client:
        gate = asyncio.Semaphore(10)

        async def call(path, actor=None, method="POST", **kw):
            if actor:
                kw.setdefault("headers", {}).update(bearer(actor))
            async with gate:
                r = await client.request(method, path, **kw)
            r.raise_for_status()
            return r.json()

        near = dict(lat=12.9716, lng=77.5946)
        group = await call(
            "eval/actors",
            json=dict(
                riders=100, customers=n, restaurants=5, near=near, rider_capacity=2
            ),
        )
        orders = set()
        assigned = {}
        finished = set()

        async def create(i):
            shop = group["restaurants"][i % 5]
            o = await call(
                "orders",
                group["customers"][i],
                json=dict(restaurant_id=shop["id"], total=2000 + i),
                headers={"Idempotency-Key": str(i)},
            )
            orders.add(o["id"])
            await call("payments/webhook", **payment(o, secret))
            for s in ("ACCEPTED", "READY"):
                await call("orders/" + o["id"] + "/status", shop, json={"status": s})

        async def move(r):
            path = "riders/" + r["id"] + "/"
            last = 0
            active = []
            while len(finished) < n:
                now = time.monotonic()
                if now - start > 120:
                    raise TimeoutError(f"{len(finished)}/{n} delivered")
                if now - last >= 5:
                    await call(
                        path + "location",
                        r,
                        json={
                            k: v + random.uniform(-0.005, 0.005)
                            for k, v in near.items()
                        },
                    )
                    last = now
                for oid, at in active.copy():
                    if now - at >= 6:
                        for s in ("PICKED_UP", "DELIVERED"):
                            await call(
                                "orders/" + oid + "/status", r, json={"status": s}
                            )
                        finished.add(oid)
                        active.remove((oid, at))
                for offer in (await call(path + "offers", r, "GET"))["offers"]:
                    oid = offer["order_id"]
                    assert oid in orders
                    result = await call(
                        path + "offers/" + offer["offer_id"] + "/accept", r
                    )
                    assert result["rider_id"] == r["id"] and oid not in assigned
                    assigned[oid] = r["id"]
                    active.append((oid, time.monotonic()))
                    assert len(active) <= r["capacity"]
                await asyncio.sleep(0.8)

        await asyncio.gather(
            *(create(i) for i in range(n)), *(move(r) for r in group["riders"])
        )
        assert finished == orders == set(assigned)
        print(
            f"{n} delivered in {time.monotonic() - start:.1f}s, 100 riders, no duplicate assignments or capacity violations"
        )


if __name__ == "__main__":
    asyncio.run(simulate(int(sys.argv[1]) if len(sys.argv) > 1 else 200))
