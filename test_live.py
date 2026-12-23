import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

import dispatch as d
import main
from simulate import bearer, payment


class Live(unittest.TestCase):
    def setUp(self):
        d.DB = ":memory:"
        main.SECRET = "test"
        main.EVAL = True
        os.environ["GEMINI_API_KEY"] = ""
        self.client = self.enterContext(TestClient(main.app))
        group = self.client.post(
            "/api/eval/actors",
            json=dict(
                customers=2,
                restaurants=1,
                riders=2,
                rider_capacity=1,
                near=dict(lat=0, lng=0),
            ),
        ).json()
        self.shop = group["restaurants"][0]
        self.customer, self.other = group["customers"]
        self.a, self.b = group["riders"]
        for i, r in enumerate((self.a, self.b)):
            self.client.post(
                "/api/riders/" + r["id"] + "/location",
                headers=bearer(r),
                json=dict(lat=0.001 * (i + 1), lng=0),
            )

    def create(self, key="one"):
        return self.client.post(
            "/api/orders",
            json=dict(restaurant_id=self.shop["id"], total=499),
            headers={**bearer(self.customer), "Idempotency-Key": key},
        ).json()

    def state(self, o, s, actor=None):
        return self.client.post(
            "/api/orders/" + o["id"] + "/status",
            json=dict(status=s),
            headers=bearer(actor or self.shop),
        )

    def ready(self, k="1"):
        o = self.create(k)
        self.assertEqual(
            self.client.post("/api/payments/webhook", **payment(o, "test")).status_code,
            200,
        )
        for s in ("ACCEPTED", "READY"):
            self.assertEqual(self.state(o, s).status_code, 200)
        return o

    def offer(self, r):
        for _ in range(100):
            items = self.client.get(
                "/api/riders/" + r["id"] + "/offers", headers=bearer(r)
            ).json()["offers"]
            if items:
                return items[0]
            time.sleep(0.03)
        self.fail("Missing offer")

    def accept(self, r, f):
        return self.client.post(
            "/api/riders/" + r["id"] + "/offers/" + f["offer_id"] + "/accept",
            headers=bearer(r),
        ).status_code

    def test_payment_and_access(self):
        with ThreadPoolExecutor(6) as pool:
            orders = list(pool.map(self.create, ["x"] * 8))
        self.assertEqual(len({x["id"] for x in orders}), 1)
        o = orders[0]
        self.assertEqual(self.state(o, "ACCEPTED").status_code, 409)
        self.assertEqual(
            self.client.get(
                "/api/orders/" + o["id"], headers=bearer(self.other)
            ).status_code,
            403,
        )
        event = payment(o, "test")
        for data, code in [
            (payment(o, "bad"), 401),
            (payment(o, "test", 1), 401),
            (event, 200),
            (event, 409),
        ]:
            self.assertEqual(
                self.client.post("/api/payments/webhook", **data).status_code, code
            )
        self.assertEqual(self.state(o, "READY").status_code, 409)
        self.assertEqual(self.state(o, "CANCELLED", self.customer).status_code, 200)
        self.assertEqual(self.state(o, "ACCEPTED").status_code, 409)

    def test_race(self):
        o = self.ready()
        f = self.offer(self.a)
        with ThreadPoolExecutor(12) as pool:
            codes = list(pool.map(lambda _: self.accept(self.a, f), range(16)))
        self.assertEqual(codes.count(200), 1)
        self.assertEqual(codes.count(409), 15)
        second = self.ready("2")
        self.assertEqual(self.offer(self.b)["order_id"], second["id"])
        info = self.client.post(
            "/api/support/ask",
            headers=bearer(self.customer),
            json=dict(order_id=o["id"], question="Where is my order?"),
        ).json()
        self.assertEqual(info["status"], "READY")
        for s in ("PICKED_UP", "DELIVERED"):
            self.assertEqual(self.state(o, s, self.a).status_code, 200)
        stream = self.client.get(
            "/api/orders/" + o["id"] + "/track", headers=bearer(self.customer)
        )
        self.assertIn("DELIVERED", stream.text)

    def test_timeout(self):
        self.ready()
        f = self.offer(self.a)
        with d.transaction() as c:
            c.execute("update offers set expires=1")
            c.execute("update jobs set due=1")
        self.assertEqual(self.accept(self.a, f), 409)
        self.assertEqual(self.offer(self.b)["order_id"], f["order_id"])

    def test_offline(self):
        with d.transaction() as c:
            c.execute(
                "update actors set ping=? where id=?", (time.time() - 61, self.a["id"])
            )
        self.ready()
        self.assertTrue(self.offer(self.b))
