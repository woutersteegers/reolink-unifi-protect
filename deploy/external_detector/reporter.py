"""Report camera-side detections to the stock proxy's AI sink."""

import asyncio
import time

from aiohttp import ClientError


class StockSink:
    # Upstream clears an open event after 2.5 seconds without accepted boxes.
    CLEAR_AFTER = 2.5

    def __init__(self, client, port):
        self.client = client
        self.url = f"http://127.0.0.1:{port}/detections"
        self.lock = asyncio.Lock()
        self.last_boxes = None

    async def _post(self, boxes):
        async with self.client.post(self.url, json={"boxes": boxes}) as response:
            response.raise_for_status()

    async def report(self, boxes):
        async with self.lock:
            await self._post(boxes)
            self.last_boxes = time.monotonic() if boxes else None
        return "arrival_time"

    async def clear_idle(self):
        while True:
            await asyncio.sleep(.25)
            async with self.lock:
                if self.last_boxes is None or time.monotonic() - self.last_boxes <= self.CLEAR_AFTER:
                    continue
                try:
                    await self._post([])
                except (ClientError, OSError, TimeoutError):
                    continue
                self.last_boxes = None
