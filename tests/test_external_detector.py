import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from unifi.cams import rtsp
from unifi.cams.base import UnifiCamBase
from unifi.cams.rtsp import RTSPCam
from unifi.external_motion import MotionReporter


@pytest.fixture
def camera():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = SimpleNamespace(external_detector=True)
    cam._detector_settings = {}
    cam._external_motion = MotionReporter(cam)
    cam._external_motion_session = None
    cam._external_motion_lock = asyncio.Lock()
    cam._external_motion_seen = 0.0
    cam._session = SimpleNamespace(closed=False)
    cam.logger = logging.getLogger(__name__)
    cam.get_uptime = lambda: 1
    cam.gen_event = lambda name, payload: (name, payload)
    cam.send = AsyncMock()
    return cam


@pytest.fixture
async def client(camera):
    app = web.Application()
    app.router.add_get("/settings", camera._handle_detector_settings)
    app.router.add_post("/motion", camera._handle_external_motion)
    async with TestClient(TestServer(app)) as client:
        yield client


async def test_settings_returns_latest_protect_payloads(camera, client, monkeypatch):
    monkeypatch.setattr(UnifiCamBase, "process_smart_motion_settings", AsyncMock())
    motion = {"enable": True, "zones": {"driveway": {}}}
    smart = {"zones": {"driveway": {"sensitivity": 50, "objectTypes": ["vehicle"]}}}
    await camera.process_smart_motion_settings(
        {"functionName": "ChangeSmartMotionSettings", "payload": {"enable": False}}
    )
    await camera.process_smart_motion_settings(
        {"functionName": "ChangeSmartMotionSettings", "payload": motion}
    )
    await camera.process_smart_motion_settings(
        {"functionName": "ChangeSmartDetectSettings", "payload": smart}
    )

    async with client.get("/settings") as response:
        assert response.status == 200
        assert await response.json() == {
            "ChangeSmartMotionSettings": motion,
            "ChangeSmartDetectSettings": smart,
        }


@pytest.mark.parametrize("body", [[], {}, {"zones": "driveway"}, {"zones": [42]}])
async def test_motion_rejects_invalid_zone_reports(camera, client, body):
    async with client.post("/motion", json=body) as response:
        assert response.status == 400
    camera.send.assert_not_awaited()


def sent_edges(camera):
    return [
        (name, payload["edgeType"], payload.get("levels"))
        for call in camera.send.await_args_list
        for name, payload in call.args
    ]


async def test_motion_reconciles_configured_zones(camera, client):
    settings = {"enable": True, "zones": {"driveway": {}, "walkway": {}}}
    camera._detector_settings["ChangeSmartMotionSettings"] = settings

    async def report(zones):
        async with client.post("/motion", json={"zones": zones}) as response:
            assert response.status == 200

    await report(["driveway", "unknown", "driveway"])
    await report(["driveway"])
    await report(["walkway"])
    settings["enable"] = False
    await report(["walkway"])

    assert sent_edges(camera) == [
        ("EventSmartMotion", "start", {"driveway": 100}),
        ("EventSmartMotion", "stop", None),
        ("EventSmartMotion", "start", {"walkway": 100}),
        ("EventSmartMotion", "stop", None),
    ]
    assert camera._external_motion.started == {}


async def test_motion_expires_after_five_seconds(camera, client, monkeypatch):
    camera._detector_settings["ChangeSmartMotionSettings"] = {
        "enable": True, "zones": {"driveway": {}}
    }
    async with client.post("/motion", json={"zones": ["driveway"]}) as response:
        assert response.status == 200
    seen = camera._external_motion_seen
    ticks = iter((seen + 5, seen + 6))
    clock = SimpleNamespace(monotonic=lambda: seen)

    async def tick(interval):
        assert interval == 1
        now = next(ticks, None)
        if now is None:
            raise asyncio.CancelledError
        assert list(camera._external_motion.started) == ["driveway"]
        clock.monotonic = lambda: now

    monkeypatch.setattr(rtsp, "time", clock)
    monkeypatch.setattr(rtsp, "asyncio", SimpleNamespace(sleep=tick))
    with pytest.raises(asyncio.CancelledError):
        await camera._expire_external_motion()

    assert sent_edges(camera)[-1] == ("EventSmartMotion", "stop", None)
    assert camera._external_motion.started == {}


@pytest.mark.parametrize(
    ("zones", "expected"),
    [
        (["low"], 1.0),
        (["medium"], 0.55),
        (["high"], 0.10),
        (["low", "high"], 0.10),
        (["missing"], 0.75),
        (["invalid"], 0.75),
        ([], 0.75),
    ],
)
def test_external_detection_cutoff(camera, zones, expected):
    camera._detector_settings["ChangeSmartDetectSettings"] = {
        "zones": {
            "low": {"sensitivity": 0},
            "medium": {"sensitivity": 50},
            "high": {"sensitivity": 100},
            "invalid": {"sensitivity": 101},
        }
    }
    assert camera._external_detection_cutoff(zones) == pytest.approx(expected)


JPEG = b"\xff\xd8image\xff\xd9"


@pytest.mark.parametrize(
    ("status", "content_type", "body", "success"),
    [
        (200, "image/jpeg", JPEG, True),
        (200, "text/plain", JPEG, False),
        (200, "image/jpeg", b"invalid", False),
        (200, "image/jpeg", b"\xff\xd8" + b"x" * (4 * 1024 * 1024) + b"\xff\xd9", False),
        (503, "image/jpeg", JPEG, False),
    ],
)
async def test_fetch_detector_frame(camera, tmp_path, status, content_type, body, success):
    async def frame(request):
        assert request.match_info["reference"] == "12345"
        return web.Response(status=status, content_type=content_type, body=body)

    app = web.Application()
    app.router.add_get("/frame/{reference}", frame)
    destination = tmp_path / "frame.jpg"
    destination.write_bytes(b"original")
    async with TestServer(app, host="127.0.0.1") as server:
        camera.args.detector_thumbnail_port = server.port
        assert await camera._fetch_detector_frame(12345, destination) is success
    assert destination.read_bytes() == (JPEG if success else b"original")


async def test_fetch_detector_frame_handles_connection_failure(camera, tmp_path):
    async with TestServer(web.Application(), host="127.0.0.1") as server:
        camera.args.detector_thumbnail_port = server.port

    destination = tmp_path / "frame.jpg"
    assert not await camera._fetch_detector_frame(12345, destination)
    assert not destination.exists()
