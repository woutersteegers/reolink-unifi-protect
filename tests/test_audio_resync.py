"""Re-encoded audio gets a continuous timeline; copied audio stays untouched."""

import argparse
import logging
import shlex
import time
from unittest.mock import AsyncMock, patch

import pytest

from unifi.cams.base import UnifiCamBase
from unifi.cams.reolink import Reolink
from unifi.cams.rtsp import RTSPCam

FILTER = f" -af {UnifiCamBase.AUDIO_RESYNC_FILTER}"


def make_cam(*options, camera_type=RTSPCam):
    parser = argparse.ArgumentParser()
    camera_type.add_parser(parser)
    required = (
        ["--source", "rtsp://192.0.2.10/main"]
        if camera_type is RTSPCam
        else ["--username", "test", "--password", "test"]
    )
    cam = camera_type.__new__(camera_type)
    cam.args = parser.parse_args([*required, *options])
    cam.logger = logging.getLogger("test")
    cam._ffmpeg_handles = {}
    cam._stream_meta = {}
    cam._streams = {}
    cam._needs_flv_timestamps = False
    cam._msg_id = 0
    cam._init_time = time.time()
    cam.stream_fps = (20, 10)
    return cam


@pytest.mark.parametrize("stream", ["video1", "video2", "video3"])
def test_default_arguments_resync_the_encoded_audio(stream):
    assert make_cam().get_audio_resync_args(stream) == FILTER


@pytest.mark.parametrize("stream", ["video1", "video2", "video3"])
def test_reolink_arguments_resync_the_encoded_audio(stream):
    assert make_cam(camera_type=Reolink).get_audio_resync_args(stream) == FILTER


@pytest.mark.parametrize(
    "ffmpeg_args",
    [
        "-c:v copy -c:a copy",
        "-c:v copy -acodec copy",
        "-c:v copy",
        "-c:v copy -codec:a aac -af volume=2",
        "-c:v copy -codec:a aac -filter:a volume=2",
        "-c:v copy -codec:a aac -an",
        '-c:v copy -codec:a aac "unbalanced',
    ],
)
def test_no_filter_when_audio_is_not_plainly_encoded(ffmpeg_args):
    cam = make_cam(f"--ffmpeg-args={ffmpeg_args}")
    assert cam.get_audio_resync_args("video1") == ""


def test_no_filter_when_audio_is_disabled():
    cam = make_cam()
    cam.args.no_audio = True
    assert cam.get_audio_resync_args("video1") == ""


def test_last_audio_codec_wins():
    cam = make_cam("--ffmpeg-args=-c:v copy -c:a aac -c:a copy")
    assert cam.get_audio_resync_args("video1") == ""


async def test_pipeline_places_the_filter_before_the_output(monkeypatch):
    cam = make_cam(camera_type=RTSPCam)
    monkeypatch.setattr("unifi.cams.base.subprocess.check_output", lambda _: b"")
    cam.get_stream_source = AsyncMock(return_value="rtsp://192.0.2.10/main")
    with patch("unifi.cams.base.subprocess.Popen") as popen:
        await cam.start_video_stream("video1", "name", ("192.0.2.1", 7550))
    argv = shlex.split(popen.call_args.args[0])
    position = argv.index("-af")
    assert argv[position + 1] == UnifiCamBase.AUDIO_RESYNC_FILTER
    assert argv.index("-i") < position < argv.index("-f")
