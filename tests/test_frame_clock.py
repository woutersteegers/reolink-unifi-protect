import asyncio
import hashlib
import io
import logging
import socket
import types
from unittest.mock import AsyncMock

from aiohttp import ClientSession, web

from test_clock_sync import flv_tag, read_stream, run_main
from unifi import clock_sync
from unifi.cams.rtsp import RTSPCam
from unifi.frame_clock import FRAME_NOTICE, RecordingClock


def test_clock_publishes_matching_picture_without_changing_recording(monkeypatch):
    picture = b"\x65\x12\x34"
    sample = len(picture).to_bytes(4, "big") + picture
    tags = [
        flv_tag(9, 0, b"\x17\x00" + bytes(3)),
        flv_tag(9, 5000, b"\x17\x01" + bytes(3) + sample),
    ]
    start = 1000.0
    times = [start, start + 0.35, start + 5.35]
    expected = run_main(monkeypatch, tags, times)
    source = b"FLV\x01\x05" + (9).to_bytes(4, "big") + bytes(4) + b"".join(tags)
    out = io.BytesIO()
    monkeypatch.setattr(clock_sync.sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(source)))
    monkeypatch.setattr(clock_sync.sys, "stdout", types.SimpleNamespace(buffer=out))
    ticks = iter(times)
    monkeypatch.setattr(clock_sync.time, "time", lambda: next(ticks))

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        session = bytes(range(16))
        clock_sync.main(types.SimpleNamespace(
            frame_clock=(receiver.getsockname()[1], session.hex())
        ))
        published = FRAME_NOTICE.unpack(receiver.recv(FRAME_NOTICE.size))
    picture_elapsed_ms = read_stream(expected)[-1]["seconds"] * 1000
    expected_wall_ms = round((start + 5.35) * 1000 + picture_elapsed_ms - 5000)
    assert published == (session, hashlib.sha256(sample).digest(), expected_wall_ms)
    assert out.getvalue() == expected


async def test_detection_sink_requires_picture_ids_and_assigns_recording_time(monkeypatch):
    monkeypatch.setattr("unifi.frame_clock.MATCH_TIMEOUT", 0.1)
    loop = asyncio.get_running_loop()
    _, clock = await loop.create_datagram_endpoint(RecordingClock, local_addr=("127.0.0.1", 0))
    port, stale_session = clock.new_recording()
    _, session = clock.new_recording()
    camera = types.SimpleNamespace(
        args=types.SimpleNamespace(external_detector=True),
        logger=logging.getLogger(__name__),
        _frame_clock=clock,
        _on_ai_boxes=AsyncMock(),
    )
    app = web.Application()
    async def handle(request):
        return await RTSPCam._handle_detections(camera, request)

    app.router.add_post("/detections", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    endpoint = f"http://127.0.0.1:{runner.addresses[0][1]}/detections"
    key = bytes(range(32))
    report = {"pictureId": key.hex(), "frameReadNs": 1234, "boxes": [{"type": "vehicle"}]}
    try:
        async with ClientSession() as client:
            pending = asyncio.ensure_future(client.post(endpoint, json=report))
            async with asyncio.timeout(1):
                while key not in clock.pending:
                    await asyncio.sleep(0.001)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.sendto(FRAME_NOTICE.pack(bytes.fromhex(stale_session), key, 1), ("127.0.0.1", port))
                sender.sendto(FRAME_NOTICE.pack(bytes.fromhex(session), key, 2), ("127.0.0.1", port))
            async with await pending as response:
                assert response.headers["X-Detection-Outcome"] == "matched_frame"
            camera._on_ai_boxes.assert_awaited_once_with(
                report["boxes"], frame_wall_ms=2, snapshot_reference=1234
            )
            async with client.post(endpoint, json=report) as response:
                assert response.status == 204
                assert response.headers["X-Detection-Outcome"] == "unmatched_frame"
            async with client.post(endpoint, json={**report, "pictureId": "ab" * 32}) as response:
                assert response.status == 204
            camera._on_ai_boxes.assert_awaited_once()
            async with client.post(endpoint, json={**report, "frameWallMs": 123}) as response:
                assert response.status == 400
            async with client.post(endpoint, json={"boxes": report["boxes"]}) as response:
                assert response.status == 400
                assert "pictureId is required" in await response.text()
            camera._on_ai_boxes.assert_awaited_once()
            async with client.post(endpoint, json={"boxes": []}) as response:
                assert response.status == 200
            camera._on_ai_boxes.assert_awaited_with(
                [], frame_wall_ms=None, snapshot_reference=None
            )
    finally:
        clock.close()
        await runner.cleanup()


async def test_pending_picture_is_discarded_when_recording_restarts():
    loop = asyncio.get_running_loop()
    _, clock = await loop.create_datagram_endpoint(RecordingClock, local_addr=("127.0.0.1", 0))
    try:
        clock.new_recording()
        pending = asyncio.create_task(clock.resolve(bytes(32)))
        await asyncio.sleep(0)
        clock.new_recording()
        assert await pending is None
    finally:
        clock.close()
