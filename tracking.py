"""One latest-value feed per order on the single-process deployment."""
import asyncio
import logging
import time
from collections import defaultdict
from contextlib import suppress


class Hub:
    def __init__(self):
        self.feeds = {}
        self.riders = defaultdict(set)

    def notify(self, keys):
        for key in keys:
            if key in self.feeds:
                self.feeds[key].wake.set()
            for feed in self.riders.get(key, ()):
                feed.wake.set()

    async def subscribe(self, oid, read):
        feed = self.feeds.get(oid)
        if feed is None:
            feed = self.feeds[oid] = Feed()
            feed.task = asyncio.create_task(self.pump(feed, read))
        queue = asyncio.Queue(maxsize=1)
        feed.queues.add(queue)
        feed.wake.set()
        try:
            while True:
                yield await queue.get()
        finally:
            feed.queues.remove(queue)
            if not feed.queues:
                del self.feeds[oid]
                self.bind(feed, None)
                feed.task.cancel()
                with suppress(asyncio.CancelledError):
                    await feed.task

    def bind(self, feed, rider):
        if feed.rider == rider:
            return
        if feed.rider:
            group = self.riders[feed.rider]
            group.discard(feed)
            if not group:
                del self.riders[feed.rider]
        feed.rider = rider
        if rider:
            self.riders[rider].add(feed)

    async def pump(self, feed, read):
        while True:
            feed.wake.clear()
            try:
                order = await asyncio.to_thread(read)
            except Exception:
                logging.exception("Tracking refresh failed")
                await asyncio.sleep(1)
                continue
            # Close the race between reading a new assignment and subscribing
            # to its rider. Re-read once after binding to that rider.
            if order.get("rider_id") != feed.rider:
                self.bind(feed, order.get("rider_id"))
                continue
            for queue in feed.queues:
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(order)
            timeout = 15
            if order.get("online") and order.get("location"):
                timeout = min(timeout, max(.05, order["location"]["at"] + 60 - time.time()))
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(feed.wake.wait(), timeout)


class Feed:
    def __init__(self):
        self.wake = asyncio.Event()
        self.queues = set()
        self.rider = None
