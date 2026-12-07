import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from deploy.external_detector.reporter import StockSink


@pytest.mark.asyncio
async def test_stock_report_and_one_delayed_clear():
    reports = []
    cleared = asyncio.Event()

    async def receive(request):
        report = await request.json()
        reports.append(report)
        if not report["boxes"]:
            cleared.set()
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_post("/detections", receive)
    async with TestServer(app) as server, ClientSession() as client:
        sink = StockSink(client, server.port)
        box = {"type": "vehicle", "coord": [100, 200, 300, 400], "track_id": 42}
        assert await sink.report([box]) == "arrival_time"
        task = asyncio.create_task(sink.clear_idle())
        try:
            await asyncio.sleep(.3)
            assert reports == [{"boxes": [box]}]
            sink.last_boxes = time.monotonic() - sink.CLEAR_AFTER - 1
            await asyncio.wait_for(cleared.wait(), 1)
            await asyncio.sleep(.3)
            assert reports == [{"boxes": [box]}, {"boxes": []}]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_report_does_not_advance_idle_deadline():
    sink = StockSink(None, 8099)
    sink._post = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await sink.report([{"type": "vehicle"}])
    assert sink.last_boxes is None
