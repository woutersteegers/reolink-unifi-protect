import argparse
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from unifi.camera_features import parse_camera_features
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
            "UVC G5 Pro",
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
    assert hello["model"] == "UVC G5 Pro"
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

    await cam.process_param_agreement({"messageId": 1})
    assert cam.gen_response.call_args.args[2]["features"] == features


@pytest.mark.asyncio
async def test_hardware_overrides_are_applied_after_camera_defaults(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "unifi-cam-proxy",
            "--host",
            "127.0.0.1",
            "--cert",
            "unused.pem",
            "--camera-features",
            '{"microphone": false}',
            "rtsp",
            "--source",
            "rtsp://127.0.0.1/high",
        ],
    )
    cam = FrigateCam.__new__(FrigateCam)
    cam.args = parse_args()
    cam._emits_h265 = lambda _: False
    cam._lo_h265_transcoding = lambda _: False

    defaults = await cam.get_feature_flags()
    advertised = await cam.get_advertised_feature_flags()
    assert defaults["mic"] is True
    assert advertised == {**defaults, "mic": 0, "hasMic": False}
    cam.args.camera_features = None
    assert await cam.get_advertised_feature_flags() == defaults


def test_rejects_unknown_model(monkeypatch):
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
            "UVC G5 Proo",
            "rtsp",
            "--source",
            "rtsp://127.0.0.1/high",
        ],
    )
    with pytest.raises(SystemExit) as error:
        parse_args()
    assert error.value.code == 2
