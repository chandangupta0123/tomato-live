import asyncio
import hmac
import hashlib
import json
import os
import random
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, suppress
from threading import Lock
from typing import Annotated, Literal

import httpx
import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from fastapi.security import HTTPBearer
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as WebError

import dispatch as d
from tracking import Hub
from support import answer, classify, enrich

windows = defaultdict(deque)
guard = Lock()


def limit(key, count):
    with guard:
        now = time.monotonic()
        q = windows[key]
        while q and q[0] <= now - 60:
            q.popleft()
        check(len(q) < count, 429, "Rate limit exceeded. Retry within a minute")
        q.append(now)


if os.path.isfile(".env"):
    for line in open(".env", encoding="utf-8-sig"):
        if "=" in line and not line.startswith("#"):
            k, v = line.strip().split("=", 1)
            os.environ.setdefault(k, v)
d.DB = os.getenv("DB_PATH", d.DB)
d.RADIUS = float(os.getenv("RADIUS_KM", d.RADIUS))
KEY = os.getenv("JWT_SECRET") or secrets.token_hex(32)
SECRET = os.getenv("WEBHOOK_SECRET", "")
EVAL = os.getenv("ENABLE_EVAL", "false").lower() in ("true", "1")


@asynccontextmanager
async def lifespan(app):
    if not SECRET:
        raise RuntimeError("Set WEBHOOK_SECRET")
    d.init()
    # Verify privileged routing without exporting a signing key or test admin.
    if EVAL:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            probe = await client.get(
                "/api/admin/delays",
                headers={"Authorization": "Bearer " + token("startup", "admin")},
            )
            probe.raise_for_status()
            if not isinstance(probe.json(), list):
                raise RuntimeError("Invalid ops response")
    loop = asyncio.get_running_loop()
    hub = app.state.hub = Hub()
    d.listener = lambda keys: loop.call_soon_threadsafe(hub.notify, keys) if hub.feeds else None
    task = asyncio.create_task(d.worker())
    yield
    d.listener = None
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    d.close()


app = FastAPI(title="Tomato Live", version="2.3.0", lifespan=lifespan)


@app.get("/", include_in_schema=False)
def home():
    return FileResponse("studio.html")


def error(status, message):
    return JSONResponse(
        {"error": {"code": status, "message": message}}, status_code=status
    )


@app.exception_handler(WebError)
async def http_error(request, e):
    return error(e.status_code, e.detail)


@app.exception_handler(RequestValidationError)
async def invalid(request, e):
    item = e.errors()[0]
    return error(422, ".".join(map(str, item["loc"])) + " " + item["msg"])


@app.exception_handler(Exception)
async def internal(request, e):
    return error(500, "Internal server error")


def check(condition, status=409, msg="Conflict"):
    if not condition:
        raise HTTPException(status, msg)


def token(id, role):
    return jwt.encode(
        dict(sub=id, role=role, exp=int(time.time()) + 86400), KEY, algorithm="HS256"
    )


def auth(credentials=Security(HTTPBearer(auto_error=False))):
    try:
        p = jwt.decode(
            credentials.credentials,
            KEY,
            algorithms=["HS256"],
            options={"require": ["exp", "role", "sub"]},
        )
        return p["role"], p["sub"], p["exp"]
    except (AttributeError, jwt.InvalidTokenError):
        raise HTTPException(401, "Invalid or expired bearer token")


User = Annotated[tuple, Depends(auth)]


def rider(user, id):
    check(user[:2] == ("rider", id), 403, "Rider access required")


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Point(Body):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


Count = Annotated[int, Field(ge=0, le=1000)]


class Actors(Body):
    riders: Count
    restaurants: Count
    customers: Count
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10)


class Order(Body):
    demo_timeout: bool = False
    payment_method: Literal["ONLINE", "COD"] = "ONLINE"
    restaurant_id: str = Field(min_length=1, max_length=100)
    total: int = Field(gt=0, le=10**9, validation_alias=AliasChoices("total", "amount"))
    dropoff: Point | None = Field(
        default=None, validation_alias=AliasChoices("dropoff", "delivery_location")
    )


class Transition(Body):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class PaymentData(Body):
    order_id: str
    amount: int = Field(gt=0)


class Payment(Body):
    id: str = Field(min_length=1, max_length=128)
    type: Literal["payment.succeeded"]
    data: PaymentData


class Question(Body):
    order_id: str
    question: str = Field(
        min_length=1,
        max_length=500,
        validation_alias=AliasChoices("question", "message"),
    )


@app.get("/health")
def health():
    with d.transaction(False) as c:
        c.execute("select 1 from jobs")
    return {"ok": True}


@app.post("/api/eval/actors")
def actors(body: Actors, request: Request):
    check(EVAL, 404, "Disabled")
    limit(("eval", request.client.host if request.client else "local"), 60)
    result = {}
    with d.transaction() as c:
        for role in ("customer", "restaurant", "rider"):
            items = result[role + "s"] = []
            for _ in range(getattr(body, role + "s")):
                id = d.uid()
                a, b = body.near.lat, body.near.lng
                cap = body.rider_capacity if role == "rider" else 0
                c.execute(
                    "insert into actors values(?,?,?,?,?,null)", (id, role, a, b, cap)
                )
                item = dict(id=id, token=token(id, role))
                if cap:
                    item["capacity"] = cap
                    d.ping(
                        c, id, max(-90, min(90, a + random.uniform(-0.002, 0.002))), b
                    )
                items.append(item)
    return result


def get(c, id, user):
    o = c.execute("select * from orders where id=?", (id,)).fetchone()
    check(o, 404, "Order not found")
    role, sub, _ = user
    check(
        role == "admin"
        or (role in ("restaurant", "customer", "rider") and o[role + "_id"] == sub),
        403,
        "Order access denied",
    )
    return o


def view(c, o):
    out = {k: o[k] for k in o.keys() if k not in ("ikey", "fingerprint")}
    out.update(paid=bool(o["paid"]), location=None, eta_seconds=None)
    if o["status"] == "DELIVERED":
        out["eta_seconds"] = 0
    if o["rider_id"] and o["status"] in ("READY", "PICKED_UP"):
        a, b, t = c.execute(
            "select lat,lng,ping from actors where id=?", (o["rider_id"],)
        ).fetchone()
        out["online"] = time.time() - t < 60
        out["location"] = dict(lat=a, lng=b, at=t)
        if out["online"]:
            route = d.itinerary(c, o["rider_id"])
            out["eta_seconds"] = next((stop["eta_seconds"] for stop in route["stops"]
                                       if stop["order_id"] == o["id"] and stop["action"] == "dropoff"), None)
            out["eta_source"] = route["speed_source"]
    refund = None
    if o["status"] == "CANCELLED" and o["paid"]:
        refund = c.execute("select amount,refunded_at,reason from mock_refunds where order_id=?",
                           (o["id"],)).fetchone()
    out["refund"] = dict(refund) if refund else None
    out["payment_status"] = (
        "REFUNDED" if refund else
        "REFUND_REVIEW" if o["paid"] and o["status"] == "CANCELLED"
        else "PAID" if o["paid"]
        else "VOID" if o["status"] == "CANCELLED"
        else "CASH_DUE" if o["payment_method"] == "COD" else "PENDING"
    )
    if o["issue"]:
        out["eta_seconds"] = None
    return out


@app.post("/api/orders", status_code=201)
def create(
    body: Order,
    user: User,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
):
    check(body.payment_method == "ONLINE", 422, "Standard orders require online payment")
    return place(body, user, key)


@app.post("/api/eval/cod-orders", status_code=201)
def demo_cod(body: Order, user: User,
             key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]):
    check(EVAL and os.getenv("ENABLE_COD_DEMO", "true").lower() == "true", 404, "Disabled")
    check(body.payment_method == "COD", 422, "COD demo only")
    return place(body, user, key)


def place(body, user, key):
    check(user[0] == "customer", 403, "Customer required")
    check(key.strip(), 422, "Empty key")
    with d.transaction() as c:
        prev = c.execute(
            "select * from orders where customer_id=? and ikey=?", (user[1], key)
        ).fetchone()
        check(not body.demo_timeout or EVAL, 403, "Demo timeout requires evaluation mode")
        omit = set() if body.demo_timeout else {"demo_timeout"}
        if body.payment_method == "ONLINE":
            omit.add("payment_method")
        fp = body.model_dump_json(exclude=omit)
        if prev:
            check(prev["fingerprint"] == fp, 409, "Key reused with different order")
            return view(c, prev)
        check(
            c.execute(
                "select 1 from actors where id=? and role='restaurant'",
                (body.restaurant_id,),
            ).fetchone(),
            404,
            "Unknown restaurant",
        )
        a, b = c.execute("select lat,lng from actors where id=?", (user[1],)).fetchone()
        if body.dropoff:
            a, b = body.dropoff.lat, body.dropoff.lng
        id = d.uid()
        now = time.time()
        c.execute(
            """insert into orders(id,customer_id,restaurant_id,total,lat,lng,ikey,fingerprint,status,created,updated,payment_method)
            values(?,?,?,?,?,?,?,?,'PLACED',?,?,?)""",
            (id, user[1], body.restaurant_id, body.total, a, b, key, fp, now, now, body.payment_method),
        )
        return view(c, get(c, id, user))


@app.post("/api/orders/{id}/status")
def status(id: str, body: Transition, user: User):
    with d.transaction() as c:
        o = get(c, id, user)
        d.mark_changed(id, o["rider_id"])
        s = body.status
        allowed = {
            "ACCEPTED": ("PLACED", "restaurant"),
            "READY": ("ACCEPTED", "restaurant"),
            "PICKED_UP": ("READY", "rider"),
            "DELIVERED": ("PICKED_UP", "rider"),
        }
        if s == "CANCELLED":
            check(o["status"] in ("PLACED", "ACCEPTED", "READY"), 409, "Cannot cancel")
            check(
                user[0] in ("admin", "restaurant")
                or (user[0] == "customer" and o["status"] == "PLACED"),
                403,
                "Cancellation forbidden",
            )
            c.execute("delete from jobs where oid=?", (id,))
            c.execute(
                "update offers set state='cancelled' where oid=? and state in ('pending','accepted')",
                (id,),
            )
        else:
            prev, role = allowed[s]
            check(user[0] in (role, "admin"), 403, "Wrong role")
            check(
                o["status"] == prev and (o["paid"] or o["payment_method"] == "COD"), 409, "Illegal transition or unpaid"
            )
            if s == "DELIVERED":
                check(not o["issue"], 409, "Resolve delivery exception first")
                check(o["paid"], 409, "Collect COD through the delivery endpoint")
            if s == "PICKED_UP":
                check(o["rider_id"], 409, "No rider")
            if s == "READY":
                now = time.time()
                c.execute("insert into prep_history values(?,?,?,?)",
                          (id,o["restaurant_id"],now,max(0,now-o["updated"])))
                c.execute("insert into dispatch_stats(oid,ready) values(?,?)",(id,time.time()))
                c.execute("insert into jobs values(?,0)", (id,))
        c.execute(
            "update orders set status=?,updated=? where id=?", (s, time.time(), id)
        )
        return view(c, get(c, id, user))


@app.post("/api/riders/{id}/location")
def location(id: str, body: Point, user: User):
    rider(user, id)
    with d.transaction() as c:
        d.ping(c, id, body.lat, body.lng)
    return {"ok": True}


@app.get("/api/riders/{id}/offers")
def offers(id: str, user: User):
    rider(user, id)
    with d.transaction(False) as c:
        return {
            "offers": [
                dict(r)
                for r in c.execute(
                    "select id offer_id,oid order_id,expires expires_at from offers where rid=? and state='pending' and expires>?",
                    (id, time.time()),
                )
            ]
        }


@app.post("/api/riders/{id}/offers/{offerId}/accept")
def accept(id: str, offerId: str, user: User):
    rider(user, id)
    with d.transaction() as c:
        offer = c.execute(
            "select * from offers where id=? and rid=?", (offerId, id)
        ).fetchone()
        check(offer, 404, "Offer not found")
        now = time.time()
        check(
            offer["state"] == "pending" and offer["expires"] > now,
            409,
            "Offer expired or closed",
        )
        cap, last = c.execute(
            "select capacity,ping from actors where id=?", (id,)
        ).fetchone()
        check(not c.execute("select 1 from pauses where rid=? and until>?", (id,now)).fetchone(),
              409, "Rider paused")
        check(now - last < 60 and d.load(c, id) < cap, 409, "Offline or full")
        oid = offer["oid"]
        d.mark_changed(oid,id)
        check(
            c.execute(
                "update orders set rider_id=?,updated=? where id=? and status='READY' and rider_id is null",
                (id, now, oid),
            ).rowcount
        )
        c.execute("update dispatch_stats set accepted=?,batched=? where oid=?",
                  (now,int(d.load(c,id)>1),oid))
        c.execute("update offers set state='accepted' where id=?", (offerId,))
        c.execute("delete from jobs where oid=?", (oid,))
        return view(c, get(c, oid, user))


@app.post("/api/payments/webhook")
async def payment(
    request: Request,
    body: Payment,
    signature: Annotated[str, Header(alias="X-Signature")],
):
    raw = await request.body()
    try:
        fields = dict(part.strip().split("=", 1) for part in signature.split(","))
        stamp = fields["t"]
        expected = hmac.new(
            SECRET.encode(), stamp.encode() + b"." + raw, "sha256"
        ).hexdigest()
        check(
            abs(time.time() - int(stamp)) <= 300
            and hmac.compare_digest(expected, fields["v1"]),
            401,
            "Invalid signature",
        )
    except (KeyError, ValueError, TypeError):
        raise HTTPException(401, "Malformed signature")
    return await asyncio.to_thread(record, body)


def record(body):
    with d.transaction() as c:
        oid = body.data.order_id
        d.mark_changed(oid)
        o = c.execute("select * from orders where id=?", (oid,)).fetchone()
        check(o, 404, "Unknown order")
        check(
            o["payment_method"] == "ONLINE" and o["total"] == body.data.amount and o["status"] == "PLACED",
            409,
            "Payment mismatch or closed",
        )
        check(
            c.execute(
                "insert or ignore into payments values(?,?)", (body.id, oid)
            ).rowcount,
            409,
            "Duplicate payment",
        )
        c.execute("update orders set paid=1,updated=? where id=?", (time.time(), oid))
    return {"ok": True}


@app.get("/api/orders/{id}")
def read(id: str, user: User):
    with d.transaction(False) as c:
        return view(c, get(c, id, user))


@app.get(
    "/api/orders/{id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def track(id: str, user: User):
    # Authorize every connection before joining a shared feed.
    def authorize():
        with d.transaction(False) as c:
            get(c, id, user)
    await asyncio.to_thread(authorize)

    async def events():
        prev = None
        feed = app.state.hub.subscribe(id, lambda: read(id, user))
        try:
            async for current in feed:
                if time.time() >= user[2]:
                    break
                if current != prev:
                    yield "data: " + json.dumps(current) + "\n\n"
                    prev = current
                else:
                    yield ": ping\n\n"
                if current["status"] in ("CANCELLED", "DELIVERED"):
                    break
        finally:
            await feed.aclose()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/support/ask")
def ask(body: Question, user: User):
    limit(("support", user[1]), 30)
    read(body.order_id, user)
    def lookup():
        with d.transaction(False) as c:
            return enrich(c, view(c, get(c, body.order_id, user)))
    return answer(body.question, lookup)


@app.get("/api/riders/{id}/route")
def route(id: str, user: User):
    """Precedence-constrained route with per-stop arrival estimates."""
    rider(user, id)
    with d.transaction(False) as c:
        return d.itinerary(c, id)


# The bundled verifier belongs only to this evaluation deployment.
# Other installations must supply their own salt:hash value.
DEFAULT_VERIFIER = "92bba41ae2e8e1fb83380fafa1170833:1b8b435c8c5addde4428dac89bc5b4507e34d4ae08c39196a479a84bc5e8a397"
COOKIE = "__Host-tomato-ops"
sessions = {}


class Login(Body):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


def admin_verifier():
    fallback = DEFAULT_VERIFIER if os.getenv("RENDER_EXTERNAL_HOSTNAME") == "tomato-live-u1n7.onrender.com" and EVAL else ""
    return os.getenv("ADMIN_VERIFIER", fallback)


def same_origin(request):
    origin = request.headers.get("origin")
    check(not origin or origin == "https://" + request.headers["host"], 403, "Invalid origin")


@app.post("/api/admin/login")
def login(body: Login, request: Request):
    same_origin(request)
    limit(("login", request.client.host if request.client else "local"), 8)
    verifier = admin_verifier()
    check(verifier, 503, "Admin login not configured")
    salt, expected = verifier.split(":")
    actual = hashlib.pbkdf2_hmac("sha256", body.password.encode(), bytes.fromhex(salt), 600000)
    check(hmac.compare_digest(actual, bytes.fromhex(expected)) and body.username == os.getenv("ADMIN_USERNAME","admin"),
          401, "Invalid username or password")
    sid = secrets.token_urlsafe(32)
    now = time.time()
    with guard:
        for old in list(sessions):
            if sessions[old] <= now:
                sessions.pop(old)
        sessions.pop(request.cookies.get(COOKIE), None)
        check(len(sessions)<100, 429, "Session limit reached")
        sessions[sid] = now + 3600
    response = JSONResponse({"ok":True}, headers={"Cache-Control":"no-store"})
    response.set_cookie(COOKIE, sid, max_age=3600, secure=True, httponly=True, samesite="strict", path="/")
    return response


@app.post("/api/admin/logout")
def logout(request: Request):
    same_origin(request)
    with guard:
        sessions.pop(request.cookies.get(COOKIE), None)
    response = JSONResponse({"ok":True})
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict", path="/")
    return response


def ops_user(request: Request, credentials=Security(HTTPBearer(auto_error=False))):
    if credentials:
        return auth(credentials)
    with guard:
        expiry = sessions.get(request.cookies.get(COOKIE), 0)
    check(expiry > time.time(), 401, "Sign in required")
    return ("admin", "dashboard", expiry)


@app.get("/api/admin/delays")
def delays(user: Annotated[tuple, Depends(ops_user)]):
    check(user[0] == "admin", 403, "Admin required")
    with d.transaction(False) as c:
        return [
            {"order_id": o["id"], "reason": classify(enrich(c, view(c, o)))}
            for o in c.execute(
                "select * from orders where status not in ('DELIVERED','CANCELLED') order by updated limit 500"
            )
        ]


@app.get("/api/eval/metrics")
def metrics():
    """Aggregate queue and fleet snapshot without customer or rider identifiers."""
    check(EVAL, 404, "Disabled")
    now = time.time()
    with d.transaction(False) as c:
        result = dict(c.execute("""
            select (select count(*) from pauses where until>?) paused,
                   (select count(*) from actors where role='rider' and ping>?) online,
                   (select count(*) from jobs) queued,
                   (select count(*) from offers where state='pending' and expires>?) pending,
                   (select count(*) from orders where status='DELIVERED') delivered
        """, (now, now-60, now)).fetchone())
        recent = c.execute("""select * from dispatch_stats where ready>=?
                              order by ready desc limit 1000""", (now-3600,)).fetchall()
        def percentile(field, p):
            values = sorted(max(0, row[field]-row["ready"]) for row in recent if row[field] is not None)
            return round(values[(len(values)*p+99)//100-1], 3) if values else None
        result.update(sample=len(recent), offer_p95=percentile("first_offer",95),
                      accept_p95=percentile("accepted",95),
                      retries=sum(max(0,row["attempts"]-1) for row in recent),
                      surge=sum(row["surge"] for row in recent),
                      batched=sum(row["batched"] for row in recent))
        return result


class DeliveryAction(Body):
    action: Literal["UNREACHABLE", "ADDRESS_UNCLEAR", "AVAILABLE", "UPDATE_PIN",
                    "REFUSE_COD", "START_RETURN", "RECEIVE_RETURN", "COLLECT_COD"]
    pin: Point | None = None
    amount: int | None = Field(default=None, strict=True, gt=0)


@app.get("/api/orders/{id}/delivery")
def history(id: str, user: User):
    with d.transaction(False) as c:
        get(c, id, user)
        return {"events": [dict(row) for row in c.execute(
            "select action,actor,at,reason from delivery_events where oid=? order by at", (id,)
        )]}


@app.post("/api/orders/{id}/delivery")
def delivery(id: str, body: DeliveryAction, user: User):
    """Resolve a delivery attempt without freeing capacity before handoff or return."""
    action = body.action
    role = user[0]
    check((body.pin is not None) == (action == "UPDATE_PIN"), 422, "Unexpected or missing pin")
    check((body.amount is not None) == (action == "COLLECT_COD"), 422, "Unexpected or missing amount")
    with d.transaction() as c:
        o = get(c, id, user)
        check(o["status"] == "PICKED_UP", 409, "No active delivery")
        issue, now = o["issue"], time.time()
        cod = o["payment_method"] == "COD"
        waiting = issue in ("UNREACHABLE", "ADDRESS_UNCLEAR")
        reason = issue
        d.mark_changed(id, o["rider_id"])
        if action == "RECEIVE_RETURN":
            check(role in ("restaurant", "admin"), 403, "Restaurant confirmation required")
            check(issue == "RETURN_REQUIRED")
            started = c.execute("select reason from delivery_events where oid=? and action='START_RETURN' order by at desc limit 1", (id,)).fetchone()
            if started and started[0] == "UNREACHABLE" and o["paid"] and not cod:
                reason = "UNREACHABLE"
                c.execute("insert into mock_refunds values(?,?,?,?,?)",
                          (id,o["customer_id"],o["total"],now,reason))
            c.execute("update orders set status='CANCELLED',issue=null where id=?", (id,))
        elif action in ("AVAILABLE", "UPDATE_PIN"):
            check(role == "customer", 403, "Customer required")
            check(waiting and now < o["deadline"], 409, "Response window closed")
            if body.pin:
                check(not c.execute("select 1 from delivery_events where oid=? and action='UPDATE_PIN'", (id,)).fetchone(),
                      409, "Pin already corrected")
                a, b = body.pin.lat, body.pin.lng
                check(d.distance(a,b,o["lat"],o["lng"]) <= 1, 422, "Correction exceeds 1 km")
                c.execute("update orders set lat=?,lng=? where id=?", (a,b,id))
            else:
                check(issue == "UNREACHABLE", 409, "Correct the pin first")
            c.execute("update orders set issue=null,deadline=null where id=?", (id,))
        elif action == "START_RETURN":
            check(role in ("rider", "admin"), 403, "Rider required")
            check(waiting and now >= o["deadline"], 409, "Wait for customer response")
            c.execute("update orders set issue='RETURN_REQUIRED',deadline=null where id=?", (id,))
        else:
            check(role == "rider" or (action == "REFUSE_COD" and role == "customer"), 403, "Rider required")
            check(issue is None or (waiting and action == "REFUSE_COD"))
            a,b,t = c.execute("select lat,lng,ping from actors where id=?", (o["rider_id"],)).fetchone()
            radius = 1 if action == "ADDRESS_UNCLEAR" else 0.2
            check(now-t < 60 and d.distance(a,b,o["lat"],o["lng"]) <= radius,
                  409, "Fresh nearby rider ping required")
            reason = action
            if action == "COLLECT_COD":
                check(cod and body.amount == o["total"], 409, "COD amount mismatch")
                c.execute("update orders set paid=1,status='DELIVERED' where id=?", (id,))
            elif action == "REFUSE_COD":
                check(cod, 409, "COD only")
                c.execute("update orders set issue='RETURN_REQUIRED',deadline=null where id=?", (id,))
            else:
                fast = EVAL and action == "UNREACHABLE" and json.loads(o["fingerprint"]).get("demo_timeout")
                c.execute("update orders set issue=?,deadline=?,attempts=attempts+1 where id=?",
                          (action,now+(5 if fast else 300),id))
        c.execute("insert into delivery_events values(?,?,?,?,?)", (id,action,role,now,reason))
        c.execute("update orders set updated=? where id=?", (now,id))
        return view(c, get(c,id,user))


class Rating(Body):
    stars: int = Field(ge=1, le=5)


def reputation(c, rid):
    count, average, low, customers = c.execute("""
        select count(*),round(avg(stars),2),sum(stars<=2),
               count(distinct case when stars<=2 then customer end)
        from (select stars,customer from reviews where rid=? order by at desc,rowid desc limit 10)
    """, (rid,)).fetchone()
    pause = c.execute("select until from pauses where rid=? and until>?", (rid,time.time())).fetchone()
    return dict(count=count, average=average, low=low or 0, low_customers=customers,
                paused_until=pause[0] if pause else None)


@app.get("/api/riders/{id}/ratings")
def rider_ratings(id: str, user: User):
    rider(user, id)
    with d.transaction(False) as c:
        return reputation(c,id)


@app.post("/api/orders/{id}/rating", status_code=201)
def rate_delivery(id: str, body: Rating, user: User):
    check(user[0] == "customer", 403, "Customer required")
    with d.transaction() as c:
        order = get(c,id,user)
        check(order["status"] == "DELIVERED",409,"Only delivered orders can be rated")
        rid = order["rider_id"]
        now = time.time()
        check(c.execute("insert or ignore into reviews values(?,?,?,?,?)",
                        (id,rid,user[1],body.stars,now)).rowcount,409,"Already rated")
        rep = reputation(c,rid)
        if (body.stars <= 2 and rep["low_customers"] >= 3 and
                rep["low"] * 2 >= rep["count"] and not rep["paused_until"]):
            c.execute("insert or replace into pauses values(?,?)",(rid,now+86400))
            # Withdraw only open offers. Accepted deliveries stay with their rider.
            c.execute("""update jobs set due=0 where oid in
                      (select oid from offers where rid=? and state='pending')""",(rid,))
            c.execute("update offers set state='expired',expires=? where rid=? and state='pending'",
                      (now,rid))
        return {"order_id":id,"stars":body.stars}
