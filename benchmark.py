"""Run the simulator against a disposable ASGI process."""
import asyncio
import os

import httpx

os.environ.update(DB_PATH=":memory:", ENABLE_EVAL="true", WEBHOOK_SECRET="local-benchmark")
from main import app
from simulate import simulate


async def run():
    async with app.router.lifespan_context(app):
        await simulate(300, httpx.ASGITransport(app=app))


if __name__ == "__main__":
    asyncio.run(run())
