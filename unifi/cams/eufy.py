"""Eufy camera source and its local H.264 and HEVC RTSP publisher."""

import argparse
import asyncio
import base64
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import time
from argparse import Namespace
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from shutil import which
from statistics import median
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from unifi.cams.base import UnifiCamBase

SDK_SCRIPTS = Path(__file__).resolve().with_suffix("")
CLOCK = 90000
TIME_BASE = Fraction(1, CLOCK)
FRAME = struct.Struct("!BQI")
AAC_FRAME = 2
VIDEO_FORMATS = {0: "h264", 1: "h264", 3: "hevc", 4: "hevc"}
VIDEO_KEYFRAMES = (1, 4)
NTP_EPOCH = 2208988800
SENDER_REPORT_INTERVAL = 5
PAYLOAD_BYTES = 1200
NAL_START = re.compile(rb"\x00\x00\x00?\x01")


class EufyCam(UnifiCamBase):
    def __init__(self, args, logger):
        super().__init__(args, logger)
        self.snapshot_dir = args.eufy_snapshot_dir

    @classmethod
    def add_parser(cls, parser):
        super().add_parser(parser)
        parser.add_argument(
            "--eufy-state-dir",
            type=Path,
            required=True,
            help="Directory containing camera-id and eufy-session.json",
        )
        parser.add_argument(
            "--eufy-sdk",
            default="eufy-sdk",
            help="Node package name or path to the SDK entry point",
        )
        parser.add_argument(
            "--eufy-port",
            type=int,
            default=3001,
            help="Loopback port for SDK health and snapshots",
        )
        parser.add_argument(
            "--eufy-rtsp-port",
            type=int,
            default=0,
            help="Loopback RTSP port for the adaptor (default: dynamic)",
        )
        parser.add_argument(
            "--eufy-min-width",
            type=int,
            default=0,
            help="Wait for at least this video width before publishing streams",
        )
        parser.add_argument(
            "--eufy-software",
            action="store_true",
            help="Use software encoding for the Low stream",
        )
        parser.add_argument(
            "--snapshot-url", "-i", help="HTTP endpoint for camera snapshots"
        )
        parser.add_argument(
            "--eufy-floodlight-cert",
            type=Path,
            help="Enable a paired Protect light with a separate client PEM",
        )
        parser.add_argument(
            "--eufy-floodlight-controller-cert",
            type=Path,
            help="Trust this CloudKey localhost certificate only on the light socket",
        )
        parser.add_argument(
            "--eufy-floodlight-click-to-adopt",
            action="store_true",
            help="Advertise a new light for adoption and pairing in Protect",
        )
        parser.set_defaults(rtsp_transport="tcp", lo_width=640, lo_height=360)

    @classmethod
    @asynccontextmanager
    async def adapter(cls, args):
        if args.rtsp_transport != "tcp":
            raise ValueError("The local Eufy RTSP adapter requires TCP")
        if which("node") is None:
            raise ValueError("The Eufy input requires Node.js")
        if not 1 <= args.eufy_port <= 65535:
            raise ValueError("The Eufy health port must be between 1 and 65535")
        if not 0 <= args.eufy_rtsp_port <= 65535:
            raise ValueError("The Eufy RTSP port must be between 0 and 65535")
        if args.eufy_min_width < 0 or min(args.lo_width, args.lo_height) < 2:
            raise ValueError("Invalid Eufy stream dimensions")

        source = Namespace(
            state_dir=args.eufy_state_dir,
            sdk_module=args.eufy_sdk,
            port=args.eufy_rtsp_port,
            health_port=args.eufy_port,
            min_width=args.eufy_min_width,
            low_width=args.lo_width,
            low_height=args.lo_height,
            software=args.eufy_software,
        )

        # A feature override can disable the light, but cannot supply missing SDK methods.
        features = getattr(args, "camera_features", None) or {}
        allow_spotlight = features.get("flash", True)
        if features.get("flash"):
            args.camera_features = {
                k: v
                for k, v in features.items()
                if k not in ("flash", "hasFlash", "flashRange")
            }

        if (
            args.eufy_floodlight_click_to_adopt or args.eufy_floodlight_controller_cert
        ) and not args.eufy_floodlight_cert:
            raise ValueError("Light enrollment requires --eufy-floodlight-cert")
        if args.eufy_floodlight_cert and allow_spotlight:
            from unifi.floodlight import Floodlight

            source.floodlight = Floodlight(
                args,
                cert=args.eufy_floodlight_cert,
                state_dir=args.eufy_state_dir,
                controller_cert=args.eufy_floodlight_controller_cert,
                click_to_adopt=args.eufy_floodlight_click_to_adopt,
            )

        def configure_video(codec, fps, sizes):
            args.eufy_spotlight = getattr(source, "spotlight_writer", None)
            args.spotlight = allow_spotlight and args.eufy_spotlight is not None
            args.hi_codec = args.lo_codec = "h265" if codec == "hevc" else "h264"
            args.hi_fps = args.lo_fps = fps
            (args.hi_width, args.hi_height), (args.lo_width, args.lo_height) = sizes

        with TemporaryDirectory(prefix="eufy-snapshots-") as directory:
            async with managed_input(source, configure_video) as (high, low):
                args.eufy_sources = {
                    "video1": high,
                    "video2": low,
                    "video3": low,
                }
                args.eufy_snapshot_dir = Path(directory)
                if args.snapshot_url is None:
                    args.snapshot_url = (
                        f"http://127.0.0.1:{args.eufy_port}/snapshot.jpg"
                    )
                yield

    async def get_stream_source(self, stream_index: str) -> str:
        return self.args.eufy_sources[stream_index]

    async def change_video_settings(self, options) -> None:
        seconds = options.get("spotlightDuration")
        if type(seconds) is int and 5 <= seconds <= 900:
            self._spotlight_seconds = seconds

    async def spotlight(self, duration_s: int) -> None:
        writer = self.args.eufy_spotlight
        if not self.args.spotlight or writer.is_closing():
            return
        seconds = (
            duration_s if duration_s > 0 else getattr(self, "_spotlight_seconds", 15)
        )
        try:
            writer.write(f"spotlight {seconds}\n".encode())
            await writer.drain()
        except ConnectionError as error:
            self.logger.warning("Eufy spotlight request failed: %s", error)

    async def get_snapshot(self) -> Path:
        image = self.snapshot_dir / "screen.jpg"
        await self.fetch_to_file(self.args.snapshot_url, image)
        return image

    def _extra_ffmpeg_args(self, stream_index=""):
        return "-c:v copy -c:a copy"

    async def process_video_settings(self, msg):
        response = await super().process_video_settings(msg)
        video = response["payload"]["video"]
        video["vinFps"] = self.args.hi_fps
        for name in ("video1", "video2", "video3"):
            stream = video[name]
            fps = stream["fps"]
            stream["maxFps"] = max(stream["maxFps"], fps)
            if fps not in stream["validFpsValues"]:
                stream["validFpsValues"] = sorted([*stream["validFpsValues"], fps])
        return response

    def _uses_source_recording_clock(self, stream_index):
        return stream_index in ("video1", "video2", "video3")

    def _emits_h265(self, stream_index=""):
        codec = (
            self.args.hi_codec if stream_index in ("", "video1") else self.args.lo_codec
        )
        return codec == "h265"


def auth_main():
    parser = argparse.ArgumentParser(
        description="Create reusable Eufy state with an interactive SDK login."
    )
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--sdk-module", default="eufy-sdk")
    parser.add_argument("--email")
    parser.add_argument("--country", help="Two-letter Eufy account country code")
    parser.add_argument("--camera-id", help="Select an account device by serial number")
    args = parser.parse_args()
    node = which("node")
    if node is None:
        parser.error("Eufy authentication requires Node.js")
    script = SDK_SCRIPTS / "authenticate.mjs"
    result = subprocess.run(
        [
            node,
            str(script),
            str(args.state_dir),
            args.sdk_module,
            args.email or "",
            args.country or "",
            args.camera_id or "",
        ],
        check=False,
    )
    raise SystemExit(result.returncode)


@asynccontextmanager
async def sdk_source(args, *, try_native=True):
    # Keep the Unix socket path short enough for macOS even with a long state path.
    with TemporaryDirectory(prefix="eufy-", dir="/tmp") as directory:
        media_socket = Path(directory) / "media.sock"
        env = dict(
            os.environ,
            EUFY_CAMERA_STATE_DIR=str(args.state_dir.resolve()),
            EUFY_SDK_MODULE=args.sdk_module,
            EUFY_CAMERA_PORT=str(args.health_port),
            EUFY_MEDIA_SOCKET=str(media_socket),
            EUFY_TRY_NATIVE_RTSP=str(int(try_native)),
        )
        process = await asyncio.create_subprocess_exec(
            "node",
            str(SDK_SCRIPTS / "adapter.mjs"),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )

        args.spotlight_writer = None

        light = getattr(args, "floodlight", None)
        light_task = None
        pending = {}

        async def set_light(on, duration_ms):
            key = secrets.token_hex(8)
            settings = {
                "requestId": key,
                "isLedForceOn": on,
                "ledDuration": duration_ms,
            }
            result = pending[key] = asyncio.get_running_loop().create_future()
            try:
                async with asyncio.timeout(4):
                    process.stdin.write(
                        f"changeLightSettings {json.dumps(settings)}\n".encode()
                    )
                    await process.stdin.drain()
                    return await result
            except (TimeoutError, ConnectionError):
                return False
            finally:
                pending.pop(key, None)

        async def read_output():
            nonlocal light_task
            # SDK login may finish after the native RTSP probe times out.
            async for line in process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if isinstance(message, dict):
                    if message.get("event") == "spotlight-ready":
                        args.spotlight_writer = process.stdin
                        if light and light_task is None:
                            light_task = asyncio.create_task(light.run(set_light))
                    elif light and message.get("event") == "lightEvent":
                        state = message["body"]["state"]
                        if state in ("on", "off"):
                            light.report(state == "on")
                        continue
                    elif light and message.get("event") == "lightResult":
                        result = pending.get(message["requestId"])
                        if result and not result.done():
                            result.set_result(message["ok"])
                        continue
                    elif message.get("event") == "adapter-listening":
                        return message
                print(
                    line.decode(errors="replace").rstrip(), file=sys.stderr, flush=True
                )

        logs = None
        native = None
        try:
            async with asyncio.timeout(10):
                message = await read_output()
                if message is None:
                    raise OSError("Eufy SDK adaptor closed before startup")
                native = message.get("rtspUrl")
                print(
                    f"Eufy health and JPEG at http://127.0.0.1:{message['port']}",
                    file=sys.stderr,
                    flush=True,
                )
            logs = asyncio.create_task(read_output())
            if (
                try_native
                and isinstance(native, str)
                and native.startswith(("rtsp://", "rtsps://"))
            ):
                yield native, True
                return
            yield media_socket, False
        finally:
            light = None
            if light_task:
                light_task.cancel()
                await asyncio.gather(light_task, return_exceptions=True)
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            if logs is not None:
                await logs


async def serve(args, *, on_ready):
    from av import FFmpegError

    for file in ("camera-id", "eufy-session.json"):
        if not (args.state_dir / file).is_file():
            raise OSError(f"Missing Eufy state file: {file}")
    port = args.port
    try_native = True
    while True:
        try:
            async with AsyncExitStack() as stack:
                source, native = await stack.enter_async_context(
                    sdk_source(args, try_native=try_native)
                )
                # A restart after the first source ends stays on P2P.
                try_native = False
                if native:
                    codec = await asyncio.to_thread(probe_native_codec, source)
                    p2p = None
                else:
                    p2p = await stack.enter_async_context(
                        open_p2p_video(source, args.min_width)
                    )
                    codec = VIDEO_FORMATS[p2p[1][0]]
                publisher = QualityStreams(
                    ffmpeg_args(
                        source if native else "pipe:0",
                        args.low_width,
                        args.low_height,
                        codec=codec,
                        hardware=sys.platform == "darwin" and not args.software,
                    ),
                    p2p=p2p,
                    min_width=args.min_width,
                )
                async with publisher.serve(port) as active_port:
                    port = active_port
                    await publisher.wait_ready()
                    on_ready(
                        publisher.urls(port),
                        publisher.codec,
                        publisher.fps,
                        publisher.sizes,
                    )
                    await asyncio.shield(publisher.run)
                    raise OSError("Eufy media publisher ended")
        except (OSError, ValueError, FFmpegError) as error:
            print(
                f"Eufy input interrupted: {error}. Restarting the adaptor.",
                file=sys.stderr,
                flush=True,
            )
            await asyncio.sleep(2)


@asynccontextmanager
async def managed_input(args, configure_video):
    ready = asyncio.get_running_loop().create_future()

    def publish(urls, codec, fps, sizes):
        configure_video(codec, fps, sizes)
        if not ready.done():
            ready.set_result(urls)

    task = asyncio.create_task(serve(args, on_ready=publish))
    try:
        await asyncio.wait((ready, task), return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            await task
            raise OSError("Eufy input stopped before startup")
        yield ready.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def read_frame(source):
    async with asyncio.timeout(30):
        kind, pts, size = FRAME.unpack(await source.readexactly(FRAME.size))
        if kind not in (*VIDEO_FORMATS, AAC_FRAME) or not 0 < size <= 16 * 1024 * 1024:
            raise ValueError("Invalid Eufy media frame")
        return kind, pts, await source.readexactly(size)


def aac_config(adts):
    if len(adts) < 7 or adts[0] != 0xFF or adts[1] & 0xF6 != 0xF0:
        raise ValueError("Invalid Eufy AAC header")
    profile = (adts[2] >> 6) + 1
    frequency = (adts[2] >> 2) & 15
    channels = ((adts[2] & 1) << 2) | (adts[3] >> 6)
    if profile != 2 or frequency >= 12 or channels not in (1, 2):
        raise ValueError("Unsupported Eufy AAC configuration")
    return struct.pack("!H", (profile << 11) | (frequency << 7) | (channels << 3))


def probe_native_codec(url):
    import av

    with av.open(url, options={"rtsp_transport": "tcp"}, timeout=(5, 5)) as media:
        video = next(iter(media.streams.video), None)
        if video is None or video.codec_context.name not in ("h264", "hevc"):
            raise ValueError("Eufy native RTSP must provide H.264 or HEVC video")
        return video.codec_context.name


@asynccontextmanager
async def open_p2p_video(media_socket, min_width):
    import av

    source, writer = await asyncio.open_unix_connection(media_socket)
    try:
        with ExitStack() as stack:
            async with asyncio.timeout(35):
                while True:
                    first = await read_frame(source)
                    if first[0] not in VIDEO_KEYFRAMES:
                        continue
                    stack.close()
                    media = stack.enter_context(
                        av.open(BytesIO(first[2]), format=VIDEO_FORMATS[first[0]])
                    )
                    video = media.streams.video[0]
                    width = video.codec_context.width
                    if width and width >= min_width:
                        break
            yield source, first, video
    except asyncio.IncompleteReadError as error:
        raise OSError("Eufy feed closed before the first video keyframe") from error
    finally:
        writer.close()
        await writer.wait_closed()


async def write_p2p_nut(source, first, video, ffmpeg_stdin):
    import av

    _, output = await asyncio.open_connection(sock=ffmpeg_stdin)
    try:
        pending = [first]
        while pending[-1][0] != AAC_FRAME:
            frame = await read_frame(source)
            if frame[1] - first[1] >= 2 * CLOCK:
                raise OSError("Eufy feed did not provide audio")
            pending.append(frame)

        adts = pending[-1][2]
        config = aac_config(adts)
        with (
            av.open(BytesIO(adts), format="aac") as audio,
            av.open(output, "w", format="nut", options={"flush_packets": "1"}) as nut,
        ):
            audio.streams.audio[0].codec_context.extradata = config
            video_stream = nut.add_stream_from_template(video, opaque=True)
            audio_stream = nut.add_stream_from_template(audio.streams.audio[0])
            video_stream.time_base = audio_stream.time_base = TIME_BASE

            async def mux(kind, pts, data):
                if kind == AAC_FRAME:
                    if aac_config(data) != config:
                        raise ValueError("Eufy AAC configuration changed")
                    data = data[7 if data[1] & 1 else 9 :]
                elif VIDEO_FORMATS[kind] != VIDEO_FORMATS[first[0]]:
                    raise ValueError("Eufy video codec changed")
                packet = av.Packet(data)
                packet.stream = audio_stream if kind == AAC_FRAME else video_stream
                packet.time_base = TIME_BASE
                packet.pts = packet.dts = pts
                packet.is_keyframe = kind in VIDEO_KEYFRAMES
                nut.mux_one(packet)
                await output.drain()

            for frame in pending:
                await mux(*frame)
            while True:
                await mux(*await read_frame(source))
    except asyncio.IncompleteReadError:
        pass
    finally:
        output.close()
        await output.wait_closed()


def ffmpeg_args(source, width, height, *, hardware, codec="h264", pace_input=False):
    args = ["ffmpeg", "-nostdin", "-loglevel", "error", "-copyts"]
    if pace_input:
        args += ["-re"]
    if source == "pipe:0":
        args += ["-f", "nut"]
    if source.startswith(("rtsp://", "rtsps://")):
        args += ["-rtsp_transport", "tcp", "-timeout", "5000000"]
    if hardware:
        args += [
            "-hwaccel",
            "videotoolbox",
            "-hwaccel_output_format",
            "videotoolbox_vld",
        ]
        scale = [
            "-filter:v:1",
            f"scale_vt=w={width}:h={height}",
            "-c:v:1",
            f"{codec}_videotoolbox",
            "-allow_sw",
            "0",
            "-realtime",
            "1",
        ]
    else:
        scale = [
            "-filter:v:1",
            f"scale={width}:{height}",
            "-c:v:1",
            "libx265" if codec == "hevc" else "libx264",
            "-preset:v:1",
            "ultrafast",
            "-tune:v:1",
            "zerolatency",
        ]
        if codec == "hevc":
            scale += ["-x265-params:v:1", "log-level=error:pools=1"]
    # File and RTSP inputs may start near zero. The P2P clock already leaves
    # room for AAC priming, so pass its video PTS through unchanged.
    offset = [] if source == "pipe:0" else ["-output_ts_offset", "1"]
    return [
        *args,
        "-i",
        source,
        "-map",
        "0:v:0",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c:v",
        "copy",
        *scale,
        "-b:v:1",
        "750k",
        "-bf:v:1",
        "0",
        "-force_key_frames:v:1",
        "expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+1))",
        "-enc_time_base:v:1",
        "1:90000",
        "-fps_mode:v:1",
        "passthrough",
        "-c:a",
        "aac",
        "-ar",
        "32000",
        "-ac",
        "1",
        "-b:a",
        "32k",
        *offset,
        "-avoid_negative_ts",
        "disabled",
        "-flush_packets",
        "1",
        "-f",
        "nut",
        "pipe:1",
    ]


class QualityStreams:
    def __init__(self, command, *, p2p=None, min_width=0):
        self.command = command
        self.p2p = p2p
        # P2P timestamps are set on the input packet before FFmpeg copies High
        # and encodes Low. Give that source timeline a wall time once.
        self.capture_reference = (p2p[1][1], time.time_ns()) if p2p else None
        self.min_width = min_width
        self.tracks = {}
        self.audio = None
        self.readers = set()
        self.ready = asyncio.Event()
        self.configured = asyncio.Event()
        self.codec = self.fps = self.sizes = None

    async def wait_ready(self):
        # P2P may start with a preview before the camera sends full-size video.
        timeout = 65 if self.p2p is not None and self.min_width else 30
        await asyncio.wait_for(self.configured.wait(), timeout=timeout)
        if self.run.done():
            await self.run
            raise OSError("Eufy media ended before publication")

    def urls(self, port):
        return [f"rtsp://127.0.0.1:{port}{path}" for path in ("/high", "/low")]

    def capture_time(self, pts):
        first_pts, first_ns = self.capture_reference
        return first_ns + (pts - first_pts) * 1_000_000_000 // CLOCK

    def broadcast(self, quality, frame):
        for target, queue in tuple(self.readers):
            if quality is None or target == quality:
                if frame is None or queue.full():
                    self.readers.discard((target, queue))
                    while not queue.empty():
                        queue.get_nowait()
                    queue.put_nowait(None)
                else:
                    queue.put_nowait(frame)

    async def read_program(self, source):
        import av

        try:
            with await asyncio.to_thread(
                av.open, source, format="nut", buffer_size=4096
            ) as media:
                high, low = media.streams.video
                config = high.codec_context
                if config.name not in ("h264", "hevc") or (
                    not config.width or config.width < self.min_width
                ):
                    raise ValueError(
                        "Eufy High input must be H.264 or HEVC and meet the minimum width"
                    )
                if low.codec_context.name != config.name:
                    raise ValueError("Eufy High and Low video codecs must match")
                self.codec = config.name
                outputs = {high.index: "/high", low.index: "/low"}
                annexb = {
                    stream.index: av.bitstream.BitStreamFilterContext(
                        f"{stream.codec_context.name}_mp4toannexb", stream
                    )
                    for stream in (high, low)
                }
                high_pts = set()
                self.tracks = {path: None for path in outputs.values()}
                audio = next(iter(media.streams.audio), None)
                if audio is not None:
                    config = audio.codec_context
                    self.audio = Track(
                        "MPEG4-GENERIC",
                        config.sample_rate,
                        "streamtype=5;profile-level-id=1;mode=AAC-hbr;"
                        f"config={config.extradata.hex()};sizelength=13;indexlength=3;indexdeltalength=3",
                        config.channels,
                    )
                self.ready.set()
                packets = iter(media.demux())
                while (
                    packet := await asyncio.to_thread(next, packets, None)
                ) is not None:
                    if packet.pts is None or not packet.size:
                        continue
                    pts = round(packet.pts * packet.time_base * CLOCK)
                    path = outputs.get(packet.stream.index)
                    if audio is not None and packet.stream.index == audio.index:
                        self.broadcast(None, MediaFrame(1, pts, (bytes(packet),)))
                        continue
                    if path is None:
                        continue
                    if path == "/high" and self.capture_reference is None:
                        self.capture_reference = pts, time.time_ns()
                    keyframe = packet.is_keyframe
                    video = packet.stream.codec_context
                    units = tuple(
                        unit
                        for filtered in annexb[packet.stream.index].filter(packet)
                        for unit in split_nals(bytes(filtered))
                    )
                    if not units:
                        continue
                    if keyframe:
                        try:
                            self.tracks[path] = video_track(units, video.name)
                        except ValueError:
                            units = split_nals(video.extradata or b"") + units
                            self.tracks[path] = video_track(units, video.name)
                    if path == "/high" and self.fps is None:
                        high_pts.add(pts)
                        if (
                            len(high_pts) >= 4
                            and max(high_pts) - min(high_pts) >= 2 * CLOCK
                        ):
                            # The native clock has frame-level precision. Use longer
                            # intervals to smooth jitter in the SDK timestamps.
                            timestamps = sorted(high_pts)
                            if self.p2p is None:
                                period = median(
                                    later - earlier
                                    for earlier, later in zip(
                                        timestamps, timestamps[1:]
                                    )
                                )
                            else:
                                stride = len(timestamps) // 4
                                period = median(
                                    (later - earlier) / (end - start)
                                    for start, earlier in enumerate(
                                        timestamps[:-stride]
                                    )
                                    for end, later in enumerate(
                                        timestamps[start + stride :], start + stride
                                    )
                                )
                            self.fps = max(1, round(CLOCK / period))
                            high_pts.clear()
                    if (
                        not self.configured.is_set()
                        and self.fps
                        and all(self.tracks.values())
                    ):
                        self.sizes = (
                            (high.width, high.height),
                            (low.width, low.height),
                        )
                        if all(width and height for width, height in self.sizes):
                            self.configured.set()
                    self.broadcast(path, MediaFrame(0, pts, units, keyframe))
        finally:
            self.ready.set()
            self.configured.set()
            self.broadcast(None, None)

    @asynccontextmanager
    async def open_feed(self, path):
        await asyncio.wait_for(self.ready.wait(), timeout=10)
        if path not in self.tracks or self.run.done():
            raise KeyError(path)
        queue = asyncio.Queue(maxsize=96)
        reader = (path, queue)
        self.readers.add(reader)
        try:
            async with asyncio.timeout(8):
                while (first := await queue.get()) is not None:
                    if first.keyframe and first.track == 0:
                        break
                else:
                    raise OSError("Eufy feed ended before a keyframe")

            async def frames():
                yield first
                while (
                    frame := await asyncio.wait_for(queue.get(), timeout=5)
                ) is not None:
                    if frame.pts >= first.pts:
                        yield frame

            tracks = (
                (self.tracks[path], self.audio) if self.audio else (self.tracks[path],)
            )
            yield Feed(tracks, first.pts, frames())
        finally:
            self.readers.discard(reader)

    @asynccontextmanager
    async def serve(self, port=0):
        with ExitStack() as stack:
            source = target = None
            if self.p2p is not None:
                source, target = socket.socketpair()
                stack.enter_context(source)
                stack.enter_context(target)
            process = stack.enter_context(
                subprocess.Popen(
                    self.command, stdin=source, stdout=subprocess.PIPE, bufsize=0
                )
            )
            input_task = None
            if source is not None:
                source.close()
                input_task = asyncio.create_task(write_p2p_nut(*self.p2p, target))
            self.run = asyncio.create_task(self.read_program(process.stdout))
            server = RtspServer(self.open_feed, self.capture_time)
            try:
                await server.start(port)
                yield server.port
            finally:
                await server.close()
                input_finished = input_task is not None and input_task.done()
                if process.poll() is None:
                    process.terminate()
                    try:
                        await asyncio.to_thread(process.wait, timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        await asyncio.to_thread(process.wait)
                try:
                    await self.run
                finally:
                    if input_finished:
                        await input_task
                    elif input_task is not None:
                        input_task.cancel()
                        await asyncio.gather(input_task, return_exceptions=True)


def split_nals(data):
    starts = list(NAL_START.finditer(data))
    return tuple(
        data[marker.end() : tail]
        for marker, tail in zip(starts, [m.start() for m in starts[1:]] + [len(data)])
        if marker.end() < tail
    )


@dataclass(frozen=True)
class MediaFrame:
    track: int
    pts: int
    units: tuple[bytes, ...]
    keyframe: bool = False


@dataclass(frozen=True)
class Track:
    codec: str
    rate: int
    fmtp: str
    channels: int = 0

    def sdp(self, index):
        payload = 96 + index
        media = "audio" if self.channels else "video"
        channels = f"/{self.channels}" if self.channels else ""
        return (
            f"m={media} 0 RTP/AVP {payload}\r\n"
            f"a=rtpmap:{payload} {self.codec}/{self.rate}{channels}\r\n"
            f"a=fmtp:{payload} {self.fmtp}\r\na=control:trackID={index}\r\n"
        )


def video_track(units, codec="h264"):
    hevc = codec == "hevc"

    def parameter_set(kind):
        for unit in units:
            nal_type = (unit[0] >> 1) & 63 if hevc else unit[0] & 31
            if nal_type == kind:
                return base64.b64encode(unit).decode()
        raise ValueError("Keyframe is missing codec parameter sets")

    if hevc:
        fmtp = ";".join(
            f"sprop-{name}={parameter_set(kind)}"
            for name, kind in (("vps", 32), ("sps", 33), ("pps", 34))
        )
        return Track("H265", CLOCK, fmtp)
    fmtp = f"packetization-mode=1;sprop-parameter-sets={parameter_set(7)},{parameter_set(8)}"
    return Track("H264", CLOCK, fmtp)


def payloads(track, unit):
    if track.channels:
        # MPEG4-GENERIC AAC-hbr: a single AU, 13-bit size and 3-bit AU index.
        if len(unit) + 4 > PAYLOAD_BYTES:
            raise ValueError("AAC access unit exceeds the RTP packet size")
        yield struct.pack("!HH", 16, len(unit) << 3) + unit
    elif len(unit) <= PAYLOAD_BYTES:
        yield unit
    else:
        if track.codec == "H265":
            header = bytes(((unit[0] & 0x81) | (49 << 1), unit[1]))
            unit_type = (unit[0] >> 1) & 63
        else:
            header = bytes(((unit[0] & 0xE0) | 28,))
            unit_type = unit[0] & 31
        unit = memoryview(unit)[len(header) :]
        step = PAYLOAD_BYTES - len(header) - 1
        for offset in range(0, len(unit), step):
            flags = (0x80 if offset == 0 else 0) | (
                0x40 if offset + step >= len(unit) else 0
            )
            yield header + bytes((flags | unit_type,)) + unit[offset : offset + step]


class RtpTrack:
    def __init__(self, track, index, channel):
        self.track = track
        self.payload = 96 + index
        self.channel = channel
        self.seq = secrets.randbits(16)
        self.ssrc = secrets.randbits(32)
        self.packet_count = self.octet_count = 0
        self.last_report = None

    def sender_report(self, stamp, clock_ns, sent_at, cname):
        seconds, nanoseconds = divmod(clock_ns, 1_000_000_000)
        report = struct.pack(
            "!BBHIIIIII",
            0x80,
            200,
            6,
            self.ssrc,
            (seconds + NTP_EPOCH) & 0xFFFFFFFF,
            (nanoseconds << 32) // 1_000_000_000,
            stamp,
            self.packet_count & 0xFFFFFFFF,
            self.octet_count & 0xFFFFFFFF,
        )
        description = struct.pack("!IBB", self.ssrc, 1, len(cname)) + cname + b"\0"
        description += b"\0" * (-len(description) % 4)
        report += struct.pack("!BBH", 0x81, 202, len(description) // 4) + description
        self.last_report = sent_at
        return struct.pack("!BBH", 0x24, self.channel + 1, len(report)) + report

    def timestamp(self, pts):
        return ((pts * self.track.rate + CLOCK // 2) // CLOCK) & 0xFFFFFFFF

    def packetize(self, frame):
        stamp = self.timestamp(frame.pts)
        packets = [part for unit in frame.units for part in payloads(self.track, unit)]
        for i, packet in enumerate(packets):
            marker = 0x80 if i == len(packets) - 1 else 0
            head = struct.pack(
                "!BBHII", 0x80, self.payload | marker, self.seq, stamp, self.ssrc
            )
            yield struct.pack(
                "!BBH", 0x24, self.channel, len(head) + len(packet)
            ) + head + packet
            self.seq = (self.seq + 1) & 0xFFFF
            self.packet_count += 1
            self.octet_count += len(packet)


@dataclass
class Feed:
    tracks: tuple[Track, ...]
    origin: int
    frames: object


class RtspServer:
    """RTSP 1.0, TCP interleaving, video/AAC, one PLAY per loopback connection."""

    def __init__(self, open_feed, capture_time=None):
        self.open_feed = open_feed
        self.capture_time = capture_time
        self.clock_reference = None
        self.cname = secrets.token_hex(12).encode()
        self.connections = set()
        self.server = None

    def reference_time(self, pts):
        if self.capture_time is not None:
            return self.capture_time(pts)
        if self.clock_reference is None:
            self.clock_reference = pts, time.time_ns()
        first_pts, first_ns = self.clock_reference
        return first_ns + (pts - first_pts) * 1_000_000_000 // CLOCK

    async def start(self, port=0):
        self.server = await asyncio.start_server(self.client, "127.0.0.1", port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server is None:
            return
        self.server.close()
        tasks = tuple(self.connections)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.server.wait_closed()

    async def client(self, reader, writer):
        task = asyncio.current_task()
        self.connections.add(task)
        play = None
        session = secrets.token_hex(8)
        feed = None
        base_url = None
        tracks = {}

        async def send_media():
            try:
                async for frame in feed.frames:
                    if track := tracks.get(frame.track):
                        now = time.monotonic()
                        if (
                            track.last_report is None
                            or now - track.last_report >= SENDER_REPORT_INTERVAL
                        ):
                            writer.write(
                                track.sender_report(
                                    track.timestamp(frame.pts),
                                    self.reference_time(frame.pts),
                                    now,
                                    self.cname,
                                )
                            )
                        writer.writelines(track.packetize(frame))
                        await asyncio.wait_for(writer.drain(), timeout=3)
            finally:
                writer.close()

        async def answer(cseq, code="200 OK", body="", **headers):
            headers["CSeq"] = cseq
            if body:
                headers["Content-Length"] = str(len(body.encode()))
            message = f"RTSP/1.0 {code}\r\n"
            message += "".join(
                f"{name.replace('_', '-')}: {value}\r\n"
                for name, value in headers.items()
            )
            writer.write((message + "\r\n" + body).encode())
            await asyncio.wait_for(writer.drain(), timeout=3)

        try:
            async with AsyncExitStack() as stack:
                try:
                    while True:
                        async with asyncio.timeout(60):
                            first = await reader.readexactly(1)
                            if first == b"$":
                                _, size = struct.unpack(
                                    "!BH", await reader.readexactly(3)
                                )
                                await reader.readexactly(size)
                                continue
                            request = first + await reader.readuntil(b"\r\n\r\n")
                            line, *fields = request.decode().strip().split("\r\n")
                            method, url, _ = line.split()
                            headers = dict(
                                (n.lower(), v.strip())
                                for n, v in (f.split(":", 1) for f in fields)
                            )
                            size = int(headers.get("content-length", "0"))
                            if size < 0 or size > 65536:
                                return
                            if size:
                                await reader.readexactly(size)
                        cseq = headers.get("cseq", "0")
                        if method == "OPTIONS":
                            await answer(
                                cseq,
                                Public="OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN",
                            )
                        elif method == "DESCRIBE" and feed is None:
                            try:
                                feed = await stack.enter_async_context(
                                    self.open_feed(urlsplit(url).path)
                                )
                            except (KeyError, OSError, ValueError, TimeoutError):
                                await answer(cseq, "503 Service Unavailable")
                                return
                            base_url = url.rstrip("/") + "/"
                            sdp = (
                                "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=Camera\r\n"
                                "c=IN IP4 127.0.0.1\r\nt=0 0\r\na=control:*\r\n"
                                + "".join(t.sdp(i) for i, t in enumerate(feed.tracks))
                            )
                            await answer(
                                cseq,
                                body=sdp,
                                Content_Base=base_url,
                                Content_Type="application/sdp",
                            )
                        elif method == "SETUP" and feed is not None and play is None:
                            cli = re.search(
                                r"interleaved=(\d+)-(\d+)", headers.get("transport", "")
                            )
                            idx = re.search(r"/trackID=(\d+)$", url)
                            if (
                                cli is None
                                or idx is None
                                or int(idx[1]) >= len(feed.tracks)
                            ):
                                await answer(cseq, "461 Unsupported Transport")
                                continue
                            index, channel = int(idx[1]), int(cli[1])
                            if channel > 254 or int(cli[2]) != channel + 1:
                                await answer(cseq, "461 Unsupported Transport")
                                continue
                            tracks[index] = RtpTrack(
                                feed.tracks[index],
                                index,
                                channel,
                            )
                            await answer(
                                cseq,
                                Session=session,
                                Transport=(
                                    f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}"
                                ),
                            )
                        elif method == "PLAY" and tracks and play is None:
                            info = ",".join(
                                f"url={base_url}trackID={i};seq={t.seq};rtptime={t.timestamp(feed.origin)}"
                                for i, t in tracks.items()
                            )
                            await answer(
                                cseq, Session=session, Range="npt=0.000-", RTP_Info=info
                            )
                            play = asyncio.create_task(send_media())
                        elif method == "GET_PARAMETER":
                            await answer(cseq, Session=session)
                        elif method == "TEARDOWN":
                            await answer(cseq, Session=session)
                            return
                        else:
                            await answer(cseq, "455 Method Not Valid in This State")
                finally:
                    if play is not None:
                        play.cancel()
                        await asyncio.gather(play, return_exceptions=True)
        except (
            OSError,
            ValueError,
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            pass
        finally:
            writer.close()
            self.connections.discard(task)
