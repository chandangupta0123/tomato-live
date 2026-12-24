import asyncio
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from queue import LifoQueue
from contextlib import contextmanager

DB = os.getenv("DB_PATH", "tomato.db")
RADIUS = float(os.getenv("RADIUS_KM", "5"))


def uid():
    return uuid.uuid4().hex


def connect():
    c = sqlite3.connect(DB, timeout=10, isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("pragma synchronous=NORMAL")
    return c


lock = threading.Lock()
connection = None
readers = LifoQueue()
listener = None
changes = set()


def mark_changed(*keys):
    """Call under the writer lock. One notification batch follows commit."""
    if listener:
        changes.update(key for key in keys if key)


@contextmanager
def transaction(write=True):
    # In-memory databases cannot share independent WAL snapshots.
    if not write and DB != ":memory:":
        reader = readers.get()
        try:
            with reader:
                reader.execute("begin")
                yield reader
        finally:
            readers.put(reader)
        return
    with lock:
        changes.clear()
        with connection as c:
            c.execute("begin immediate" if write else "begin")
            yield c
        # SQLite has committed. Rolled-back writes never reach this point.
        if changes and listener:
            listener(tuple(changes))


def init():
    global connection
    connection = c = connect()
    c.executescript("""
    pragma journal_mode=WAL;
    create table if not exists reviews(
        oid text primary key, rid text not null, customer text not null,
        stars integer not null check(stars between 1 and 5), at real not null);
    create index if not exists recent_reviews on reviews(rid,at desc);
    create table if not exists pauses(rid text primary key, until real not null);
    create table if not exists speeds(rid text primary key,kph real,at real);
    create table if not exists dispatch_stats(
        oid text primary key, ready real, first_offer real, accepted real,
        attempts integer default 0, surge integer default 0, batched integer default 0);
    create index if not exists recent_dispatch on dispatch_stats(ready);
    create table if not exists actors(
      id text primary key, role text, lat real,lng real, capacity integer, ping real);
    create virtual table if not exists geo using rtree(idx,south,north,west,east);
    create table if not exists orders(
      id text primary key,customer_id text,restaurant_id text,total integer,
      lat real,lng real,ikey text,fingerprint text,status text,paid integer default 0,
      rider_id text,created real,updated real,unique(customer_id,ikey));
    create table if not exists prep_history(
      oid text primary key, shop text not null, finished real not null, seconds real not null);
    create index if not exists prep_shop on prep_history(shop,finished desc);
    create index if not exists fleet on actors(ping) where role='rider';
    create index if not exists lifecycle on orders(status);
    create trigger if not exists capacity_guard before update of rider_id,status on orders
    when new.rider_id is not null and new.status in ('READY','PICKED_UP')
      and (select count(*) from orders where rider_id=new.rider_id
           and status in ('READY','PICKED_UP') and id<>new.id)
          >= coalesce((select capacity from actors where id=new.rider_id),0)
    begin
      select raise(abort,'rider capacity exceeded');
    end;
    create index if not exists ready_shop on orders(restaurant_id,rider_id) where status='READY';
    create index if not exists active on orders(rider_id,status);
    create table if not exists payments(id text primary key,order_id text unique);
    create table if not exists jobs(oid text primary key,due real);
    create index if not exists schedule on jobs(due);
    create table if not exists offers(id text primary key,oid text,rid text,expires real,state text);
    create unique index if not exists exclusive on offers(oid) where state in ('pending','accepted');
    create index if not exists live_expiry on offers(expires) where state='pending';
    create index if not exists reserved on offers(rid,state,expires);
    create index if not exists history on offers(oid,rid,state);
    """)
    c.execute("""create table if not exists mock_refunds(
        order_id text primary key, customer_id text not null, amount integer not null,
        refunded_at real not null, reason text not null)""")
    columns = {row[1] for row in c.execute("pragma table_info(orders)")}
    for field in ("payment_method text default 'ONLINE'", "issue text", "deadline real", "attempts integer default 0"):
        if field.split()[0] not in columns:
            c.execute("alter table orders add column " + field)
    c.execute("""create table if not exists delivery_events(
        oid text, action text, actor text, at real, reason text)""")
    c.execute("create index if not exists delivery_history on delivery_events(oid,at)")
    if DB != ":memory:":
        for _ in range(6):
            reader = connect()
            reader.execute("pragma query_only=ON")
            readers.put(reader)


def close():
    with lock:
        connection.close()
        while not readers.empty():
            readers.get_nowait().close()


def distance(a, b, x, y):
    h = (
        math.sin(math.radians(a - x) / 2) ** 2
        + math.cos(math.radians(a))
        * math.cos(math.radians(x))
        * math.sin(math.radians(b - y) / 2) ** 2
    )
    return 12742 * math.asin(math.sqrt(min(1, h)))


def load(c, rid):
    return c.execute(
        "select count(*) from orders where rider_id=? and status in ('READY','PICKED_UP')",
        (rid,),
    ).fetchone()[0]


def ping(c, rid, a, b):
    now = time.time()
    prev = c.execute("select lat,lng,ping from actors where id=?", (rid,)).fetchone()
    if prev and prev[2] and 2 <= now-prev[2] <= 30:
        speed = 3600 * distance(a,b,prev[0],prev[1]) / (now-prev[2])
        if speed <= 75:
            c.execute("""insert into speeds values(?,?,?) on conflict(rid) do update set
                kph=case when excluded.at-at>120 then excluded.kph
                         else 0.7*kph+0.3*excluded.kph end, at=excluded.at""",
                      (rid,min(45,max(6,speed)),now))
    idx = c.execute(
        "update actors set lat=?,lng=?,ping=? where id=? returning rowid",
        (a, b, time.time(), rid),
    ).fetchone()[0]
    mark_changed(rid)
    c.execute("insert or replace into geo values(?,?,?,?,?)", (idx, a, a, b, b))


def nearest(c, a, b, radius, now):
    dy = radius / 110
    dx = dy / max(0.000001, math.cos(math.radians(min(90, abs(a) + dy))))
    if abs(b) + dx >= 180:
        dx = 360
    rows = c.execute(
        """select id,lat,lng,capacity,ping from geo g cross join actors a on a.rowid=g.idx
        where south<=? and north>=? and west<=? and east>=? and ping>?
        and not exists(select 1 from pauses p where p.rid=a.id and p.until>?)""",
        (a + dy, a - dy, b + dx, b - dx, now - 60, now),
    )
    return sorted((distance(a, b, x, y), rid, cap, ping) for rid, x, y, cap, ping in rows)


def dispatch(c, oid, occupancy=None, nearby=None):
    if occupancy is None:
        occupancy = {}
    now = time.time()
    c.execute(
        "update offers set state='expired' where oid=? and state='pending' and expires<=?",
        (oid, now),
    )
    shop = c.execute(
        """select a.lat,a.lng,o.updated from orders o join actors a on a.id=o.restaurant_id
        where o.id=? and o.status='READY' and o.rider_id is null""",
        (oid,),
    ).fetchone()
    if not shop:
        c.execute("delete from jobs where oid=?", (oid,))
        return
    a, b, ready = shop
    surge = (
        now - ready >= 10
        and c.execute("select count(*) from (select 1 from jobs limit 20)").fetchone()[
            0
        ]
        >= 20
    )
    radius = RADIUS * (1.5 if surge else 1)
    # Coordinates are stable while this batch holds the writer lock.
    if nearby is None:
        nearby = {}
    key = (a, b, radius)
    if key not in nearby:
        nearby[key] = nearest(c, a, b, radius, now)
    candidates = nearby[key]
    tried = dict(
        c.execute(
            "select rid,max(expires) from offers where oid=? and state='expired' group by rid",
            (oid,),
        )
    )
    due = now + 1
    # Keep nearest-first dispatch. During surge break equal-distance ties
    # in favor of riders already collecting at the same restaurant.
    compatible = set()
    if surge:
        compatible = {row[0] for row in c.execute("""select rider_id from orders
            where status='READY' and rider_id is not null and restaurant_id=
            (select restaurant_id from orders where id=?)""", (oid,))}
    def priority(row):
        dist, rider_id, _, _ = row
        return tried.get(rider_id, 0), dist, rider_id not in compatible
    if tried or compatible:
        candidates = sorted(candidates, key=priority)
    for d, rid, cap, ping_at in candidates:
        if ping_at <= now - 60:
            continue
        if d > radius:
            continue
        if rid not in occupancy:
            held = c.execute(
                "select count(*) from offers where rid=? and state='pending' and expires>?",
                (rid, now),
            ).fetchone()[0]
            occupancy[rid] = load(c, rid) + held
        if occupancy[rid] >= cap:
            continue
        occupancy[rid] += 1
        due = time.time() + 30
        c.execute("""update dispatch_stats set first_offer=coalesce(first_offer,?),
            attempts=attempts+1,surge=max(surge,?) where oid=?""", (due-30,int(surge),oid))
        c.execute(
            "insert into offers values(?,?,?,?,'pending')", (uid(), oid, rid, due)
        )
        break
    c.execute("update jobs set due=? where oid=?", (due, oid))


def drain():
    with transaction(False) as c:
        if not c.execute(
            "select 1 from jobs where due<=? limit 1", (time.time(),)
        ).fetchone():
            return False
    with transaction() as c:
        jobs = c.execute(
            "select oid from jobs where due<=? order by due limit 24", (time.time(),)
        ).fetchall()
        occupancy = {}  # Only valid under this write transaction.
        nearby = {}
        deadline = time.monotonic() + 0.012
        for row in jobs:
            dispatch(c, row[0], occupancy, nearby)
            if time.monotonic() >= deadline:
                break
    return True


async def worker():
    while True:
        try:
            if await asyncio.to_thread(drain):
                continue
        except Exception:
            logging.exception("Dispatch retry")
        await asyncio.sleep(0.15)


def optimal_route(a, b, pending):
    """Minimize distance over legal stop sequences for up to three orders."""
    if not pending:
        return 0.0, []
    options = []
    for oid, steps in pending.items():
        kind, x, y = steps[0]
        options.append((distance(a, b, x, y), oid, kind, x, y))
    if len(pending) > 3:
        options = [min(options)]
    best = (math.inf, [])
    for leg, oid, kind, x, y in options:
        rest = pending.copy()
        if len(rest[oid]) == 1:
            del rest[oid]
        else:
            rest[oid] = rest[oid][1:]
        remaining, stops = optimal_route(x, y, rest)
        if leg + remaining < best[0]:
            stop = dict(order_id=oid, action=kind, lat=x, lng=y)
            best = leg + remaining, [stop] + stops
    return best


def itinerary(c, rid):
    a, b = c.execute("select lat,lng from actors where id=?", (rid,)).fetchone()
    pending = {}
    for oid, status, x, y, u, v, issue in c.execute(
        """select o.id,o.status,r.lat,r.lng,o.lat,o.lng,o.issue from orders o
        join actors r on o.restaurant_id=r.id where o.rider_id=?
        and o.status in ('READY','PICKED_UP') order by o.created""", (rid,)
    ):
        if issue == "RETURN_REQUIRED":
            pending[oid] = [("return", x, y)]
        else:
            pending[oid] = ([("pickup", x, y)] if status == "READY" else []) + [("dropoff", u, v)]
    km, stops = optimal_route(a, b, pending)
    speed = c.execute("select kph from speeds where rid=? and at>?", (rid,time.time()-120)).fetchone()
    kph = round(speed[0],1) if speed else 20
    elapsed = 0
    for stop in stops:
        # Approximate street distance and effective progress from recent GPS pings.
        x, y = stop["lat"], stop["lng"]
        elapsed += 3600 * 1.18 * distance(a,b,x,y) / kph
        stop["eta_seconds"] = round(elapsed)
        elapsed += 90 if stop["action"] == "pickup" else 45
        a,b = x,y
    return dict(stops=stops, distance_km=round(km,3), speed_kph=kph,
                speed_source="recent_gps" if speed else "default")
