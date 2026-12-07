# Camera-side detections

A detector can read the same camera RTSP URL as the proxy and report boxes
to the existing AI sink. Run the proxy's RTSP source with
`--ai-sink-port 8099 --http-bind-address 127.0.0.1` and run the detector
on that host. Each box uses the stock AI sink's fields.

```python
import asyncio
from contextlib import suppress

from aiohttp import ClientSession, ClientTimeout
from deploy.external_detector.reporter import StockSink


async def report_camera_detections(detections):
    # The application supplies an async iterator of nonempty box lists
    # from its camera stream.
    async with ClientSession(timeout=ClientTimeout(total=1)) as client:
        sink = StockSink(client, 8099)
        idle = asyncio.create_task(sink.clear_idle())
        try:
            async for boxes in detections:
                await sink.report(boxes)
        finally:
            idle.cancel()
            with suppress(asyncio.CancelledError):
                await idle
```

The proxy uses report arrival time and keeps its usual tracking and
filtering. The reporter sends an empty box list once a running detector
stops seeing objects. The bundled camera sidecar can continue using the
same stock sink.
