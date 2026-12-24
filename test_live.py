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

    def doorstep(self, cod=False):
        if cod:
            o = self.client.post("/api/eval/cod-orders", headers={**bearer(self.customer), "Idempotency-Key":"cod"},
                json=dict(restaurant_id=self.shop["id"], total=499, payment_method="COD")).json()
            self.assertEqual(self.client.post("/api/payments/webhook", **payment(o,"test")).status_code,409)
            for s in ("ACCEPTED","READY"):
                self.assertEqual(self.state(o,s).status_code,200)
        else:
            o = self.ready()
        self.assertEqual(self.accept(self.a,self.offer(self.a)),200)
        self.assertEqual(self.state(o,"PICKED_UP",self.a).status_code,200)
        self.path = "/api/orders/"+o["id"]+"/delivery"
        return o

    def act(self, actor, action, code=200, **kw):
        result = self.client.post(self.path, headers=bearer(actor),json=dict(action=action,**kw))
        self.assertEqual(result.status_code,code,result.text)
        return result.json()

    def test_unreachable_return(self):
        o = self.doorstep()
        self.act(self.b,"UNREACHABLE",403)
        self.act(self.a,"UNREACHABLE")
        self.act(self.a,"START_RETURN",409)
        self.assertEqual(self.state(o,"DELIVERED",self.a).status_code,409)
        with d.transaction() as c:
            c.execute("update orders set deadline=0 where id=?", (o["id"],))
        self.act(self.a,"START_RETURN")
        self.act(self.a,"RECEIVE_RETURN",403)
        returned = self.act(self.shop,"RECEIVE_RETURN")
        self.assertEqual(returned["payment_status"], "REFUNDED")
        self.assertEqual(returned["status"], "CANCELLED")
        self.assertEqual(returned["refund"]["amount"], o["total"])
        self.act(self.shop,"RECEIVE_RETURN",409)
        self.assertEqual(self.state(o,"DELIVERED",self.a).status_code,409)
        with d.transaction(False) as c:
            self.assertEqual(c.execute("select count(*) from mock_refunds").fetchone()[0],1)
        reply = self.client.post("/api/support/ask", headers=bearer(self.customer),
            json={"order_id":o["id"],"question":"Where is my order?"}).json()
        self.assertIn("refunded",reply["answer"])

    def test_correct_pin(self):
        o = self.doorstep()
        self.act(self.a,"ADDRESS_UNCLEAR")
        self.act(self.customer,"AVAILABLE",409)
        self.act(self.customer,"UPDATE_PIN",422,pin=dict(lat=1,lng=0))
        self.act(self.customer,"UPDATE_PIN",pin=dict(lat=0.001,lng=0))
        self.assertEqual(self.state(o,"DELIVERED",self.a).status_code,200)

    def test_refusal(self):
        self.doorstep(True)
        self.act(self.customer,"REFUSE_COD")
        self.act(self.a,"COLLECT_COD",409,amount=499)
        with d.transaction(False) as c:
            self.assertEqual(d.load(c,self.a["id"]),1)
        self.assertEqual(self.act(self.shop,"RECEIVE_RETURN")["payment_status"],"VOID")
        with d.transaction(False) as c:
            self.assertEqual(d.load(c,self.a["id"]),0)

    def test_cash(self):
        o = self.doorstep(True)
        self.assertEqual(self.state(o,"DELIVERED",self.a).status_code,409)
        self.act(self.a,"COLLECT_COD",409,amount=1)
        self.assertTrue(self.act(self.a,"COLLECT_COD",amount=499)["paid"])
        self.act(self.a,"COLLECT_COD",409,amount=499)

    def test_chat_payment_and_ownership(self):
        o = self.create()
        def ask(actor):
            return self.client.post("/api/support/ask", headers=bearer(actor),
                json={"order_id":o["id"],"question":"Payment status"})
        self.assertEqual(ask(self.other).status_code,403)
        self.assertIn("Waiting for online payment",ask(self.customer).json()["answer"])
        self.client.post("/api/payments/webhook", **payment(o,"test"))
        self.assertIn("Payment received",ask(self.customer).json()["answer"])

    def test_cod_isolation(self):
        payload = dict(restaurant_id=self.shop["id"],total=99,payment_method="COD")
        headers = {**bearer(self.customer),"Idempotency-Key":"blocked"}
        self.assertEqual(self.client.post("/api/orders",json=payload,headers=headers).status_code,422)
        from unittest.mock import patch
        with patch.dict(os.environ, {"ENABLE_COD_DEMO":"false"}):
            self.assertEqual(self.client.post("/api/eval/cod-orders",json=payload,headers=headers).status_code,404)

    def test_admin_and_invalid_token(self):
        path = "/api/admin/delays"
        self.assertEqual(self.client.get(path, headers=bearer(self.customer)).status_code,403)
        self.assertEqual(self.client.get(path,headers={"Authorization":"Bearer invalid"}).status_code,401)
        o = self.create()
        rows = self.client.get(path,headers={"Authorization":"Bearer "+main.token("ops","admin")}).json()
        self.assertIn({"order_id":o["id"],"reason":"awaiting_payment"},rows)

    def test_batch_route(self):
        with d.transaction() as c:
            c.execute("update actors set capacity=2 where id=?", (self.a["id"],))
        for key in ("a","b"):
            self.ready(key)
            self.assertEqual(self.accept(self.a,self.offer(self.a)),200)
        route = self.client.get("/api/riders/"+self.a["id"]+"/route",headers=bearer(self.a)).json()
        self.assertEqual(len(route["stops"]),4)
        for oid in {x["order_id"] for x in route["stops"]}:
            self.assertEqual([x["action"] for x in route["stops"] if x["order_id"]==oid],["pickup","dropoff"])
        metrics = self.client.get("/api/eval/metrics").json()
        self.assertEqual(metrics["batched"],1)
        self.assertGreaterEqual(metrics["accept_p95"],metrics["offer_p95"])

    def test_recent_speed_and_stale_location(self):
        o = self.ready()
        self.assertEqual(self.accept(self.a,self.offer(self.a)),200)
        with d.transaction() as c:
            for i in range(2):
                c.execute("update actors set ping=? where id=?", (time.time()-5,self.a["id"]))
                d.ping(c,self.a["id"],.001,0)
            route = d.itinerary(c,self.a["id"])
            self.assertEqual(route["speed_source"],"recent_gps")
            self.assertLess(route["speed_kph"],20)
            c.execute("update actors set ping=? where id=?", (time.time()-61,self.a["id"]))
        data = self.client.get("/api/orders/"+o["id"],headers=bearer(self.customer)).json()
        self.assertIsNone(data["eta_seconds"])

    def test_provider_failure(self):
        from unittest.mock import patch
        import httpx
        o = self.create()
        with patch.dict(os.environ, {"GEMINI_API_KEY":"fake"}), patch("support.httpx.post",side_effect=httpx.TimeoutException("offline")):
            reply = self.client.post("/api/support/ask",headers=bearer(self.customer),
                json={"order_id":o["id"],"question":"Why is it late?"}).json()
        self.assertEqual((reply["provider"],reply["status"],reply["delay_reason"]),("local","PLACED","awaiting_payment"))

    def test_surge_expansion(self):
        with d.transaction() as c:
            d.ping(c,self.a["id"],.055,0)
            d.ping(c,self.b["id"],.09,0)
            c.executemany("insert into jobs values(?,?)",[(str(i),time.time()+300) for i in range(19)])
        o = self.ready()
        with d.transaction() as c:
            c.execute("update orders set updated=? where id=?", (time.time()-11,o["id"]))
            c.execute("update jobs set due=0 where oid=?", (o["id"],))
        self.assertEqual(self.offer(self.a)["order_id"],o["id"])
        self.assertEqual(self.client.get("/api/eval/metrics").json()["surge"],1)

    def test_admin_browser_session(self):
        from unittest.mock import patch
        import hashlib
        password = "test-session"
        digest = hashlib.pbkdf2_hmac("sha256",password.encode(),bytes(16),600000).hex()
        with patch.dict(os.environ,{"ADMIN_VERIFIER":"00"*16+":"+digest,"ADMIN_USERNAME":"admin"}):
            base = "https://testserver/api/admin/"
            login = {"username":"admin","password":"bad"}
            self.assertEqual(self.client.post(base+"login",json=login).status_code,401)
            login["password"]=password
            self.assertEqual(self.client.post(base+"login",json=login,headers={"Origin":"https://other.example"}).status_code,403)
            result = self.client.post(base+"login",json=login)
            self.assertEqual(result.status_code,200)
            for flag in ("HttpOnly","Secure","SameSite=strict"):
                self.assertIn(flag,result.headers["set-cookie"])
            self.assertEqual(self.client.get(base+"delays").status_code,200)
            cookie = main.COOKIE+"="+result.cookies[main.COOKIE]
            self.assertEqual(self.client.post(base+"logout").status_code,200)
            self.assertEqual(self.client.get(base+"delays",headers={"Cookie":cookie}).status_code,401)

    def test_review_permissions(self):
        o = self.create()
        path = "/api/orders/"+o["id"]+"/rating"
        for actor,stars,code in [(self.customer,1,409),(self.other,1,403),(self.a,1,403),(self.customer,6,422)]:
            self.assertEqual(self.client.post(path,headers=bearer(actor),json={"stars":stars}).status_code,code)

    def test_reviews_reassign_pending(self):
        with d.transaction() as c:
            c.execute("update actors set capacity=2 where id=?", (self.a["id"],))
        o = self.ready()
        self.assertEqual(self.accept(self.a,self.offer(self.a)),200)
        for status in ("PICKED_UP","DELIVERED"):
            self.assertEqual(self.state(o,status,self.a).status_code,200)
        self.ready("next")
        pending = self.offer(self.a)
        with d.transaction() as c:
            for i in range(2):
                c.execute("insert into reviews values(?,?,?,?,?)",(str(i),self.a["id"],str(i),2,time.time()))
        path = "/api/orders/"+o["id"]+"/rating"
        for code in (201,409):
            self.assertEqual(self.client.post(path,headers=bearer(self.customer),json={"stars":1}).status_code,code)
        self.assertEqual(self.accept(self.a,pending),409)
        self.assertEqual(self.offer(self.b)["order_id"],pending["order_id"])
        self.assertEqual(self.client.get("/api/eval/metrics").json()["paused"],1)
        with d.transaction() as c:
            c.execute("update pauses set until=0")
        self.assertEqual(self.client.get("/api/eval/metrics").json()["paused"],0)

    def test_support_history(self):
        o = self.create()
        self.client.post("/api/payments/webhook", **payment(o, "test"))
        self.state(o,"ACCEPTED")
        def ask():
            return self.client.post("/api/support/ask",headers=bearer(self.customer),
                json={"order_id":o["id"],"question":"Why is it late?"}).json()
        with d.transaction() as c:
            c.execute("update orders set updated=? where id=?", (time.time()-700,o["id"]))
            c.executemany("insert into prep_history values(?,?,?,?)",
                          [(str(i),self.shop["id"],time.time(),400) for i in range(9)])
            c.execute("insert into prep_history values('demo',?,?,2)",(self.shop["id"],time.time()))
        self.assertIsNone(ask()["history"])
        with d.transaction() as c:
            c.execute("insert into prep_history values('tenth',?,?,400)",(self.shop["id"],time.time()))
        result=ask()
        self.assertEqual(result["delay_reason"],"preparation")
        self.assertEqual(result["history"]["threshold_seconds"],500)
        self.assertIn("400 seconds",result["answer"])

    def test_rollback_does_not_publish(self):
        from unittest.mock import patch
        calls=[]
        with patch.object(d,"listener",calls.append):
            with self.assertRaises(RuntimeError):
                with d.transaction() as c:
                    d.ping(c,self.a["id"],0,0)
                    raise RuntimeError()
            self.assertEqual(calls,[])
            with d.transaction() as c:
                d.ping(c,self.b["id"],0,0)
            self.assertEqual(calls,[(self.b["id"],)])


class Fanout(unittest.IsolatedAsyncioTestCase):
    async def test_shared_reads(self):
        import asyncio
        from tracking import Hub
        hub=Hub()
        calls=[]
        def read():
            calls.append(1)
            return {"rider_id":"r","seq":len(calls)}
        clients=[hub.subscribe("order",read) for _ in range(100)]
        async def collect():
            return await asyncio.wait_for(asyncio.gather(*(anext(c) for c in clients)), 5)
        try:
            await collect()
            before=len(calls)
            hub.notify(["unrelated"])
            await asyncio.sleep(.05)
            self.assertEqual(len(calls),before)
            hub.notify(["r"])
            rows=await collect()
            self.assertEqual(len(calls),before+1)
            self.assertTrue(all(row["seq"]==before+1 for row in rows))
        finally:
            for client in clients:
                await client.aclose()
        self.assertFalse(hub.feeds)
        self.assertFalse(hub.riders)
