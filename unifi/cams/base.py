import argparse
import asyncio
import atexit
import json
import logging
import os
import re
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import urllib
from abc import ABCMeta, abstractmethod
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Optional

import aiohttp
import packaging
import websockets

from unifi.cams.detection_sink import DetectionSink
from unifi.core import RetryableError
from unifi.hw_check import check_hw

AVClientRequest = AVClientResponse = dict[str, Any]


def jpeg_size(path: Path) -> Optional[tuple[int, int]]:
    """(width, height) from a JPEG's start-of-frame marker, or None if unreadable."""
    try:
        data = path.read_bytes()[:65536]
    except OSError:
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            return (width, height) if width and height else None
        i += 2 + int.from_bytes(data[i + 2 : i + 4], "big")
    return None


class SmartDetectObjectType(Enum):
    PERSON = "person"
    VEHICLE = "vehicle"
    ANIMAL = "animal"


class UnifiCamBase(DetectionSink, metaclass=ABCMeta):
    def __init__(self, args: argparse.Namespace, logger: logging.Logger) -> None:
        self.args = args
        self.logger = logger

        self._msg_id: int = 0
        self._init_time: float = time.time()
        self._streams: dict[str, str] = {}
        self._motion_snapshot: Optional[Path] = None
        self._motion_snapshot_task: Optional[asyncio.Task] = None
        self._motion_snapshot_is_external = False
        # The one scratch file motion snapshots are written to. Reused
        # across events: one leaked ~2MB JPEG per event filled the host's
        # docker.img in a few days.
        self._motion_snapshot_file: Optional[Path] = None
        # Per-object cropped snapshots for the current smart event.
        # Announced in the stop payload's smartDetectSnapshots; Protect
        # then fetches each by filename (GetRequest) and uses the square
        # image as the event's zoomed thumbnail (isRealCropped needs
        # width == height). Without these Protect center-crops the full
        # frame, which on a panorama shows nothing useful.
        self._smart_snapshots: list = []
        self._smart_snapshot_files: dict[str, Path] = {}
        # Smart-detect config pushed by Protect (ChangeSmartDetectSettings):
        # enabled classes, and the zone polygons the user drew in the UI.
        # None = not told yet, allow everything everywhere.
        self.smart_detect_enabled: Optional[set] = None
        self.smart_detect_zones: Optional[dict] = None
        self.smart_exclude_zones: Optional[dict] = None
        # Must stay small: Protect's ds daemon parses trackerID as a u32, and
        # trackerID is derived from this id (see trigger_motion_start). Seeding
        # it from the epoch overflowed that field and every event was dropped.
        self._motion_event_id: int = 0
        self._motion_event_ts: Optional[float] = None
        self._motion_object_type: Optional[SmartDetectObjectType] = None
        self._ffmpeg_handles: dict[str, subprocess.Popen] = {}
        # stream_index -> (stream_name, (host, port)); lets the
        # watchdog respawn a stream Protect isn't actively cycling.
        self._stream_meta: dict[str, tuple[str, tuple[str, int]]] = {}
        self._watchdog_task: Optional[asyncio.Task] = None

        # Set up ssl context for requests
        self._ssl_context = ssl.create_default_context()
        self._ssl_context.check_hostname = False
        self._ssl_context.verify_mode = ssl.CERT_NONE
        self._ssl_context.load_cert_chain(args.cert, args.cert)
        self._session: Optional[websockets.legacy.client.WebSocketClientProtocol] = None
        atexit.register(self.close_streams)

        self._needs_flv_timestamps: bool = False
        self._init_detection_sink()

    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser) -> None:
        cls._add_detection_options(parser)
        parser.add_argument(
            "--ffmpeg-args",
            "-f",
            default="-c:v copy -ar 32000 -ac 1 -codec:a aac -b:a 32k",
            help="Transcoding args for `ffmpeg -i <src> <args> <dst>`",
        )
        parser.add_argument(
            "--rtsp-transport",
            default="tcp",
            choices=["tcp", "udp", "http", "udp_multicast"],
            help="RTSP transport protocol used by stream",
        )
        # --- House: Intel QSV hardware transcode (any source) ---
        # UniFi Protect cannot play a proxied H.265 live stream (the snapshot
        # renders but live view spins forever), so the camera's HEVC main stream
        # must reach Protect as H.264. Measured on this NAS (i5-1235U Iris Xe):
        # HEVC decode 1.12x, but 3840-wide H.264 encode only 0.66x — the encode
        # block is the limit, not the API (VAAPI and QSV performed the same).
        # 2560x776 sustains 1.02x, so scale down as part of the transcode.
        # QSV over VAAPI: VAAPI failed with "Cannot allocate memory" at every
        # size here; QSV via vpp_qsv is stable. (scale_qsv does NOT work — it
        # fails to configure its input pad; vpp_qsv is the working scaler.)
        parser.add_argument(
            "--hw-transcode",
            action="store_true",
            help="Hardware-transcode the high stream to H.264 using --hw-backend",
        )
        parser.add_argument(
            "--hw-backend",
            default="qsv",
            choices=["qsv", "vaapi"],
            help="Hardware backend: qsv for Intel (default), vaapi for AMD/Mesa",
        )
        parser.add_argument(
            "--vaapi-driver",
            default=None,
            help="Optional libva driver override (e.g. iHD or radeonsi); default: auto",
        )
        parser.add_argument(
            "--hw-device",
            default="/dev/dri/renderD128",
            help="DRM render node for hardware transcoding",
        )
        parser.add_argument(
            "--transcode-width",
            default=2560,
            type=int,
            help="Output width for --hw-transcode (height from --transcode-height)",
        )
        parser.add_argument(
            "--transcode-height",
            default=776,
            type=int,
            help="Output height for --hw-transcode",
        )
        parser.add_argument(
            "--transcode-bitrate",
            default="6M",
            help="Target bitrate for the hardware H.264 encode",
        )
        # --- House: honest per-channel codec + resolution advertisement ---
        # Upstream hardcodes every channel as "h264" at 1080p. If the hi stream
        # actually carries HEVC, Protect is told h264, tries to decode it as
        # h264, and live view spins forever (the snapshot still works because
        # ffmpeg renders that separately). Declaring the truth per channel lets
        # the hi stream be H.265 passthrough while the low streams stay H.264 —
        # no transcoding anywhere. Runtime flags so this is tunable without a
        # rebuild.
        parser.add_argument(
            "--hi-codec",
            default="h264",
            choices=["h264", "h265"],
            help="Codec ACTUALLY carried by the high-quality stream (video1)",
        )
        parser.add_argument("--hi-width", default=1920, type=int)
        parser.add_argument("--hi-height", default=1080, type=int)
        parser.add_argument("--hi-fps", default=15, type=int)
        parser.add_argument(
            "--lo-codec",
            default="h264",
            choices=["h264", "h265"],
            help="Codec actually carried by the medium/low streams (video2/3)",
        )
        parser.add_argument("--lo-width", default=1280, type=int)
        parser.add_argument("--lo-height", default=720, type=int)
        parser.add_argument("--lo-fps", default=15, type=int)
        # With camera-level videoCodec=h265 (enhanced encoding) Protect
        # expects EVERY channel to carry HEVC and skips H.264 segments
        # (msr: "TranscodeSegment codec mismatch"). This QSV-encodes the
        # already-H.264 lo channels to HEVC on the iGPU — 1920x576@30
        # measured ~4.4x realtime, so two channels fit easily.
        parser.add_argument(
            "--lo-h265-transcode",
            action="store_true",
            help="Hardware-transcode the medium/low channels to H.265 using --hw-backend",
        )
        parser.add_argument(
            "--lo-transcode-bitrate",
            default="1M",
            help="Bitrate for --lo-h265-transcode",
        )

        parser.add_argument(
            "--lo-audio-args",
            default=None,
            help="Audio args for --lo-h265-transcode only; default: QSV copy, "
            "VA-API AAC 16k mono. For FFmpeg 7 use '-ar 16000 -ac 1 -c:a aac -b:a 32k'",
        )
        parser.add_argument(
            "--no-audio",
            action="store_true",
            help="Disable audio on every channel, including the reolink source",
        )
        parser.add_argument(
            "--lo-scale",
            action="store_true",
            help="With --lo-h265-transcode, scale lower channels to --lo-width x "
            "--lo-height using Intel QSV or VA-API (--hw-backend). A shared relay "
            "is required to consolidate upstream camera connections",
        )

    async def _run(self, ws) -> None:
        self._session = ws
        if not getattr(self, "_hw_checked", False):
            self._hw_checked = True
            await self._check_hw()
        await self.init_adoption()
        self._start_managed_sidecar()
        if self._detector_provider() is not None:
            self._start_external_detector_watchers()
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watch_streams())
        while True:
            try:
                msg = await ws.recv()
            except websockets.exceptions.ConnectionClosed as e:
                # Includes a clean 1000 close (ConnectionClosedOK), which
                # Protect sends e.g. when it rejects a hello; letting that
                # escape crashed the whole process.
                self.logger.info(f"Connection to {self.args.host} was closed: {e}")
                raise RetryableError()

            if msg is not None:
                force_reconnect = await self.process(msg)
                if force_reconnect:
                    self.logger.info("Reconnecting...")
                    raise RetryableError()

    async def run(self) -> None:
        return

    async def get_video_settings(self) -> dict[str, Any]:
        return {}

    async def change_video_settings(self, options) -> None:
        return

    async def reboot_camera(self) -> None:
        """Called when Protect asks the camera to reboot; override to act."""
        return

    async def continuous_move(self, x: int, y: int, z: int) -> None:
        """Called on each Protect PTZ joystick/zoom tick; override to act."""
        return

    async def ptz_position(self) -> Optional[dict[str, Any]]:
        """Reply payload for GetCurrentPosition, or None to just echo the request."""
        return None

    async def spotlight(self, duration_s: int) -> None:
        """Called for Protect's TurnOnColorNightVision (light on for duration_s)."""
        return

    async def ptz_preset(self, payload: dict[str, Any]) -> None:
        """Called for Protect's Preset/Home messages (home view is slot -1)."""
        return

    @abstractmethod
    async def get_snapshot(self) -> Path:
        raise NotImplementedError("You need to write this!")

    @abstractmethod
    async def get_stream_source(self, stream_index: str) -> str:
        raise NotImplementedError("You need to write this!")

    @staticmethod
    def redact_secrets(text: str) -> str:
        # `docker logs` is shared freely; stream URLs carry the camera
        # password (rtsp://user:pass@host), so scrub credentials before any
        # command line or URL is logged. Reolink API URLs carry it as a query
        # parameter instead.
        text = re.sub(r"//[^/@\s\"]+@", "//***:***@", text)
        return re.sub(r"(password=)[^&\s\"']*", r"\1***", text)

    def _hw_transcoding(self, stream_index: str = "") -> bool:
        # Only the HIGH-quality stream is transcoded. Protect opens several
        # channels at once, and this iGPU fits exactly ONE 2560-wide transcode
        # (1.02x); transcoding two starves the encoder and both respawn-loop.
        # The other channels are served from an already-H.264 source instead.
        if not getattr(self.args, "hw_transcode", False):
            return False
        return stream_index in ("", "video1")

    def _lo_h265_transcoding(self, stream_index: str = "") -> bool:
        return getattr(self.args, "lo_h265_transcode", False) and stream_index in (
            "video2",
            "video3",
        )

    def _hw_backend(self) -> str:
        return getattr(self.args, "hw_backend", "qsv")

    async def _check_hw(self) -> None:
        # Once per process: a wrong or unpinned libva driver otherwise shows
        # up only as transcoded channels respawn-looping. Logged, not fatal:
        # passthrough channels still record without the iGPU.
        if not (
            getattr(self.args, "hw_transcode", False)
            or getattr(self.args, "lo_h265_transcode", False)
        ):
            return
        pinned = getattr(self.args, "vaapi_driver", None) or os.environ.get(
            "LIBVA_DRIVER_NAME"
        )
        ok, detail = await check_hw(self.args.hw_device, self._hw_backend(), pinned)
        if ok:
            self.logger.info(f"iGPU check passed: {detail}")
        else:
            self.logger.error(f"iGPU check FAILED: {detail}")

    def _emits_h265(self, stream_index: str = "") -> bool:
        # Channels whose FLV output carries HEVC and therefore needs the
        # unifi.hevc_flv rewrite before clock_sync.
        if self._lo_h265_transcoding(stream_index):
            return True
        return (
            stream_index in ("", "video1")
            and getattr(self.args, "hi_codec", "h264") == "h265"
            and not self._hw_transcoding(stream_index)
        )

    def get_extra_ffmpeg_args(self, stream_index: str = "") -> str:
        args = self._extra_ffmpeg_args(stream_index)
        if getattr(self.args, "no_audio", False):
            args += " -an"
        return args

    # Some cameras (seen on a Reolink doorbell) stamp audio RTP packets with
    # jittery times: 64 ms AAC frames arrive stamped 3 to 200 ms apart. The
    # AAC encoder copies that jitter into the FLV timestamps, and Protect's
    # browser player then gets overlapping and missing audio and never
    # starts. aresample with async rebuilds a continuous audio timeline:
    # every output frame follows the one before it. It follows slow drift
    # against the video with at most 100 samples per second of stretch, and
    # it inserts or drops audio only when the error passes 1 second.
    AUDIO_RESYNC_FILTER = "aresample=async=100:min_hard_comp=1.0"

    def get_audio_resync_args(self, stream_index: str = "") -> str:
        """Audio filter arguments for streams that re-encode audio.

        Returns an empty string for copied or disabled audio (a filter is
        an error there) and when the arguments already hold an audio filter.
        """
        try:
            argv = shlex.split(self.get_extra_ffmpeg_args(stream_index))
        except ValueError:
            return ""
        codec = None
        for flag, value in zip(argv, argv[1:]):
            if flag in ("-c:a", "-codec:a", "-acodec"):
                codec = value
        has_filter = any(
            flag in ("-af", "-filter:a", "-filter_complex", "-an") for flag in argv
        )
        if codec in (None, "copy") or has_filter:
            return ""
        return f" -af {self.AUDIO_RESYNC_FILTER}"

    def _extra_ffmpeg_args(self, stream_index: str = "") -> str:
        if self._hw_backend() == "vaapi":
            if self._lo_h265_transcoding(stream_index):
                # Keep the substream's size; normalize 10-bit input to the
                # 8-bit surfaces used by the HEVC Main encoder.
                lo_fps = getattr(self.args, "lo_fps", None) or 30
                size = (
                    f"w={self.args.lo_width}:h={self.args.lo_height}:"
                    if getattr(self.args, "lo_scale", False)
                    else ""
                )
                audio = getattr(self.args, "lo_audio_args", None) or (
                    "-ar 16000 -ac 1 -codec:a aac -b:a 32k"
                )
                return (
                    f'-vf "scale_vaapi={size}format=nv12" -c:v hevc_vaapi'
                    f" -b:v {self.args.lo_transcode_bitrate} -g {lo_fps} -bf 0 {audio}"
                )
            if self._hw_transcoding(stream_index):
                hi_fps = getattr(self.args, "hi_fps", None) or 30
                return (
                    f'-vf "scale_vaapi=w={self.args.transcode_width}'
                    f':h={self.args.transcode_height}:format=nv12"'
                    f" -c:v h264_vaapi -b:v {self.args.transcode_bitrate}"
                    f" -g {hi_fps} -bf 0"
                    " -ar 16000 -ac 1 -codec:a aac -b:a 32k"
                )
        if self._lo_h265_transcoding(stream_index):
            # Scaling is opt-in; a relay, not the scaler, shares camera sessions.
            # -g = 1s keyframe cadence: hevc_qsv's default GOP is many
            # seconds long, which forced Protect's thumbnailer to decode
            # 8+s of video per event thumb (10-25s, queueing) — the app
            # then falls back to a stale full-frame snapshot.
            lo_fps = getattr(self.args, "lo_fps", None) or 30
            scale = (
                f'-vf "vpp_qsv=w={self.args.lo_width}:h={self.args.lo_height}" '
                if getattr(self.args, "lo_scale", False)
                else ""
            )
            audio = getattr(self.args, "lo_audio_args", None) or "-c:a copy"
            return (
                f"{scale}-c:v hevc_qsv -b:v {self.args.lo_transcode_bitrate}"
                f" -g {lo_fps} {audio}"
            )
        # Post-input (encode) slot: scale + encode H.264, both on the iGPU.
        if self._hw_transcoding(stream_index):
            return (
                f'-vf "vpp_qsv=w={self.args.transcode_width}'
                f':h={self.args.transcode_height}"'
                f" -c:v h264_qsv -b:v {self.args.transcode_bitrate}"
                " -ar 32000 -ac 1 -codec:a aac -b:a 32k"
            )
        return self.args.ffmpeg_args

    async def get_feature_flags(self) -> dict[str, Any]:
        # Protect gates codec support on the CAPABILITIES the camera reports,
        # not on the per-channel "type" in ChangeVideoSettings: the bootstrap
        # keeps a camera-level videoCodec (default h264) that governs decode,
        # and the "enhanced encoding" (H.265) option only exists when the
        # camera's featureFlags.videoCodecs contains "h265" (observed empty
        # for this proxy vs ["h264","h265",...] on real G6/Doorbell cams).
        # Protect renames feature keys on ingest (videoMode->videoModes,
        # motionDetect->motionAlgorithms), so the camera-side key for the
        # codec list is uncertain — send singular and plural forms; unknown
        # keys are ignored.
        # Vocabulary matched to a real G5's measured hello (rjmotion/finch):
        # plural key names, mic as an int, capability booleans alongside.
        codecs = ["h264"]
        if self._emits_h265("video1") or self._lo_h265_transcoding("video2"):
            codecs.append("h265")
        flags = {
            "mic": 1,
            "aec": [],
            "videoMode": ["default"],
            "motionDetect": ["enhanced"],
            # Classes the Reolink's own on-camera AI can emit; also what
            # Protect needs to see for AI Port pairing to make sense.
            # Key spelling on the wire is uncertain (videoCodecs needed
            # the plural form) — send the variants; unknown keys are
            # ignored.
            "smartDetect": ["person", "vehicle", "animal"],
            "smartDetectTypes": ["person", "vehicle", "animal"],
            "smartDetectAudioTypes": [],
            "hasSmartDetect": True,
            "videoCodecs": codecs,
            "audioCodecs": ["aac"],
            "audioStyle": ["nature"],
            "hasHdr": False,
            "hasWdr": True,
            "hasMic": True,
            "hasSpeaker": bool(getattr(self.args, "speaker", False)),
            "hasInfrared": False,
            "hasMotionZones": True,
            "hasPrivacyMask": False,
            "isPtz": False,
            # Protect derives aiPortCompatibleResolutions /
            # supportAiPortResolution from the camera's advertised
            # scaling tiers; without these it computes [] and the AI Port
            # pairing UI never offers the camera. Values mirror a real 4K
            # camera's ladder.
            "maxScaleDownLevel": 2,
            "downScaleResolutions": [[3840, 2160], [2688, 1512], [1920, 1080]],
        }
        if getattr(self.args, "doorbell", False):
            # Protect shows doorbell UI off featureFlags.doorbell
            flags["doorbell"] = True
        if getattr(self.args, "ptz", False):
            # Protect derives isPtz from the short `ptz` key (like `speaker`)
            flags["ptz"] = True
            flags["isPtz"] = True
        if getattr(self.args, "speaker", False):
            # Protect maps hasSpeaker from the camera's short `speaker` key
            flags["speaker"] = True
        if getattr(self.args, "spotlight", False):
            # Protect maps hasFlash/flashRange from `flash`/`flashRange` and then
            # offers its light action (it sends TurnOnColorNightVision)
            flags["flash"] = True
            flags["hasFlash"] = True
            flags["flashRange"] = 10
        flags.update(await self._external_detector_flags())
        return flags

    async def _protect_login(self, session: "aiohttp.ClientSession") -> Optional[str]:
        base = f"https://{self.args.host}"
        async with session.post(
            f"{base}/api/auth/login",
            headers={"Origin": base, "Referer": base + "/"},
            json={
                "username": self.args.protect_ring_user,
                "password": self.args.protect_ring_password,
                "rememberMe": False,
            },
            ssl=False,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Protect login failed: HTTP {resp.status}")
            return resp.headers.get("X-CSRF-Token") or resp.headers.get(
                "X-Updated-CSRF-Token"
            )

    async def trigger_ring(self) -> None:
        # Protect has no camera->NVR ring message; a real ring (push, call
        # screen, thumbnail, chip) comes from the Access doorbell endpoint,
        # which needs a normal login session (an Integration API key gets 401).
        self.logger.info("Doorbell button press detected")
        user = getattr(self.args, "protect_ring_user", None)
        if not user or not getattr(self.args, "protect_ring_password", None):
            self.logger.info("No --protect-ring-user/password; not ringing Protect")
            return
        now = time.time()
        if now - getattr(self, "_last_ring_ts", 0) < 10:
            return
        self._last_ring_ts = now
        base = f"https://{self.args.host}"
        mac = self.args.mac.replace(":", "").upper()
        jar = aiohttp.CookieJar(unsafe=True)
        try:
            async with aiohttp.ClientSession(cookie_jar=jar) as session:
                for attempt in (1, 2):
                    csrf = await self._protect_login(session)
                    headers = {"Origin": base, "Referer": base + "/"}
                    if csrf:
                        headers["X-CSRF-Token"] = csrf
                    async with session.get(
                        f"{base}/proxy/protect/api/cameras",
                        headers=headers,
                        ssl=False,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        cams = await resp.json(content_type=None)
                    cam = next(
                        (
                            c
                            for c in cams
                            if str(c.get("mac", "")).replace(":", "").upper() == mac
                        ),
                        None,
                    )
                    if not cam:
                        self.logger.warning(f"Camera {mac} not found in Protect")
                        return
                    start = int(now * 1000)
                    async with session.post(
                        f"{base}/proxy/protect/api/events/access/action",
                        headers=headers,
                        json={
                            "action": "door_bell",
                            "camera_id": cam["id"],
                            "start_time": start,
                            "end_time": start + 3000,
                        },
                        ssl=False,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        if resp.status in (401, 403) and attempt == 1:
                            continue
                        self.logger.info(f"Rang Protect: HTTP {resp.status}")
                        return
        except Exception as e:
            self.logger.warning(f"Ringing Protect failed: {e}")

    # API for subclasses
    async def trigger_motion_start(
        self,
        object_type: Optional[SmartDetectObjectType] = None,
        descriptors: Optional[list] = None,
        *,
        frame_wall_ms: Optional[int] = None,
        snapshot_fetch: Optional[Callable[[Path], Awaitable[bool]]] = None,
        from_sidecar: bool = False,
    ) -> None:
        if self._detector_owns_events() and not from_sidecar:
            return
        if not self._motion_event_ts:
            stamp = frame_wall_ms if object_type else None
            if stamp is None:
                stamp = int(round(time.time() * 1000))
            payload: dict[str, Any] = {
                # Real wall/monotonic clocks: Protect timestamps each
                # descriptor sample off clockBestWall when persisting
                # smartDetectTracks — zeros make every sample land at
                # epoch 0, the track is discarded, and the event
                # thumbnail cropper has no box to zoom to.
                "clockBestMonotonic": int(self.get_uptime()),
                "clockBestWall": stamp,
                "clockMonotonic": int(self.get_uptime()),
                "clockStream": int(self.get_uptime()),
                "clockStreamRate": 1000,
                "clockWall": stamp,
                "edgeType": "start",
                "eventId": self._motion_event_id,
                "eventType": "motion",
                "levels": {"0": 47},
                "motionHeatmap": "",
                "motionSnapshot": "",
            }
            if object_type:
                if descriptors is None:
                    # Synthetic centered box in Protect's 0-1000
                    # [x, y, w, h] space (measured from real cameras'
                    # smartDetectRaws) for callers with no coordinates.
                    descriptors = [
                        self.build_smart_descriptor(
                            object_type.value,
                            self.SYNTHETIC_BOX,
                            0.9,
                            self.synthetic_tracker_id(),
                        )
                    ]
                payload.update(
                    {
                        "objectTypes": sorted({d["objectType"] for d in descriptors}),
                        "edgeType": "enter",
                        # zonesStatusesSchema: record of OBJECTS with a
                        # status label — a bare number fails the whole
                        # AJV message.
                        "zonesStatus": {
                            str(z): {"level": self.SMART_ZONE_LEVEL, "status": "enter"}
                            for d in descriptors
                            for z in d["zones"]
                        }
                        or {"1": {"level": self.SMART_ZONE_LEVEL, "status": "enter"}},
                        "smartDetectSnapshot": "",
                        **self.EMPTY_SNAPSHOT_FIELDS,
                        # Protect 7.x validates this against its
                        # smartDetectObjectsTransformMessage schema and
                        # derives the event's smartDetectTypes ONLY from
                        # non-stationary track descriptors; without them
                        # (or without displayTimeoutMSec, which is
                        # required) validation fails and the event saves
                        # with smartDetectTypes [] — shown as generic
                        # motion.
                        "displayTimeoutMSec": self.SMART_DISPLAY_TIMEOUT_MS,
                        "descriptors": descriptors,
                    }
                )

            self.logger.info(
                f"Triggering motion start (idx: {self._motion_event_id})"
                + f" for {object_type.value}"
                if object_type
                else ""
            )
            await self.send(
                self.gen_event(
                    "EventSmartDetect" if object_type else "EventAnalytics",
                    payload,
                ),
            )
            self._motion_event_ts = time.time()
            self._motion_object_type = object_type

            self._motion_snapshot_is_external = snapshot_fetch is not None
            if snapshot_fetch is not None:
                self._motion_snapshot = None
                self._motion_snapshot_task = self._spawn_request(
                    self._capture_detector_snapshot(self._motion_event_id, snapshot_fetch)
                )
            else:
                # Capture snapshot at beginning of motion event for thumbnail.
                # Written next to the destination and swapped in atomically:
                # an upload of the previous event's snapshot may still hold
                # the old inode open.
                dst = self._motion_snapshot_scratch()
                part = dst.with_name(dst.name + ".part")
                try:
                    shutil.copyfile(await self.get_snapshot(), part)
                    os.replace(part, dst)
                    self.logger.debug(f"Captured motion snapshot to {dst}")
                    self._motion_snapshot = dst
                except FileNotFoundError:
                    part.unlink(missing_ok=True)

    async def _capture_detector_snapshot(
        self, event_id: int, snapshot_fetch: Callable[[Path], Awaitable[bool]]
    ) -> None:
        dst = self._motion_snapshot_scratch()
        part = dst.with_name(dst.name + ".part")
        try:
            if await snapshot_fetch(part) and self._motion_event_id == event_id and self._motion_event_ts:
                os.replace(part, dst)
                self._motion_snapshot = dst
        except OSError:
            self.logger.exception("Failed to capture detector snapshot")
        finally:
            part.unlink(missing_ok=True)

    # Slightly above the sidecar's report interval so each box is
    # replaced before it lingers — 5000 painted a comet trail of
    # stale positions behind moving subjects.
    SMART_DISPLAY_TIMEOUT_MS = 600

    # ds requires a `level` next to `status` in every zonesStatus entry (real
    # cameras send 0-100, ~65-90 while something is in the zone); without it
    # the frame fails ds's typed parse and is relayed to Protect, which
    # rejects it as "not expected over avclient".
    SMART_ZONE_LEVEL = 80

    # Centred box (Protect's 0-1000 [x, y, w, h] space) used when a detection
    # has no coordinates of its own, e.g. the camera's push events.
    SYNTHETIC_BOX = [250, 250, 500, 500]

    def synthetic_tracker_id(self) -> int:
        return (self._motion_event_id + 1) * 100

    # Present (empty) on every real enter/moving frame; the leave frame fills them in.
    EMPTY_SNAPSHOT_FIELDS: dict[str, Any] = {
        "smartDetectSnapshotFullFoV": "",
        "smartDetectSnapshotFullFoVHeight": 0,
        "smartDetectSnapshotFullFoVWidth": 0,
        "smartDetectSnapshots": [],
    }

    # Colours the real cameras draw each class in.
    BOX_COLORS = {"person": "red", "vehicle": "cyan", "animal": "white"}

    def build_smart_descriptor(
        self,
        object_type: str,
        coord: list,
        confidence: float,
        tracker_id: int,
        zones: Optional[list] = None,
    ) -> dict[str, Any]:
        # Shape per Protect 7.x's smartDetectObjectsTransformMessage
        # schema, field for field what a real G5's frames carry (read from ds's
        # payloads.jsonl); coord is 0-1000 [x, y, w, h]. tracker_id must be
        # STABLE per physical object across reports or the UI stacks a
        # new box per update instead of moving one.
        now_ms = int(round(time.time() * 1000))
        seen = self.__dict__.setdefault("_first_shown_ms", {})
        if len(seen) > 256:
            seen.clear()
        first_shown = seen.setdefault(int(tracker_id), now_ms)
        return {
            "trackerID": int(tracker_id),
            "name": "",
            "confidenceLevel": int(round(confidence * 100)),
            "coord": [int(c) for c in coord],
            "objectType": object_type,
            "zones": [int(z) for z in zones] if zones else [1],
            "lines": [],
            "loiterZones": [],
            "intelligenceZones": [],
            "secondLensZones": [],
            "stationary": False,
            "attributes": None,
            "coord3d": [-1, -1],
            "boxColor": self.BOX_COLORS.get(object_type, "white"),
            "firstShownTimeMs": first_shown,
            "idleSinceTimeMs": 0,
            "tag": "",
        }

    def _normalize_boxes(self, boxes, filter_box=None):
        priority = [name.strip() for name in self.args.ai_classes.split(",") if name.strip()]
        descriptors = []
        for index, box in enumerate(boxes):
            kind, coord = box.get("type"), box.get("coord")
            if kind not in priority or not coord or len(coord) != 4:
                continue
            confidence = box.get("confidence") or 0.8
            if filter_box is None:
                confidence, zones = float(confidence), box.get("zones")
            else:
                attributes = filter_box(kind, coord, confidence)
                if attributes is None:
                    continue
                confidence, zones = attributes
            descriptors.append(self.build_smart_descriptor(
                kind, coord, confidence, box.get("track_id", 9000 + index), zones=zones,
            ))
        return priority, descriptors

    async def _apply_box_descriptors(
        self, descriptors, priority, *, frame_wall_ms, snapshot_fetch=None,
        allow_upgrade=True, log_detail=None,
    ):
        kinds = {descriptor["objectType"] for descriptor in descriptors}
        lead = next(kind for kind in priority if kind in kinds)
        crops = None
        if self._motion_event_ts:
            previous = self._box_event_lead
            if not (allow_upgrade and previous in priority and priority.index(lead) < priority.index(previous)):
                await self.trigger_motion_update(descriptors, frame_wall_ms=frame_wall_ms)
                return
            if log_detail is not None:
                self.logger.info(f"AI class upgrade {previous} -> {lead} ({log_detail}) — retyping event")
            crops = list(self._smart_snapshots)
            await self.trigger_motion_stop(from_sidecar=True)
        elif log_detail is not None:
            self.logger.info(f"AI boxes: {log_detail} — starting smart event")

        await self.trigger_motion_start(
            SmartDetectObjectType(lead), descriptors=descriptors, frame_wall_ms=frame_wall_ms,
            snapshot_fetch=snapshot_fetch, from_sidecar=True,
        )
        if crops is not None:
            self._smart_snapshots = crops
        self._box_event_lead = lead

    async def trigger_motion_update(
        self, descriptors: list, *, frame_wall_ms: Optional[int] = None
    ) -> None:
        """Stream a `moving` track update for an ongoing smart event.

        Real cameras send these continuously so the detection box
        follows the subject; Protect merges them into the open event.
        """
        if not self._motion_event_ts or not descriptors:
            return
        stamp = frame_wall_ms
        if stamp is None:
            stamp = int(round(time.time() * 1000))
        payload: dict[str, Any] = {
            "clockBestMonotonic": int(self.get_uptime()),
            "clockBestWall": stamp,
            "clockMonotonic": int(self.get_uptime()),
            "clockStream": int(self.get_uptime()),
            "clockStreamRate": 1000,
            "clockWall": stamp,
            "edgeType": "moving",
            "eventId": self._motion_event_id,
            "eventType": "motion",
            "objectTypes": sorted({d["objectType"] for d in descriptors}),
            "zonesStatus": {
                str(z): {"level": self.SMART_ZONE_LEVEL, "status": "moving"}
                for d in descriptors
                for z in d["zones"]
            }
            or {"1": {"level": self.SMART_ZONE_LEVEL, "status": "moving"}},
            "displayTimeoutMSec": self.SMART_DISPLAY_TIMEOUT_MS,
            "descriptors": descriptors,
            **self.EMPTY_SNAPSHOT_FIELDS,
        }
        await self.send(self.gen_event("EventSmartDetect", payload))

    async def trigger_motion_stop(self, *, from_sidecar: bool = False) -> None:
        if self._detector_owns_events() and not from_sidecar:
            return
        snapshot_task = getattr(self, "_motion_snapshot_task", None)
        if snapshot_task is not None:
            self._motion_snapshot_task = None
            snapshot_task.cancel()
            await asyncio.gather(snapshot_task, return_exceptions=True)
        motion_start_ts = self._motion_event_ts
        motion_object_type = self._motion_object_type
        if motion_start_ts:
            payload: dict[str, Any] = {
                "clockBestMonotonic": int(self.get_uptime()),
                "clockBestWall": int(round(motion_start_ts * 1000)),
                "clockMonotonic": int(self.get_uptime()),
                "clockStream": int(self.get_uptime()),
                "clockStreamRate": 1000,
                "clockWall": int(round(time.time() * 1000)),
                "edgeType": "stop",
                "eventId": self._motion_event_id,
                "eventType": "motion",
                "levels": {"0": 49},
                "motionHeatmap": "heatmap.png",
                "motionSnapshot": "motionsnap.jpg",
            }
            if motion_object_type:
                payload.update(
                    {
                        "objectTypes": [motion_object_type.value],
                        "edgeType": "leave",
                        "zonesStatus": {
                            "1": {"level": self.SMART_ZONE_LEVEL, "status": "leave"}
                        },
                        "smartDetectSnapshot": "motionsnap.jpg",
                        "displayTimeoutMSec": self.SMART_DISPLAY_TIMEOUT_MS,
                        "descriptors": [],
                    }
                )
                payload.update(self._stage_full_fov())
                if self._smart_snapshots:
                    payload["smartDetectSnapshots"] = list(self._smart_snapshots)
                    payload["trackerIDAttrMap"] = {
                        str(entry["trackerID"]): {
                            "objectType": entry["smartDetectSnapshotType"],
                            "zone": [1],
                        }
                        for entry in self._smart_snapshots
                    }
                    self.logger.info(
                        "Announcing object crops: "
                        + ", ".join(
                            f"{e['smartDetectSnapshotType']}"
                            f"#{e['trackerID']}:{e['smartDetectSnapshot']}"
                            for e in self._smart_snapshots
                        )
                    )
                self._smart_snapshots = []
            self.logger.info(
                f"Triggering motion stop (idx: {self._motion_event_id})"
                + f" for {motion_object_type.value}"
                if motion_object_type
                else ""
            )
            await self.send(
                self.gen_event(
                    "EventSmartDetect" if motion_object_type else "EventAnalytics",
                    payload,
                ),
            )
            self._motion_event_id += 1
            self._motion_event_ts = None
            self._motion_object_type = None

    def update_motion_snapshot(self, path: Path) -> None:
        self._motion_snapshot = path

    def _motion_snapshot_scratch(self) -> Path:
        if self._motion_snapshot_file is None:
            fd, name = tempfile.mkstemp(prefix="motionsnap-", suffix=".jpg")
            os.close(fd)
            self._motion_snapshot_file = Path(name)
        return self._motion_snapshot_file

    # How long a finished per-object crop stays on disk once its event
    # is over. Protect fetches crops right after the stop payload, so
    # this only needs to outlive a slow NVR, not a long event: crops
    # belonging to the event still in progress are never pruned.
    CROP_RETENTION_SEC = 600

    def _stage_full_fov(self) -> dict[str, Any]:
        """Announce the event's full frame like real cameras do.

        Their leave frame names a full-field-of-view jpeg plus its size; ds then
        asks for it and stores thumbnailFullfovId. Without it only the per-object
        crop exists and the event card has no wide view.
        """
        src = self._motion_snapshot
        if not src or not src.exists():
            return {}
        fname = f"fullfov_{self._motion_event_id}.jpg"
        # Same pruned directory as the per-object crops, not the temp root.
        dst = Path(getattr(self, "snapshot_dir", None) or src.parent, fname)
        try:
            shutil.copyfile(src, dst)
        except OSError:
            return {}
        self._smart_snapshot_files[fname] = dst
        self.prune_stale_crops()
        width, height = jpeg_size(dst) or (0, 0)
        return {
            "smartDetectSnapshotFullFoV": fname,
            "smartDetectSnapshotFullFoVHeight": height,
            "smartDetectSnapshotFullFoVWidth": width,
        }

    @staticmethod
    def _schedule_box_crops(descriptors, scheduled, schedule, make_crop, *crop_args):
        for descriptor in descriptors:
            tracker = descriptor["trackerID"]
            if tracker not in scheduled:
                scheduled.add(tracker)
                schedule(make_crop(tracker, descriptor["objectType"], descriptor["coord"], *crop_args))

    async def _save_object_crop(
        self, src: Path, tracker_id: int, kind: str, coord: list, ts_ms: int,
        *, event_id: Optional[int] = None,
    ) -> None:
        """Render an object crop and register it for Protect to fetch."""
        # Size the crop from the frame actually being cropped: the snapshot
        # can be the small sub-stream image, not the main stream's size.
        size = jpeg_size(src)
        if size:
            fw, fh = size
        else:
            fw = int(getattr(self.args, "hi_width", 0) or 1920)
            fh = int(getattr(self.args, "hi_height", 0) or 1080)
        x, y, w, h = (float(c) for c in coord)
        box_w, box_h = w * fw / 1000, h * fh / 1000
        cx, cy = (x + w / 2) * fw / 1000, (y + h / 2) * fh / 1000
        side = int(min(fw, fh, max(320, min(fh, max(box_w, box_h) * 2.2))))
        left = int(min(max(cx - side / 2, 0), fw - side))
        top = int(min(max(cy - side / 2, 0), fh - side))

        fname = f"detect_{tracker_id}.jpg" if event_id is None else f"detect_{event_id}_{tracker_id}.jpg"
        destination = Path(self.snapshot_dir, fname)
        out = destination if event_id is None else src.with_name(fname)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-vf",
            f"crop={side}:{side}:{left}:{top}",
            str(out),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=15)
        if proc.returncode != 0 or not out.exists():
            self.logger.warning(f"Object crop failed for tracker {tracker_id}")
            return
        if event_id is not None:
            if self._motion_event_id != event_id or not self._motion_event_ts:
                return
            out.replace(destination)
        self._smart_snapshot_files[fname] = destination
        self.prune_stale_crops()
        if not self._motion_event_ts:
            # Event already ended; the stop payload went out without
            # this crop and appending now would pollute the next one.
            return
        self._smart_snapshots.append(
            {
                "trackerID": int(tracker_id),
                "clockBestMonotonic": int(self.get_uptime()),
                "clockBestWall": ts_ms,
                "confidenceLevel": 90,
                "coord": [int(c) for c in coord],
                "framingRect": [int(c) for c in coord],
                "reVerifyEligible": False,
                "smartDetectSnapshot": fname,
                "smartDetectSnapshotHeight": side,
                "smartDetectSnapshotType": kind,
                "smartDetectSnapshotName": fname,
                "smartDetectSnapshotWidth": side,
            }
        )
        self.logger.info(
            f"Object crop ready: {kind}#{tracker_id}"
            f" {side}x{side}@{left},{top} -> {fname}"
        )

    def prune_stale_crops(self) -> None:
        cutoff = time.time() - self.CROP_RETENTION_SEC
        in_flight = {e["smartDetectSnapshot"] for e in self._smart_snapshots}
        for fname, path in list(self._smart_snapshot_files.items()):
            if fname in in_flight:
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    del self._smart_snapshot_files[fname]
            except FileNotFoundError:
                del self._smart_snapshot_files[fname]

    def _remove_scratch_files(self) -> None:
        for path in self._smart_snapshot_files.values():
            path.unlink(missing_ok=True)
        self._smart_snapshot_files = {}
        if self._motion_snapshot_file is not None:
            part = self._motion_snapshot_file.with_name(
                self._motion_snapshot_file.name + ".part"
            )
            part.unlink(missing_ok=True)
            self._motion_snapshot_file.unlink(missing_ok=True)
            self._motion_snapshot_file = None
        self._motion_snapshot = None

    # A camera dropping off Wi-Fi used to hang a snapshot fetch for aiohttp's
    # default 5 minutes, and the timeout then escaped as a non-ClientError.
    SNAPSHOT_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=10, sock_connect=5)
    SNAPSHOT_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=30, sock_connect=5)

    async def fetch_to_file(self, url: str, dst: Path) -> bool:
        try:
            # ssl=False: snapshot URLs point at LAN cameras with self-signed
            # certs (this Reolink is HTTPS-only), which fail verification.
            async with aiohttp.request(
                "GET", url, ssl=False, timeout=self.SNAPSHOT_FETCH_TIMEOUT
            ) as resp:
                if resp.status != 200:
                    self.logger.error(f"Error retrieving file {resp.status}")
                    return False
                body = await resp.read()
                # Atomic replace: the destination is read concurrently
                # (motion-snapshot copies, upload handlers); writing it in
                # place hands them truncated JPEGs that render grey/black.
                tmp = dst.with_name(dst.name + ".part")
                with tmp.open("wb") as f:
                    f.write(body)
                os.replace(tmp, dst)
                return True
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            # The exception text can carry the URL, and with it the password.
            self.logger.warning(
                f"Snapshot fetch failed: {type(e).__name__}"
                f" ({self.redact_secrets(str(e))})"
            )
            return False

    # Protocol implementation
    def gen_msg_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    async def init_adoption(self) -> None:
        self.logger.info(
            f"Adopting with token [{self.args.token[:4]}…] and mac [{self.args.mac}]"
        )
        payload: dict[str, Any] = {
            "adoptionCode": self.args.token,
            "connectionHost": self.args.host,
            "connectionSecurePort": 7442,
            "fwVersion": self.args.fw_version,
            "hwrev": 19,
            "idleTime": 191.96,
            "ip": self.args.ip,
            "mac": self.args.mac,
            "model": self.args.model,
            "name": self.args.name,
            "protocolVersion": 67,
            "rebootTimeoutSec": 30,
            "semver": "v4.4.8",
            "totalLoad": 0.5474,
            "upgradeTimeoutSec": 150,
            "uptime": int(self.get_uptime()),
            "features": await self.get_feature_flags(),
        }
        if getattr(self.args, "sysid", None):
            # Full identity block: Protect >=3.0 no longer copies `model`
            # from the hello (service.js dropped `type: o.model`), so model
            # recognition keys on sysid/platform/firmwareBuild plus the hex
            # camera-model WSS header (core.py). fwVersion must be the
            # SHORT form (e.g. "5.3.95") when this is used.
            payload.update(
                {
                    "sysid": int(self.args.sysid, 0),
                    "platform": self.args.platform,
                    "firmwareBuild": self.args.fw_build,
                    "semver": f"v{self.args.fw_version}",
                    "hwaddr": ":".join(
                        self.args.mac[i : i + 2] for i in range(0, 12, 2)
                    ).lower(),
                    "lensmodel": self.args.model,
                    "cameraName": self.args.name,
                    "isGen5s": True,
                    "isDoorbellSeries": bool(getattr(self.args, "doorbell", False)),
                }
            )
        await self.send(self.gen_response("ubnt_avclient_hello", payload=payload))

    async def process_hello(self, msg: AVClientRequest) -> None:
        controller_version = packaging.version.parse(
            msg["payload"].get("controllerVersion")
        )
        self._needs_flv_timestamps = controller_version >= packaging.version.parse(
            "1.21.4"
        )

    async def process_param_agreement(self, msg: AVClientRequest) -> AVClientResponse:
        return self.gen_response(
            "ubnt_avclient_paramAgreement",
            msg["messageId"],
            {
                "authToken": self.args.token,
                "features": await self.get_feature_flags(),
            },
        )

    # The push URI carries the short version as a path token, in either
    # form seen so far:
    #   https://<nvr>:7444/internal/update/sav837gw/uvc/firmware/5.5.31/<MAC>
    #   https://fw-download.ubnt.com/data/uvc/e7fc-sav837gw-5.4.132-<uuid>.bin
    FW_URI_VERSION = re.compile(r"(?:^|[/-])(\d+\.\d+\.\d+)(?=[/-]|\.bin$|$)")
    # Legacy (pre-sysid) binaries carry a plaintext long-form version at
    # offset 4, e.g. UVC.S2L.v4.23.8.67.0eba6e3.200526.1046. The "v" plus
    # dotted numbers is required: current (sav837gw) binaries open with a
    # printable hex digest that a looser check adopted as the version.
    FW_HEADER_VERSION = re.compile(r"[A-Za-z0-9._-]*v\d+\.\d+\.\d+[A-Za-z0-9._-]*")

    async def _fetch_firmware_header(self, url: str) -> bytes:
        headers = {"Range": "bytes=0-100"}
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, ssl=False) as r:
                return await r.content.readexactly(54)

    async def process_upgrade(self, msg: AVClientRequest) -> None:
        """Pretend to install the pushed firmware by adopting its version.

        The reconnect that follows reports the new version, so Protect
        stops re-pushing it. An unrecognisable version is never adopted:
        reconnecting with junk gets the socket closed by Protect.
        """
        url = msg["payload"]["uri"]
        version = None
        m = self.FW_URI_VERSION.search(urllib.parse.urlparse(url).path)
        if m:
            version = m.group(1)
        elif not getattr(self.args, "sysid", None):
            # The header holds the long form, which is only right without
            # --sysid (that mode advertises the short form).
            try:
                raw = (await self._fetch_firmware_header(url))[4:54]
                text = raw.split(b"\x00", 1)[0].decode("ascii")
                if self.FW_HEADER_VERSION.fullmatch(text):
                    version = text
            except Exception as e:
                self.logger.warning(f"Firmware header fetch failed: {e}")
        if version is None:
            self.logger.warning(
                f"Ignoring firmware push: no version found in {url};"
                f" staying on {self.args.fw_version}"
            )
            return
        self.logger.info(
            f"Pretending to upgrade firmware {self.args.fw_version} -> {version}"
        )
        self.args.fw_version = version

    async def process_isp_settings(self, msg: AVClientRequest) -> AVClientResponse:
        payload = {
            "aeMode": "auto",
            "aeTargetPercent": 50,
            "aggressiveAntiFlicker": 0,
            "brightness": 50,
            "contrast": 50,
            "criticalTmpOfProtect": 40,
            "darkAreaCompensateLevel": 0,
            "denoise": 50,
            "enable3dnr": 1,
            "enableMicroTmpProtect": 1,
            "enablePauseMotion": 0,
            "flip": 0,
            "focusMode": "ztrig",
            "focusPosition": 0,
            "forceFilterIrSwitchEvents": 0,
            "hue": 50,
            "icrLightSensorNightThd": 0,
            "icrSensitivity": 0,
            "irLedLevel": 215,
            "irLedMode": "auto",
            "irOnStsBrightness": 0,
            "irOnStsContrast": 0,
            "irOnStsDenoise": 0,
            "irOnStsHue": 0,
            "irOnStsSaturation": 0,
            "irOnStsSharpness": 0,
            "irOnStsWdr": 0,
            "irOnValBrightness": 50,
            "irOnValContrast": 50,
            "irOnValDenoise": 50,
            "irOnValHue": 50,
            "irOnValSaturation": 50,
            "irOnValSharpness": 50,
            "irOnValWdr": 1,
            "mirror": 0,
            "queryIrLedStatus": 0,
            "saturation": 50,
            "sharpness": 50,
            "touchFocusX": 1001,
            "touchFocusY": 1001,
            "wdr": 1,
            "zoomPosition": 0,
        }
        payload.update(await self.get_video_settings())
        return self.gen_response(
            "ResetIspSettings",
            msg["messageId"],
            payload,
        )

    async def process_video_settings(self, msg: AVClientRequest) -> AVClientResponse:
        # Advertise the encoded output, which may differ from the camera source.
        transcode_hi = self._hw_transcoding("video1")
        hi_codec = "h264" if transcode_hi else self.args.hi_codec
        hi_width = self.args.transcode_width if transcode_hi else self.args.hi_width
        hi_height = self.args.transcode_height if transcode_hi else self.args.hi_height
        lo_codec = "h265" if self._lo_h265_transcoding("video2") else self.args.lo_codec
        vid_dst = {
            "video1": ["file:///dev/null"],
            "video2": ["file:///dev/null"],
            "video3": ["file:///dev/null"],
        }

        if msg["payload"] is not None and "video" in msg["payload"]:
            for k, v in msg["payload"]["video"].items():
                if v:
                    if "avSerializer" in v:
                        vid_dst[k] = v["avSerializer"]["destinations"]
                        if "/dev/null" in vid_dst[k]:
                            self.stop_video_stream(k)
                        elif "parameters" in v["avSerializer"]:
                            self._streams[k] = stream = v["avSerializer"]["parameters"][
                                "streamName"
                            ]
                            try:
                                host, port = urllib.parse.urlparse(
                                    v["avSerializer"]["destinations"][0]
                                ).netloc.split(":")
                                await self.start_video_stream(
                                    k, stream, destination=(host, int(port))
                                )
                            except ValueError:
                                pass

        return self.gen_response(
            "ChangeVideoSettings",
            msg["messageId"],
            {
                "audio": {
                    "bitRate": 32000,
                    "channels": 1,
                    "description": "audio track",
                    "enableTemporalNoiseShaping": False,
                    "enabled": True,
                    "mode": 0,
                    "quality": 0,
                    # The camera's native AAC is 16 kHz mono and is passed
                    # through (-c:a copy) — the same rate the real UniFi
                    # HEVC wire carries. volume 0 made Protect store
                    # micVolume=0 / mic disabled.
                    "sampleRate": 16000,
                    "type": "aac",
                    "volume": 100,
                },
                "firmwarePath": "/lib/firmware/",
                "video": {
                    "enableHrd": False,
                    "hdrMode": 0,
                    "lowDelay": False,
                    "videoMode": "default",
                    "videoCodec": hi_codec,
                    "mjpg": {
                        "avSerializer": {
                            "destinations": [
                                "file:///tmp/snap.jpeg",
                                "file:///tmp/snap_av.jpg",
                            ],
                            "parameters": {
                                "audioId": 1000,
                                "enableTimestampsOverlapAvoidance": False,
                                "suppressAudio": True,
                                "suppressVideo": False,
                                "videoId": 1001,
                            },
                            "type": "mjpg",
                        },
                        "bitRateCbrAvg": 500000,
                        "bitRateVbrMax": 500000,
                        "bitRateVbrMin": None,
                        "description": "JPEG pictures",
                        "enabled": True,
                        "fps": 5,
                        "height": 720,
                        "isCbr": False,
                        "maxFps": 5,
                        "minClientAdaptiveBitRate": 0,
                        "minMotionAdaptiveBitRate": 0,
                        "nMultiplier": None,
                        "name": "mjpg",
                        "quality": 80,
                        "sourceId": 3,
                        "streamId": 8,
                        "streamOrdinal": 3,
                        "type": "mjpg",
                        "validBitrateRangeMax": 6000000,
                        "validBitrateRangeMin": 32000,
                        "width": 1280,
                    },
                    "video1": {
                        "M": 1,
                        "N": 30,
                        "avSerializer": {
                            "destinations": vid_dst["video1"],
                            "parameters": (
                                None
                                if "video1" not in self._streams
                                else {
                                    "audioId": None,
                                    "streamName": self._streams["video1"],
                                    "suppressAudio": None,
                                    "suppressVideo": None,
                                    "videoId": None,
                                }
                            ),
                            "type": "extendedFlv",
                        },
                        "bitRateCbrAvg": 6000000,
                        "bitRateVbrMax": 12000000,
                        "bitRateVbrMin": 48000,
                        "description": "Hi quality video track",
                        "enabled": True,
                        "fps": self.args.hi_fps,
                        "gopModel": 0,
                        "height": hi_height,
                        "horizontalFlip": False,
                        "isCbr": False,
                        "maxFps": 30,
                        "minClientAdaptiveBitRate": 0,
                        "minMotionAdaptiveBitRate": 0,
                        "nMultiplier": 6,
                        "name": "video1",
                        "sourceId": 0,
                        "streamId": 1,
                        "streamOrdinal": 0,
                        "type": hi_codec,
                        "validBitrateRangeMax": 16000000,
                        "validBitrateRangeMin": 32000,
                        "validFpsValues": [
                            1,
                            2,
                            3,
                            4,
                            5,
                            6,
                            8,
                            9,
                            10,
                            12,
                            15,
                            16,
                            18,
                            20,
                            24,
                            25,
                            30,
                        ],
                        "verticalFlip": False,
                        "width": hi_width,
                    },
                    "video2": {
                        "M": 1,
                        "N": 30,
                        "avSerializer": {
                            "destinations": vid_dst["video2"],
                            "parameters": (
                                None
                                if "video2" not in self._streams
                                else {
                                    "audioId": None,
                                    "streamName": self._streams["video2"],
                                    "suppressAudio": None,
                                    "suppressVideo": None,
                                    "videoId": None,
                                }
                            ),
                            "type": "extendedFlv",
                        },
                        "bitRateCbrAvg": 500000,
                        "bitRateVbrMax": 1200000,
                        "bitRateVbrMin": 48000,
                        "currentVbrBitrate": 1200000,
                        "description": "Medium quality video track",
                        "enabled": True,
                        "fps": self.args.lo_fps,
                        "gopModel": 0,
                        "height": self.args.lo_height,
                        "horizontalFlip": False,
                        "isCbr": False,
                        "maxFps": 30,
                        "minClientAdaptiveBitRate": 0,
                        "minMotionAdaptiveBitRate": 0,
                        "nMultiplier": 6,
                        "name": "video2",
                        "sourceId": 1,
                        "streamId": 2,
                        "streamOrdinal": 1,
                        "type": lo_codec,
                        "validBitrateRangeMax": 1500000,
                        "validBitrateRangeMin": 32000,
                        "validFpsValues": [
                            1,
                            2,
                            3,
                            4,
                            5,
                            6,
                            8,
                            9,
                            10,
                            12,
                            15,
                            16,
                            18,
                            20,
                            24,
                            25,
                            30,
                        ],
                        "verticalFlip": False,
                        "width": self.args.lo_width,
                    },
                    "video3": {
                        "M": 1,
                        "N": 30,
                        "avSerializer": {
                            "destinations": vid_dst["video3"],
                            "parameters": (
                                None
                                if "video3" not in self._streams
                                else {
                                    "audioId": None,
                                    "streamName": self._streams["video3"],
                                    "suppressAudio": None,
                                    "suppressVideo": None,
                                    "videoId": None,
                                }
                            ),
                            "type": "extendedFlv",
                        },
                        "bitRateCbrAvg": 300000,
                        "bitRateVbrMax": 200000,
                        "bitRateVbrMin": 48000,
                        "currentVbrBitrate": 200000,
                        "description": "Low quality video track",
                        "enabled": True,
                        "fps": self.args.lo_fps,
                        "gopModel": 0,
                        "height": self.args.lo_height,
                        "horizontalFlip": False,
                        "isCbr": False,
                        "maxFps": 30,
                        "minClientAdaptiveBitRate": 0,
                        "minMotionAdaptiveBitRate": 0,
                        "nMultiplier": 6,
                        "name": "video3",
                        "sourceId": 2,
                        "streamId": 4,
                        "streamOrdinal": 2,
                        "type": lo_codec,
                        "validBitrateRangeMax": 750000,
                        "validBitrateRangeMin": 32000,
                        "validFpsValues": [
                            1,
                            2,
                            3,
                            4,
                            5,
                            6,
                            8,
                            9,
                            10,
                            12,
                            15,
                            16,
                            18,
                            20,
                            24,
                            25,
                            30,
                        ],
                        "verticalFlip": False,
                        "width": self.args.lo_width,
                    },
                    "vinFps": 30,
                },
            },
        )

    async def process_device_settings(self, msg: AVClientRequest) -> AVClientResponse:
        return self.gen_response(
            "ChangeDeviceSettings",
            msg["messageId"],
            {
                "name": self.args.name,
                "timezone": "PST8PDT,M3.2.0,M11.1.0",
            },
        )

    async def process_osd_settings(self, msg: AVClientRequest) -> AVClientResponse:
        return self.gen_response(
            "ChangeOsdSettings",
            msg["messageId"],
            {
                "_1": {
                    "enableDate": 1,
                    "enableLogo": 1,
                    "enableReportdStatsLevel": 0,
                    "enableStreamerStatsLevel": 0,
                    "tag": self.args.name,
                },
                "_2": {
                    "enableDate": 1,
                    "enableLogo": 1,
                    "enableReportdStatsLevel": 0,
                    "enableStreamerStatsLevel": 0,
                    "tag": self.args.name,
                },
                "_3": {
                    "enableDate": 1,
                    "enableLogo": 1,
                    "enableReportdStatsLevel": 0,
                    "enableStreamerStatsLevel": 0,
                    "tag": self.args.name,
                },
                "_4": {
                    "enableDate": 1,
                    "enableLogo": 1,
                    "enableReportdStatsLevel": 0,
                    "enableStreamerStatsLevel": 0,
                    "tag": self.args.name,
                },
                "enableOverlay": 1,
                "logoScale": 50,
                "overlayColorId": 0,
                "textScale": 50,
                "useCustomLogo": 0,
            },
        )

    async def process_network_status(self, msg: AVClientRequest) -> AVClientResponse:
        return self.gen_response(
            "NetworkStatus",
            msg["messageId"],
            {
                "connectionState": 2,
                "connectionStateDescription": "CONNECTED",
                "defaultInterface": "eth0",
                "dhcpLeasetime": 86400,
                "dnsServer": "8.8.8.8 4.2.2.2",
                "gateway": "192.168.103.1",
                "ipAddress": self.args.ip,
                "linkDuplex": 1,
                "linkSpeedMbps": 100,
                "mode": "dhcp",
                "networkMask": "255.255.255.0",
            },
        )

    async def process_sound_led_settings(
        self, msg: AVClientRequest
    ) -> AVClientResponse:
        return self.gen_response(
            "ChangeSoundLedSettings",
            msg["messageId"],
            {
                "ledFaceAlwaysOnWhenManaged": 1,
                "ledFaceEnabled": 1,
                "speakerEnabled": 1,
                "speakerVolume": 100,
                "systemSoundsEnabled": 1,
                "userLedBlinkPeriodMs": 0,
                "userLedColorFg": "blue",
                "userLedOnNoff": 1,
            },
        )

    async def process_change_isp_settings(
        self, msg: AVClientRequest
    ) -> AVClientResponse:
        payload = {
            "aeMode": "auto",
            "aeTargetPercent": 50,
            "aggressiveAntiFlicker": 0,
            "brightness": 50,
            "contrast": 50,
            "criticalTmpOfProtect": 40,
            "dZoomCenterX": 50,
            "dZoomCenterY": 50,
            "dZoomScale": 0,
            "dZoomStreamId": 4,
            "darkAreaCompensateLevel": 0,
            "denoise": 50,
            "enable3dnr": 1,
            "enableExternalIr": 0,
            "enableMicroTmpProtect": 1,
            "enablePauseMotion": 0,
            "flip": 0,
            "focusMode": "ztrig",
            "focusPosition": 0,
            "forceFilterIrSwitchEvents": 0,
            "hue": 50,
            "icrLightSensorNightThd": 0,
            "icrSensitivity": 0,
            "irLedLevel": 215,
            "irLedMode": "auto",
            "irOnStsBrightness": 0,
            "irOnStsContrast": 0,
            "irOnStsDenoise": 0,
            "irOnStsHue": 0,
            "irOnStsSaturation": 0,
            "irOnStsSharpness": 0,
            "irOnStsWdr": 0,
            "irOnValBrightness": 50,
            "irOnValContrast": 50,
            "irOnValDenoise": 50,
            "irOnValHue": 50,
            "irOnValSaturation": 50,
            "irOnValSharpness": 50,
            "irOnValWdr": 1,
            "lensDistortionCorrection": 1,
            "masks": None,
            "mirror": 0,
            "queryIrLedStatus": 0,
            "saturation": 50,
            "sharpness": 50,
            "touchFocusX": 1001,
            "touchFocusY": 1001,
            "wdr": 1,
            "zoomPosition": 0,
        }

        if msg["payload"]:
            await self.change_video_settings(msg["payload"])

        payload.update(await self.get_video_settings())
        return self.gen_response("ChangeIspSettings", msg["messageId"], payload)

    async def process_analytics_settings(
        self, msg: AVClientRequest
    ) -> AVClientResponse:
        return self.gen_response(
            "ChangeAnalyticsSettings", msg["messageId"], msg["payload"]
        )

    async def process_smart_motion_settings(
        self, msg: AVClientRequest
    ) -> AVClientResponse:
        # Protect pushes the per-camera smart-detection config here (on
        # connect and whenever the user toggles a class in the UI). The
        # enabled classes live in an objectTypes list; honor them so the
        # Protect toggles actually control which events we forward.
        payload = msg.get("payload") or {}
        if self._detector_provider() is not None:
            self._detector_settings[msg["functionName"]] = payload
        types: Optional[set] = None
        containers = [payload, payload.get("smartDetectSettings") or {}]
        # Classes may sit per smart-detect zone; the event types are the
        # union across zones. zones is a dict keyed by zone id here.
        zones = payload.get("zones")
        zone_values = (
            zones.values()
            if isinstance(zones, dict)
            else zones if isinstance(zones, list) else []
        )
        containers.extend(z for z in zone_values if isinstance(z, dict))
        for container in containers:
            if isinstance(container, dict) and isinstance(
                container.get("objectTypes"), list
            ):
                types = (types or set()) | {str(t) for t in container["objectTypes"]}
        if types is not None:
            self.smart_detect_enabled = types
            self.logger.info(
                f"Protect smart-detect classes: {sorted(self.smart_detect_enabled)}"
            )
        if msg["functionName"] == "ChangeSmartDetectSettings":
            self.smart_detect_zones = self._parse_zone_map(payload.get("zones"))
            self.smart_exclude_zones = self._parse_zone_map(payload.get("excludeZones"))
            for label, zmap in (
                ("zones", self.smart_detect_zones),
                ("exclude zones", self.smart_exclude_zones),
            ):
                for zid, zone in (zmap or {}).items():
                    self.logger.info(
                        f"Protect smart-detect {label}[{zid}]:"
                        f" {len(zone['poly'])} vertices,"
                        f" classes {sorted(zone['object_types'] or ['any'])}"
                    )
        return self.gen_response(msg["functionName"], response_to=msg["messageId"])

    @staticmethod
    def _parse_zone_map(container: Any) -> dict:
        """Protect zone map ({id: {coord: [x1,y1,x2,y2,...], ...}}) into
        {id: {poly: [(x,y)...], object_types: set|None}} in 0-1000 space."""
        zones: dict = {}
        if not isinstance(container, dict):
            return zones
        for zid, zone in container.items():
            if not isinstance(zone, dict):
                continue
            coord = zone.get("coord") or []
            if len(coord) < 6 or len(coord) % 2:
                continue
            poly = [
                (float(coord[i]), float(coord[i + 1])) for i in range(0, len(coord), 2)
            ]
            types = zone.get("objectTypes")
            zones[str(zid)] = {
                "poly": poly,
                "object_types": {str(t) for t in types} if types else None,
            }
        return zones

    @staticmethod
    def _point_in_poly(x: float, y: float, poly: list) -> bool:
        inside = False
        j = len(poly) - 1
        for i in range(len(poly)):
            xi, yi = poly[i]
            xj, yj = poly[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
        return inside

    def smart_zones_containing(self, kind: str, x: float, y: float) -> Optional[list]:
        """Zone ids whose polygon contains (x, y) and whose class list
        allows `kind`. None = no zone config known (filtering off);
        [] = the point is outside every applicable zone (drop it)."""
        zones = self.smart_detect_zones
        if zones is None:
            return None
        for zone in (self.smart_exclude_zones or {}).values():
            if zone["object_types"] is not None and kind not in zone["object_types"]:
                continue
            if self._point_in_poly(x, y, zone["poly"]):
                return []
        if not zones:
            return None
        return [
            zid
            for zid, zone in zones.items()
            if (zone["object_types"] is None or kind in zone["object_types"])
            and self._point_in_poly(x, y, zone["poly"])
        ]

    async def process_snapshot_request(
        self, msg: AVClientRequest
    ) -> Optional[AVClientResponse]:
        snapshot_type = msg["payload"]["what"]
        filename = msg["payload"].get("filename")
        snapshot_task = getattr(self, "_motion_snapshot_task", None)
        if filename and filename in self._smart_snapshot_files:
            # Event image or object crop announced with this filename.
            path = self._smart_snapshot_files[filename]
        elif snapshot_type in {"motionSnapshot", "smartDetectZoneSnapshot"} or (
            snapshot_type == "motionSnapshotFullFoV"
            and getattr(self, "_motion_snapshot_is_external", False)
        ):
            event_id = self._motion_event_id
            if snapshot_task is not None and not snapshot_task.done():
                await asyncio.wait({snapshot_task})
            path = self._motion_snapshot if event_id == self._motion_event_id else None
        else:
            path = await self.get_snapshot()
            # The capture process this starts (or restarts) takes a moment to produce
            # its first frame. A request landing right after adoption/reconnect, before
            # that frame exists, used to fail outright with no retry; wait briefly for it
            # instead, bounded well under Protect's own request timeout.
            if path and not path.exists():
                for _ in range(25):  # ~5s at 0.2s steps
                    await asyncio.sleep(0.2)
                    if path.exists():
                        break

        if path and path.exists():
            async with aiohttp.ClientSession(
                timeout=self.SNAPSHOT_UPLOAD_TIMEOUT
            ) as session:
                try:
                    with open(path, "rb") as payload_file:
                        files = {"payload": payload_file}
                        files.update(msg["payload"].get("formFields", {}))
                        async with session.post(
                            msg["payload"]["uri"],
                            data=files,
                            ssl=self._ssl_context,
                        ):
                            pass
                    self.logger.info(
                        f"Uploaded {snapshot_type}"
                        f" ({path.stat().st_size} bytes) from {path}"
                    )
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    self.logger.exception("Failed to upload snapshot")
        else:
            self.logger.warning(
                f"Snapshot file {path} is not ready yet, skipping upload"
            )

        if msg["responseExpected"]:
            return self.gen_response("GetRequest", response_to=msg["messageId"])

    async def process_time(self, msg: AVClientRequest) -> AVClientResponse:
        return self.gen_response(
            "ubnt_avclient_paramAgreement",
            msg["messageId"],
            {
                "monotonicMs": self.get_uptime(),
                "wallMs": int(round(time.time() * 1000)),
                "features": {},
            },
        )

    def gen_event(self, name: str, payload: dict[str, Any]) -> AVClientResponse:
        # ds parses event envelopes with a typed schema that also requires timeStamp,
        # as an RFC 3339 string (an integer is rejected); other message kinds are not
        # parsed that way.
        msg = self.gen_response(name, payload=payload)
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        msg["timeStamp"] = stamp.replace("+00:00", "Z")  # type: ignore[typeddict-unknown-key]
        return msg

    def gen_response(
        self, name: str, response_to: int = 0, payload: Optional[dict[str, Any]] = None
    ) -> AVClientResponse:
        if not payload:
            payload = {}
        return {
            "from": "ubnt_avclient",
            "functionName": name,
            "inResponseTo": response_to,
            "messageId": self.gen_msg_id(),
            "payload": payload,
            "responseExpected": False,
            "to": "UniFiVideo",
        }

    def get_uptime(self) -> float:
        return time.time() - self._init_time

    async def send(self, msg: AVClientRequest) -> None:
        self.logger.debug(f"Sending: {msg}")
        ws = self._session
        if ws:
            await ws.send(json.dumps(msg).encode())

    async def process(self, msg: bytes) -> bool:
        m = json.loads(msg)
        fn = m["functionName"]

        self.logger.info(f"Processing [{fn}] message")
        self.logger.debug(f"Message contents: {m}")

        if (("responseExpected" not in m) or (m["responseExpected"] is False)) and (
            fn
            not in [
                "GetRequest",
                "ChangeVideoSettings",
                "UpdateFirmwareRequest",
                "Reboot",
                "ubnt_avclient_hello",
                "ContinuousMove",
                "Preset",
                "Home",
                "TurnOnColorNightVision",
            ]
        ):
            return False

        res: Optional[AVClientResponse] = None

        if fn == "ubnt_avclient_time":
            res = await self.process_time(m)
        elif fn == "ubnt_avclient_hello":
            await self.process_hello(m)
        elif fn == "ubnt_avclient_paramAgreement":
            res = await self.process_param_agreement(m)
        elif fn == "ResetIspSettings":
            res = await self.process_isp_settings(m)
        elif fn == "ChangeVideoSettings":
            res = await self.process_video_settings(m)
        elif fn == "ChangeDeviceSettings":
            res = await self.process_device_settings(m)
        elif fn == "ChangeOsdSettings":
            res = await self.process_osd_settings(m)
        elif fn == "NetworkStatus":
            res = await self.process_network_status(m)
        elif fn == "AnalyticsTest":
            res = self.gen_response("AnalyticsTest", response_to=m["messageId"])
        elif fn == "ChangeTalkbackSettings":
            res = await self.process_talkback_settings(m)
        elif fn == "ChangeSoundLedSettings":
            res = await self.process_sound_led_settings(m)
        elif fn == "ChangeIspSettings":
            res = await self.process_change_isp_settings(m)
        elif fn == "ChangeAnalyticsSettings":
            res = await self.process_analytics_settings(m)
        elif fn == "GetRequest":
            # Answered off the message loop: fetching from a struggling camera
            # and uploading take seconds, and every other Protect request
            # (time sync, settings) used to wait behind them.
            self._spawn_request(self._answer_snapshot_request(m))
            return False
        elif fn == "UpdateUsernamePassword":
            res = self.gen_response(
                "UpdateUsernamePassword", response_to=m["messageId"]
            )
        elif fn in ("ChangeSmartDetectSettings", "ChangeSmartMotionSettings"):
            res = await self.process_smart_motion_settings(m)
        elif fn == "UpdateFirmwareRequest":
            await self.process_upgrade(m)
            return True
        elif fn == "Reboot":
            await self.reboot_camera()
            return True
        elif fn == "ContinuousMove":
            payload = m.get("payload") or {}
            await self.continuous_move(
                payload.get("x", 0), payload.get("y", 0), payload.get("z", 0)
            )
        elif fn == "GetCurrentPosition":
            position = await self.ptz_position()
            if position is not None:
                res = self.gen_response(
                    fn, response_to=m["messageId"], payload=position
                )
        elif fn == "TurnOnColorNightVision":
            payload = m.get("payload") or {}
            self.logger.info(f"Spotlight request: {json.dumps(payload)}")
            await self.spotlight(int(payload.get("spotlightDuration") or 0))
        elif fn in ("Preset", "Home"):
            self.logger.info(f"PTZ {fn} message: {json.dumps(m.get('payload') or {})}")
            await self.ptz_preset({"function": fn, **(m.get("payload") or {})})

        if res is None and m.get("responseExpected"):
            # Protect 7.x sends many settings requests (talkback, clarity
            # zones, audio events, smart motion, face DB, ...) and stalls
            # 5 s on each unanswered one — including at viewer join.
            # Acknowledge anything we don't specifically handle by
            # echoing its payload, exactly like the specific handlers do.
            res = self.gen_response(
                fn, response_to=m["messageId"], payload=m.get("payload") or {}
            )

        if res is not None:
            await self.send(res)

        return False

    def _spawn_request(self, coro) -> asyncio.Task:
        tasks = self.__dict__.setdefault("_request_tasks", set())
        task = asyncio.create_task(coro)
        tasks.add(task)  # keep a reference until it finishes
        task.add_done_callback(tasks.discard)
        return task

    async def _answer_snapshot_request(self, m: AVClientRequest) -> None:
        try:
            res = await self.process_snapshot_request(m)
            if res is not None:
                await self.send(res)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception("Snapshot request failed")

    def _cancel_request_tasks(self) -> None:
        for task in list(self.__dict__.get("_request_tasks", ())):
            task.cancel()

    async def process_talkback_settings(self, m: dict[str, Any]) -> AVClientResponse:
        payload = m.get("payload") or {}
        self.logger.info(f"ChangeTalkbackSettings payload: {json.dumps(payload)}")
        if getattr(self.args, "speaker", False):
            port = int(payload.get("bindPort") or 7004)
            await self._start_talkback_listener(port)
        return self.gen_response(
            "ChangeTalkbackSettings", response_to=m["messageId"], payload=payload
        )

    async def _start_talkback_listener(self, port: int) -> None:
        if getattr(self, "_talkback_transport", None):
            return
        logger = self.logger
        bridge = None
        if getattr(self.args, "talkback_bridge", False) and getattr(
            self.args, "reolink_ai_host", None
        ):
            from unifi.talkback import TalkbackBridge

            bridge = TalkbackBridge(
                f"rtsp://{self.args.reolink_ai_host}:554/h264Preview_01_main",
                self.args.reolink_ai_user,
                self.args.reolink_ai_password,
                logger,
            )
            logger.info("Talkback bridge enabled (AAC -> G.711 -> ONVIF backchannel)")

        class _Probe(asyncio.DatagramProtocol):
            count = 0

            def datagram_received(self, data: bytes, addr) -> None:
                _Probe.count += 1
                if bridge:
                    bridge.feed(data)
                if _Probe.count <= 20 or _Probe.count % 200 == 0:
                    hdr = ""
                    if len(data) >= 12:
                        hdr = (
                            f" rtp v={data[0] >> 6} pt={data[1] & 0x7F}"
                            f" seq={int.from_bytes(data[2:4], 'big')}"
                            f" ts={int.from_bytes(data[4:8], 'big')}"
                            f" ssrc={int.from_bytes(data[8:12], 'big'):08x}"
                        )
                    logger.info(
                        f"talkback udp #{_Probe.count} from {addr[0]}:{addr[1]}"
                        f" len={len(data)}{hdr} head={data[:16].hex()}"
                    )

        loop = asyncio.get_running_loop()
        self._talkback_transport, _ = await loop.create_datagram_endpoint(
            _Probe, local_addr=("0.0.0.0", port)
        )
        self.logger.info(f"Talkback UDP listener on 0.0.0.0:{port}")

    def get_base_ffmpeg_args(self, stream_index: str = "") -> str:
        # No -use_wallclock_as_timestamps: stamping packets with network
        # ARRIVAL time makes audio PTS bursty (TCP-interleaved RTSP
        # delivers in bursts) — audible as crackle/dropouts. The camera's
        # RTP clock gives exactly-spaced timestamps; clock_sync's periodic
        # onClockSync ties them to wall time for Protect.
        base_args = [
            "-avoid_negative_ts",
            "make_zero",
            "-fflags",
            "+genpts+discardcorrupt",
        ]

        try:
            output = subprocess.check_output(["ffmpeg", "-h", "full"])
            if b"stimeout" in output:
                base_args.append("-stimeout 15000000")
            else:
                base_args.append("-timeout 15000000")
        except subprocess.CalledProcessError:
            self.logger.exception("Could not check for ffmpeg options")

        # Keep decoded frames on the selected GPU for scaling and encoding.
        prefix = ""
        if self._hw_transcoding(stream_index) or self._lo_h265_transcoding(
            stream_index
        ):
            device = shlex.quote(self.args.hw_device)
            if self._hw_backend() == "vaapi":
                # Automatic decoder threading can exhaust FFmpeg 6 VA-API
                # surface pools on workers with many CPUs. Decode on the GPU
                # with one submission thread; QSV/passthrough stay unchanged.
                prefix = (
                    f"-hwaccel vaapi -hwaccel_device {device}"
                    " -hwaccel_output_format vaapi -threads 1 "
                )
            else:
                # Let ffmpeg select the decoder for either H.264 or HEVC.
                prefix = f"-hwaccel qsv -qsv_device {device} "
        return prefix + " ".join(base_args)

    async def video_command(self, stream_index, stream_name):
        clock = getattr(self, "_recording_clock", None)
        source = await self.get_stream_source(stream_index)
        output_args = self.get_extra_ffmpeg_args(stream_index)
        ffmpeg = (
            f"ffmpeg -nostdin -loglevel error -y"
            f" {self.get_base_ffmpeg_args(stream_index)} -rtsp_transport"
            f" {self.args.rtsp_transport} -i {shlex.quote(source)}"
            f" {output_args} {self.get_audio_resync_args(stream_index)}"
            f" -metadata streamName={stream_name}"
        )
        clock_sync = f"{sys.executable} -u -m unifi.clock_sync"
        if self._needs_flv_timestamps:
            clock_sync += " --write-timestamps"
        hevc = self._emits_h265(stream_index)
        if stream_index == "video1" and clock:
            # Exact matching uses the unmodified video PTS.
            options = shlex.split(output_args)
            video_codec = next((
                value for flag, value in reversed(list(zip(options, options[1:])))
                if flag in ("-c", "-codec", "-c:v", "-codec:v")
            ), None)
            enabled = video_codec == "copy" and urllib.parse.urlsplit(source).scheme in ("rtsp", "rtsps")
            port, session = clock.begin(timing_supported=enabled)
            if enabled:
                codec = "hevc" if hevc else "h264"
                return (
                    f"{clock_sync} --detector-video-port {port} --detector-video-session {session}"
                    f" --video-codec {codec} --ffmpeg-command {shlex.quote(ffmpeg)}"
                )
        # Convert Enhanced-RTMP HEVC tags to Protect's codec-id-8 framing.
        hevc_filter = f"{sys.executable} -m unifi.hevc_flv | " if hevc else ""
        return f"{ffmpeg} -f flv - | {hevc_filter}{clock_sync}"

    async def start_video_stream(
        self, stream_index: str, stream_name: str, destination: tuple[str, int]
    ):
        has_spawned = stream_index in self._ffmpeg_handles
        is_dead = has_spawned and self._ffmpeg_handles[stream_index].poll() is not None

        if not has_spawned or is_dead:
            if is_dead:
                self.stop_video_stream(stream_index)
            pipeline = await self.video_command(stream_index, stream_name)
            cmd = f"{pipeline} | nc {destination[0]} {destination[1]}"

            if is_dead:
                self.logger.warn(f"Previous ffmpeg process for {stream_index} died.")

            # Shell quoting can split a password across quote transitions, so
            # redacting the assembled command cannot reliably hide credentials.
            self.logger.info(f"Spawning ffmpeg for {stream_index} ({stream_name})")
            # start_new_session: the whole pipeline (ffmpeg, the
            # hevc_flv/clock_sync helpers, nc) shares one process
            # group so stop_video_stream can tear it down as a unit
            # instead of orphaning ffmpeg when only the shell is killed.
            self._stream_meta[stream_index] = (stream_name, destination)
            driver = getattr(self.args, "vaapi_driver", None)
            environment = os.environ.copy()
            if driver:
                environment["LIBVA_DRIVER_NAME"] = driver
            self._ffmpeg_handles[stream_index] = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                env=environment,
                shell=True,
                start_new_session=True,
            )

    def stop_video_stream(self, stream_index: str):
        if stream_index == "video1" and (clock := getattr(self, "_recording_clock", None)):
            clock.reset()
        handle = self._ffmpeg_handles.pop(stream_index, None)
        self._stream_meta.pop(stream_index, None)
        if handle is None:
            return
        self.logger.info(f"Stopping stream {stream_index}")
        self.stop_process_group(handle)

    @staticmethod
    def stop_process_group(handle: subprocess.Popen):
        # start_new_session makes the original PID the group ID even if the
        # shell has already exited and its pipeline members are still alive.
        try:
            os.killpg(handle.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        handle.wait(timeout=2)

    async def close(self):
        self.logger.info("Cleaning up instance")
        await self._stop_managed_sidecar()
        if self._detector_provider() is not None:
            await self._stop_external_detector_watchers()
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        self._cancel_request_tasks()
        try:
            await self.trigger_motion_stop()
        finally:
            self.close_streams()
            self._remove_scratch_files()

    def close_streams(self):
        for stream in list(self._ffmpeg_handles):
            self.stop_video_stream(stream)

    # --- stream watchdog -------------------------------------------------
    # ffmpeg feeds Protect through a shell pipeline
    # (ffmpeg | hevc_flv | clock_sync | nc). Popen tracks the *shell*, and
    # the shell lives as long as ffmpeg does, so poll() cannot see a stream
    # that is alive but delivering nothing — a collapsing camera uplink
    # (ffmpeg starved) or an NVR that dropped the FLV socket (nc gone). Both
    # silently stop recording. The watchdog restarts a stream that produces
    # no output for STREAM_SILENCE_LIMIT_SEC, or exited outright.
    STREAM_WATCHDOG_INTERVAL_SEC = 15
    STREAM_SILENCE_LIMIT_SEC = 45

    async def _watch_streams(self) -> None:
        progress: dict[str, tuple[int, float]] = {}
        try:
            while True:
                await asyncio.sleep(self.STREAM_WATCHDOG_INTERVAL_SEC)
                try:
                    await self._watchdog_tick(progress)
                except Exception:
                    self.logger.exception("Stream watchdog tick failed")
        except asyncio.CancelledError:
            raise

    async def _watchdog_tick(
        self, progress: dict[str, tuple[int, float]], now: Optional[float] = None
    ) -> None:
        now = time.time() if now is None else now
        for stream_index, handle in list(self._ffmpeg_handles.items()):
            meta = self._stream_meta.get(stream_index)
            if handle.poll() is not None:
                self.logger.warning(
                    f"Stream {stream_index} pipeline exited"
                    f" (rc={handle.returncode}); restarting"
                )
                progress.pop(stream_index, None)
                if meta:
                    await self.start_video_stream(stream_index, meta[0], meta[1])
                continue
            produced = self._stream_output_bytes(stream_index)
            if produced is None:
                continue  # can't measure output here; never a false restart
            prev = progress.get(stream_index)
            if prev is None or produced > prev[0]:
                progress[stream_index] = (produced, now)
                continue
            silent_for = now - prev[1]
            if silent_for >= self.STREAM_SILENCE_LIMIT_SEC:
                self.logger.warning(
                    f"Stream {stream_index} produced no output for"
                    f" {int(silent_for)}s; forcing restart"
                )
                progress.pop(stream_index, None)
                self.stop_video_stream(stream_index)
                if meta:
                    await self.start_video_stream(stream_index, meta[0], meta[1])

    def _stream_output_bytes(self, stream_index: str) -> Optional[int]:
        """Total bytes written by the pipeline for a stream, or None.

        Sums wchar across every descendant of the tracked shell (ffmpeg and
        the nc/helper stages). A healthy stream advances this every second;
        a stalled one flatlines. Returns None off Linux / without /proc so
        the watchdog degrades to exit-detection only.
        """
        handle = self._ffmpeg_handles.get(stream_index)
        if handle is None:
            return None
        total = 0
        seen = False
        for pid in self._descendant_pids(handle.pid):
            try:
                with open(f"/proc/{pid}/io") as f:
                    for line in f:
                        if line.startswith("wchar:"):
                            total += int(line.split()[1])
                            seen = True
                            break
            except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
                continue
        return total if seen else None

    @staticmethod
    def _descendant_pids(root: int) -> list[int]:
        try:
            pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
        except OSError:
            return []
        children: dict[int, list[int]] = {}
        for pid in pids:
            try:
                with open(f"/proc/{pid}/stat") as f:
                    data = f.read()
                # comm (field 2) may contain spaces/parens; ppid follows ')'.
                ppid = int(data[data.rindex(")") + 1 :].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            children.setdefault(ppid, []).append(pid)
        out: list[int] = []
        stack = list(children.get(root, []))
        while stack:
            pid = stack.pop()
            out.append(pid)
            stack.extend(children.get(pid, []))
        return out
