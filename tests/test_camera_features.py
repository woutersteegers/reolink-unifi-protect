import argparse
import sys
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from unifi.camera_features import (
    fetch_detector_features,
    parse_camera_features,
    parse_detector_capabilities_port,
)
from unifi.cams.frigate import FrigateCam
from unifi.cams.rtsp import RTSPCam
from unifi.main import parse_args


@pytest.mark.parametrize(
    "config",
    [
        "{",
        "[]",
        '{"unknown": false}',
        '{"microphone": 1}',
        '{"hdr": "false"}',
        '{"shutterModes": "auto"}',
        '{"shutterModes": [""]}',
    ],
)
def test_rejects_invalid_feature_config(config):
    with pytest.raises(argparse.ArgumentTypeError):
        parse_camera_features(config)


@pytest.mark.asyncio
async def test_camera_hello_advertises_configured_model_and_features(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "unifi-cam-proxy",
            "--host",
            "127.0.0.1",
            "--cert",
            "unused.pem",
            "--model",
            "Eufy T8420",
            "--camera-features",
            '{"microphone": true, "speaker": true, "hdr": false, "horizontalFlip": false,'
            ' "verticalFlip": false, "accelerometer": false, "shutterModes": [], "spotlight": false}',
            "rtsp",
            "--source",
            "rtsp://127.0.0.1/high",
        ],
    )
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = parse_args()
    cam.args.token = "test-token"
    cam.args.mac = "001122334455"
    cam.args.spotlight = True
    cam.logger = Mock()
    cam.get_uptime = lambda: 0
    cam._emits_h265 = lambda _: False
    cam._lo_h265_transcoding = lambda _: False
    cam.gen_response = Mock()
    cam.send = AsyncMock()

    await cam.init_adoption()

    assert cam.gen_response.call_args.args == ("ubnt_avclient_hello",)
    hello = cam.gen_response.call_args.kwargs["payload"]
    assert hello["model"] == "Eufy T8420"
    features = hello["features"]
    assert features["mic"] == 1
    assert features["videoMode"] == []
    assert features["flashRange"] == 0
    for key in ("hasMic", "speaker", "hasSpeaker", "hasWdr", "hasMotionZones"):
        assert features[key] is True
    for key in (
        "hdr",
        "hasHdr",
        "horizontalFlip",
        "verticalFlip",
        "accelerometer",
        "flash",
        "hasFlash",
    ):
        assert features[key] is False
    cam.send.assert_awaited_once()


@pytest.mark.parametrize("value", ["-1", "0", "65536", "host"])
def test_rejects_invalid_detector_port(value):
    with pytest.raises(argparse.ArgumentTypeError):
        parse_detector_capabilities_port(value)


async def test_detector_capabilities_are_advertised_after_a_failed_lookup(monkeypatch):
    response = {
        "motion": False,
        "objectTypes": ["animal", "animal"],
        "audioTypes": ["bark"],
    }
    requests = []

    async def capabilities(_request):
        requests.append(True)
        if len(requests) == 1:
            return web.Response(status=503)
        return web.json_response(response)

    app = web.Application()
    app.router.add_get("/capabilities", capabilities)
    async with TestServer(app) as server:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "unifi-cam-proxy",
                "--host",
                "127.0.0.1",
                "--cert",
                "unused.pem",
                "--detector-capabilities-port",
                str(server.port),
                "--camera-features",
                '{"microphone": false}',
                "rtsp",
                "--source",
                "rtsp://127.0.0.1/high",
            ],
        )
        cam = FrigateCam.__new__(FrigateCam)
        cam.args = parse_args()
        cam.args.token = "test-token"
        cam.logger = Mock()
        cam.get_uptime = lambda: 0
        cam._emits_h265 = lambda _: False
        cam._lo_h265_transcoding = lambda _: False
        cam.gen_response = Mock()
        cam.send = AsyncMock()

        await cam.init_adoption()
        defaults = cam.gen_response.call_args.kwargs["payload"]["features"]
        assert defaults["smartDetect"] == ["person", "vehicle"]
        assert defaults["hasMotionZones"] is True

        await cam.process_param_agreement({"messageId": 1})
        features = cam.gen_response.call_args.args[2]["features"]
        assert features["smartDetect"] == features["smartDetectTypes"] == ["animal"]
        assert features["motionDetect"] == []
        assert features["hasMotionZones"] is False
        assert features["hasSmartDetect"] is True
        assert features["smartDetectAudioTypes"] == []
        assert features["hasMic"] is False

        response.update(motion=True, objectTypes=[])
        await cam.init_adoption()
        features = cam.gen_response.call_args.kwargs["payload"]["features"]
        assert features["hasMotionZones"] is True
        assert features["motionDetect"] == ["enhanced"]
        assert features["smartDetect"] == features["smartDetectTypes"] == []
        assert features["hasSmartDetect"] is False


@pytest.mark.parametrize(
    "payload",
    [
        "not JSON",
        '{"motion": 1, "objectTypes": []}',
        '{"motion": true, "objectTypes": ["unknown"]}',
        '{"motion": true, "objectTypes": ["person"], "audioTypes": false}',
        '{"motion": true, "objectTypes": ["person"]}' + " " * 4096,
    ],
)
async def test_invalid_detector_payload_keeps_defaults(payload):
    app = web.Application()

    async def capabilities(_request):
        return web.Response(text=payload, content_type="application/json")

    app.router.add_get("/capabilities", capabilities)
    async with TestServer(app) as server:
        assert await fetch_detector_features(server.port, {"person"}) == {}


async def test_detector_lookup_does_not_follow_redirects():
    redirected = []

    async def capabilities(_request):
        raise web.HTTPFound("/other")

    async def other(_request):
        redirected.append(True)
        return web.json_response({"motion": True, "objectTypes": ["person"]})

    app = web.Application()
    app.router.add_get("/capabilities", capabilities)
    app.router.add_get("/other", other)
    async with TestServer(app) as server:
        assert await fetch_detector_features(server.port, {"person"}) == {}
    assert not redirected
