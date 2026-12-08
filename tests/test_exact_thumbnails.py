import argparse
import asyncio
import logging
import shutil
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from unifi.cams.base import jpeg_size
from unifi.cams.rtsp import RTSPCam


@pytest.fixture
async def camera(tmp_path, monkeypatch):
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser)
    args = parser.parse_args(["--source", "rtsp://fixture", "--ai-min-movement", "0"])
    args.cert = "fixture"
    monkeypatch.setattr("ssl.SSLContext.load_cert_chain", lambda *_: None)
    monkeypatch.setattr(RTSPCam, "start_snapshot_stream", lambda self: None)
    with monkeypatch.context() as setup:
        setup.setattr("unifi.cams.rtsp.tempfile.mkdtemp", lambda: str(tmp_path))
        cam = RTSPCam(args, logging.getLogger("thumbnail-test"))
    cam._motion_snapshot_file = tmp_path / "preview.jpg"
    cam.send = AsyncMock()
    await cam._start_ai_sink("127.0.0.1", 0)
    try:
        yield cam
    finally:
        await cam._close_ai_sidecar()


async def create_jpeg(path):
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is required to exercise the actual crop")
    ffmpeg = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=red:s=640x360",
        "-frames:v",
        "1",
        "-threads",
        "1",
        str(path),
    )
    assert await ffmpeg.wait() == 0
    return path.read_bytes()


@pytest.mark.parametrize("exact", [False, True])
async def test_event_preview_and_object_crop_use_the_selected_frame(
    camera, tmp_path, exact
):
    source = tmp_path / "fixture.jpg"
    image = await create_jpeg(source)
    start_request = asyncio.Event()
    finish_request = asyncio.Event()
    fetched = []
    uploads = []

    async def fetch(request):
        fetched.append(request.match_info["reference"])
        start_request.set()
        await finish_request.wait()
        return web.Response(body=image, content_type="image/jpeg")

    async def upload(request):
        part = await (await request.multipart()).next()
        uploads.append(await part.read())
        return web.Response()

    app = web.Application()
    app.add_routes(
        [
            web.get("/frame/{reference}", fetch),
            web.post("/upload", upload),
        ]
    )
    async with TestServer(app) as server, ClientSession() as client:
        camera.args.detector_thumbnail_port = server.port
        camera.get_snapshot = AsyncMock(return_value=source)
        camera.smart_detect_enabled = {"vehicle"}
        payload = {
            "boxes": [
                {
                    "type": "person",
                    "confidence": 0.1,
                    "coord": [200, 200, 400, 400],
                    "track_id": 78,
                    "zones": [4],
                },
            ],
            "frameWallMs": 123_456,
        }
        if exact:
            # Other camera sources can supply an exact crop without the RTSP snapshot hook.
            camera._make_object_crop = None
            camera.snapshot_dir = None
            payload["frameReadNs"] = 123
        port = camera.sink_runner.addresses[0][1]
        async with client.post(
            f"http://127.0.0.1:{port}/detections", json=payload
        ) as response:
            assert response.status == 200
        descriptor = camera.send.await_args.args[0]["payload"]["descriptors"][0]
        assert descriptor["confidenceLevel"] == 10
        assert descriptor["zones"] == [4]
        if exact:
            assert camera._motion_snapshot is None
            camera.get_snapshot.assert_not_awaited()
            await asyncio.wait_for(start_request.wait(), 1)
            request = asyncio.create_task(
                camera.process_snapshot_request(
                    {
                        "payload": {
                            "what": "motionSnapshot",
                            "uri": str(server.make_url("/upload")),
                        },
                        "responseExpected": False,
                    }
                )
            )
            await asyncio.sleep(0)
            assert not request.done()
            finish_request.set()
            await asyncio.wait_for(request, 2)
            assert uploads == [image]
        else:
            assert camera._motion_snapshot.read_bytes() == image
            assert not fetched
        async with asyncio.timeout(5):
            while not camera._smart_snapshots:
                await asyncio.sleep(0.01)
        assert camera._motion_snapshot.read_bytes() == image
        crop = camera._smart_snapshots[0]
        if exact:
            camera._sink_last_boxes_ts = time.monotonic() - camera.AI_CLEAR_AFTER_SEC
            async with asyncio.timeout(2):
                while camera._motion_event_ts:
                    await asyncio.sleep(0.01)
        else:
            await camera.trigger_motion_stop()
        leave = camera.send.await_args.args[0]["payload"]
        assert leave["smartDetectSnapshots"] == [crop]
        full_frame = camera._smart_snapshot_files[leave["smartDetectSnapshotFullFoV"]]
        assert full_frame.read_bytes() == image
        assert crop["trackerID"] == 78
        path = camera._smart_snapshot_files[crop["smartDetectSnapshot"]]
        assert jpeg_size(path) == (360, 360)
        if exact:
            assert crop["clockBestWall"] == 123_456
            assert fetched == ["123"]
            camera.get_snapshot.assert_not_awaited()


@pytest.mark.parametrize(
    "status, content_type, body",
    [
        (404, "image/jpeg", b""),
        (200, "text/plain", b"not a JPEG"),
        (200, "image/jpeg", b"not a JPEG"),
        (200, "image/jpeg", b"x" * (4 * 1024 * 1024 + 1)),
    ],
)
async def test_failed_frame_fetch_does_not_replace_preview(
    camera, status, content_type, body
):
    async def fetch(_request):
        return web.Response(status=status, content_type=content_type, body=body)

    app = web.Application()
    app.router.add_get("/frame/123", fetch)
    camera._motion_event_ts = 1
    async with TestServer(app) as server:
        camera.args.detector_thumbnail_port = server.port
        assert await camera._fetch_detection_frame(123, 0, True) is None
    assert camera._motion_snapshot is None
    assert not Path(camera._motion_snapshot_file).exists()
