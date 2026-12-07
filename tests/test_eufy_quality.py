import asyncio
import base64
import json
import shutil
import signal
import struct
import subprocess
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import av
import pytest

from unifi.cams.eufy import (
    CLOCK,
    MediaFrame,
    QualityStreams,
    RtpTrack,
    RtspServer,
    Track,
    ffmpeg_args,
)


@pytest.mark.asyncio
async def test_rtsp_shutdown_closes_idle_clients():
    server = RtspServer(None)
    await server.close()
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    try:
        async with asyncio.timeout(1):
            while not server.connections:
                await asyncio.sleep(0)
            await server.close()
            assert await reader.read() == b""
            assert not server.connections
    finally:
        writer.close()
        await writer.wait_closed()
        await server.close()


def test_camera_rtp_timestamp_wraps_consistently_for_reconnected_clients():
    camera_pts = (1 << 32) + 6000
    frame = MediaFrame(0, camera_pts + 6000, (b"\x41next",))
    for channel in (0, 2):
        client = RtpTrack(Track("H264", CLOCK, ""), 0, channel)
        packet = next(client.packetize(frame))
        assert struct.unpack_from("!I", packet, 8)[0] == 12000


def test_eufy_delivery_buffer_grows_to_next_25_ms():
    subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            """
import assert from "node:assert/strict";
import { FramePacer, TICKS_PER_MS } from "./unifi/cams/eufy/adapter.mjs";

let now = 1000;
Object.defineProperty(globalThis, "performance", { value: { now: () => now } });
const delivered = [];
const pacer = new FramePacer(200, (kind, _frame, stamp) => delivered.push([kind, stamp]));
const pushVideo = (media, delay) => {
  now = 1000 + media + delay;
  pacer.push("video", {}, media * TICKS_PER_MS);
};

pushVideo(0, 0);
assert.equal(pacer.bufferMs, 200);
pushVideo(250, 203);
assert.equal(pacer.bufferMs, 225);
pacer.push("audio", {}, 250 * TICKS_PER_MS);

now = 1474;
pacer.flush();
assert.deepEqual(delivered, [["video", 0]]);
now = 1475;
pacer.flush();
assert.deepEqual(delivered, [["video", 0], ["video", 22500], ["audio", 22500]]);

pushVideo(500, 238);
assert.equal(pacer.bufferMs, 250);
pushVideo(1000, 20);
assert.equal(pacer.bufferMs, 250);
pacer.close();

const newSession = new FramePacer(200, () => {});
assert.equal(newSession.bufferMs, 200);
""",
        ],
        check=True,
    )


@pytest.mark.asyncio
async def test_recovery_reuses_the_advertised_port(tmp_path, monkeypatch):
    from unifi.cams import eufy

    for file in ("camera-id", "eufy-session.json"):
        (tmp_path / file).touch()
    attempts = []
    reopened = asyncio.Event()

    @asynccontextmanager
    async def sdk(_, *, try_native):
        yield "rtsp://fixture/source", False

    @asynccontextmanager
    async def p2p_video(_, min_width):
        yield None, (1,), None

    class Publisher:
        def __init__(self, _, *, p2p, min_width):
            self.run = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def serve(self, port):
            attempts.append(port)
            try:
                if len(attempts) == 1:
                    self.run.set_result(None)
                else:
                    reopened.set()
                yield 8554
            finally:
                if not self.run.done():
                    self.run.set_result(None)

        async def wait_ready(self):
            first = len(attempts) == 1
            self.codec, self.fps = ("h264", 15) if first else ("hevc", 30)
            self.sizes = (((1920, 1080) if first else (3840, 2160)), (640, 360))

        def urls(self, port):
            return [f"rtsp://127.0.0.1:{port}/high"]

    monkeypatch.setattr(eufy, "sdk_source", sdk)
    monkeypatch.setattr(eufy, "open_p2p_video", p2p_video)
    monkeypatch.setattr(eufy, "QualityStreams", Publisher)
    monkeypatch.setattr(eufy.asyncio, "sleep", AsyncMock())
    args = SimpleNamespace(
        state_dir=tmp_path,
        port=0,
        min_width=0,
        low_width=640,
        low_height=360,
        software=True,
    )
    formats = []
    task = asyncio.create_task(
        eufy.serve(
            args,
            on_ready=lambda urls, codec, fps, sizes: formats.append(
                (codec, fps, sizes)
            ),
        )
    )
    try:
        await asyncio.wait_for(reopened.wait(), 1)
        assert attempts == [0, 8554]
        assert formats == [
            ("h264", 15, ((1920, 1080), (640, 360))),
            ("hevc", 30, ((3840, 2160), (640, 360))),
        ]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="requires FFmpeg")
async def test_eufy_quality_urls_share_audio_and_video_timeline(tmp_path):
    source = tmp_path / "camera.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-t",
            "8",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-bf",
            "0",
            "-g",
            "21",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
    )
    publisher = QualityStreams(
        ffmpeg_args(str(source), 160, 90, hardware=False, pace_input=True)
    )

    async def read(path):
        async with publisher.open_feed(path) as feed:
            assert [(track.codec, track.rate) for track in feed.tracks] == [
                ("H264", 90000),
                ("MPEG4-GENERIC", 32000),
            ]
            video, audio = {}, {}
            async for frame in feed.frames:
                (audio if frame.track else video)[frame.pts] = frame.units
                if len(video) >= 37:
                    return video, audio
            pytest.fail(f"{path} ended before delivering 37 pictures")

    async with publisher.serve():
        high, medium, low = await asyncio.wait_for(
            asyncio.gather(read("/high"), read("/low"), read("/low")),
            timeout=8,
        )
    video_times = high[0].keys() & medium[0].keys() & low[0].keys()
    assert len(video_times) >= 20
    assert all(medium[0][pts] == low[0][pts] for pts in video_times)
    audio_times = high[1].keys() & medium[1].keys() & low[1].keys()
    assert len(audio_times) >= 35
    assert all(high[1][pts] == medium[1][pts] == low[1][pts] for pts in audio_times)


async def read_rtp_timestamps(url, count):
    address = urlsplit(url)
    reader, writer = await asyncio.open_connection(address.hostname, address.port)

    async def request(method, cseq, target=url, headers=""):
        writer.write(
            f"{method} {target} RTSP/1.0\r\nCSeq: {cseq}\r\n{headers}\r\n".encode()
        )
        await writer.drain()
        status, *lines = (await reader.readuntil(b"\r\n\r\n")).strip().split(b"\r\n")
        assert status == b"RTSP/1.0 200 OK"
        fields = dict(line.lower().split(b": ", 1) for line in lines)
        await reader.readexactly(int(fields.get(b"content-length", 0)))

    try:
        await request("DESCRIBE", 1)
        await request(
            "SETUP",
            2,
            f"{url}/trackID=0",
            "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n",
        )
        await request("PLAY", 3)
        stamps = []
        while len(stamps) < count:
            marker, channel, size = struct.unpack("!BBH", await reader.readexactly(4))
            assert marker == ord("$")
            packet = await reader.readexactly(size)
            if channel == 0 and packet[1] & 0x80:
                stamps.append(struct.unpack_from("!I", packet, 4)[0])
        return stamps
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("node", "ffmpeg", "ffprobe")),
    reason="requires Node.js and FFmpeg",
)
@pytest.mark.parametrize(
    ("native_width", "fps", "codec"),
    [
        (0, 15, "h264"),
        (352, 15, "h264"),
        (352, 30, "h264"),
        (256, 15, "h264"),
        (0, 30, "hevc"),
        (352, 30, "hevc"),
        (352, 15, "hevc"),
    ],
    ids=[
        "p2p",
        "native-30-to-p2p-15",
        "native-15-to-p2p-30",
        "undersized-native",
        "hevc-p2p",
        "hevc-native-15-to-p2p-30",
        "hevc-native-30-to-p2p-15",
    ],
)
async def test_sdk_input_serves_all_stock_proxy_urls(
    tmp_path, native_width, fps, codec
):
    native_usable = native_width >= 320
    native_fps = 30 if fps == 15 else 15
    video_codec = "libx264" if codec == "h264" else "libx265"
    encoder_args = (
        [] if codec == "h264" else ["-x265-params", "pools=1:log-level=error"]
    )
    sdk_codec = "h264" if codec == "h264" else "h265"
    source = tmp_path / "camera.ts"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=320x180:rate={fps}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            "15",
            "-c:v",
            video_codec,
            *encoder_args,
            "-preset",
            "ultrafast",
            "-bf",
            "0",
            "-g",
            str(fps),
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            str(source),
        ],
        check=True,
    )
    frames = []
    with av.open(str(source)) as media:
        for packet in media.demux():
            if packet.pts is None or not packet.size:
                continue
            kind = packet.stream.type
            frames.append(
                {
                    "kind": kind,
                    "at": round(packet.pts * packet.time_base * 1000),
                    "frame": {
                        "codec": sdk_codec if kind == "video" else "aac-lc",
                        "keyframe": kind == "video" and packet.is_keyframe,
                        "data": base64.b64encode(bytes(packet)).decode(),
                    },
                }
            )
    frames.sort(key=lambda row: row["at"])
    capture_times = []
    for row in frames:
        if row["kind"] == "video":
            jitter = (0, 9, -4, 14, -9, 4, 16)
            stamp = row["at"] + jitter[len(capture_times) % len(jitter)]
            row["frame"]["sourceTimestamp"] = stamp
            capture_times.append(stamp)
    expected_rtp_times = [
        (1000 + stamp - capture_times[0]) * 90 for stamp in capture_times
    ]
    (tmp_path / "frames.json").write_text(json.dumps(frames))
    (tmp_path / "camera-id").write_text("fixture")
    (tmp_path / "eufy-session.json").write_text("{}")
    sdk = tmp_path / "sdk.mjs"
    sdk.write_text("""
import { EventEmitter } from "node:events";
import { readFileSync } from "node:fs";
const frames = JSON.parse(readFileSync(new URL("frames.json", import.meta.url)));
export const LoginStatus = { Ok: 0 };
export class FileSessionStore {
  load() { return { accountUserId: "fixture", openudid: "fixture" }; }
}
export class EufyMega extends EventEmitter {
  async login() { return { status: LoginStatus.Ok }; }
  async disconnect() {}
  async getDevice() {
    const url = readFileSync(new URL("native-url", import.meta.url), "utf8");
    return {
      rtsp: () => ({ published: !!url, url }),
      camera: () => ({
        live, snapshotLive: async () => ({ jpeg: Buffer.from([255, 216, 255, 217]) }),
      }),
    };
  }
}
async function live() {
  const feed = new EventEmitter();
  const timers = frames.map(({kind, at, frame}) => setTimeout(() => {
    frame.data = Buffer.from(frame.data, "base64");
    feed.emit(kind, frame);
  }, at - frames[0].at));
  feed.stop = () => timers.forEach(clearTimeout);
  return feed;
}
""")
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        free_port = listener.getsockname()[1]

    native_server = AsyncExitStack()
    native_url = ""
    if native_width:
        native_clip = tmp_path / "native.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={native_width}x{native_width * 9 // 16}:rate={native_fps}",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:sample_rate=32000",
                "-t",
                "2",
                "-c:v",
                video_codec,
                *encoder_args,
                "-preset",
                "ultrafast",
                "-bf",
                "0",
                "-g",
                str(native_fps),
                "-c:a",
                "aac",
                str(native_clip),
            ],
            check=True,
        )
        command = ffmpeg_args(
            str(native_clip), 160, 90, hardware=False, codec=codec, pace_input=True
        )
        source_option = command.index("-i")
        command[source_option:source_option] = ["-stream_loop", "-1"]
        publisher = QualityStreams(command)
        native_port = await native_server.enter_async_context(publisher.serve())
        native_url = f"rtsp://127.0.0.1:{native_port}/high"
    (tmp_path / "native-url").write_text(native_url)

    adaptor = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """
import asyncio
from unittest.mock import patch
from unifi import main
from unifi.cams.rtsp import RTSPCam

class TestCore:
    def __init__(self, args, cam, logger):
        self.cam = cam

    async def run(self):
        high = await self.cam.get_stream_source("video1")
        medium = await self.cam.get_stream_source("video2")
        low = await self.cam.get_stream_source("video3")
        assert not isinstance(self.cam, RTSPCam)
        assert (await self.cam.get_snapshot()).read_bytes() == bytes((255, 216, 255, 217))
        print(high, medium, low, flush=True)
        previous = None
        while True:
            response = await self.cam.process_video_settings({"messageId": 1, "payload": None})
            video = response["payload"]["video"]
            config = (video["video1"]["type"], video["video1"]["fps"], video["video3"]["fps"],
                      video["video1"]["width"], video["video1"]["height"],
                      video["video3"]["width"], video["video3"]["height"])
            assert (video["video2"]["width"], video["video2"]["height"]) == config[5:]
            assert all(video[key]["type"] == config[0] for key in ("video2", "video3"))
            assert video["vinFps"] == config[1]
            assert all(self.cam._emits_h265(key) == (config[0] == "h265")
                       for key in ("video1", "video2", "video3"))
            if config != previous:
                print("format", *config, flush=True)
                previous = config
            await asyncio.sleep(0.05)

main.Core = TestCore
with patch("ssl.SSLContext.load_cert_chain"):
    main.main()
""",
        "--host",
        "127.0.0.1",
        "--cert",
        "unused.pem",
        "--token",
        "fixture",
        "eufy",
        "--eufy-state-dir",
        str(tmp_path),
        "--eufy-sdk",
        str(sdk),
        "--eufy-port",
        str(free_port),
        "--eufy-min-width",
        "320",
        "--lo-width",
        "160",
        "--lo-height",
        "90",
        "--eufy-software",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def probe(url):
        process = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "5000000",
            "-count_frames",
            "-read_intervals",
            "%+#36",
            "-show_entries",
            "stream=codec_name,width,height,sample_rate,nb_read_frames",
            "-of",
            "json",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            return None
        streams = json.loads(stdout)["streams"]
        for stream in streams:
            assert int(stream.pop("nb_read_frames", 0)) >= 3, stderr.decode()
        return streams

    try:
        async with asyncio.timeout(22):
            while line := await adaptor.stdout.readline():
                if line.startswith(b"rtsp://"):
                    break
        urls = line.decode().split()
        rate = native_fps if native_usable else fps
        width, height = (352, 198) if native_usable else (320, 180)
        assert (
            await asyncio.wait_for(adaptor.stdout.readline(), 3)
        ).decode().split() == [
            "format",
            sdk_codec,
            str(rate),
            str(rate),
            str(width),
            str(height),
            "160",
            "90",
        ]
        assert len(urls) == 3
        assert urls[0] != native_url
        assert [urlsplit(url).path for url in urls] == ["/high", "/low", "/low"]
        assert urls[1] == urls[2]
        high, medium, low = await asyncio.gather(*(probe(url) for url in urls))
        assert high == [
            {"codec_name": codec, "width": width, "height": height},
            {"codec_name": "aac", "sample_rate": "32000"},
        ]
        assert (
            medium
            == low
            == [{"codec_name": codec, "width": 160, "height": 90}, high[1]]
        )
        if native_usable:
            await native_server.aclose()
            assert (
                await asyncio.wait_for(adaptor.stdout.readline(), 15)
            ).decode().split() == [
                "format",
                sdk_codec,
                str(fps),
                str(fps),
                "320",
                "180",
                "160",
                "90",
            ]
            async with asyncio.timeout(20):
                while True:
                    high, medium, low = await asyncio.gather(
                        *(probe(url) for url in urls)
                    )
                    if high and medium and low and high[0]["width"] == 320:
                        break
                    await asyncio.sleep(0.25)
            assert high == [
                {"codec_name": codec, "width": 320, "height": 180},
                {"codec_name": "aac", "sample_rate": "32000"},
            ]
            assert (
                medium
                == low
                == [{"codec_name": codec, "width": 160, "height": 90}, high[1]]
            )

        async with asyncio.timeout(8):
            high_pts, medium_pts, low_pts = await asyncio.gather(
                *(read_rtp_timestamps(url, fps * 2 + 5) for url in urls)
            )
        for timeline in (high_pts, medium_pts, low_pts):
            start = expected_rtp_times.index(timeline[0])
            assert timeline == expected_rtp_times[start : start + len(timeline)]
        assert len(set(high_pts) & set(medium_pts) & set(low_pts)) >= 18
    finally:
        await native_server.aclose()
        if adaptor.returncode is None:
            adaptor.send_signal(signal.SIGTERM)
        _, stderr = await asyncio.wait_for(adaptor.communicate(), 10)
        if adaptor.returncode != 0:
            pytest.fail(stderr.decode())


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node.js")
@pytest.mark.parametrize(
    ("published", "has_url"), [(True, True), (True, False), (False, True)]
)
async def test_selects_native_rtsp_only_if_published(tmp_path, published, has_url):
    from unifi.cams import eufy

    url = "rtsp://fixture/native"
    (tmp_path / "camera-id").write_text("fixture")
    (tmp_path / "eufy-session.json").write_text("{}")
    (tmp_path / "rtsp.json").write_text(
        json.dumps(
            {
                "published": published,
                "url": url if has_url else "",
            }
        )
    )
    sdk = tmp_path / "sdk.mjs"
    sdk.write_text("""
import { EventEmitter } from "node:events";
import { readFileSync, writeFileSync } from "node:fs";
const rtsp = JSON.parse(readFileSync(new URL("rtsp.json", import.meta.url)));
export const LoginStatus = { Ok: 0 };
export class FileSessionStore {
  load() { return { accountUserId: "fixture", openudid: "fixture" }; }
}
export class EufyMega extends EventEmitter {
  async login() { return { status: LoginStatus.Ok }; }
  async disconnect() {}
  async getDevice() { return { rtsp: () => rtsp }; }
  async reportedRtspUrl() {
    writeFileSync(new URL("lookup", import.meta.url), "called");
    return "rtsp://fixture/native";
  }
}
""")
    args = SimpleNamespace(
        state_dir=tmp_path, sdk_module=str(sdk), health_port=0, min_width=1920
    )
    async with eufy.sdk_source(args) as (
        source,
        selected_native,
    ):
        assert selected_native is published
        if published:
            assert source == url
        else:
            assert source.name == "media.sock"
    assert (tmp_path / "lookup").exists() is (published and not has_url)


def test_sender_report_maps_reconnected_tracks_to_one_capture_clock(monkeypatch):
    from unifi.cams.eufy import NTP_EPOCH

    monkeypatch.setattr(
        "unifi.cams.eufy.time.time_ns", lambda: 1_700_000_000_000_000_000
    )
    server = RtspServer(None)
    server.reference_time((1 << 33) - 90000)
    picture = MediaFrame(0, 1 << 33, (bytes((0x65,)) + b"picture",), True)
    for channel in (0, 2):
        track = RtpTrack(Track("H264", CLOCK, ""), 0, channel)
        packets = list(track.packetize(picture))
        assert len(packets) == 1
        report = track.sender_report(
            track.timestamp(picture.pts),
            server.reference_time(picture.pts),
            0,
            server.cname,
        )
        assert struct.unpack("!BBH", report[:4]) == (36, channel + 1, len(report) - 4)
        assert struct.unpack("!BBHIIIIII", report[4:32]) == (
            0x80,
            200,
            6,
            track.ssrc,
            1_700_000_001 + NTP_EPOCH,
            0,
            0,
            1,
            len(picture.units[0]),
        )


@pytest.mark.parametrize("size", [(1920, 1080), (3840, 2160), (5120, 2880)])
async def test_eufy_camera_passes_discovered_video_settings(
    monkeypatch, tmp_path, size
):
    import argparse
    from contextlib import asynccontextmanager

    from unifi.cams.eufy import EufyCam

    @asynccontextmanager
    async def managed_input(args, configure_video):
        assert args.port == 8554
        configure_video("hevc", 30, (size, (640, 360)))
        yield [f"rtsp://127.0.0.1:{args.port}/{tier}" for tier in ("high", "low")]

    monkeypatch.setattr("unifi.cams.eufy.which", lambda _: "fixture")
    monkeypatch.setattr("unifi.cams.eufy.managed_input", managed_input)
    parser = argparse.ArgumentParser()
    EufyCam.add_parser(parser)
    args = parser.parse_args(
        ["--eufy-state-dir", str(tmp_path), "--eufy-rtsp-port", "8554"]
    )
    async with EufyCam.adapter(args):
        assert (args.hi_codec, args.lo_codec) == ("h265", "h265")
        assert (args.hi_fps, args.lo_fps) == (30, 30)
        assert (args.hi_width, args.hi_height) == size
        assert (args.lo_width, args.lo_height) == (640, 360)
        assert args.eufy_sources["video1"] == "rtsp://127.0.0.1:8554/high"
        assert args.eufy_sources["video2"] == "rtsp://127.0.0.1:8554/low"
        assert args.eufy_sources["video3"] == "rtsp://127.0.0.1:8554/low"
