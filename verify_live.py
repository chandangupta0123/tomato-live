"""Exercise a freshly deployed evaluation service with synthetic accounts."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from simulate import bearer, payment


def verify():
    url = os.environ["BASE_URL"].rstrip("/")
    secret = os.environ["WEBHOOK_SECRET"]
    client = httpx.Client(base_url=url, timeout=75)

    def call(method, path, actor=None, code=200, **kw):
        if actor:
            kw.setdefault("headers", {}).update(bearer(actor))
        res = client.request(method, path, **kw)
        print(method, path, res.status_code, flush=True)
        assert res.status_code == code, (
            res.text[:120] if res.status_code >= 400 else "Unexpected success"
        )
        return res.json() if "json" in res.headers["content-type"] else res.text

    assert call("GET", "/health")["ok"]
    assert "Swagger" in call("GET", "/docs")
    print("OpenAPI paths", len(call("GET", "/openapi.json")["paths"]))
    point = {"lat": 12.9716, "lng": 77.5946}
    g = call(
        "POST",
        "/api/eval/actors",
        json=dict(customers=2, restaurants=1, riders=1, near=point, rider_capacity=2),
    )
    u, v = g["customers"]
    r = g["riders"][0]
    s = g["restaurants"][0]
    rp = "/api/riders/" + r["id"]
    call("POST", rp + "/location", r, json=point)
    call("POST", rp + "/location", r, 422, json=dict(lat=99, lng=0))

    def create():
        return call(
            "POST",
            "/api/orders",
            u,
            201,
            headers={"Idempotency-Key": "live-test"},
            json=dict(
                restaurant_id=s["id"], total=5200, dropoff=dict(lat=12.99, lng=77.60)
            ),
        )

    o = create()
    assert o["id"] == create()["id"]
    p = "/api/orders/" + o["id"]
    call("GET", p, code=401)
    call("GET", p, v, 403)
    call("GET", "/api/admin/delays", u, 403)

    def state(status, actor=s, code=200):
        return call("POST", p + "/status", actor, code, json=dict(status=status))

    state("ACCEPTED", s, 409)
    hook = "/api/payments/webhook"
    call("POST", hook, code=401, **payment(o, "incorrect"))
    event = payment(o, secret)
    call("POST", hook, **event)
    call("POST", hook, code=409, **event)
    state("ACCEPTED")
    state("READY")
    for _ in range(15):
        offers = call("GET", rp + "/offers", r)["offers"]
        if offers:
            break
        time.sleep(0.4)
    offer = next(x for x in offers if x["order_id"] == o["id"])
    path = rp + "/offers/" + offer["offer_id"] + "/accept"
    assert call("POST", path, r)["rider_id"] == r["id"]
    call("POST", path, r, 409)
    assert len(call("GET", rp + "/route", r)["stops"]) == 2
    for question in ["Where is my order?", "Why is it late?"]:
        data = call(
            "POST",
            "/api/support/ask",
            u,
            json=dict(order_id=o["id"], question=question),
        )
        print(data["provider"], data["tool"], data["status"], flush=True)
        assert data["tool"] == ("explain_delay" if "late" in question else "get_order")
        assert data["status"] == "READY"
    state("PICKED_UP", r)

    def move():
        time.sleep(2)
        call("POST", rp + "/location", r, json=dict(lat=12.985, lng=77.60))
        time.sleep(3)
        state("DELIVERED", r)

    events = []
    with ThreadPoolExecutor(1) as pool:
        with client.stream("GET", p + "/track", headers=bearer(u)) as stream:
            assert (
                stream.status_code == 200
                and "text/event-stream" in stream.headers["content-type"]
            )
            task = pool.submit(move)
            for line in stream.iter_lines():
                if line.startswith("data:"):
                    obj = json.loads(line[5:])
                    events.append(obj["eta_seconds"])
                    print("SSE", obj["status"], events[-1], flush=True)
            task.result()
    assert call("GET", p, u)["status"] == "DELIVERED"
    assert len(events) >= 3 and events[0] > events[1] > events[-1] == 0
    client.close()
    print("PASS")


if __name__ == "__main__":
    verify()
