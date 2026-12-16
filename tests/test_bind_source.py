import argparse
import logging
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from unifi.cams.rtsp import RTSPCam
from unifi.core import Core


@pytest.mark.parametrize("bind_source", [False, True])
async def test_source_address_applies_to_both_protect_connections(
    monkeypatch, bind_source
):
    args = argparse.Namespace(
        ip="192.0.2.42",
        host="192.0.2.1",
        mac="001122334455",
        token="fixture",
        cert="fixture.pem",
        rtsp_transport="tcp",
        bind_source=bind_source,
    )
    camera = RTSPCam.__new__(RTSPCam)
    camera.args = args
    camera.logger = logging.getLogger("bind-source-test")
    camera._run = AsyncMock()
    camera.run = AsyncMock()
    camera.close = AsyncMock()
    camera._ffmpeg_handles = {}
    camera._stream_meta = {}
    camera._needs_flv_timestamps = False
    camera.get_stream_source = AsyncMock(return_value="rtsp://camera/main")
    camera.get_base_ffmpeg_args = Mock(return_value="")
    camera.get_extra_ffmpeg_args = Mock(return_value="-c:v copy")
    camera._emits_h265 = Mock(return_value=False)
    monkeypatch.setattr("ssl.SSLContext.load_cert_chain", lambda *_: None)
    connect = AsyncMock(return_value=SimpleNamespace())
    spawn = Mock()
    monkeypatch.setattr("unifi.core.websockets.connect", connect)
    monkeypatch.setattr("unifi.cams.base.subprocess.Popen", spawn)

    await Core(args, camera, camera.logger).run()
    assert connect.call_args.kwargs["local_addr"] == (
        (args.ip, 0) if bind_source else None
    )

    await camera.start_video_stream("video1", "fixture", (args.host, 7550))
    nc = shlex.split(spawn.call_args.args[0].rsplit("|", 1)[1])
    binding = ["-s", args.ip] if bind_source else []
    assert nc == ["nc", *binding, args.host, "7550"]
